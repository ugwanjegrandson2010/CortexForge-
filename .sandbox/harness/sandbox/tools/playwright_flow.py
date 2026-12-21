#!/usr/bin/env python3
"""Playwright implementation of the same JSON browser flow used by the CDP runner.

Installed by the app runner when the browser engine is playwright. The flow
schema is identical to sandbox/tools/cdp_flow.js so a manifest can run locally
on CDP and in CI on Playwright (or vice versa) without changes.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a JSON browser flow with Playwright")
    parser.add_argument("--url", required=True, help="base URL")
    parser.add_argument("--flow", required=True, help="flow JSON path")
    parser.add_argument("--out", default="playwright-report.json")
    parser.add_argument("--shots", default="shots")
    parser.add_argument("--browser", default="", help="chromium, firefox or webkit")
    parser.add_argument("--timeout-ms", type=int, default=120000)
    parser.add_argument("--headed", action="store_true")
    return parser.parse_args()


def build_report(engine: str, browser: str, start_url: str) -> dict:
    return {
        "ok": False,
        "engine": engine,
        "browser": browser,
        "start_url": start_url,
        "final_url": "",
        "final_title": "",
        "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "finished": "",
        "duration_s": 0,
        "steps": [],
        "page_errors": [],
        "console_errors": [],
        "failed_requests": [],
        "screenshots": [],
        "failure": None,
    }


def run_flow(
    flow: dict,
    base_url: str,
    shots: Path,
    browser_name: str,
    timeout_ms: int,
    headed: bool,
    out_path: Path,
) -> int:
    started = time.time()
    report = build_report("playwright", browser_name, base_url)
    report["timeout_ms"] = timeout_ms
    report["fail_on_page_error"] = flow.get("fail_on_page_error", True) is not False
    report["fail_on_console_error"] = flow.get("fail_on_console_error") is True
    report["fail_on_failed_request"] = flow.get("fail_on_failed_request") is True

    shots.mkdir(parents=True, exist_ok=True)
    browser = None
    context = None
    page = None
    playwright_sync = None
    current_step = None
    failure = None
    deadline = time.time() + timeout_ms / 1000

    try:
        playwright_sync = sync_playwright()
        playwright = playwright_sync.start()
        launcher = {
            "chromium": playwright.chromium,
            "firefox": playwright.firefox,
            "webkit": playwright.webkit,
        }.get(browser_name, playwright.chromium)
        browser = launcher.launch(headless=not headed)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        def on_page_error(error: Any) -> None:
            report["page_errors"].append(str(error))

        def on_console(message: Any) -> None:
            if message.type == "error":
                report["console_errors"].append(message.text)

        def on_request_failed(request: Any) -> None:
            report["failed_requests"].append({"url": request.url, "error_text": request.failure})

        page.on("pageerror", on_page_error)
        page.on("console", on_console)
        page.on("requestfailed", on_request_failed)

        start_url = flow.get("start") or "/"
        if not start_url.startswith("http"):
            start_url = base_url.rstrip("/") + "/" + start_url.lstrip("/")
        report["start_url"] = start_url
        page.goto(start_url, wait_until="load")
        page.wait_for_timeout(200)

        for index, step in enumerate(flow.get("steps", [])):
            if time.time() > deadline:
                failure = {"step": index, "action": step.get("action"), "message": f"flow timed out after {timeout_ms}ms"}
                break
            action = step.get("action")
            current_step = {
                "index": index,
                "action": action,
                "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            step_started = time.time()
            step_timeout = int(step.get("timeout_ms") or min(30000, max(1000, timeout_ms - int((time.time() - started) * 1000))))
            try:
                if action == "goto":
                    value = step.get("value") or "/"
                    url = value if value.startswith("http") else base_url.rstrip("/") + "/" + value.lstrip("/")
                    page.goto(url, wait_until="load")
                    page.wait_for_timeout(200)
                    report["final_url"] = url
                    result = {"ok": True, "detail": f"navigated to {url}"}
                elif action == "click":
                    selector = step["selector"]
                    page.locator(selector).first.click(timeout=step_timeout)
                    result = {"ok": True, "detail": f"clicked {selector}"}
                elif action == "click_text":
                    text = step.get("value") or step.get("text")
                    page.get_by_text(text, exact=False).first.click(timeout=step_timeout)
                    result = {"ok": True, "detail": f"clicked text {text!r}"}
                elif action == "fill":
                    selector = step["selector"]
                    page.locator(selector).first.fill(str(step.get("value", "")), timeout=step_timeout)
                    result = {"ok": True, "detail": f"filled {selector}"}
                elif action in {"wait", "assert_visible"}:
                    selector = step["selector"]
                    page.locator(selector).first.wait_for(state="visible", timeout=step_timeout)
                    result = {"ok": True, "detail": f"visible: {selector}"}
                elif action in {"wait_for_text", "assert_text"}:
                    text = step.get("text") or step.get("value")
                    selector = step.get("selector")
                    page.wait_for_function(
                        """args => {
                            const [text, selector] = args;
                            const scope = selector ? document.querySelector(selector) : document.body;
                            if (!scope) return false;
                            const norm = (value) => (value || '').replace(/\\s+/g, ' ').trim();
                            return norm(scope.innerText).toLowerCase().includes(
                                text.replace(/\\s+/g, ' ').trim().toLowerCase()
                            );
                        }""",
                        arg=[text, selector],
                        timeout=step_timeout,
                    )
                    result = {"ok": True, "detail": f"text found: {text}"}
                elif action == "screenshot":
                    name = step.get("value") or f"screenshot-{int(time.time())}.png"
                    path = shots / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(path), full_page=False)
                    report["screenshots"].append(str(path))
                    result = {"ok": True, "detail": str(path), "screenshot": str(path)}
                elif action == "eval":
                    value = page.evaluate(f"() => ({step['value']})")
                    rendered = value if isinstance(value, str) else json.dumps(value)
                    result = {"ok": True, "detail": str(rendered or "")[:500]}
                elif action == "press":
                    selector = step["selector"]
                    page.locator(selector).first.press(step["key"], timeout=step_timeout)
                    result = {"ok": True, "detail": f"pressed {step['key']}"}
                else:
                    raise ValueError(f"unknown flow action: {action}")
            except Exception as exc:
                failure = {"step": index, "action": action, "message": str(exc)}
                break

            current_step["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            current_step["duration_ms"] = int((time.time() - step_started) * 1000)
            current_step["ok"] = True
            current_step["detail"] = result.get("detail", "")
            if result.get("screenshot"):
                report["screenshots"].append(result["screenshot"])
            report["steps"].append(current_step)

        if failure is None:
            try:
                report["final_url"] = page.url
                report["final_title"] = page.title()
                if report["fail_on_page_error"] and report["page_errors"]:
                    raise RuntimeError(f"page errors: {report['page_errors'][0]}")
                if report["fail_on_console_error"] and report["console_errors"]:
                    raise RuntimeError(f"console errors: {report['console_errors'][0]}")
                if report["fail_on_failed_request"] and report["failed_requests"]:
                    raise RuntimeError(f"failed requests: {report['failed_requests'][0]['url']}")
                report["ok"] = True
            except Exception as exc:
                failure = {"step": None, "action": None, "message": str(exc)}
    except Exception as exc:
        if failure is None:
            failure = {
                "step": current_step["index"] if current_step else None,
                "action": current_step["action"] if current_step else None,
                "message": str(exc),
            }
    finally:
        if failure is not None and page is not None:
            try:
                failure_shot = shots / "failure.png"
                page.screenshot(path=str(failure_shot), full_page=False)
                report["screenshots"].append(str(failure_shot))
            except Exception:
                pass
        report["ok"] = failure is None
        report["failure"] = failure
        report["duration_s"] = round(time.time() - started, 3)
        report["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright_sync is not None:
            try:
                playwright_sync.stop()
            except Exception:
                pass
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"{'PASS' if report['ok'] else 'FAIL'} playwright flow in {report['duration_s']}s")
        if failure is not None:
            print(f"  step {failure['step']} ({failure['action']}): {failure['message']}")
    return 0 if report["ok"] else 1

def main() -> int:
    args = parse_args()
    flow = json.loads(Path(args.flow).read_text(encoding="utf-8"))
    browser_name = args.browser or flow.get("browser") or "chromium"
    if browser_name not in {"chromium", "firefox", "webkit"}:
        browser_name = "chromium"
    return run_flow(
        flow,
        args.url.rstrip("/"),
        Path(args.shots),
        browser_name,
        args.timeout_ms,
        args.headed,
        Path(args.out),
    )


if __name__ == "__main__":
    raise SystemExit(main())