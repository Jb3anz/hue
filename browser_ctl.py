"""Fast, deterministic Playwright browser controller for H.U.E. (zero pixel guessing, 0 MB VRAM!).

Runs Playwright's sync API in a dedicated worker thread using the user's already-installed
Chrome or Edge (`channel="chrome"` / `channel="msedge"`) so it works 100% offline with zero
extra browser download. Exposes compact DOM element refs (`[e1]`, `[e2]`, ...) that even
small local models (`4b`/`9b`/`35b`) can click/type reliably in ~50ms!
"""
import atexit
import queue
import re
import threading
import urllib.parse

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except Exception:
    sync_playwright = None
    HAS_PLAYWRIGHT = False

_worker_lock = threading.Lock()
_cmd_q: queue.Queue = queue.Queue()
_worker_started = False
_refs_js = """
() => {
  for (const old of document.querySelectorAll('[data-hue-ref]')) old.removeAttribute('data-hue-ref');
  const sels = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[contenteditable="true"]';
  const els = Array.from(document.querySelectorAll(sels));
  const out = [];
  let n = 0;
  for (const el of els) {
    if (n >= 40) break;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
    const r = el.getBoundingClientRect();
    if (r.width < 12 || r.height < 12 || r.bottom < 0 || r.top > window.innerHeight + 60) continue;
    n += 1;
    const ref = 'e' + n;
    el.setAttribute('data-hue-ref', ref);
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || tag;
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.innerText ||
      el.getAttribute('value') ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      ''
    ).replace(/\\s+/g, ' ').trim().slice(0, 56);
    if (!label && tag !== 'input' && tag !== 'textarea') { n -= 1; continue; }
    out.push({ ref, role, label: label || tag });
  }
  const body = (document.body && document.body.innerText ? document.body.innerText : '')
    .replace(/\\s+/g, ' ').trim().slice(0, 1200);
  return { url: location.href, title: document.title, elements: out, text: body };
}
"""


def _normalize_url(target: str) -> str:
    s = (target or "").strip()
    if not s:
        return "https://www.google.com"
    if re.match(r"^(?:https?|file|data):", s, re.I):
        return s
    # Local IP / router / localhost
    if re.match(r"^(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?:/.*)?$", s) or s.lower().startswith("localhost"):
        return "http://" + s
    # Domain-like ("chatgpt.com", "youtube.com/...")
    if " " not in s and "." in s and not s.startswith("."):
        return "https://" + s
    # Search query
    return "https://www.bing.com/search?q=" + urllib.parse.quote_plus(s)


