"""Run a declarative application check: install, server, browser flow, tests.

The manifest is JSON and is deliberately small: a root, optional install/setup
commands, an optional server command plus a health URL, a browser flow, and
optional shell/API tests. The runner creates an isolated virtual environment,
starts the server on a free port, drives a real browser over CDP or Playwright,
runs the tests, and writes a report plus logs/screenshots into an output
directory. Every phase is optional, but at least one of server/url or a browser
flow/test must be present.

Example manifest (see app.example.json)::

    {
      "name": "example-web",
      "root": ".",
      "install": ["${PYTHON} -m pip install -e ."],
      "server": ["${PYTHON}", "-m", "myapp", "--port", "$PORT", "--db", "$DB"],
      "health": "/health",
      "browser": "auto",
      "flow": {
        "start": "/",
        "steps": [
          {"action": "wait_for_text", "text": "Hello"},
          {"action": "screenshot", "value": "home.png"}
        ]
      }
    }
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .core import Result, execute

TOOLS_DIR = Path(__file__).resolve().parent / "tools"
CDP_RUNNER = TOOLS_DIR / "cdp_flow.js"
PLAYWRIGHT_RUNNER = TOOLS_DIR / "playwright_flow.py"

ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


class AppError(RuntimeError):
    pass


@dataclass
class AppSpec:
    name: str
    root: str = "."
    python: Optional[str] = None
    venv: bool = True
    install: list = field(default_factory=list)
    setup: list = field(default_factory=list)
    server: Optional[list] = None
    url: Optional[str] = None
    health: str = "/api/health"
    ready_timeout: float = 30.0
    browser: str = "auto"
    flow: dict = field(default_factory=dict)
    flow_file: Optional[str] = None
    tests: list = field(default_factory=list)
    timeout: float = 180.0
    env: dict = field(default_factory=dict)
    artifacts: list = field(default_factory=list)
    chrome: Optional[str] = None
    email_prefix: str = "sandbox-qa"
    email_domain: str = "example.com"
    fail_on_page_error: bool = True
    fail_on_console_error: bool = False
    fail_on_failed_request: bool = False
    manifest_path: str = ""
    raw: dict = field(default_factory=dict, repr=False)


def _as_list(value: Any, label: str) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, list):
        return [str(item) for item in value]
    raise AppError(f"{label} must be a string or list of strings")


def _load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AppError(f"manifest not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise AppError(f"manifest is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AppError(f"manifest must be a JSON object: {path}")
    return data


def load_manifest(path: str | Path) -> AppSpec:
    path = Path(path).resolve()
    raw = _load_json(path)
    name = str(raw.get("name") or path.stem)
    flow = raw.get("flow")
    flow_file = raw.get("flow_file")
    if flow_file:
        flow_path = (path.parent / str(flow_file)).resolve()
        flow = _load_json(flow_path)
    if flow is None:
        flow = {}
    if not isinstance(flow, dict):
        raise AppError("flow must be a JSON object")
    spec = AppSpec(
        name=name,
        root=str((path.parent / str(raw.get("root", "."))).resolve()),
        python=raw.get("python"),
        venv=bool(raw.get("venv", True)),
        install=_as_list(raw.get("install"), "install"),
        setup=_as_list(raw.get("setup"), "setup"),
        server=_as_list(raw.get("server"), "server") or None,
        url=raw.get("url"),
        health=str(raw.get("health", "/api/health")),
        ready_timeout=float(raw.get("ready_timeout", 30)),
        browser=str(raw.get("browser", "auto")).lower(),
        flow=flow,
        flow_file=str(flow_file) if flow_file else None,
        tests=_as_list(raw.get("tests"), "tests"),
        timeout=float(raw.get("timeout", 180)),
        env={str(k): str(v) for k, v in (raw.get("env") or {}).items()},
        artifacts=[str(p) for p in (raw.get("artifacts") or [])],
        chrome=raw.get("chrome"),
        email_prefix=str(raw.get("email_prefix", "sandbox-qa")),
        email_domain=str(raw.get("email_domain", "example.com")),
        fail_on_page_error=bool(raw.get("fail_on_page_error", True)),
        fail_on_console_error=bool(raw.get("fail_on_console_error", False)),
        fail_on_failed_request=bool(raw.get("fail_on_failed_request", False)),
        manifest_path=str(path),
        raw=raw,
    )
    if spec.browser not in {"auto", "cdp", "playwright", "none"}:
        raise AppError(f"browser must be auto, cdp, playwright or none: {spec.browser}")
    if not spec.server and not spec.url and not spec.flow and not spec.tests:
        raise AppError("manifest needs server/url, a flow, or tests")
    return spec


def _expand(value: str, variables: dict[str, str]) -> str:
    def replace(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        if key not in variables:
            raise AppError(f"unexpanded ${{{key}}} in command; known variables: {', '.join(sorted(variables))}")
        return variables[key]

    return ENV_RE.sub(replace, value)


def _expand_argv(argv: list, variables: dict[str, str]) -> list:
    return [_expand(str(item), variables) for item in argv]


def _ensure_python(argv: list, python: str) -> list:
    """Use the app virtualenv for obvious interpreter/pip commands."""
    if not argv:
        return argv
    joined = " ".join(argv)
    if "${PYTHON}" in joined:
        return argv
    if argv[0] in {"python", "python3", "pip", "pip3"}:
        return [python] + argv[1:]
    return argv


def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _ensure_venv(spec: AppSpec, root: Path, log_path: Path) -> tuple[str, Path]:
    if spec.python:
        return spec.python, root / ".sandbox" / "system-python"
    if not spec.venv:
        return sys.executable, root / ".sandbox" / "system-python"
    venv = root / ".sandbox" / "venv"
    python = _venv_python(venv)
    if python.exists():
        return str(python), venv
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"\n--- creating virtualenv {venv} ---\n")
        log.flush()
        result = subprocess.run(
            [sys.executable, "-m", "venv", str(venv)],
            stdout=log, stderr=subprocess.STDOUT, text=True,
        )
    if result.returncode != 0 or not python.exists():
        raise AppError(f"could not create virtualenv at {venv}; see {log_path}")
    return str(python), venv


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(url: str, process: subprocess.Popen, log_path: Path, timeout: float) -> None:
    deadline = time.time() + timeout
    last_error = "not ready"
    while time.time() < deadline:
        if process.poll() is not None:
            tail = _tail(log_path, 4000)
            raise AppError(f"server exited with code {process.returncode} before becoming healthy:\n{tail}")
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if 200 <= response.status < 400:
                    return
                last_error = f"HTTP {response.status}"
        except Exception as exc:  # connection refused, HTTP error, timeout
            last_error = str(exc)
        time.sleep(0.2)
    raise AppError(f"server did not become healthy at {url} within {timeout:g}s: {last_error}\n{_tail(log_path, 4000)}")


def _tail(path: Path, limit: int = 4000) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    return text[-limit:]


def _stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except Exception:
        try:
            process.terminate()
        except Exception:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except Exception:
            process.kill()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass


def _run_phase(
    label: str,
    argv: list,
    *,
    cwd: Path,
    env: dict,
    log_path: Path,
    timeout: float,
    variables: dict[str, str],
    python: str,
) -> Result:
    expanded = _expand_argv(_ensure_python(argv, python), variables)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    result = execute(
        expanded,
        cwd=str(cwd),
        env=env,
        timeout=timeout,
        log_path=str(log_path),
        target=f"app:{label}",
    )
    return result


def _subst_flow(flow: dict, variables: dict[str, str]) -> dict:
    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return _expand(value, variables)
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    return walk(flow)


def _ensure_playwright(python: str, log_path: Path) -> None:
    check = subprocess.run(
        [python, "-c", "import playwright, sys; sys.exit(0)"],
        capture_output=True, text=True,
    )
    if check.returncode != 0:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log:
            log.write("\n--- installing playwright ---\n")
            log.flush()
            install = subprocess.run(
                [python, "-m", "pip", "install", "playwright"],
                stdout=log, stderr=subprocess.STDOUT, text=True,
            )
        if install.returncode != 0:
            raise AppError(f"could not install playwright: {install.stdout[-2000:]}")
    with log_path.open("a", encoding="utf-8") as log:
        log.write("\n--- installing chromium ---\n")
        log.flush()
        install_args = [python, "-m", "playwright", "install", "chromium"]
        if os.name == "posix" and shutil.which("sudo"):
            sudo = subprocess.run(["sudo", "-n", "true"], capture_output=True)
            if sudo.returncode == 0:
                install_args.insert(-1, "--with-deps")
        installed = subprocess.run(install_args, stdout=log, stderr=subprocess.STDOUT, text=True)
    if installed.returncode != 0:
        raise AppError(f"could not install chromium: {installed.stdout[-2000:]}")


def _run_browser(
    spec: AppSpec,
    flow: dict,
    python: str,
    out_dir: Path,
    browser: str,
    timeout: float,
    base_url: str,
) -> dict:
    shots = out_dir / "screenshots"
    shots.mkdir(parents=True, exist_ok=True)
    flow_path = out_dir / "flow.json"
    flow_path.write_text(json.dumps(flow, indent=2) + "\n", encoding="utf-8")
    browser_report = out_dir / "browser-report.json"
    browser_log = out_dir / "browser.log"
    browser_log.write_text("", encoding="utf-8")

    if browser == "none":
        return {"ok": True, "engine": "none", "report": None, "log": None, "screenshots": []}

    if browser == "cdp":
        node = shutil.which("node")
        if not node:
            return {
                "ok": False,
                "engine": "cdp",
                "error": "node was not found; install Node 22+ or use --browser playwright",
                "report": None,
                "log": str(browser_log),
                "screenshots": [],
            }
        cmd = [
            node, str(CDP_RUNNER),
            "--url", base_url,
            "--flow", str(flow_path),
            "--out", str(browser_report),
            "--shots", str(shots),
            "--timeout-ms", str(int(timeout * 1000)),
        ]
        if spec.chrome:
            cmd += ["--chrome", spec.chrome]
        elif os.environ.get("CHROME_PATH"):
            cmd += ["--chrome", os.environ["CHROME_PATH"]]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30)
        browser_log.write_text(completed.stdout + "\n" + completed.stderr, encoding="utf-8")
        report = _read_json(browser_report)
        if report is None:
            return {
                "ok": False,
                "engine": "cdp",
                "error": f"CDP runner did not write a report; see {browser_log}\n{completed.stdout[-2000:]}{completed.stderr[-2000:]}",
                "report": None,
                "log": str(browser_log),
                "screenshots": [],
            }
        report["engine"] = "cdp"
        return report

    if browser == "playwright":
        try:
            _ensure_playwright(python, browser_log)
        except AppError as exc:
            return {"ok": False, "engine": "playwright", "error": str(exc), "report": None,
                    "log": str(browser_log), "screenshots": []}
        cmd = [
            python, str(PLAYWRIGHT_RUNNER),
            "--url", base_url,
            "--flow", str(flow_path),
            "--out", str(browser_report),
            "--shots", str(shots),
            "--timeout-ms", str(int(timeout * 1000)),
        ]
        engine = flow.get("browser") or "chromium"
        if engine in {"chromium", "firefox", "webkit"}:
            cmd += ["--browser", engine]
        completed = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30)
        browser_log.write_text(completed.stdout + "\n" + completed.stderr, encoding="utf-8")
        report = _read_json(browser_report)
        if report is None:
            return {
                "ok": False,
                "engine": "playwright",
                "error": f"Playwright runner did not write a report; see {browser_log}\n{completed.stdout[-2000:]}{completed.stderr[-2000:]}",
                "report": None,
                "log": str(browser_log),
                "screenshots": [],
            }
        report["engine"] = "playwright"
        return report

    return {"ok": False, "engine": browser, "error": f"unsupported browser engine: {browser}",
            "report": None, "log": str(browser_log), "screenshots": []}

def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def _app_failure(
    spec: AppSpec,
    out_dir: Path,
    message: str,
    *,
    phase: str = "",
    detail: Optional[dict] = None,
    started: float = 0.0,
    browser_report: Optional[dict] = None,
    test_results: Optional[list] = None,
) -> dict:
    report = {
        "ok": False,
        "name": spec.name,
        "phase": phase,
        "failure": {"message": message, **(detail or {})},
        "duration_s": round(time.time() - started, 3) if started else 0,
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "logs": {
            "output": str(out_dir / "output.log"),
            "server": str(out_dir / "server.log"),
            "browser": str(out_dir / "browser.log"),
        },
        "artifacts": [str(out_dir / "report.json")],
    }
    if browser_report is not None:
        report["browser"] = {
            "ok": bool(browser_report.get("ok")),
            "engine": browser_report.get("engine"),
            "report": str(out_dir / "browser-report.json"),
            "failure": browser_report.get("failure"),
            "page_errors": browser_report.get("page_errors", [])[:20],
            "console_errors": browser_report.get("console_errors", [])[:20],
            "failed_requests": browser_report.get("failed_requests", [])[:20],
            "screenshots": browser_report.get("screenshots", []),
        }
    if test_results is not None:
        report["tests"] = test_results
    return report


def run_app(
    spec: AppSpec,
    *,
    browser: Optional[str] = None,
    out_dir: Optional[str | Path] = None,
    chrome: Optional[str] = None,
) -> Result:
    started = time.time()
    root = Path(spec.root).resolve()
    if not root.exists():
        return Result(
            f"app:{spec.name}", ["sandbox", "app", spec.manifest_path], str(root), 2, 0.0, False,
            f"app root does not exist: {root}\n", note="missing app root",
        )
    selected_browser = (browser or spec.browser).lower()
    if selected_browser not in {"auto", "cdp", "playwright", "none"}:
        return Result(
            f"app:{spec.name}", ["sandbox", "app", spec.manifest_path], str(root), 2, 0.0, False,
            f"unsupported browser: {selected_browser}\n", note="bad browser selection",
        )

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S-%f")[:-3]
    if out_dir:
        run_dir = Path(out_dir).resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = root / ".sandbox" / "runs" / f"{stamp}-{os.getpid()}"
        run_dir.mkdir(parents=True, exist_ok=True)
    screenshots = run_dir / "screenshots"
    screenshots.mkdir(parents=True, exist_ok=True)
    output_log = run_dir / "output.log"
    output_log.write_text("", encoding="utf-8")

    def log_line(message: str) -> None:
        with output_log.open("a", encoding="utf-8") as handle:
            handle.write(f"\n[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {message}\n")

    log_line(f"app {spec.name} root={root} browser={selected_browser}")
    port = _free_port()
    db_path = run_dir / "app.db"
    if spec.server:
        base_url = f"http://127.0.0.1:{port}"
    elif spec.url:
        base_url = spec.url.rstrip("/")
    else:
        base_url = ""
    email = f"{spec.email_prefix}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ').lower()}@{spec.email_domain}"
    variables = {
        "RUN_DIR": str(run_dir),
        "OUT_DIR": str(run_dir),
        "ROOT": str(root),
        "NOW": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
        "PORT": str(port),
        "DB": str(db_path),
        "URL": base_url,
        "BASE_URL": base_url,
        "EMAIL": email,
    }
    variables.update({str(k): str(v) for k, v in spec.env.items()})
    if spec.chrome:
        variables["CHROME_PATH"] = spec.chrome

    python: Optional[str] = None
    venv_dir: Optional[Path] = None
    server_process: Optional[subprocess.Popen] = None
    browser_result: Optional[dict] = None
    test_results: list = []
    failure: Optional[dict] = None
    phase = "start"
    flow = _subst_flow(spec.flow, variables) if spec.flow else {}

    try:
        # Dependencies / environment.
        if spec.install or spec.setup:
            python, venv_dir = _ensure_venv(spec, root, run_dir / "venv.log")
            variables["PYTHON"] = python
            log_line(f"python={python} venv={venv_dir}")
            if spec.install:
                phase = "install"
                result = _run_phase(
                    "install", spec.install, cwd=root, env=os.environ.copy(),
                    log_path=run_dir / "install.log", timeout=min(spec.timeout, 300),
                    variables=variables, python=python,
                )
                if not result.ok():
                    failure = {
                        "message": f"install failed with exit code {result.exit_code}",
                        "output": _tail(Path(result.log_path), 4000) if result.log_path else result.output[-4000:],
                    }
            if not failure and spec.setup:
                phase = "setup"
                result = _run_phase(
                    "setup", spec.setup, cwd=root, env=os.environ.copy(),
                    log_path=run_dir / "setup.log", timeout=min(spec.timeout, 300),
                    variables=variables, python=python,
                )
                if not result.ok():
                    failure = {
                        "message": f"setup failed with exit code {result.exit_code}",
                        "output": _tail(Path(result.log_path), 4000) if result.log_path else result.output[-4000:],
                    }
        else:
            python, venv_dir = _ensure_venv(spec, root, run_dir / "venv.log")
            variables["PYTHON"] = python

        # Server (or an explicit external URL).
        if spec.server:
            phase = "server"
            server_log = run_dir / "server.log"
            server_argv = _expand_argv(_ensure_python(spec.server, python or sys.executable), variables)
            log_line(f"server: {' '.join(server_argv)} (port {port})")
            server_log.write_text("", encoding="utf-8")
            try:
                with server_log.open("w", encoding="utf-8") as log:
                    server_process = subprocess.Popen(
                        server_argv,
                        cwd=str(root),
                        env={**os.environ.copy(), **variables},
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        start_new_session=(os.name != "nt"),
                        text=True,
                        bufsize=1,
                    )
            except Exception as exc:
                failure = {"message": f"could not start server: {exc}"}
            if not failure:
                try:
                    health_url = base_url + spec.health
                    _wait_for_health(health_url, server_process, server_log, spec.ready_timeout)
                    log_line(f"server healthy at {health_url}")
                except AppError as exc:
                    failure = {"message": str(exc), "server_log": str(server_log)}
        elif not spec.url and selected_browser != "none" and flow:
            failure = {"message": "manifest has a browser flow but no server/url"}

        # Browser flow.
        if not failure and selected_browser != "none" and flow:
            phase = "browser"
            if selected_browser == "auto":
                check = subprocess.run([python, "-c", "import playwright"], capture_output=True, text=True)
                selected_browser = "playwright" if check.returncode == 0 else "cdp"
                log_line(f"auto browser -> {selected_browser}")
            if selected_browser == "cdp" and not shutil.which("node"):
                failure = {"message": "browser cdp requires Node 22+; install Node or use --browser playwright"}
            else:
                browser_result = _run_browser(spec, flow, python, run_dir, selected_browser, spec.timeout, base_url)
                if not browser_result.get("ok"):
                    failure = {
                        "message": browser_result.get("error") or "browser flow failed",
                        "step": (browser_result.get("failure") or {}).get("step"),
                        "action": (browser_result.get("failure") or {}).get("action"),
                    }

        # Tests (after the browser so a UI failure is reported first).
        if not failure and spec.tests:
            phase = "tests"
            for index, test in enumerate(spec.tests):
                test_log = run_dir / f"test-{index}.log"
                result = _run_phase(
                    f"test-{index}", test, cwd=root, env=os.environ.copy(),
                    log_path=test_log, timeout=min(spec.timeout, 300),
                    variables=variables, python=python,
                )
                test_results.append({
                    "command": test,
                    "ok": result.ok(),
                    "exit_code": result.exit_code,
                    "duration_s": round(result.duration, 3),
                    "log": str(test_log),
                    "output_tail": _tail(Path(result.log_path), 2000) if result.log_path else result.output[-2000:],
                })
                if not result.ok():
                    failure = {"message": f"test {index} failed with exit code {result.exit_code}",
                               "output": test_results[-1]["output_tail"]}
                    break

        if not failure:
            report = {
                "ok": True,
                "name": spec.name,
                "root": str(root),
                "platform": platform.platform(),
                "python": python,
                "venv": str(venv_dir) if venv_dir else None,
                "browser": {
                    "requested": browser or spec.browser,
                    "used": selected_browser,
                    "engine": (browser_result or {}).get("engine"),
                    "report": str(run_dir / "browser-report.json") if browser_result and browser_result.get("report") else None,
                    "screenshots": (browser_result or {}).get("screenshots", []),
                    "failure": (browser_result or {}).get("failure"),
                },
                "server": {
                    "command": spec.server,
                    "port": port if spec.server else None,
                    "url": base_url,
                    "healthy": bool(spec.server),
                },
                "flow": {"steps": len(flow.get("steps", [])), "report": str(run_dir / "browser-report.json") if browser_result else None},
                "tests": test_results,
                "artifacts": [str(run_dir / "report.json")],
                "duration_s": round(time.time() - started, 3),
            }
            _write_report(run_dir / "report.json", report)
            log_line(f"PASS app {spec.name} in {report['duration_s']}s")
            return Result(
                f"app:{spec.name}",
                ["sandbox", "app", spec.manifest_path],
                str(root),
                0,
                report["duration_s"],
                False,
                f"PASS app:{spec.name} browser={selected_browser} duration={report['duration_s']}s\n"
                f"run dir: {run_dir}\nreport: {run_dir / 'report.json'}",
                log_path=str(output_log),
                screenshot=_first_screenshot(screenshots),
                artifacts=[str(run_dir / "report.json"), str(run_dir / "browser-report.json"),
                           *sorted(str(p) for p in screenshots.glob("*.png"))],
                note="",
                started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
    except AppError as exc:
        failure = {"message": str(exc)}
    except Exception as exc:
        failure = {"message": f"unexpected runner error: {exc}", "type": type(exc).__name__}
    finally:
        if server_process is not None:
            _stop_process(server_process)

    failure = failure or {"message": "unknown failure"}
    report = _app_failure(
        spec, run_dir, failure.get("message", "app failed"),
        phase=phase, detail=failure, started=started, browser_report=browser_result,
        test_results=test_results or None,
    )
    report["duration_s"] = round(time.time() - started, 3)
    _write_report(run_dir / "report.json", report)
    log_line(f"FAIL app {spec.name} in {report['duration_s']}s: {failure.get('message')}")
    return Result(
        f"app:{spec.name}",
        ["sandbox", "app", spec.manifest_path],
        str(root),
        1,
        report["duration_s"],
        False,
        f"FAIL app:{spec.name} phase={phase} duration={report['duration_s']}s\n"
        f"  {failure.get('message')}\n"
        f"run dir: {run_dir}\nreport: {run_dir / 'report.json'}",
        log_path=str(output_log),
        screenshot=_first_screenshot(screenshots),
        artifacts=[str(run_dir / "report.json"), str(run_dir / "browser-report.json"),
                   *sorted(str(p) for p in screenshots.glob("*.png"))],
        note=failure.get("message", ""),
        started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

def _first_screenshot(screenshots: Path) -> Optional[str]:
    pngs = sorted(screenshots.glob("*.png"))
    return str(pngs[0]) if pngs else None