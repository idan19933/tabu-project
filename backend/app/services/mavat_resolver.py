"""
mavat_resolver.py — browser-driven mavat client (the ONLY thing that works).

Every useful mavat call is bot-gated, so the whole pipeline runs in a real
browser (Playwright sync api; safe inside FastAPI sync `def` routes, which run
in a threadpool):

  * /sv3/Search ............. reCAPTCHA v3 (401 CaptchaNotValid otherwise)
  * /SV4/1?mid=... .......... needs a reCAPTCHA token in an Authorization header
  * /zipAttacments .......... needs a reCAPTCHA token in the POST body

The browser mints those tokens invisibly. So we:
  1. search the plan number, follow the result link -> internal mid,
  2. open the plan page (captures the /SV4/1?mid= JSON = doc inventory),
  3. expand every accordion and click each section's zip-download icon; the
     SPA fires /zipAttacments and the browser downloads the zip, which we save.

Verified end-to-end against רג/1489 (plan 506-0303826): downloads הוראות /
תשריט / נספחים / נוסחי-פרסום zips.

Run requirements: a host that reaches mavat + google reCAPTCHA, with
``playwright install chromium`` done. Selectors are isolated as constants.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

log = logging.getLogger("mavat_resolver")

SV3_URL = "https://mavat.iplan.gov.il/SV3"
SV4_API_RE = re.compile(r"/rest/api/SV4/1\?")
PLAN_LINK_RE = re.compile(r"/SV4/1/(\d+)/310")

# Best-effort selectors (tune here if the SPA markup shifts).
SEARCH_PLACEHOLDER_RE = re.compile("הקלד")          # "הקלדת שם או מספר"
SEARCH_BUTTON_RE = re.compile("חיפוש")
RESULT_LINK_SELECTOR = 'a[href*="/SV4/1/"]'
# Download retry: reCAPTCHA-score flakiness means some sections fail per pass.
# We click each section once per round (deduped by section title) and retry
# only the ones that failed; each section is dropped after 2 no-download tries.
MAX_DOWNLOAD_ROUNDS = 4

ACCORDION_TITLE_SELECTOR = '.uk-accordion-title'
# Section "download all as zip" buttons — one per accordion section. Targeting
# ONLY these (not the per-document `.sv4-icon-docs-view` *view* icons, which
# open a viewer and obstruct later clicks) makes the download deterministic.
ZIP_ICON_SELECTOR = '[class*="download-zip"]'

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


class ResolveError(RuntimeError):
    pass


def _launch(p, headless: bool):
    browser = p.chromium.launch(headless=headless)
    ctx = browser.new_context(locale="he-IL", accept_downloads=True, user_agent=UA)
    return browser, ctx


def _search_to_mid(page, plan_number: str, timeout_ms: int) -> str:
    """Search the plan number and return its internal mid."""
    from playwright.sync_api import TimeoutError as PWTimeout

    page.goto(SV3_URL, wait_until="networkidle", timeout=timeout_ms)
    box = page.get_by_placeholder(SEARCH_PLACEHOLDER_RE)
    box.wait_for(state="visible", timeout=15_000)
    box.fill(plan_number)
    try:
        page.get_by_role("button", name=SEARCH_BUTTON_RE).first.click(timeout=5000)
    except Exception:
        box.press("Enter")

    try:
        page.wait_for_selector(RESULT_LINK_SELECTOR, timeout=timeout_ms, state="attached")
    except PWTimeout:
        raise ResolveError(f"No search results for '{plan_number}'")

    for a in page.query_selector_all(RESULT_LINK_SELECTOR):
        m = PLAN_LINK_RE.search(a.get_attribute("href") or "")
        if m:
            return m.group(1)
    raise ResolveError(f"Could not resolve mid for '{plan_number}'")


# a mavat plan number token, e.g. "תא/ 1219", "רג/1489", "תמא/35"
PLAN_NO_RE = re.compile(r"[א-ת]{1,4}\s*/\s*\d[\d/]*")


def search_by_parcel(gush: str, helka: str | None = None, *, headless: bool = True,
                     timeout_ms: int = 60_000) -> list[dict[str, Any]]:
    """Return [{plan_number, mid}] for plans referencing this גוש ("תכניות חלות").

    Uses the working SV3 free-text search with the query ``גוש <gush>`` (the only
    form that returns parcel results — "גוש X חלקה Y" yields nothing). This is
    gush-level recall; the dossier then point-in-polygons each plan's SHP to the
    plot actually containing the parcel, which is the precise filter. Reuses the
    reCAPTCHA-passing browser session.
    """
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PWTimeout
    except ImportError as e:  # pragma: no cover
        raise ResolveError("playwright not installed") from e

    with sync_playwright() as p:
        browser, ctx = _launch(p, headless)
        page = ctx.new_page()
        try:
            page.goto(SV3_URL, wait_until="networkidle", timeout=timeout_ms)
            page.wait_for_timeout(1500)
            box = page.get_by_placeholder(SEARCH_PLACEHOLDER_RE)
            box.wait_for(state="visible", timeout=15_000)
            box.fill(f"גוש {gush}")
            try:
                page.get_by_role("button", name=SEARCH_BUTTON_RE).first.click(timeout=5000)
            except Exception:
                box.press("Enter")
            try:
                page.wait_for_selector(RESULT_LINK_SELECTOR, timeout=timeout_ms,
                                       state="attached")
            except PWTimeout:
                return []
            page.wait_for_timeout(1500)
            rows = page.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('a[href*="/SV4/1/"]').forEach(a => {
                        const href = a.getAttribute('href') || '';
                        const m = href.match(/\\/SV4\\/1\\/(\\d+)/);
                        const row = a.closest('tr,li,[role=row]') || a.parentElement;
                        const txt = (row ? row.innerText : a.innerText || '')
                                    .replace(/\\s+/g, ' ').trim();
                        out.push({mid: m ? m[1] : null, txt});
                    });
                    return out;
                }""")
            out, seen = [], set()
            for r in rows:
                mid = r.get("mid")
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                m = PLAN_NO_RE.search(r.get("txt") or "")
                plan_no = re.sub(r"\s*", "", m.group(0)) if m else mid
                out.append({"plan_number": plan_no, "mid": mid})
            log.info("search_by_parcel גוש %s -> %d plans: %s", gush, len(out),
                     [o["plan_number"] for o in out])
            return out
        finally:
            ctx.close()
            browser.close()