def _worker_loop():
    pw = None
    browser = None
    context = None
    page = None
    cur_channel = ""

    def _ensure_page(channel: str = ""):
        nonlocal pw, browser, context, page, cur_channel
        want = (channel or "").strip().lower()
        if want not in ("chrome", "msedge", "edge"):
            want = ""
        if want == "edge":
            want = "msedge"

        if page is not None and not page.is_closed():
            if not want or want == cur_channel:
                return page

        # Close old browser if switching channels
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
            browser = None
            context = None
            page = None

        if pw is None:
            pw = sync_playwright().start()

        order = [want] + [c for c in ("chrome", "msedge") if c != want] if want else ["chrome", "msedge"]
        last_err = None
        for ch in order:
            try:
                browser = pw.chromium.launch(channel=ch, headless=False)
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                cur_channel = ch
                return page
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Could not launch Chrome or Edge via Playwright: {last_err}")

    def _format_snap(pg) -> str:
        data = pg.evaluate(_refs_js)
        lines = [f"URL: {data.get('url', '')}", f"Title: {data.get('title', '')}", "ELEMENTS:"]
        for el in data.get("elements") or []:
            lines.append(f"  [{el['ref']}] {el['role']} \"{el['label']}\"")
        if not data.get("elements"):
            lines.append("  (no visible interactive elements)")
        txt = (data.get("text") or "").strip()
        if txt:
            lines.append(f"TEXT_PREVIEW: {txt[:650]}")
        return "\n".join(lines)

    while True:
        item = _cmd_q.get()
        if item is None:
            break
        action, args, out_q = item
        try:
            if action == "close":
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
                if pw is not None:
                    try:
                        pw.stop()
                    except Exception:
                        pass
                browser = None; context = None; page = None; pw = None; cur_channel = ""
                out_q.put((True, "Closed Playwright browser."))
                continue

            if action == "open":
                url = _normalize_url(args.get("url", ""))
                pg = _ensure_page(args.get("browser", ""))
                pg.goto(url, wait_until="domcontentloaded", timeout=25000)
                try:
                    pg.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                out_q.put((True, f"Opened {url}\n" + _format_snap(pg)))
                continue

            if action == "snapshot":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet. Call browser_open(url=...) first."))
                else:
                    out_q.put((True, _format_snap(page)))
                continue

            def _loc(target: str):
                if re.match(r"^e\d+$", target, re.I):
                    return page.locator(f'[data-hue-ref="{target.lower()}"]').first
                if target:
                    return page.get_by_placeholder(target).or_(page.get_by_label(target)).or_(page.get_by_text(target)).first
                return page.locator('textarea, input[type="text"], input[type="search"], [contenteditable="true"]').first

            def _interact_loc(target: str):
                if re.match(r"^e\d+$", target, re.I):
                    return page.locator(f'[data-hue-ref="{target.lower()}"]').first
                return page.get_by_role("link", name=target).or_(
                    page.get_by_role("button", name=target)
                ).or_(page.get_by_text(target)).first

            def _follow_new_tab(old_pages, old_url: str) -> str:
                nonlocal page
                note = ""
                try:
                    page.wait_for_timeout(250)
                    if context is not None:
                        pages = [pg for pg in context.pages if not pg.is_closed()]
                        new_pages = [pg for pg in pages if pg not in old_pages]
                        if new_pages:
                            page = new_pages[-1]
                            try:
                                page.wait_for_load_state("domcontentloaded", timeout=6000)
                            except Exception:
                                pass
                            note = " (switched to new tab)"
                except Exception:
                    pass
                try:
                    page.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
                try:
                    if not note and page.url == old_url:
                        note = " (URL unchanged — link may have opened a preview/overlay or needed a different ref)"
                except Exception:
                    pass
                return note

            if action == "wait_click":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet. Call browser_open first."))
                    continue
                target = str(args.get("target") or "").strip()
                state = str(args.get("wait_for") or "visible")
                loc = _interact_loc(target)
                try:
                    if state == "visible":
                        loc.wait_for(state="visible", timeout=8000)
                    elif state == "hidden":
                        loc.wait_for(state="hidden", timeout=8000)
                    elif state == "stable":
                        loc.wait_for(state="stable", timeout=8000)
                    elif state == "attached":
                        loc.wait_for(state="attached", timeout=8000)
                except Exception:
                    pass
                old_pages = list(context.pages) if context is not None else []
                old_url = page.url
                loc.click(timeout=6000)
                note = _follow_new_tab(old_pages, old_url)
                out_q.put((True, f"Clicked '{target}'{note}.\n" + _format_snap(page)))
                continue

            if action == "click":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet. Call browser_open first."))
                    continue
                target = str(args.get("target") or "").strip()
                old_pages = list(context.pages) if context is not None else []
                old_url = page.url
                try:
                    _interact_loc(target).click(timeout=6000)
                except Exception as click_err:
                    # Stale ref or DOM re-render — return fresh snapshot so the model stops looping blindly
                    snap_txt = ""
                    try:
                        snap_txt = "\n" + _format_snap(page)
                    except Exception:
                        pass
                    out_q.put((False, f"Click failed for '{target}' (ref may be stale or hidden): {str(click_err).splitlines()[0]}{snap_txt}"))
                    continue
                note = _follow_new_tab(old_pages, old_url)
                out_q.put((True, f"Clicked '{target}'{note}.\n" + _format_snap(page)))
                continue

            def _fill_or_replace(loc, text: str, delay_ms: int = 12):
                """Fill an input cleanly, replacing any existing value instead of appending."""
                loc.click(timeout=6000)
                try:
                    loc.fill(text, timeout=4000)
                    return
                except Exception:
                    pass
                # Fallback for contenteditable/custom search boxes: always clear existing text first!
                page.keyboard.press("Control+a")
                page.keyboard.press("Backspace")
                page.keyboard.type(text, delay=delay_ms)

            if action == "type_fast":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet. Call browser_open first."))
                    continue
                target = str(args.get("target") or "").strip()
                text = str(args.get("text") or "")
                enter = bool(args.get("press_enter", True))
                _fill_or_replace(_loc(target), text, delay_ms=0)
                if enter:
                    page.keyboard.press("Enter")
                out_q.put((True, f"Typed '{text[:60]}'" + (" and pressed Enter." if enter else ".") + "\n" + _format_snap(page)))
                continue

            if action == "type":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet. Call browser_open first."))
                    continue
                target = str(args.get("target") or "").strip()
                text = str(args.get("text") or "")
                enter = bool(args.get("press_enter", True))
                _fill_or_replace(_loc(target), text, delay_ms=12)
                if enter:
                    page.keyboard.press("Enter")
                try:
                    page.wait_for_load_state("networkidle", timeout=2500)
                except Exception:
                    pass
                out_q.put((True, f"Typed '{text[:60]}'" + (" and pressed Enter." if enter else ".") + "\n" + _format_snap(page)))
                continue

            if action == "press":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet."))
                    continue
                key = str(args.get("key") or "Enter")
                page.keyboard.press(key)
                try:
                    page.wait_for_load_state("networkidle", timeout=2500)
                except Exception:
                    pass
                out_q.put((True, f"Pressed {key}.\n" + _format_snap(page)))
                continue

            if action == "read":
                if page is None or page.is_closed():
                    out_q.put((True, "No Playwright browser tab is open yet."))
                    continue
                txt = page.evaluate("() => (document.body?.innerText || '').replace(/\\s+/g,' ').trim().slice(0, 2600)")
                out_q.put((True, f"URL: {page.url}\nTitle: {page.title()}\n\n{txt}"))
                continue

            out_q.put((False, f"Unknown browser action: {action}"))
        except Exception as e:
            err_s = str(e)
            if "has been closed" in err_s.lower() or "target closed" in err_s.lower():
                browser = None; context = None; page = None; cur_channel = ""
                out_q.put((False, "Browser tab was closed — call browser_open(url=...) to open a fresh tab."))
            else:
                out_q.put((False, f"Browser error ({action}): {e}"))


