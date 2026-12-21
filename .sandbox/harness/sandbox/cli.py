"""Command-line interface for the sandbox harness."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path

from .app import load_manifest, run_app
from .matrix import DEFAULT_OSES, matrix_init, matrix_run
from .core import (
    Spec,
    collect_artifacts,
    default_report_path,
    format_result,
    read_history,
    write_report,
)
from .providers import android_check, execute_spec
from .watch import watch


def _env_pairs(pairs):
    result = {}
    for item in pairs or []:
        if "=" not in item:
            raise argparse.ArgumentTypeError(f"expected K=V, got {item!r}")
        key, value = item.split("=", 1)
        result[key] = value
    return result


def _strip_dashdash(args):
    if args and args[0] == "--":
        args = args[1:]
    return args


def _report(result, path):
    report = write_report(result, path)
    print(format_result(result))
    print(f"  report: {report}")
    return 0 if result.ok() else 1


def cmd_run(args):
    argv = _strip_dashdash(getattr(args, "cmd", None))
    if not argv:
        print("run: missing command (use: sandbox run TARGET -- CMD ...)", file=sys.stderr)
        raise SystemExit(2)
    spec = Spec(
        target=args.target,
        argv=argv,
        workdir=args.workdir,
        env=_env_pairs(args.env),
        timeout=args.timeout,
        screenshot=args.screenshot,
        log_path=args.log,
    )
    result = execute_spec(spec)
    if args.artifact:
        result = collect_artifacts(result, args.artifact)
    return _report(result, args.report or default_report_path())


def cmd_web(args):
    spec = Spec(
        target="web",
        argv=[args.url],
        workdir=args.workdir,
        env=_env_pairs(args.env),
        timeout=args.timeout,
        screenshot=args.screenshot,
        log_path=args.log,
        window=args.window,
    )
    result = execute_spec(spec)
    return _report(result, args.report or default_report_path())


def cmd_android(args):
    result = android_check(
        args.serial,
        args.apk,
        args.package,
        args.activity,
        args.wait,
        args.screenshot,
        args.logcat,
        args.timeout,
    )
    return _report(result, args.report or default_report_path())


def _parse_oses(value: str) -> list:
    return [item.strip() for item in str(value).split(",") if item.strip()]


def cmd_matrix_init(args):
    repo = Path(args.repo).resolve()
    manifest = Path(args.manifest).resolve() if args.manifest else None
    if manifest is None:
        for candidate in (repo / "sandbox-app.json", repo / ".sandbox" / "app.json"):
            if candidate.exists():
                manifest = candidate
                break
    if manifest is None:
        print("error: --manifest is required (or place sandbox-app.json/.sandbox/app.json in the repo)", file=sys.stderr)
        return 2
    info = matrix_init(
        repo,
        manifest,
        manifest_name=args.manifest_name,
        harness_dir=args.harness_dir,
        out_dir=args.out_dir,
        workflow_name=args.workflow_name,
        oses=_parse_oses(args.os),
        browser=args.browser,
        force=args.force,
    )
    print("matrix init ok")
    print(f"  manifest: {info['manifest']}")
    print(f"  harness:  {info['harness']}")
    print(f"  workflow: {info['workflow']}")
    print(f"  browser:  {info['browser']}  oses: {', '.join(info['oses'])}")
    print("next:")
    for command in info["commands"]:
        print(f"  $ {command}")
    return 0


def cmd_matrix_run(args):
    result = matrix_run(
        args.repo,
        args.workflow,
        ref=args.ref,
        oses=_parse_oses(args.os),
        artifact_dir=args.artifact_dir,
        timeout=args.timeout,
        wait_timeout=args.wait_timeout,
    )
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(format_result(result))
        print(f"  report: {report_path}")
    return 0 if result.ok() else 1


def cmd_app(args):
    spec = load_manifest(args.manifest)
    if args.timeout:
        spec.timeout = args.timeout
    if args.browser:
        spec.browser = args.browser
    if args.chrome:
        spec.chrome = args.chrome
    result = run_app(
        spec,
        browser=args.browser,
        out_dir=args.out_dir,
        chrome=args.chrome,
    )
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return 0 if result.ok() else 1
    print(format_result(result))
    print(f"  report: {report_path}")
    if args.out_dir:
        app_report = Path(args.out_dir).resolve() / "report.json"
        if app_report.exists():
            print(f"  app report: {app_report}")
    return 0 if result.ok() else 1


def cmd_watch(args):
    if args.target == "web":
        if not args.url:
            raise SystemExit("watch web requires --url URL")
        spec = Spec(
            target="web",
            argv=[args.url],
            workdir=args.workdir,
            env=_env_pairs(args.env),
            timeout=args.timeout,
            screenshot=args.screenshot,
            log_path=args.log,
            window=args.window,
        )
    else:
        argv = _strip_dashdash(getattr(args, "cmd", None))
        if not argv:
            print("watch: missing command (use: sandbox watch TARGET --path DIR -- CMD ...)", file=sys.stderr)
            raise SystemExit(2)
        spec = Spec(
            target=args.target,
            argv=argv,
            workdir=args.workdir,
            env=_env_pairs(args.env),
            timeout=args.timeout,
            screenshot=args.screenshot,
            log_path=args.log,
            window=args.window,
        )
    watch(
        spec,
        args.path,
        args.interval,
        args.debounce,
        Path(args.history),
        Path(args.report),
        args.exit_on_fail,
    )
    return 0


def cmd_report(args):
    data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(data, indent=2))
        return 0
    status = "PASS" if data.get("ok") else ("TIMEOUT" if data.get("timed_out") else "FAIL")
    print(f"{status}  target={data.get('target')} exit={data.get('exit_code')} duration={data.get('duration_s')}s")
    print(f"  cmd: {shlex.join(data.get('argv', []))}")
    if data.get("note"):
        print(f"  note: {data['note']}")
    if data.get("log_path"):
        print(f"  log: {data['log_path']}")
    if data.get("screenshot"):
        print(f"  screenshot: {data['screenshot']}")
    if args.show_output:
        lines = (data.get("output") or "").splitlines()[-40:]
        print("  output (tail):")
        for line in lines:
            print(f"   {line}")
    return 0 if data.get("ok") else 1


def cmd_history(args):
    entries = read_history(args.history, args.limit)
    if not entries:
        print("no runs recorded")
        return 0
    for entry in entries:
        mark = "PASS" if entry.get("ok") else "FAIL"
        print(
            f"{entry.get('ts', '?')}  {mark}  {entry.get('target')}  "
            f"exit={entry.get('exit_code')}  {entry.get('duration_s', 0):.2f}s  "
            f"{shlex.join(entry.get('argv', []))}"
        )
    return 0


def build_parser(include_command=True):
    parser = argparse.ArgumentParser(
        prog="sandbox",
        description="Run and watch app checks across targets with headless artifacts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a command in a target")
    run.add_argument("target", help="local, docker:IMAGE, android[SERIAL], vm:IMAGE")
    run.add_argument("--workdir")
    run.add_argument("--env", action="append", metavar="K=V")
    run.add_argument("--timeout", type=float)
    run.add_argument("--log")
    run.add_argument("--screenshot")
    run.add_argument("--artifact", action="append", metavar="PATH")
    run.add_argument("--report")
    if include_command:
        run.add_argument("cmd", nargs=argparse.REMAINDER)
    run.set_defaults(func=cmd_run)

    web = sub.add_parser("web", help="headless browser check of a URL")
    web.add_argument("url")
    web.add_argument("--screenshot", default=".sandbox/screenshot.png")
    web.add_argument("--window", default="1024x768", metavar="WxH")
    web.add_argument("--workdir")
    web.add_argument("--env", action="append", metavar="K=V")
    web.add_argument("--timeout", type=float)
    web.add_argument("--log")
    web.add_argument("--report")
    web.set_defaults(func=cmd_web)

    android = sub.add_parser("android", help="install/launch an APK and capture a screenshot + logcat")
    android.add_argument("--serial")
    android.add_argument("--apk", required=True)
    android.add_argument("--package", required=True)
    android.add_argument("--activity", required=True)
    android.add_argument("--wait", type=float, default=5.0)
    android.add_argument("--screenshot", default=".sandbox/android.png")
    android.add_argument("--logcat", type=int, default=50)
    android.add_argument("--timeout", type=float, default=30.0)
    android.add_argument("--log")
    android.add_argument("--report")
    android.set_defaults(func=cmd_android)

    app = sub.add_parser("app", help="run a declarative app check (server + browser flow + tests)")
    app.add_argument("manifest")
    app.add_argument("--browser", choices=["auto", "cdp", "playwright", "none"])
    app.add_argument("--out-dir")
    app.add_argument("--report", default=".sandbox/last-app.json")
    app.add_argument("--chrome")
    app.add_argument("--timeout", type=float)
    app.add_argument("--json", action="store_true")
    app.set_defaults(func=cmd_app)

    matrix = sub.add_parser("matrix", help="cross-OS GitHub Actions matrix")
    matrix_sub = matrix.add_subparsers(dest="matrix_command", required=True)

    mi = matrix_sub.add_parser("init", help="generate harness/manifest/workflow for a cross-OS matrix")
    mi.add_argument("repo", nargs="?", default=".")
    mi.add_argument("--manifest")
    mi.add_argument("--manifest-name", default="sandbox-app.json")
    mi.add_argument("--harness-dir", default=".sandbox/harness")
    mi.add_argument("--out-dir", default=".sandbox/out")
    mi.add_argument("--workflow-name", default="sandbox-matrix")
    mi.add_argument("--os", default="ubuntu-latest,macos-latest,windows-latest")
    mi.add_argument("--browser", default="playwright", choices=["cdp", "playwright", "auto", "none"])
    mi.add_argument("--force", action="store_true")
    mi.set_defaults(func=cmd_matrix_init)

    mr = matrix_sub.add_parser("run", help="dispatch, wait for and collect a matrix run")
    mr.add_argument("--repo", default=".")
    mr.add_argument("--workflow", default="sandbox-matrix")
    mr.add_argument("--ref", default="main")
    mr.add_argument("--os", default="ubuntu-latest,macos-latest,windows-latest")
    mr.add_argument("--artifact-dir", default=".sandbox/artifacts")
    mr.add_argument("--timeout", type=float, default=1800)
    mr.add_argument("--wait-timeout", type=float, default=180)
    mr.add_argument("--report", default=".sandbox/last-matrix.json")
    mr.add_argument("--json", action="store_true")
    mr.set_defaults(func=cmd_matrix_run)

    watchp = sub.add_parser("watch", help="re-run a job when files change")
    watchp.add_argument("target", help="local, docker:IMAGE, android[SERIAL], vm:IMAGE, or web")
    watchp.add_argument("--path", required=True)
    watchp.add_argument("--url", help="required when target is web")
    watchp.add_argument("--interval", type=float, default=1.0)
    watchp.add_argument("--debounce", type=float, default=0.5)
    watchp.add_argument("--workdir")
    watchp.add_argument("--env", action="append", metavar="K=V")
    watchp.add_argument("--timeout", type=float)
    watchp.add_argument("--screenshot")
    watchp.add_argument("--log")
    watchp.add_argument("--window", default="1024x768")
    watchp.add_argument("--history", default=".sandbox/history.jsonl")
    watchp.add_argument("--report", default=".sandbox/last.json")
    watchp.add_argument("--exit-on-fail", action="store_true")
    if include_command:
        watchp.add_argument("cmd", nargs=argparse.REMAINDER)
    watchp.set_defaults(func=cmd_watch)

    report = sub.add_parser("report", help="print a run report JSON")
    report.add_argument("file")
    report.add_argument("--show-output", action="store_true")
    report.add_argument("--json", action="store_true")
    report.set_defaults(func=cmd_report)

    history = sub.add_parser("history", help="show recent watch history")
    history.add_argument("--history", default=".sandbox/history.jsonl")
    history.add_argument("--limit", type=int, default=20)
    history.set_defaults(func=cmd_history)

    return parser


def main(argv=None):
    parser = build_parser(include_command=False)
    raw = list(sys.argv[1:] if argv is None else argv)
    command = None
    if "--" in raw:
        split = raw.index("--")
        option_argv, command = raw[:split], raw[split + 1:]
    else:
        option_argv = raw
    args = parser.parse_args(option_argv)
    if command is not None:
        if getattr(args, "command", None) not in ("run", "watch"):
            parser.error("this command does not take a child command")
        args.cmd = command
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())