"""Core execution, reporting, and change detection for the sandbox harness."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

EXCLUDE_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".sandbox",
    ".gradle",
    ".m2",
    ".cache",
    "build",
    "dist",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _state_base() -> Path:
    return Path(".sandbox")


def ensure_state_dir(base: Optional[Path] = None) -> Path:
    base = Path(base or _state_base())
    (base / "logs").mkdir(parents=True, exist_ok=True)
    return base


def default_log_path(base: Optional[Path] = None) -> Path:
    base = ensure_state_dir(base)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    return base / "logs" / f"run-{stamp}.log"


def default_report_path(base: Optional[Path] = None) -> Path:
    base = Path(base or _state_base())
    base.mkdir(parents=True, exist_ok=True)
    return base / "last.json"


@dataclass
class Spec:
    target: str
    argv: list
    workdir: Optional[str] = None
    env: dict = field(default_factory=dict)
    timeout: Optional[float] = None
    screenshot: Optional[str] = None
    log_path: Optional[str] = None
    window: str = "1024x768"


@dataclass
class Result:
    target: str
    argv: list
    cwd: str
    exit_code: int
    duration: float
    timed_out: bool = False
    output: str = ""
    log_path: Optional[str] = None
    screenshot: Optional[str] = None
    artifacts: list = field(default_factory=list)
    note: str = ""
    started: str = ""

    def ok(self) -> bool:
        return (not self.timed_out) and self.exit_code == 0

    def to_dict(self) -> dict:
        return {
            "started": self.started or utcnow(),
            "target": self.target,
            "argv": self.argv,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "duration_s": round(self.duration, 3),
            "timed_out": self.timed_out,
            "ok": self.ok(),
            "note": self.note,
            "log_path": self.log_path,
            "screenshot": self.screenshot,
            "artifacts": self.artifacts,
            "output": self.output,
        }


def _find_executable(name: str) -> bool:
    if os.path.sep in name:
        return os.path.isfile(name) and os.access(name, os.X_OK)
    return shutil.which(name) is not None


def execute(
    argv,
    cwd=None,
    env=None,
    timeout: Optional[float] = None,
    stream=None,
    log_path: Optional[str] = None,
    target: str = "?",
) -> Result:
    """Run a command, stream combined output, capture it, enforce a timeout."""
    stream = stream or sys.stdout
    argv = [str(a) for a in argv]
    t0 = time.time()
    started = utcnow()
    cwd = cwd or os.getcwd()

    if not argv:
        return Result(target, [], cwd, 2, 0.0, False, "empty command\n", target=target, note="no command")

    if not _find_executable(argv[0]):
        msg = f"{argv[0]}: command not found\n"
        if log_path:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            Path(log_path).write_text(msg, encoding="utf-8")
        return Result(
            target, argv, cwd, 127, time.time() - t0, False, msg,
            log_path=log_path, note="executable not found", started=started,
        )

    full_env = os.environ.copy()
    if env:
        full_env.update({str(k): str(v) for k, v in env.items()})

    log_file = None
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "w", encoding="utf-8")

    lines = []
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=full_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        if log_file:
            log_file.write(f"failed to start: {exc}\n")
            log_file.close()
        return Result(
            target, argv, cwd, 127, time.time() - t0, False,
            f"failed to start: {exc}\n", log_path=log_path,
            note="failed to start process", started=started,
        )

    def reader():
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            stream.write(line)
            stream.flush()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()

    timed_out = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = proc.wait()
        timed_out = True
        rc = 124

    thread.join(timeout=2)
    duration = time.time() - t0
    output = "".join(lines)

    if log_file:
        log_file.write(output)
        log_file.close()

    return Result(
        target=target,
        argv=argv,
        cwd=cwd,
        exit_code=rc,
        duration=duration,
        timed_out=timed_out,
        output=output,
        log_path=str(log_path) if log_path else None,
        started=started,
    )


def write_report(result: Result, path: Optional[Path] = None) -> Path:
    path = Path(path or default_report_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
    return path


def format_result(result: Result) -> str:
    status = "PASS" if result.ok() else ("TIMEOUT" if result.timed_out else "FAIL")
    lines = [
        f"{status}  target={result.target} exit={result.exit_code} duration={result.duration:.2f}s"
    ]
    lines.append(f"  cmd: {shlex.join(result.argv)}")
    if result.note:
        lines.append(f"  note: {result.note}")
    if result.log_path:
        lines.append(f"  log: {result.log_path}")
    if result.screenshot:
        lines.append(f"  screenshot: {result.screenshot}")
    if result.artifacts:
        lines.append("  artifacts: " + ", ".join(result.artifacts))
    return "\n".join(lines)


def collect_artifacts(result: Result, paths: Iterable[str], base: str = ".sandbox/artifacts") -> Result:
    base_dir = Path(base)
    base_dir.mkdir(parents=True, exist_ok=True)
    for raw in paths:
        src = Path(raw)
        if not src.exists():
            continue
        dest = base_dir / src.name
        if src.is_dir():
            shutil.copytree(src, dest, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dest)
        result.artifacts.append(str(dest))
    return result


def signature(path: str, excludes: Iterable[str] = EXCLUDE_DIRS) -> str:
    """Cheap content signature: relative path + size + mtime_ns for every file."""
    digest = hashlib.sha1()
    excludes = set(excludes)
    for root, dirs, files in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in excludes)
        for name in sorted(files):
            full = os.path.join(root, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            digest.update(f"{os.path.relpath(full, path)}\n{st.st_size}\n{st.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def append_history(path, result: Result) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": result.started or utcnow(),
        "target": result.target,
        "argv": result.argv,
        "exit_code": result.exit_code,
        "duration_s": round(result.duration, 3),
        "ok": result.ok(),
        "timed_out": result.timed_out,
        "log_path": result.log_path,
        "screenshot": result.screenshot,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def read_history(path, limit: int = 20) -> list:
    path = Path(path)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries[-limit:]