"""Cross-OS app checks: generate a GitHub Actions matrix and collect its reports.

The workflow runs the sandbox app runner on ubuntu-latest, macos-latest and
windows-latest. Each job installs the app, starts its server, drives the browser
flow with Playwright, and uploads .sandbox/out/. The matrix CLI dispatches the
workflow, waits for it, downloads the artifacts, and parses one report.json per
OS. It exits non-zero unless the GitHub run succeeded and every OS report is ok.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .core import Result

DEFAULT_OSES = ["ubuntu-latest", "macos-latest", "windows-latest"]
SAFE_NAME = re.compile(r"^[A-Za-z0-9._/-]+$")


class MatrixError(RuntimeError):
    pass


def _run(cmd: list, cwd: Optional[str | Path] = None, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise MatrixError(f"command not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise MatrixError(f"command timed out after {timeout:g}s: {' '.join(cmd)}") from exc


def _gh(args: list, cwd: Optional[str | Path] = None) -> str:
    result = _run(["gh", *args], cwd=cwd)
    if result.returncode != 0:
        raise MatrixError(f"gh {' '.join(args)} failed ({result.returncode}):\n{result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def _gh_json(args: list, cwd: Optional[str | Path] = None) -> object:
    output = _gh(args, cwd=cwd)
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise MatrixError(f"gh {' '.join(args)} returned non-JSON output: {output[:2000]}") from exc


def _copy_harness(repo: Path, harness_dir: Path) -> Path:
    package = Path(__file__).resolve().parent
    target = repo / harness_dir / "sandbox"
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        package,
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".venv", "venv"),
    )
    return target


def _workflow_yaml(
    name: str,
    manifest_name: str,
    harness_dir: str,
    out_dir: str,
    browser: str,
    oses: list,
) -> str:
    os_json = json.dumps(oses)
    template = """name: @@NAME@@
on:
  workflow_dispatch:
    inputs:
      os_list:
        description: JSON array of GitHub runners
        required: false
        default: '@@OS_JSON@@'
permissions:
  contents: read
jobs:
  app:
    name: app (${{ matrix.os }})
    runs-on: ${{ matrix.os }}
    strategy:
      fail-fast: false
      matrix:
        os: ${{ fromJson(inputs.os_list) }}
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Cache Playwright browsers
        uses: actions/cache@v4
        with:
          path: |
            ~/.cache/ms-playwright
            ~/Library/Caches/ms-playwright
            ~/AppData/Local/ms-playwright
          key: playwright-browsers-${{ runner.os }}-v1
      - name: Run sandbox app
        env:
          PYTHONPATH: ${{ github.workspace }}/@@HARNESS_DIR@@
        run: python -m sandbox run app @@MANIFEST_NAME@@ --browser @@BROWSER@@ --out-dir @@OUT_DIR@@ --report @@OUT_DIR@@/cli-report.json
      - name: Upload sandbox report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: sandbox-${{ matrix.os }}
          path: @@OUT_DIR@@/
          if-no-files-found: warn
