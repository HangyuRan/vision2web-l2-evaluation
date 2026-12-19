#!/usr/bin/env python3
"""Deterministic functional + visual probe for a locally served frontend app.

For each required route: direct entry, reload check, link crawl, pageerror /
console-error / requestfailed / HTTP>=400 capture, full-page screenshot, and a
blank-page heuristic. Optionally runs a declarative interaction spec and builds
side-by-side prototype-vs-render comparison images. Prints a JSON report.

Deterministic, offline (only talks to --base), cwd-independent.

Exit codes: 0 = clean (all routes ok, all interactions pass, no crawl errors),
1 = defects found (report on stdout), 2 = usage or environment error.
"""

import argparse
import json
import os
import re
import sys


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="probe.py",
        description="Probe a locally served site: routes, reload, crawl, interactions, errors, screenshots.",
    )
    p.add_argument("--base", required=True,
                   help="Base URL of the running app, e.g. http://localhost:3000")
    p.add_argument("--routes", nargs="+", default=["/"],
                   help="Required routes to verify, in order (default: /)")
    p.add_argument("--interactions", default=None,
                   help="Path to a JSON interaction spec (list of tests).")
    p.add_argument("--prototype-map", nargs="*", default=[],
                   help="Pairs '<prototype image>=<route>' for side-by-side comparisons.")
    p.add_argument("--screenshots", required=True,
                   help="Directory for screenshots and comparison images.")
    p.add_argument("--report", default=None,
                   help="Also write the JSON report to this file.")
    p.add_argument("--crawl", type=int, default=15,
                   help="Max same-origin links to crawl per run (default 15).")
    p.add_argument("--viewport", default="1920x1080", help="Viewport WxH (default 1920x1080).")
    p.add_argument("--goto-timeout-ms", type=int, default=30000)
    p.add_argument("--settle-ms", type=int, default=2000,
                   help="Stabilization wait after each navigation (default 2000).")
    p.add_argument("--no-auto-clicks", action="store_true",
                   help="Disable the automatic per-route interaction smoke test "
                        "(click visible controls and check for hard defects).")
    p.add_argument("--auto-click-cap", type=int, default=10,
                   help="Max controls to auto-click per route (default 10).")
    return p.parse_args(argv)


def launch_browser(pw):
    try:
        return pw.chromium.launch(), None
    except Exception:
        for exe in ("/usr/bin/chromium", "/usr/bin/chromium-browser",
                    "/usr/bin/google-chrome"):
            if os.path.exists(exe):
                try:
                    return pw.chromium.launch(executable_path=exe,
                                              args=["--no-sandbox"]), None
                except Exception as exc:  # noqa: BLE001
                    return None, "browser launch failed (also tried %s): %s" % (exe, exc)
        return None, "browser launch failed: no chromium found"


# request-failure errorText values that mean "the page deliberately cancelled the
# request" (an SPA route change or a carousel swapping out a still-loading image).
# These are not app defects and must not fail the probe.
ABORT_FAILURE_TEXTS = ("ERR_ABORTED", "ERR_INCOMPLETE_CHUNKED_ENCODING")


def failure_text(request):
    """Return the request's failure errorText.

    Playwright 1.65 exposes ``Request.failure`` as ``str | None`` (older versions
    gave a dict with an ``errorText`` key). The previous code assumed a dict and
    crashed on a non-empty string, taking down the whole probe (seen in the field
    and reproduced). Handle all three shapes."""
    failure = getattr(request, "failure", None)
    if isinstance(failure, dict):
        return failure.get("errorText") or ""
    return failure or ""


class PageCollector:
    """Attaches listeners to one page and accumulates defect evidence."""

    def __init__(self, page):
        self.page = page
        self.pageerrors = []
        self.console_errors = []
        self.console_warnings = 0
        self.reqfailed = []
        self.req_aborted = []
        self.http_errors = []
        page.on("pageerror", lambda e: self.pageerrors.append(str(e)[:300]))
        page.on("console", self._on_console)
        page.on("requestfailed", self._on_request_failed)
        page.on("response", self._on_response)

    def _on_console(self, msg):
        if msg.type == "error":
            self.console_errors.append(msg.text[:300])
        elif msg.type == "warning":
            self.console_warnings += 1

    def _on_request_failed(self, request):
        text = failure_text(request)
        entry = "%s %s" % (request.url, text)
        if any(tok in text for tok in ABORT_FAILURE_TEXTS):
            # Deliberate cancel (route change / carousel): record, do not fail.
            self.req_aborted.append(entry[:300])
        else:
            self.reqfailed.append(entry[:300])

    def _on_response(self, resp):
        if resp.status >= 400:
            self.http_errors.append("%d %s" % (resp.status, resp.url)[:300])


