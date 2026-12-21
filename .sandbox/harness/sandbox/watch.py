"""Watch a path and re-run a job whenever it changes."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from .core import append_history, format_result, signature, write_report
from .providers import execute_spec


def watch(
    spec,
    path: str,
    interval: float,
    debounce: float,
    history: Path,
    last_report: Path,
    exit_on_fail: bool,
    stream=None,
):
    stream = stream or sys.stdout
    path = str(Path(path).resolve())
    if not Path(path).exists():
        raise SystemExit(f"watch path not found: {path}")

    runs = 0

    def run_once():
        nonlocal runs
        runs += 1
        result = execute_spec(spec)
        report = write_report(result, last_report)
        append_history(history, result)
        stream.write("\n" + "=" * 70 + "\n")
        stream.write(f"run {runs} @ {result.started}\n")
        stream.write(format_result(result) + "\n")
        stream.write(f"  report: {report}\n")
        stream.flush()
        return result

    stream.write(f"watching {path} (interval={interval:g}s, debounce={debounce:g}s)\n")
    stream.flush()

    # Run once immediately so the watcher gives feedback right away.
    initial = run_once()
    last_run_sig = signature(path)
    prev_sig = last_run_sig
    last_change = None

    try:
        while True:
            time.sleep(interval)
            now = time.time()
            current_sig = signature(path)

            if current_sig != last_run_sig:
                if current_sig != prev_sig:
                    last_change = now
                prev_sig = current_sig
                if last_change is not None and now - last_change >= debounce:
                    last_run_sig = current_sig
                    last_change = None
                    result = run_once()
                    if exit_on_fail and not result.ok():
                        stream.write("exiting (--exit-on-fail)\n")
                        break
            else:
                prev_sig = current_sig
                last_change = None
    except KeyboardInterrupt:
        stream.write(f"\nwatcher stopped after {runs} run(s)\n")