"""
    return (
        template.replace("@@NAME@@", name)
        .replace("@@OS_JSON@@", os_json)
        .replace("@@HARNESS_DIR@@", harness_dir)
        .replace("@@MANIFEST_NAME@@", manifest_name)
        .replace("@@BROWSER@@", browser)
        .replace("@@OUT_DIR@@", out_dir)
    )


def matrix_init(
    repo: str | Path,
    manifest: str | Path,
    *,
    manifest_name: str = "sandbox-app.json",
    harness_dir: str = ".sandbox/harness",
    out_dir: str = ".sandbox/out",
    workflow_name: str = "sandbox-matrix",
    oses: Optional[list] = None,
    browser: str = "playwright",
    force: bool = False,
) -> dict:
    repo = Path(repo).resolve()
    manifest = Path(manifest).resolve()
    if not repo.is_dir():
        raise MatrixError(f"repo does not exist: {repo}")
    if not manifest.is_file():
        raise MatrixError(f"manifest does not exist: {manifest}")
    if not SAFE_NAME.match(manifest_name) or not SAFE_NAME.match(harness_dir) or not SAFE_NAME.match(out_dir):
        raise MatrixError("manifest_name, harness_dir and out_dir must be simple paths (letters, digits, . _ / -)")
    if not SAFE_NAME.match(workflow_name):
        raise MatrixError(f"workflow_name must match {SAFE_NAME.pattern}: {workflow_name}")
    if browser not in {"cdp", "playwright", "auto", "none"}:
        raise MatrixError(f"browser must be cdp, playwright, auto or none: {browser}")
    oses = list(oses or DEFAULT_OSES)
    if not oses:
        raise MatrixError("oses must not be empty")

    harness_target = repo / harness_dir / "sandbox"
    manifest_target = repo / manifest_name
    workflow_path = repo / ".github" / "workflows" / f"{workflow_name}.yml"
    if not force and (harness_target.exists() or manifest_target.exists() or workflow_path.exists()):
        raise MatrixError(
            "refusing to overwrite generated files without --force: "
            f"{harness_target}, {manifest_target}, {workflow_path}"
        )

    _copy_harness(repo, Path(harness_dir))
    manifest_target.write_text(manifest.read_text(encoding="utf-8"), encoding="utf-8")
    workflow_path.parent.mkdir(parents=True, exist_ok=True)
    workflow_path.write_text(
        _workflow_yaml(workflow_name, manifest_name, harness_dir, out_dir, browser, oses),
        encoding="utf-8",
    )

    return {
        "repo": str(repo),
        "manifest": str(manifest_target),
        "harness": str(repo / harness_dir),
        "workflow": str(workflow_path),
        "workflow_name": workflow_name,
        "manifest_name": manifest_name,
        "harness_dir": harness_dir,
        "out_dir": out_dir,
        "browser": browser,
        "oses": oses,
        "commands": [
            f"git -C {repo} add {manifest_name} {harness_dir} .github/workflows/{workflow_name}.yml",
            f"git -C {repo} commit -m \"Add cross-OS sandbox matrix\"",
            f"git -C {repo} push",
            f"sandbox matrix run --repo {repo} --workflow {workflow_name} --ref main",
        ],
    }


def _parse_gh_time(value: str) -> datetime:
    # GitHub returns ISO-8601 with a Z; datetime.fromisoformat handles it in 3.11+.
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _wait_for_run(workflow: str, ref: str, since: datetime, timeout: float = 180) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = _gh_json(
            ["run", "list", "--workflow", workflow, "--branch", ref, "--limit", "10",
             "--json", "databaseId,createdAt,conclusion,status,url"],
        )
        for run in runs or []:
            try:
                created = _parse_gh_time(run["createdAt"])
            except Exception:
                continue
            if created >= since.replace(microsecond=0) - timedelta(seconds=5):
                return run
        time.sleep(5)
    raise MatrixError(f"no new workflow run appeared for {workflow} on {ref} within {timeout:g}s")


def _poll_run(run_id: int, timeout: float = 1800, log: Optional[list] = None) -> dict:
    deadline = time.time() + timeout
    last_status = None
    while time.time() < deadline:
        data = _gh_json(["run", "view", str(run_id), "--json", "status,conclusion,jobs,url"])
        status = data.get("status")
        if status != last_status:
            last_status = status
            if log is not None:
                log.append(f"run {run_id}: status={status} conclusion={data.get('conclusion')}")
            print(f"run {run_id}: {status} conclusion={data.get('conclusion')}", flush=True)
        if status == "completed":
            return data
        time.sleep(15)
    raise MatrixError(f"run {run_id} did not finish within {timeout:g}s")


def _artifact_rows(artifact_dir: Path, oses: list) -> list:
    rows = []
    reports = sorted(artifact_dir.rglob("report.json"))
    by_os: dict[str, dict] = {}
    for report_path in reports:
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        artifact = report_path.parent.name
        os_name = artifact[8:] if artifact.startswith("sandbox-") else artifact
        by_os[os_name] = {
            "os": os_name,
            "ok": bool(report.get("ok")),
            "browser": (report.get("browser") or {}).get("engine") or (report.get("browser") or {}).get("used") or "",
            "duration_s": report.get("duration_s"),
            "failure": (report.get("failure") or {}).get("message") if not report.get("ok") else "",
            "report": str(report_path),
        }
    for os_name in oses:
        row = by_os.get(os_name)
        if row is None:
            row = {"os": os_name, "ok": False, "browser": "", "duration_s": None,
                   "failure": "missing app report artifact", "report": None}
        rows.append(row)
    for os_name, row in sorted(by_os.items()):
        if os_name not in oses:
            rows.append(row)
    return rows


def _table(rows: list) -> str:
    lines = ["OS                 APP    BROWSER   DURATION   FAILURE"]
    lines.append("-" * 78)
    for row in rows:
        app = "PASS" if row["ok"] else "FAIL"
        browser = row.get("browser") or "-"
        duration = f"{row['duration_s']:.1f}s" if isinstance(row.get("duration_s"), (int, float)) else "-"
        failure = (row.get("failure") or "").replace("\n", " ")[:120]
        lines.append(f"{row['os']:<19} {app:<6} {browser:<9} {duration:<10} {failure}")
    return "\n".join(lines)


def matrix_run(
    repo: str | Path,
    workflow: str,
    *,
    ref: str = "main",
    oses: Optional[list] = None,
    artifact_dir: str | Path = ".sandbox/artifacts",
    timeout: float = 1800,
    wait_timeout: float = 180,
) -> Result:
    repo = Path(repo).resolve()
    artifact_dir = Path(artifact_dir).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    oses = list(oses or DEFAULT_OSES)
    log_path = artifact_dir / "matrix.log"
    log_lines: list[str] = []

    def log(message: str) -> None:
        print(message, flush=True)
        log_lines.append(message)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(message + "\n")
        except OSError:
            pass

    started = time.time()
    log(f"matrix repo={repo} workflow={workflow} ref={ref} os={','.join(oses)}")
    try:
        auth = _run(["gh", "auth", "status"])
        if auth.returncode != 0:
            raise MatrixError("gh is not authenticated; run `gh auth login` (and grant workflow scope if this repo needs it)")
        owner_repo = _gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=repo)
        log(f"repository={owner_repo}")

        trigger = datetime.now(timezone.utc).replace(microsecond=0)
        dispatch = _run(
            ["gh", "workflow", "run", workflow, "--ref", ref, "-f", f"os_list={json.dumps(oses)}"],
            cwd=repo,
        )
        if dispatch.returncode != 0:
            raise MatrixError(f"gh workflow run failed:\n{dispatch.stderr.strip() or dispatch.stdout.strip()}")
        log(f"dispatched: {(dispatch.stdout or dispatch.stderr).strip()[:2000]}")

        run = _wait_for_run(workflow, ref, trigger, timeout=wait_timeout)
        run_id = int(run["databaseId"])
        log(f"run id={run_id} url={run.get('url', '')}")
        data = _poll_run(run_id, timeout=timeout, log=log_lines)
        conclusion = data.get("conclusion")
        log(f"run conclusion={conclusion}")

        download = _run(["gh", "run", "download", str(run_id), "--dir", str(artifact_dir)], cwd=repo)
        if download.returncode != 0:
            log(f"artifact download failed: {download.stderr.strip()[:2000]}")
        rows = _artifact_rows(artifact_dir, oses)
        table = _table(rows)
        log(table)
        all_ok = conclusion == "success" and all(row["ok"] for row in rows if row["os"] in oses)
        if not all_ok:
            log("matrix result: FAIL (missing/failed OS report(s))")
        else:
            log("matrix result: PASS")
        return Result(
            f"matrix:{workflow}",
            ["sandbox", "matrix", "run", "--repo", str(repo), "--workflow", workflow, "--ref", ref],
            str(repo),
            0 if all_ok else 1,
            round(time.time() - started, 3),
            False,
            f"{table}\n\nrun: {data.get('url', '')}\nconclusion: {conclusion}\nartifacts: {artifact_dir}",
            log_path=str(log_path),
            artifacts=[str(artifact_dir), *[row["report"] for row in rows if row.get("report")]],
            note="" if all_ok else "one or more OS reports missing or failing",
            started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    except MatrixError as exc:
        log(f"MATRIX ERROR: {exc}")
        return Result(
            f"matrix:{workflow}",
            ["sandbox", "matrix", "run", "--repo", str(repo), "--workflow", workflow, "--ref", ref],
            str(repo),
            2,
            round(time.time() - started, 3),
            False,
            f"MATRIX ERROR: {exc}\n\n{log_text(log_lines)}",
            log_path=str(log_path),
            artifacts=[str(artifact_dir)],
            note=str(exc),
            started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    except Exception as exc:
        log(f"MATRIX UNEXPECTED ERROR: {type(exc).__name__}: {exc}")
        return Result(
            f"matrix:{workflow}",
            ["sandbox", "matrix", "run", "--repo", str(repo), "--workflow", workflow, "--ref", ref],
            str(repo),
            2,
            round(time.time() - started, 3),
            False,
            f"MATRIX UNEXPECTED ERROR: {type(exc).__name__}: {exc}\n\n{log_text(log_lines)}",
            log_path=str(log_path),
            artifacts=[str(artifact_dir)],
            note=f"{type(exc).__name__}: {exc}",
            started=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )


def log_text(lines: list) -> str:
    return "\n".join(lines)