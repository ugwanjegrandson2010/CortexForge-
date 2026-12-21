"""Execution providers (targets) for the sandbox harness."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .core import Result, Spec, execute, default_log_path


def parse_target(target: str):
    if target == "local":
        return "local", None
    if target == "web":
        return "web", None
    if target.startswith("docker:"):
        image = target.split(":", 1)[1]
        if not image:
            raise ValueError("docker target needs an image, e.g. docker:python:3.12")
        return "docker", image
    if target == "android" or target.startswith("android:"):
        serial = target.split(":", 1)[1] if ":" in target else None
        return "android", serial
    if target.startswith("vm:"):
        image = target.split(":", 1)[1]
        if not image:
            raise ValueError("vm target needs an image path")
        return "vm", image
    raise ValueError(f"unknown target: {target}")


def _log(spec: Spec) -> str:
    return spec.log_path or str(default_log_path())


def _cwd(spec: Spec) -> str:
    return spec.workdir or os.getcwd()


def run_local(spec: Spec) -> Result:
    return execute(
        spec.argv,
        cwd=_cwd(spec),
        env=spec.env,
        timeout=spec.timeout,
        log_path=_log(spec),
        target=spec.target,
    )


def run_docker(spec: Spec) -> Result:
    _, image = parse_target(spec.target)
    if not shutil.which("docker"):
        return Result(
            spec.target, spec.argv, _cwd(spec), 127, 0.0, False,
            "docker: executable not found\n", log_path=_log(spec),
            note="docker not installed",
        )
    argv = ["docker", "run", "--rm", "-v", f"{_cwd(spec)}:/work", "-w", "/work", "-e", "HOME=/tmp"]
    for key, value in (spec.env or {}).items():
        argv += ["-e", f"{key}={value}"]
    argv += [image] + list(spec.argv)
    return execute(
        argv, cwd=_cwd(spec), timeout=spec.timeout,
        log_path=_log(spec), target=spec.target,
    )


def run_android(spec: Spec) -> Result:
    _, serial = parse_target(spec.target)
    adb = ["adb"] + (["-s", serial] if serial else [])
    if not shutil.which("adb"):
        return Result(
            spec.target, spec.argv, _cwd(spec), 127, 0.0, False,
            "adb: executable not found\n", log_path=_log(spec),
            note="adb not installed",
        )
    shell_argv = adb + ["shell", "sh", "-c", shlex.join(spec.argv)]
    result = execute(
        shell_argv, cwd=_cwd(spec), env=spec.env, timeout=spec.timeout,
        log_path=_log(spec), target=spec.target,
    )
    if spec.screenshot:
        cap = subprocess.run(adb + ["exec-out", "screencap", "-p"], capture_output=True)
        if cap.returncode == 0 and cap.stdout:
            Path(spec.screenshot).parent.mkdir(parents=True, exist_ok=True)
            Path(spec.screenshot).write_bytes(cap.stdout)
            result.screenshot = spec.screenshot
        else:
            stderr = cap.stderr.decode(errors="replace") if isinstance(cap.stderr, bytes) else (cap.stderr or "")
            result.note = (result.note + " " if result.note else "") + f"screencap failed: {err.strip()}"
            if result.ok():
                result.exit_code = 1
    return result


def run_web(spec: Spec) -> Result:
    url = spec.argv[0] if spec.argv else ""
    exe = shutil.which("firefox") or shutil.which("firefox-esr")
    if not exe:
        return Result(
            spec.target, spec.argv, _cwd(spec), 127, 0.0, False,
            "firefox: executable not found\n", log_path=_log(spec),
            note="firefox not installed",
        )
    if not spec.screenshot:
        spec.screenshot = ".sandbox/screenshot.png"
    Path(spec.screenshot).parent.mkdir(parents=True, exist_ok=True)
    profile = tempfile.mkdtemp(prefix="sandbox-ff-")
    try:
        window_arg = spec.window.replace("x", ",") if "x" in spec.window else spec.window
        argv = [
            exe, "--headless", "--no-remote", "--profile", profile,
            "--screenshot", spec.screenshot,
            "--window-size", window_arg,
            url,
        ]
        env = dict(spec.env or {})
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        result = execute(
            argv, cwd=_cwd(spec), env=env, timeout=spec.timeout,
            log_path=_log(spec), target=spec.target,
        )
        if not os.path.exists(spec.screenshot) or os.path.getsize(spec.screenshot) == 0:
            result.exit_code = 1
            result.note = (result.note + " " if result.note else "") + "firefox did not produce a screenshot"
        else:
            result.screenshot = spec.screenshot
        return result
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def run_vm(spec: Spec) -> Result:
    _, image = parse_target(spec.target)
    if not shutil.which("qemu-system-x86_64"):
        return Result(
            spec.target, spec.argv, _cwd(spec), 127, 0.0, False,
            "qemu-system-x86_64: executable not found\n", log_path=_log(spec),
            note="QEMU not installed; install qemu-system-x86 and provide a disk image",
        )
    if not os.path.exists("/dev/kvm"):
        return Result(
            spec.target, spec.argv, _cwd(spec), 127, 0.0, False,
            "qemu-system-x86_64 found but /dev/kvm is missing\n",
            log_path=_log(spec), note="no KVM; full-system emulation will be very slow",
        )
    argv = [
        "qemu-system-x86_64", "-m", "1024", "-nographic",
        "-drive", f"file={image},format=raw",
    ] + list(spec.argv)
    return execute(
        argv, cwd=_cwd(spec), env=spec.env, timeout=spec.timeout,
        log_path=_log(spec), target=spec.target,
    )


def _android_result(target, apk, lines, duration, screenshot, note):
    return Result(
        target, [apk], os.getcwd(), 0 if not note else 1, duration, False,
        "\n".join(lines) + "\n", screenshot=screenshot, note=note,
    )


def android_check(serial, apk, package, activity, wait, screenshot, logcat_lines, timeout):
    target = "android-check"
    started = time.time()
    if not shutil.which("adb"):
        return Result(target, [apk or ""], os.getcwd(), 127, 0.0, False,
                      "adb: executable not found\n", note="adb not installed")
    if not apk or not os.path.isfile(apk):
        return Result(target, [apk or ""], os.getcwd(), 2, 0.0, False,
                      f"APK not found: {apk}\n", note="missing APK")
    if not package:
        return Result(target, [apk], os.getcwd(), 2, 0.0, False,
                      "package is required\n", note="missing --package")
    if not activity:
        return Result(target, [apk], os.getcwd(), 2, 0.0, False,
                      "activity is required\n", note="missing --activity")

    adb = ["adb"] + (["-s", serial] if serial else [])
    lines = []
    ok = True

    def step(args):
        nonlocal ok
        try:
            proc = subprocess.run(adb + args, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            lines.append(f"$ adb {' '.join(args)}\nTIMEOUT")
            ok = False
            return None
        lines.append(f"$ adb {' '.join(args)}\n{(proc.stdout or '') + (proc.stderr or '')}".rstrip())
        if proc.returncode != 0:
            ok = False
        return proc

    step(["install", "-r", apk])
    if not ok:
        return _android_result(target, apk, lines, time.time() - started, screenshot, "install failed")

    step(["shell", "am", "start", "-W", "-S", "-n", f"{package}/{activity}"])
    if not ok:
        return _android_result(target, apk, lines, time.time() - started, screenshot, "activity start failed")

    if wait and wait > 0:
        time.sleep(wait)

    if screenshot:
        cap = subprocess.run(adb + ["exec-out", "screencap", "-p"], capture_output=True)
        if cap.returncode == 0 and cap.stdout:
            Path(screenshot).parent.mkdir(parents=True, exist_ok=True)
            Path(screenshot).write_bytes(cap.stdout)
        else:
            ok = False
            lines.append("screencap failed")

    step(["logcat", "-d", "-t", str(logcat_lines)])
    return _android_result(
        target, apk, lines, time.time() - started, screenshot,
        "" if ok else "one or more steps failed",
    )


def execute_spec(spec: Spec) -> Result:
    kind, value = parse_target(spec.target)
    if kind == "local":
        return run_local(spec)
    if kind == "docker":
        return run_docker(spec)
    if kind == "android":
        return run_android(spec)
    if kind == "web":
        return run_web(spec)
    if kind == "vm":
        return run_vm(spec)
    raise ValueError(kind)