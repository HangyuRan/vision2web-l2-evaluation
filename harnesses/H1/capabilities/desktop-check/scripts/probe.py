#!/usr/bin/env python3
"""Drive local desktop frontend scenarios, optionally starting the delivered launcher."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error, expect, sync_playwright


DESKTOP = {"width": 1920, "height": 1080}
NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")
PAINT = """() => {
    if (document.querySelector('vite-error-overlay')) return false;
    const root = document.querySelector('main, [role=main], #root, #app') || document.body;
    const visibleMedia = [...root.querySelectorAll('img, canvas, video')].some(e =>
        e.getBoundingClientRect().width >= 100 && e.getBoundingClientRect().height >= 80 &&
        (!(e instanceof HTMLImageElement) || e.naturalWidth > 0));
    return root.innerText.trim().length >= 20 || visibleMedia;
}"""
IMAGES = """() => {
    const imgs = [...document.images].filter(i => (i.currentSrc || i.getAttribute('src')) &&
        (i.getAttribute('loading') !== 'lazy' ||
         (i.getBoundingClientRect().bottom > 0 && i.getBoundingClientRect().top < innerHeight) || i.complete));
    return {
        broken: imgs.filter(i => i.complete && !i.naturalWidth).map(i => i.currentSrc || i.src).slice(0, 12),
        pending: imgs.filter(i => !i.complete).length
    };
}"""


def run_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError(f"invalid scenario or capture name: {name!r}")
    return name


def local_path(path):
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise ValueError(f"expected a same-origin path, got {path!r}")
    return path


def origin(url):
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


def same_origin(url, base):
    scheme, host, port = origin(url)
    base_scheme, base_host, base_port = origin(base)
    loopback = {"localhost", "127.0.0.1", "::1"}
    return (scheme == base_scheme and port == base_port
            and (host == base_host or host in loopback and base_host in loopback))


def port_busy():
    for family, address in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as client:
                client.settimeout(.15)
                if client.connect_ex((address, 3000)) == 0:
                    return True
        except OSError:
            continue
    return False


@contextmanager
def serve(workspace, out, timeout):
    launcher = workspace / "start.sh"
    if not launcher.is_file() or not launcher.stat().st_size:
        raise ValueError(f"missing or empty launcher: {launcher}")
    if port_busy():
        raise ValueError("port 3000 is already listening; stop the existing server first")
    with (out / "server.log").open("wb") as log:
        process = subprocess.Popen(["bash", str(launcher)], cwd=workspace, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = monotonic() + timeout
            while monotonic() < deadline:
                if process.poll() is not None:
                    raise ValueError(f"launcher exited {process.returncode}; read server.log")
                if port_busy():
                    break
                sleep(.15)
            else:
                raise ValueError("launcher did not bind port 3000; read server.log")
            yield "http://localhost:3000"
        finally:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            except ProcessLookupError:
                process.wait()


def locator_for(page, target):
    if isinstance(target, str):
        return page.locator(target)
    if not isinstance(target, dict):
        raise ValueError("target must be a CSS selector or a locator object")
    if "role" in target:
        locator = page.get_by_role(target["role"], name=target.get("name"),
                                   exact=target.get("exact", True))
    elif "label" in target:
        locator = page.get_by_label(target["label"], exact=target.get("exact", True))
    else:
        locator = page.locator(target["css"])
    if "nth" in target:
        locator = locator.nth(target["nth"])
    return locator


def load_page(page, base, path):
    target = urljoin(base, local_path(path))
    previous = urlsplit(page.url)
    destination = urlsplit(target)
    response = page.goto(target, wait_until="domcontentloaded")
    if (response is None and same_origin(previous.geturl(), base)
            and (previous.path, previous.query) == (destination.path, destination.query)
            and (previous.fragment or destination.fragment)):
        page.wait_for_url(lambda url: url == target, wait_until="domcontentloaded")
        return
    check_response(response, base)


def check_response(response, base):
    if response is None or not response.ok or not same_origin(response.url, base):
        raise ValueError(f"navigation did not return a successful local document: {response.url if response else 'no response'}")


def screenshot(page, out, name, full=False):
    path = out / f"{run_name(name)}.png"
    page.screenshot(path=str(path), full_page=full, animations="disabled")
    return path.name


def run_step(page, base, step, out, scenario, timeout):
    action = step["do"]
    if action == "goto":
        load_page(page, base, step["path"])
    elif action == "reload":
        check_response(page.reload(wait_until="domcontentloaded"), base)
    elif action == "url":
        path = local_path(step["path"])
        wanted = urlsplit(path)

        def matches(url):
            parts = urlsplit(url)
            return (same_origin(url, base) and parts.path == wanted.path
                    and (not wanted.query or parts.query == wanted.query)
                    and (not wanted.fragment or parts.fragment == wanted.fragment))

        try:
            page.wait_for_url(matches, wait_until="domcontentloaded")
        except Error as exc:
            raise ValueError(f"expected URL {path!r}, observed {page.url}") from exc
    elif action == "capture":
        return screenshot(page, out, f'{scenario}-{run_name(step["name"])}', step.get("full", False))
    else:
        locator = locator_for(page, step["target"])
        if action == "click":
            locator.click()
        elif action == "download":
            with page.expect_download(timeout=timeout) as event:
                locator.click()
            download = event.value
            failure = download.failure()
            if failure:
                raise ValueError(f"download failed: {failure}")
            if "filename" in step and download.suggested_filename != step["filename"]:
                raise ValueError(f"expected download {step['filename']!r}, got {download.suggested_filename!r}")
            if not download.path().stat().st_size:
                raise ValueError("download is empty")
        elif action == "hover":
            locator.hover()
        elif action == "fill":
            locator.fill(step["value"])
        elif action == "select":
            option = {"label": step["label"]} if "label" in step else {"value": step["value"]}
            locator.select_option(**option)
        elif action == "check":
            locator.set_checked(step.get("value", True))
        elif action == "press":
            locator.press(step["key"])
        elif action == "scroll":
            locator.scroll_into_view_if_needed()
        elif action == "visible":
            expect(locator).to_be_visible(timeout=timeout)
        elif action == "hidden":
            expect(locator).to_be_hidden(timeout=timeout)
        elif action == "disabled":
            expect(locator).to_be_disabled(timeout=timeout)
        elif action == "enabled":
            expect(locator).to_be_enabled(timeout=timeout)
        elif action == "text":
            expect(locator).to_contain_text(step["value"], timeout=timeout)
        elif action == "value":
            expect(locator).to_have_value(step["value"], timeout=timeout)
        elif action == "count":
            expect(locator).to_have_count(step["value"], timeout=timeout)
        elif action == "attr":
            expect(locator).to_have_attribute(step["name"], step["value"], timeout=timeout)
        else:
            raise ValueError(f"unknown step: {action!r}")
    return None


def audit_images(page, result):
    images = page.evaluate(IMAGES)
    for src in images["broken"]:
        if src not in result["broken_images"] and len(result["broken_images"]) < 12:
            result["broken_images"].append(src)
    result["pending_images"] = max(result["pending_images"], images["pending"])


def scenario_check(browser, base, out, timeout, scenario):
    name = scenario["name"]
    context = browser.new_context(viewport=DESKTOP, service_workers="block")
    page = context.new_page()
    page.set_default_timeout(timeout)
    result = {"name": name, "completed_steps": 0, "screenshots": [], "page_errors": [],
              "console_errors": [], "local_http_errors": [], "local_request_failures": [],
              "blocked_external": [], "broken_images": [], "pending_images": 0}

    def record(key, value):
        if len(result[key]) < 8 and value not in result[key]:
            result[key].append(value)

    def route_request(route):
        url = route.request.url
        if url.startswith(("http://", "https://")) and not same_origin(url, base):
            record("blocked_external", url[:300])
            route.abort()
        else:
            route.continue_()

    def response_seen(response):
        if response.status >= 400 and same_origin(response.url, base):
            record("local_http_errors", [response.status, response.url[:300]])

    def request_failed(request):
        if same_origin(request.url, base) and request.failure != "net::ERR_ABORTED":
            record("local_request_failures", [request.failure, request.url[:300]])

    context.route("**/*", route_request)
    context.on("response", response_seen)
    context.on("requestfailed", request_failed)
    page.on("pageerror", lambda error: record("page_errors", str(error)[:300]))
    page.on("console", lambda msg: record("console_errors", msg.text[:300]) if msg.type == "error" else None)
    step_name = "initial navigation"
    try:
        load_page(page, base, scenario.get("path", "/"))
        if "ready" in scenario:
            expect(locator_for(page, scenario["ready"])).to_be_visible(timeout=timeout)
        else:
            page.wait_for_function(PAINT, timeout=timeout)
        for index, step in enumerate(scenario.get("steps", []), start=1):
            step_name = f"step {index} ({step.get('do')})"
            capture = run_step(page, base, step, out, name, timeout)
            if capture:
                result["screenshots"].append(capture)
                audit_images(page, result)
            result["completed_steps"] = index
        step_name = "final capture"
        result["screenshots"].append(screenshot(page, out, name, scenario.get("full", False)))
        audit_images(page, result)
    except (Error, AssertionError, OSError, ValueError, KeyError, TypeError) as exc:
        result["failure"] = f"{step_name}: {str(exc)[:650]}"
        if not page.is_closed():
            try:
                result["screenshots"].append(screenshot(page, out, f"failure-{name}"))
            except Error:
                pass
    finally:
        result["url"] = page.url
        context.close()
    result["ok"] = not any(result.get(key) for key in ("failure", "page_errors", "local_http_errors",
                                                       "local_request_failures", "broken_images"))
    return result


def scenarios_from(plan):
    scenarios = json.loads(plan.read_text())
    if not isinstance(scenarios, list) or not scenarios:
        raise ValueError("plan must contain a nonempty array of scenarios")
    names = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict) or not isinstance(scenario.get("steps", []), list):
            raise ValueError("scenario must be an object with optional steps array")
        name = run_name(scenario.get("name"))
        if name in names:
            raise ValueError(f"duplicate scenario: {name}")
        names.add(name)
        local_path(scenario.get("path", "/"))
        for step in scenario.get("steps", []):
            if not isinstance(step, dict) or not isinstance(step.get("do"), str):
                raise ValueError(f"scenario {name} has a step without 'do'")
            if step["do"] == "capture":
                capture = f'{name}-{run_name(step.get("name"))}'
                run_name(capture)
                if capture in names:
                    raise ValueError(f"duplicate capture: {capture}")
                names.add(capture)
    return scenarios


def browser_checks(args, base, scenarios, report):
    with sync_playwright() as playwright:
        options = {"headless": True, "args": ["--no-sandbox"]}
        if args.chromium:
            options["executable_path"] = str(args.chromium)
        browser = playwright.chromium.launch(**options)
        try:
            for scenario in scenarios:
                result = scenario_check(browser, base, args.out, args.timeout_ms, scenario)
                report["scenarios"].append(result)
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--launch", action="store_true", help="start /workspace/start.sh on free port 3000")
    mode.add_argument("--url", help="existing localhost server URL")
    parser.add_argument("--workspace", type=Path, default=Path("/workspace"))
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--only", action="append", metavar="NAME", help="run only this scenario (repeatable)")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--timeout-ms", type=int, default=3500)
    parser.add_argument("--startup-seconds", type=float, default=15)
    parser.add_argument("--chromium", type=Path, help="existing Chromium executable override")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    report = {"mode": "launcher" if args.launch else "preview", "scenarios": []}
    try:
        if args.timeout_ms < 1 or not 0 < args.startup_seconds <= 60:
            raise ValueError("timeout must be positive and startup window at most 60 seconds")
        scenarios = scenarios_from(args.plan)
        if args.only:
            wanted = set(args.only)
            unknown = wanted - {scenario["name"] for scenario in scenarios}
            if unknown:
                raise ValueError(f"unknown scenario names: {', '.join(sorted(unknown))}")
            scenarios = [scenario for scenario in scenarios if scenario["name"] in wanted]
        if args.launch:
            with serve(args.workspace.resolve(), args.out, args.startup_seconds) as base:
                browser_checks(args, base, scenarios, report)
        else:
            base = urlsplit(args.url)
            if (base.scheme not in ("http", "https") or base.hostname not in ("localhost", "127.0.0.1", "::1")
                    or base.username is not None or base.path not in ("", "/") or base.query or base.fragment):
                raise ValueError("--url must be a localhost HTTP(S) origin")
            browser_checks(args, args.url, scenarios, report)
    except (Error, OSError, ValueError) as exc:
        report["failure"] = str(exc)[:700]
    report["ok"] = "failure" not in report and all(item["ok"] for item in report["scenarios"])
    (args.out / "report.json").write_text(json.dumps(report, indent=2))
    failures = [{"name": r["name"], "reason": (r.get("failure") or next(
        (f"{key}: {r[key][0]}" for key in ("page_errors", "local_http_errors", "local_request_failures",
                                         "broken_images") if r[key]), ""))[:200]}
                for r in report["scenarios"] if not r["ok"]]
    print(json.dumps({"ok": report["ok"], "passed": sum(r["ok"] for r in report["scenarios"]),
                      "total": len(report["scenarios"]), "failed": failures[:6],
                      "error": report.get("failure"), "report": str(args.out / "report.json")}))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
