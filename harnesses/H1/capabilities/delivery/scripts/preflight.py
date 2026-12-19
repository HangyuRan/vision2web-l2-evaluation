#!/usr/bin/env python3
"""Delivery preflight: verify the offline delivery contract of a workspace.

Static checks on start.sh / README.md / build output, then a dynamic cold-start
probe: launches start.sh from a clean temporary cwd in its own process group,
polls the port with a bounded timeout, verifies real page content and local
asset loading (HTTP and, when a browser is available, console/pageerror level),
and kills only the process group it spawned.

Deterministic, cwd-independent, offline.

Exit codes: 0 = all required checks pass, 1 = one or more required checks fail,
2 = usage error.
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="preflight.py",
        description="Verify start.sh + README.md + build output, then cold-start probe the app on its port.",
    )
    p.add_argument("--workspace", default="/workspace",
                   help="Workspace root containing start.sh (default /workspace).")
    p.add_argument("--port", type=int, default=3000, help="Expected port (default 3000).")
    p.add_argument("--timeout", type=int, default=45,
                   help="Max seconds to wait for the server to come up (default 45).")
    p.add_argument("--report", default=None, help="Also write the JSON report here.")
    return p.parse_args(argv)


def read_file(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def static_checks(ws, port):
    checks = {}

    def add(name, ok, detail, required=True):
        checks[name] = {"pass": bool(ok), "detail": detail, "required": required}

    start = os.path.join(ws, "start.sh")
    text = read_file(start)
    add("start_sh_exists", text is not None and text.strip() != "",
        "missing or empty start.sh")
    if text is None or not text.strip():
        return checks
    lines = [l for l in text.splitlines() if l.strip()]
    add("start_sh_shebang", lines[0].startswith("#!"), "first line: %r" % lines[0][:40])
    add("start_sh_executable", os.access(start, os.X_OK), "executable bit set")
    add("start_sh_cd_own_dir",
        re.search(r"cd\s+[\"']?\$\(dirname\s+[\"']?\$0", text) is not None,
        "must cd into its own directory before launching")
    port_ref = {"pass": str(port) in text,
                "detail": "port %d referenced in start.sh" % port}
    if not port_ref["pass"]:
        # The port may live in the server script start.sh execs (e.g. server.js).
        m = re.search(r"^\s*exec\s+(\S+)(?:\s+(\S+))?", text, re.M)
        if m:
            for cand in (m.group(2), m.group(1)):
                if not cand or cand.startswith("-") or cand in (
                        "node", "nodejs", "python3", "python", "npm", "npx",
                        "bash", "sh", "deno", "bun"):
                    continue
                target = cand if os.path.isabs(cand) else os.path.join(ws, cand)
                tgt_text = read_file(target)
                if tgt_text is not None and str(port) in tgt_text:
                    port_ref = {"pass": True,
                                "detail": "port %d found in exec target %s"
                                % (port, os.path.basename(target))}
                    break
    add("start_sh_port", port_ref["pass"], port_ref["detail"])
    add("start_sh_foreground", re.search(r"^\s*exec\s+\S", text, re.M) is not None,
        "server must be launched via exec (foreground, becomes the process)")
    bg_lines = [l for l in text.splitlines()
                if l.strip() and not l.strip().startswith("#")
                and re.search(r"&\s*$", l)]
    add("start_sh_no_background", not bg_lines,
        "server must not be backgrounded with &%s"
        % (": %r" % bg_lines[0][:60] if bg_lines else ""))
    if re.search(r"\bvite\b", text):
        add("vite_strict_port", "--strictPort" in text,
            "vite must run with --strictPort so it cannot shift to %d+1" % (port + 1))
    add("no_blind_process_kill",
        not re.search(r"\b(pkill|killall)\b", text),
        "must not pkill/killall (would kill unrelated processes)")
    if re.search(r"\b(vite\b|npm\s+run\s+(dev|start)|next\s+dev)\b", text) \
            and not re.search(r"\b(vite\s+preview|serve|http\.server|server\.js)\b", text):
        add("static_build_delivery", os.path.isdir(os.path.join(ws, "dist")),
            "start.sh relies on a dev server or node_modules, which are not guaranteed "
            "to persist into a fresh offline container; serve a static build instead "
            "(dist/ + dependency-free server)", required=True)

    readme = os.path.join(ws, "README.md")
    rtext = read_file(readme)
    add("readme_exists", rtext is not None and rtext.strip() != "", "missing or empty README.md")
    if rtext:
        add("readme_startup_command",
            ("start.sh" in rtext) or re.search(r"npm\s+run", rtext) is not None,
            "README must document the real startup command")
        add("readme_port", str(port) in rtext,
            "README should mention the served port", required=False)
    return checks


def port_free(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) != 0


def fetch(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:  # noqa: BLE001
        return None, ""


def http_asset_check(base, port):
    """HTTP-level: fetch /, then every local asset URL referenced in the HTML."""
    status, html = fetch(base + "/", 8)
    result = {"root_status": status, "broken": [], "checked": 0,
              "body_chars": len(html or "")}
    if status != 200 or not html:
        return result
    refs = set(re.findall(r"""(?:src|href)=["']([^"']+)["']""", html))
    for ref in refs:
        if ref.startswith(("http://", "https://", "data:", "//", "#", "mailto:")):
            continue
        url = base + (ref if ref.startswith("/") else "/" + ref)
        if urllib.parse.urlparse(url).path in ("", "/"):
            continue
        code, _ = fetch(url, 5)
        result["checked"] += 1
        if code is None or code >= 400:
            result["broken"].append("%s (%s)" % (ref, code))
    return result


GENERIC_RESOURCE_404 = re.compile(r"Failed to load resource:.*\b40\d\b")


def browser_check(base, port, shot_path):
    """Playwright-level: real DOM content, console/page errors, failed requests."""
    from playwright.sync_api import sync_playwright
    out = {"body_chars": 0, "pageerrors": [], "console_errors": [],
           "reqfailed": [], "http_errors": [], "broken_images": 0}
    fav_status, _ = fetch(base + "/favicon.ico", 5)
    with sync_playwright() as pw:
        browser = None
        try:
            browser = pw.chromium.launch()
        except Exception:
            for exe in ("/usr/bin/chromium", "/usr/bin/chromium-browser"):
                if os.path.exists(exe):
                    try:
                        browser = pw.chromium.launch(executable_path=exe,
                                                     args=["--no-sandbox"])
                        break
                    except Exception:  # noqa: BLE001
                        continue
        if browser is None:
            return None
        page = browser.new_page(viewport={"width": 1920, "height": 1080})
        page.on("pageerror", lambda e: out["pageerrors"].append(str(e)[:200]))
        page.on("console", lambda m: out["console_errors"].append(m.text[:200])
                if m.type == "error" else None)
        page.on("requestfailed", lambda r: out["reqfailed"].append(r.url[:200]))
        page.on("response", lambda r: out["http_errors"].append(r.url[:200])
                if r.status >= 400 else None)
        try:
            page.goto(base + "/", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(2500)
            out["body_chars"] = page.evaluate(
                "() => (document.body ? document.body.innerText : '').trim().length")
            out["broken_images"] = page.evaluate(
                "() => Array.from(document.images).filter(i => i.complete && i.naturalWidth === 0).length")
            # The browser auto-requests /favicon.ico; when it 404s it shows up
            # only as a generic console error (no response event). Page-referenced
            # broken assets always appear in http_errors, so when there are none
            # the generic 404 entries are favicon noise.
            if fav_status == 404 and not out["http_errors"]:
                before = len(out["console_errors"])
                out["console_errors"] = [e for e in out["console_errors"]
                                         if not GENERIC_RESOURCE_404.search(e)]
                if len(out["console_errors"]) < before:
                    out["favicon_note"] = "implicit /favicon.ico 404 treated as browser noise"
            try:
                page.screenshot(path=shot_path, full_page=True)
                out["screenshot"] = shot_path
            except Exception:  # noqa: BLE001
                pass
        finally:
            browser.close()
    return out


def dynamic_check(ws, port, timeout, workdir):
    start = os.path.join(ws, "start.sh")
    result = {"ran": False}
    if not port_free(port):
        result["skipped"] = "port %d is already in use; refusing to launch (and refusing to kill anything)" % port
        return result
    base = "http://127.0.0.1:%d" % port
    cwd = os.path.join(workdir, "cwd")
    os.makedirs(cwd, exist_ok=True)
    logf = os.path.join(workdir, "server.log")
    child = None
    try:
        with open(logf, "wb") as lf:
            child = subprocess.Popen(["bash", start], cwd=cwd, stdout=lf, stderr=lf,
                                     start_new_session=True)
        result["ran"] = True
        up = False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if child.poll() is not None:
                result["server_died"] = True
                result["server_exit_code"] = child.returncode
                result["server_log_tail"] = tail(logf)
                break
            code, _ = fetch(base + "/", 2)
            if code == 200:
                up = True
                break
            time.sleep(0.5)
        if not up and "server_died" not in result:
            result["server_died"] = True
            result["detail"] = "server did not come up within %ds" % timeout
            result["server_log_tail"] = tail(logf)
        if up:
            result["up"] = True
            result["http"] = http_asset_check(base, port)
            # favicon: the browser implicitly requests /favicon.ico when the page
            # declares no icon; a 404 there is a local HTTP>=400 the contract
            # forbids. Only a confirmed 404 with no declared icon is a defect
            # (a declared <link rel=icon> pointing at a real asset means the
            # browser never requests /favicon.ico, so a 404 there is harmless).
            fav_status, _ = fetch(base + "/favicon.ico", 5)
            _, root_html = fetch(base + "/", 8)
            declares_icon = bool(root_html) and re.search(
                r'<link[^>]+rel=["\'][^"\']*\bicon\b', root_html) is not None
            result["favicon"] = {
                "status": fav_status,
                "declares_icon": declares_icon,
                "ok": not (fav_status is not None and fav_status >= 400
                           and not declares_icon),
            }
            shot = os.path.join(workdir, "shot.png")
            try:
                brow = browser_check(base, port, shot)
                result["browser"] = brow if brow is not None else {"unavailable": "no chromium"}
            except Exception as exc:  # noqa: BLE001
                result["browser"] = {"error": str(exc)[:160]}
    finally:
        if child is not None and child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except OSError:
                    pass
    return result


def tail(path, n=600):
    try:
        with open(path, errors="replace") as f:
            return f.read()[-n:]
    except OSError:
        return ""


def evaluate(static, dyn, port):
    problems = []
    for name, c in static.items():
        if not c["pass"] and c["required"]:
            problems.append("static:%s: %s" % (name, c["detail"]))
    if dyn.get("ran"):
        if dyn.get("server_died"):
            problems.append("dynamic: server died or never came up (%s)"
                            % dyn.get("detail", "exit=%s" % dyn.get("server_exit_code")))
        else:
            http = dyn.get("http", {})
            if http.get("root_status") != 200:
                problems.append("dynamic: root status %s" % http.get("root_status"))
            if http.get("body_chars", 0) < 30:
                problems.append("dynamic: root page has no real content")
            if http.get("broken"):
                problems.append("dynamic: broken local assets: %s" % ", ".join(http["broken"][:8]))
            brow = dyn.get("browser") or {}
            for key, label in (("pageerrors", "page errors"),
                               ("console_errors", "console errors"),
                               ("reqfailed", "failed requests"),
                               ("http_errors", "HTTP>=400")):
                if brow.get(key):
                    problems.append("dynamic: %s: %s" % (label, "; ".join(brow[key][:5])))
            if brow.get("broken_images"):
                problems.append("dynamic: %d broken images in DOM" % brow["broken_images"])
            fav = dyn.get("favicon")
            if fav is not None and not fav.get("ok"):
                problems.append(
                    "dynamic: /favicon.ico returns %s and the page declares no "
                    "<link rel=icon>, so the browser's implicit favicon request "
                    "404s (a local HTTP >= 400). Serve /favicon.ico in server.js "
                    "(the dist favicon or a small generated .ico)."
                    % fav.get("status"))
    elif dyn.get("skipped"):
        if dyn["skipped"].startswith("start.sh missing"):
            problems.append("dynamic: start.sh missing, probe not run")
        else:
            problems.append("dynamic: skipped (%s). A pass without a probe is not a "
                            "verification: stop the server you started on port %d by "
                            "its own PID (never pattern-kill), then re-run the "
                            "preflight." % (dyn["skipped"], port))
    return problems


def main(argv=None):
    args = parse_args(argv)
    ws = os.path.abspath(args.workspace)
    if not os.path.isdir(ws):
        sys.stderr.write("error: workspace not found: %s\n" % ws)
        return 2
    workdir = tempfile.mkdtemp(prefix="h0_preflight_")
    try:
        static = static_checks(ws, args.port)
        start = os.path.join(ws, "start.sh")
        dyn = dynamic_check(ws, args.port, args.timeout, workdir) \
            if read_file(start) else {"skipped": "start.sh missing"}
        problems = evaluate(static, dyn, args.port)
        report = {"workspace": ws, "port": args.port,
                  "static": static, "dynamic": dyn,
                  "overall_pass": not problems, "problems": problems}
        text = json.dumps(report, indent=1)
        if args.report:
            with open(args.report, "w") as f:
                f.write(text + "\n")
        sys.stdout.write(text + "\n")
        return 0 if not problems else 1
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