def _call(action: str, args: dict | None = None, timeout: float = 35.0) -> str:
    global _worker_started
    if not HAS_PLAYWRIGHT:
        return "Playwright isn't installed in venv (pip install playwright)."
    with _worker_lock:
        if not _worker_started:
            threading.Thread(target=_worker_loop, daemon=True).start()
            _worker_started = True
    out_q: queue.Queue = queue.Queue()
    _cmd_q.put((action, args or {}, out_q))
    try:
        _, res = out_q.get(timeout=timeout)
        return str(res)
    except queue.Empty:
        return f"Browser action '{action}' timed out."


def open_url(url: str, browser: str = "") -> str:
    return _call("open", {"url": url, "browser": browser})


def snapshot() -> str:
    return _call("snapshot")


def click(target: str) -> str:
    return _call("click", {"target": target})


def type_into(text: str, target: str = "", press_enter: bool = True) -> str:
    return _call("type", {"target": target, "text": text, "press_enter": press_enter})


def press(key: str) -> str:
    return _call("press", {"key": key})


def wait_click(target: str, wait_for: str = "visible") -> str:
    """Wait for an in-page state (visible/hidden/stable/attached) then click — no fixed sleep."""
    return _call("wait_click", {"target": target, "wait_for": wait_for})


def type_fast(text: str, target: str = "", press_enter: bool = True) -> str:
    """Type with zero per-character delay (fast lane) — no fixed sleep."""
    return _call("type_fast", {"target": target, "text": text, "press_enter": press_enter})


def read_page() -> str:
    return _call("read")


def close() -> str:
    if not _worker_started:
        return "Browser wasn't running."
    return _call("close", timeout=8.0)


atexit.register(close)