def resolve_plan(plan_number: str, *, headless: bool = True,
                 timeout_ms: int = 60_000) -> dict[str, Any]:
    """Return ``{"mid", "plan_number", "plan_json"}`` (no download)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise ResolveError("playwright not installed: pip install playwright && "
                           "playwright install chromium") from e

    cap: dict[str, Any] = {"plan_json": None}

    with sync_playwright() as p:
        browser, ctx = _launch(p, headless)
        page = ctx.new_page()

        def on_resp(r):
            try:
                if SV4_API_RE.search(r.url) and r.status == 200 \
                        and "json" in r.headers.get("content-type", ""):
                    cap["plan_json"] = r.json()
            except Exception:
                pass
        page.on("response", on_resp)

        try:
            mid = _search_to_mid(page, plan_number, timeout_ms)
            page.goto(f"https://mavat.iplan.gov.il/SV4/1/{mid}/310",
                      wait_until="domcontentloaded", timeout=timeout_ms)
            for _ in range(30):
                if cap["plan_json"] is not None:
                    break
                page.wait_for_timeout(1000)
            return {"mid": mid, "plan_number": plan_number,
                    "plan_json": cap["plan_json"]}
        finally:
            ctx.close()
            browser.close()


def download_appendices(plan_number: str, out_dir: str, *, headless: bool = True,
                        timeout_ms: int = 90_000) -> dict[str, Any]:
    """Resolve the plan and download every section zip into ``out_dir``.

    Returns ``{"plan_number","mid","output_dir","count","files":[{name,bytes}]}``.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # pragma: no cover
        raise ResolveError("playwright not installed: pip install playwright && "
                           "playwright install chromium") from e

    os.makedirs(out_dir, exist_ok=True)
    cap: dict[str, Any] = {"plan_json": None}
    saved: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    # Pre-seed from any zips already on disk so a re-run only fetches the
    # sections a previous (flaky) run missed — e.g. קבצים דיגיטלים for analysis.
    for _f in os.listdir(out_dir):
        if _f.lower().endswith(".zip"):
            seen_names.add(_f)
            saved.append({"name": _f,
                          "bytes": os.path.getsize(os.path.join(out_dir, _f))})

    with sync_playwright() as p:
        browser, ctx = _launch(p, headless)
        page = ctx.new_page()

        def on_resp(r):
            try:
                if SV4_API_RE.search(r.url) and r.status == 200 \
                        and "json" in r.headers.get("content-type", ""):
                    cap["plan_json"] = r.json()
            except Exception:
                pass
        page.on("response", on_resp)

        def _section_title(el):
            """The accordion-section name a download button belongs to."""
            try:
                t = el.evaluate(
                    "el => { const li = el.closest('li, .uk-accordion > *');"
                    " const h = li && li.querySelector('.uk-accordion-title');"
                    " return h ? h.innerText.split('\\n')[0].trim() : ''; }")
                return (t or "").strip()
            except Exception:
                return ""

        try:
            from playwright.sync_api import TimeoutError as PWTimeout

            mid = _search_to_mid(page, plan_number, timeout_ms)
            page.goto(f"https://mavat.iplan.gov.il/SV4/1/{mid}/310",
                      wait_until="domcontentloaded", timeout=timeout_ms)
            # wait for the plan body to actually render (slow machines need more
            # than a fixed sleep, else 0 buttons are found and the folder is empty)
            try:
                page.wait_for_selector(ACCORDION_TITLE_SELECTOR, timeout=timeout_ms)
            except Exception:
                pass
            page.wait_for_timeout(3000)

            # expand every accordion so the section download buttons go live
            for t in page.query_selector_all(ACCORDION_TITLE_SELECTOR):
                try:
                    t.scroll_into_view_if_needed(timeout=1500)
                    t.click(timeout=2000)
                    page.wait_for_timeout(400)
                except Exception:
                    pass

            try:
                page.wait_for_selector(ZIP_ICON_SELECTOR, timeout=20_000)
            except Exception:
                pass
            page.wait_for_timeout(1500)

            # The ~N download buttons are really a handful of SECTIONS, each often
            # duplicated (desktop+mobile views). Dedupe by section title and click
            # each section ONCE with expect_download — re-clicking a section
            # restarts its (sometimes slow, e.g. 'קבצים דיגיטלים' SHP) server-side
            # zip and it never finishes. Retry only sections that fail, twice each
            # (reCAPTCHA-score rejection produces no download).
            buttons = page.query_selector_all(ZIP_ICON_SELECTOR)
            sections, seen_t = [], set()
            for el in buttons:
                t = _section_title(el)
                if t and t not in seen_t:
                    seen_t.add(t)
                    sections.append(t)
            log.info("plan %s: %d buttons / %d sections: %s",
                     plan_number, len(buttons), len(sections), sections)

            done_sections: set[str] = set()
            for t in sections:                        # respect pre-seeded files
                if any(t in f for f in seen_names):
                    done_sections.add(t)
            fails: dict[str, int] = {}

            for rnd in range(MAX_DOWNLOAD_ROUNDS):
                missing = [t for t in sections if t not in done_sections]
                if not missing:
                    break
                by_title: dict[str, Any] = {}
                for el in page.query_selector_all(ZIP_ICON_SELECTOR):
                    t = _section_title(el)
                    if t in missing and t not in by_title:
                        by_title[t] = el
                for t, el in by_title.items():
                    try:
                        el.scroll_into_view_if_needed(timeout=2000)
                        with page.expect_download(timeout=50_000) as di:
                            el.click(timeout=3000, force=True)
                        dl = di.value                 # download has STARTED
                        name = dl.suggested_filename or (t + ".zip")
                        safe = name.replace("/", "_").replace("\\", "_")
                        done_sections.add(t)
                        if safe in seen_names:
                            continue
                        dest = os.path.join(out_dir, safe)
                        dl.save_as(dest)              # blocks until fully written
                        seen_names.add(safe)
                        saved.append({"name": safe, "bytes": os.path.getsize(dest)})
                        log.info("saved %s (%d bytes)", safe, saved[-1]["bytes"])
                    except PWTimeout:
                        fails[t] = fails.get(t, 0) + 1
                        if fails[t] >= 2:             # likely empty section — drop
                            done_sections.add(t)
                        log.info("section '%s' no download (try %d)", t, fails.get(t, 0))
                    except Exception as e:            # noqa: BLE001
                        log.error("section '%s' failed: %s", t, e)
                log.info("plan %s: round %d -> %d/%d sections done",
                         plan_number, rnd + 1, len(done_sections), len(sections))

            log.info("plan %s: %d sections, %d files saved",
                     plan_number, len(sections), len(saved))
            return {"plan_number": plan_number, "mid": mid,
                    "output_dir": out_dir, "count": len(saved), "files": saved}
        finally:
            ctx.close()
            browser.close()