GENERIC_RESOURCE_404 = re.compile(r"Failed to load resource:.*\b40\d\b")


def favicon_status(base):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(base.rstrip("/") + "/favicon.ico", timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:  # noqa: BLE001
        return None


def drop_favicon_noise(col, fav_status):
    """The browser auto-requests /favicon.ico; a 404 there shows up only as a
    generic console error (no response event). Page-referenced broken assets,
    by contrast, always appear in http_errors. When there are no page-level
    HTTP errors and the favicon is missing, the generic 404 console entries
    are favicon noise and are dropped (recorded as a note instead)."""
    if fav_status != 404 or col.http_errors:
        return False
    kept = [e for e in col.console_errors if not GENERIC_RESOURCE_404.search(e)]
    dropped = len(col.console_errors) - len(kept)
    col.console_errors = kept
    return dropped > 0


def slug(route):
    s = re.sub(r"^/+", "", route.strip("/"))
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_")
    return s or "home"


def route_state(base, page, route, args, shots, visited, fav_status=None):
    col = PageCollector(page)
    url = base.rstrip("/") + ("/" if not route.startswith("/") else route)
    state = {"url": url, "ok": True}
    try:
        resp = page.goto(url, wait_until="domcontentloaded",
                         timeout=args.goto_timeout_ms)
        state["status"] = resp.status if resp else None
    except Exception as exc:  # noqa: BLE001
        state["error"] = "goto failed: %s" % str(exc)[:200]
        state["ok"] = False
        return state
    page.wait_for_timeout(args.settle_ms)
    try:
        state["title"] = page.title()
        state["h1"] = page.evaluate(
            "() => { const e = document.querySelector('h1'); "
            "return e ? e.innerText.trim().slice(0, 160) : null; }")
        state["body_chars"] = page.evaluate(
            "() => (document.body ? document.body.innerText : '').trim().length")
    except Exception:  # noqa: BLE001 - page may be gone; keep partial state
        pass
    shot = os.path.join(shots, "route_%s.png" % slug(route))
    try:
        page.screenshot(path=shot, full_page=True)
        state["screenshot"] = shot
    except Exception as exc:  # noqa: BLE001
        state["screenshot_error"] = str(exc)[:120]
    state["blank"] = state.get("body_chars", 0) < 30
    # reload / persistence check
    try:
        page.reload(wait_until="domcontentloaded", timeout=args.goto_timeout_ms)
        page.wait_for_timeout(args.settle_ms // 2)
        chars2 = page.evaluate(
            "() => (document.body ? document.body.innerText : '').trim().length")
        state["reload_ok"] = chars2 >= max(30, int(state.get("body_chars", 0) * 0.5))
    except Exception:  # noqa: BLE001
        state["reload_ok"] = False
    if drop_favicon_noise(col, fav_status):
        state["favicon_note"] = "implicit /favicon.ico 404 treated as browser noise"
    state.update({
        "pageerrors": col.pageerrors,
        "console_errors": col.console_errors,
        "console_warnings": col.console_warnings,
        "reqfailed": col.reqfailed,
        "req_aborted": col.req_aborted,
        "http_errors": col.http_errors,
    })
    # req_aborted is deliberately excluded: a cancelled in-flight load (route
    # change, carousel) is normal SPA behavior, not a defect.
    if (state["status"] or 0) >= 400 or state["pageerrors"] or state["console_errors"] \
            or state["http_errors"] or state["reqfailed"] or state["blank"] \
            or not state.get("reload_ok"):
        state["ok"] = False
    # same-origin links for the crawl (dedupe later; do not touch visited yet)
    try:
        hrefs = page.evaluate(
            "() => Array.from(document.querySelectorAll('a[href]'))"
            ".map(a => a.getAttribute('href')).filter(Boolean)")
        for h in hrefs:
            if h.startswith("/") and h not in state.get("links", []):
                state.setdefault("links", []).append(h)
    except Exception:  # noqa: BLE001
        pass
    return state


def run_interactions(base, browser, context_factory, spec, args, shots):
    results = []
    for test in spec:
        name = test.get("name", "unnamed")
        route = test.get("route", "/")
        steps = test.get("steps", [])
        result = {"name": name, "route": route, "ok": True, "failed_step": None,
                  "detail": None}
        page = browser.new_page(viewport=context_factory())
        col = PageCollector(page)
        try:
            page.goto(base.rstrip("/") + ("/" if not route.startswith("/") else route),
                      wait_until="domcontentloaded", timeout=args.goto_timeout_ms)
            page.wait_for_timeout(args.settle_ms)
            for i, step in enumerate(steps):
                try:
                    _run_step(page, step, args)
                except Exception as exc:  # noqa: BLE001
                    result["ok"] = False
                    result["failed_step"] = i
                    result["detail"] = "%s: %s" % (
                        json.dumps(step)[:160], str(exc)[:200])
                    try:
                        result["screenshot"] = os.path.join(shots, "it_%s_fail.png" % name)
                        page.screenshot(path=result["screenshot"], full_page=True)
                    except Exception:  # noqa: BLE001
                        pass
                    break
            if result["ok"]:
                errs = col.pageerrors + col.console_errors + col.http_errors
                if errs:
                    result["ok"] = False
                    result["detail"] = "errors after interaction: %s" % "; ".join(errs[:5])
        except Exception as exc:  # noqa: BLE001
            result["ok"] = False
            result["failed_step"] = -1
            result["detail"] = "setup failed: %s" % str(exc)[:200]
        finally:
            page.close()
        results.append(result)
    return results


def _run_step(page, step, args):
    timeout = step.get("timeout_ms", 8000)
    if "click" in step:
        page.locator(step["click"]).first.click(timeout=timeout)
    elif "click_text" in step:
        page.get_by_text(step["click_text"], exact=False).first.click(timeout=timeout)
    elif "fill" in step:
        page.locator(step["fill"]).first.fill(step.get("value", ""), timeout=timeout)
    elif "press" in step:
        page.locator(step["press"]).first.press(step.get("key", "Enter"), timeout=timeout)
    elif "wait_ms" in step:
        page.wait_for_timeout(int(step["wait_ms"]))
    elif "expect_text" in step:
        page.wait_for_function(
            "(re) => document.body && document.body.innerText.match(new RegExp(re, 'is'))",
            arg=step["expect_text"], timeout=timeout)
    elif "expect_visible" in step:
        page.locator(step["expect_visible"]).first.wait_for(state="visible", timeout=timeout)
    elif "expect_gone" in step:
        page.locator(step["expect_gone"]).first.wait_for(state="hidden", timeout=timeout)
    elif "expect_count" in step:
        page.wait_for_function(
            "(sel) => document.querySelectorAll(sel).length",
            arg=step["expect_count"], timeout=timeout)
    else:
        raise ValueError("unknown step: %s" % json.dumps(step)[:120])


# One selector string shared by the candidate query and the click locator so that
# ``nth(idx)`` in the locator matches the idx computed in the DOM query (document
# order is identical for both).
AUTO_INTERACTIVE_SELECTOR = ("button, [role=tab], [role=button], input[type=checkbox], "
                             "input[type=radio], select, summary")

# Returns the visible, clickable interactive controls on the current page,
# de-duplicated by (tag, label) so a row of identical dots/tabs is tested once.
# ``idx`` is the element's position in the full querySelectorAll result.
AUTO_CANDIDATES_JS = """
(sel) => {
  const els = Array.from(document.querySelectorAll(sel));
  const seen = new Set();
  const out = [];
  els.forEach((el, idx) => {
    const tag = el.tagName.toLowerCase();
    if (el.disabled) return;
    if (el.getAttribute('type') === 'submit') return;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return;
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return;
    const label = ((el.innerText || el.value || el.getAttribute('aria-label')
                    || el.className || tag) + '')
      .replace(/\\s+/g, ' ').trim().slice(0, 40) || tag;
    const key = tag + '|' + label;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({tag: tag, label: label, idx: idx});
  });
  return out;
}
"""


def run_auto_interactions(base, browser, viewport, routes, args, shots):
    """Advisory interaction smoke test.

    On each required route, click (or, for a ``<select>``: change) up to
    ``--auto-click-cap`` visible interactive controls and record whether any of
    them produced a hard defect (a new page error or an HTTP>=400). This is a
    cheap, free coverage net for apps that ship without a hand-written interaction
    spec, and it surfaces controls that crash on first use. Console-only fallout
    is reported but non-fatal (a cancelled in-flight load, for example, is normal
    SPA behavior). A control that navigates away is handled: we return to the
    route and reset the error baseline so the navigation itself is not blamed on
    the click. A route is ``ok`` only if no clicked control produced a hard
    defect; that is what gates the exit code."""
    results = {}
    for route in routes:
        url = base.rstrip("/") + ("/" if not route.startswith("/") else route)
        entry = {"route": route, "tested": 0, "errors": [], "consoles": [],
                 "navigations": 0, "skipped": 0, "ok": True}
        page = browser.new_page(viewport=viewport)
        col = PageCollector(page)
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=args.goto_timeout_ms)
            page.wait_for_timeout(args.settle_ms)
            cands = page.evaluate(AUTO_CANDIDATES_JS, AUTO_INTERACTIVE_SELECTOR)
            for c in cands[: max(0, args.auto_click_cap)]:
                entry["tested"] += 1
                before = (len(col.pageerrors), len(col.http_errors),
                          len(col.console_errors))
                path_before = page.evaluate("() => location.pathname")
                try:
                    if c["tag"] == "select":
                        page.evaluate(
                            "(sel) => { const el = document.querySelectorAll(sel)["
                            + str(c["idx"]) + "];"
                            " if (el && el.options.length > 1) { el.selectedIndex = 1;"
                            " el.dispatchEvent(new Event('change', {bubbles: true})); } }",
                            AUTO_INTERACTIVE_SELECTOR)
                    else:
                        page.locator(AUTO_INTERACTIVE_SELECTOR).nth(c["idx"]).click(
                            timeout=4000)
                    page.wait_for_timeout(700)
                    if page.evaluate("() => location.pathname") != path_before:
                        entry["navigations"] += 1
                        page.goto(url, wait_until="domcontentloaded",
                                  timeout=args.goto_timeout_ms)
                        page.wait_for_timeout(args.settle_ms // 2)
                        col.pageerrors = []
                        col.http_errors = []
                        col.console_errors = []
                        continue
                    new_pe = col.pageerrors[before[0]:]
                    new_http = col.http_errors[before[1]:]
                    new_con = col.console_errors[before[2]:]
                    if new_pe or new_http:
                        entry["errors"].append(
                            "%s %s -> %s" % (c["tag"], c["label"],
                                             "; ".join((new_pe + new_http)[:2]))[:300])
                        entry["ok"] = False
                    elif new_con:
                        entry["consoles"].append(
                            "%s %s -> %s" % (c["tag"], c["label"], new_con[0])[:300])
                    page.keyboard.press("Escape")
                except Exception:  # noqa: BLE001 - an un-clickable control is skipped
                    entry["skipped"] += 1
        except Exception as exc:  # noqa: BLE001
            # Unreachable route here is already reported by the route check; just
            # record it, do not double-fail the sweep.
            entry["setup_failed"] = str(exc)[:160]
        finally:
            page.close()
        results[route] = entry
    return results


def build_comparisons(pairs, shots, state_by_route, base):
    out = []
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return out
    for pair in pairs:
        if "=" not in pair:
            continue
        proto_path, route = pair.split("=", 1)
        state = state_by_route.get(route)
        if not state or not state.get("screenshot") or not os.path.exists(proto_path):
            out.append({"prototype": proto_path, "route": route,
                        "error": "missing prototype or route screenshot"})
            continue
        out_path = os.path.join(shots, "cmp_%s" % os.path.basename(proto_path))
        try:
            proto = Image.open(proto_path).convert("RGB")
            shot = Image.open(state["screenshot"]).convert("RGB")
            h = 1500
            proto = proto.resize((int(proto.width * h / proto.height), h), Image.LANCZOS)
            shot = shot.resize((int(shot.width * h / shot.height), h), Image.LANCZOS)
            gap = 24
            canvas = Image.new("RGB", (proto.width + shot.width + gap, h + 40), "white")
            canvas.paste(proto, (0, 40))
            canvas.paste(shot, (proto.width + gap, 40))
            draw = ImageDraw.Draw(canvas)
            draw.text((8, 8), "PROTOTYPE", fill="black")
            draw.text((proto.width + gap + 8, 8), "RENDERED", fill="black")
            canvas.save(out_path)
            out.append({"prototype": proto_path, "route": route, "comparison": out_path})
        except Exception as exc:  # noqa: BLE001
            out.append({"prototype": proto_path, "route": route,
                        "error": str(exc)[:160]})
    return out


def main(argv=None):
    args = parse_args(argv)
    if not re.match(r"^https?://", args.base):
        sys.stderr.write("error: --base must be a http(s) URL\n")
        return 2
    os.makedirs(args.screenshots, exist_ok=True)
    spec = []
    if args.interactions:
        try:
            with open(args.interactions) as f:
                spec = json.load(f)
            if not isinstance(spec, list):
                raise ValueError("interaction spec must be a list")
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("error: interaction spec: %s\n" % exc)
            return 2

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser, err = launch_browser(pw)
        if browser is None:
            sys.stderr.write("error: %s\n" % err)
            return 2
        viewport = {"width": 1920, "height": 1080}
        m = re.match(r"^(\d+)x(\d+)$", args.viewport)
        if m:
            viewport = {"width": int(m.group(1)), "height": int(m.group(2))}
        try:
            page = browser.new_page(viewport=viewport)
            page.goto(args.base.rstrip("/") + "/", wait_until="domcontentloaded",
                      timeout=args.goto_timeout_ms)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("error: base URL unreachable (%s): %s\n" % (args.base, exc))
            browser.close()
            return 2
        page.close()

        visited = set("/" + r.lstrip("/") for r in args.routes)
        fav_status = favicon_status(args.base)
        routes = {}
        main_page = browser.new_page(viewport=viewport)
        for route in args.routes:
            routes[route] = route_state(args.base, main_page, route, args,
                                        args.screenshots, visited, fav_status)
        main_page.close()

        # crawl: one level over links seen on the required routes
        crawled = {}
        crawl_page = browser.new_page(viewport=viewport)
        seen_crawl = set()
        queue = []
        for s in routes.values():
            for h in s.get("links", []):
                if h not in visited and h not in seen_crawl:
                    seen_crawl.add(h)
                    queue.append(h)
        for link in queue[: max(0, args.crawl)]:
            visited.add(link)
            crawled[link] = route_state(args.base, crawl_page, link, args,
                                        args.screenshots, visited, fav_status)
        crawl_page.close()

        interactions = run_interactions(
            args.base, browser, lambda: viewport, spec, args, args.screenshots)
        auto_interactions = {}
        if not args.no_auto_clicks:
            auto_interactions = run_auto_interactions(
                args.base, browser, viewport, list(routes.keys()), args, args.screenshots)
        comparisons = build_comparisons(args.prototype_map, args.screenshots, routes,
                                        args.base)
        browser.close()

    def count(key):
        return sum(len(s.get(key, [])) for s in list(routes.values()) + list(crawled.values()))

    routes_ok = sum(1 for s in routes.values() if s.get("ok"))
    crawl_errors = sum(1 for s in crawled.values() if not s.get("ok"))
    inter_ok = sum(1 for t in interactions if t["ok"])
    auto_entries = list(auto_interactions.values())
    auto_failed = sum(1 for e in auto_entries if not e.get("ok"))
    report = {
        "base": args.base,
        "favicon_status": fav_status,
        "summary": {
            "routes": len(routes),
            "routes_ok": routes_ok,
            "blank_pages": sum(1 for s in routes.values() if s.get("blank")),
            "http_errors": count("http_errors"),
            "pageerrors": count("pageerrors"),
            "console_errors": count("console_errors"),
            "reqfailed": count("reqfailed"),
            "req_aborted": count("req_aborted"),
            "crawled": len(crawled),
            "crawl_errors": crawl_errors,
            "interactions_total": len(interactions),
            "interactions_passed": inter_ok,
            "auto_clicks_total": sum(e.get("tested", 0) for e in auto_entries),
            "auto_clicks_failed": auto_failed,
        },
        "routes": routes,
        "crawled": crawled,
        "interactions": interactions,
        "auto_interactions": auto_interactions,
        "comparisons": comparisons,
    }
    text = json.dumps(report, indent=1)
    if args.report:
        with open(args.report, "w") as f:
            f.write(text + "\n")
    sys.stdout.write(text + "\n")
    clean = (routes_ok == len(routes) and crawl_errors == 0
             and (not interactions or inter_ok == len(interactions))
             and auto_failed == 0)
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
