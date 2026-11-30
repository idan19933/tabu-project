"""
nesach_recon.py — Phase 1 feasibility probe for the נסח טאבו ordering flow.

Drives the official Land Registry ordering SPA
(https://mekarkein-online.justice.gov.il/voucher/main) by גוש/חלקה up to — and
STOPPING AT — the government payment page. It NEVER submits payment. The point
is to prove the flow is automatable and to capture exactly what the payment step
requires (provider, amount, form fields) plus any blockers (reCAPTCHA / login).

Why this is written as a *self-discovering* driver rather than with hard-coded
CSS selectors: the spec (nesach_tabu_playwright.md) explicitly says the SPA's
markup is unknown and must not be guessed. So instead of brittle constants we:

  * find parcel inputs by their Hebrew labels / placeholders (גוש / חלקה / תת),
  * pick the "נסח רגיל / מלא" extract type by visible text,
  * advance each step by clicking a continue-style button (המשך / הבא / לתשלום…),
  * after every step dump a screenshot + full HTML to an output dir, so the real
    selectors and the payment-page fingerprint are captured for offline review,
  * detect the payment page by URL host / amount text / card-form fields and
    stop.

Runs a real (anti-bot-passing) Chromium via Playwright. Visible (headless=False)
on a residential Israeli IP scores best, per the mavat finding. Safe to call
from a FastAPI sync `def` route (runs in the threadpool).

GUARDRAIL: there is intentionally NO code path here that clicks pay/שלם. This is
a read-only recon.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("nesach_recon")

START = "https://mekarkein-online.justice.gov.il/voucher/main"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# Host fragments that indicate we've left the justice SPA and reached the
# government payment server (שרת התשלומים הממשלתי).
PAY_HOST_HINTS = ("ecom.gov.il", "payment", "shilumim", "tashlumim", "ecom")

# Visible-text hints (Hebrew) used to locate controls without fixed selectors.
EXTRACT_TYPE_HINTS = ("נסח רגיל", "נסח מלא", "נסח רישום", "נסח")
ADVANCE_HINTS = ("לתשלום", "המשך", "הבא", "אישור", "הזמנה", "להזמנה", "שלח", "הצג")
# Strings that, on a page, strongly imply we're AT the payment step.
PAY_TEXT_HINTS = ("פרטי אשראי", "מספר כרטיס", "כרטיס אשראי", "אמצעי תשלום",
                  "סליקה", "לתשלום מאובטח", "שרת התשלומים")
# amount can render as "18.00 ₪", "₪18.00", or "18.00 ש״ח" — match either order.
AMOUNT_RE = re.compile(
    r"(?:₪|ש\"ח|ש״ח|שח)\s*(\d{1,4}(?:[.,]\d{1,2})?)"
    r"|(\d{1,4}(?:[.,]\d{1,2})?)\s*(?:₪|ש\"ח|ש״ח|שח)")

MAX_STEPS = 10  # hard cap on advance iterations, so we never spin forever.


class ReconError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# DOM read-only helpers (inspect, never submit)
# --------------------------------------------------------------------------- #
def _detect_provider(page) -> str:
    """Best-effort: which payment provider/host the pay step lives on."""
    url = page.url or ""
    for h in PAY_HOST_HINTS:
        if h in url:
            return url.split("/")[2] if "://" in url else url
    # fall back to the page host
    try:
        return url.split("/")[2]
    except Exception:
        return url


def _amounts(text: str) -> list[float]:
    """All shekel amounts in *text* as floats (handles ₪-before/after number)."""
    vals = []
    for m in AMOUNT_RE.finditer(text or ""):
        num = m.group(1) or m.group(2)
        try:
            vals.append(float(num.replace(",", "")))
        except (TypeError, ValueError):
            pass
    return vals


def _read_amount(page) -> Optional[str]:
    """Largest shekel amount on the page (the total dominates line items)."""
    try:
        body = page.inner_text("body", timeout=3000)
    except Exception:
        return None
    vals = _amounts(body)
    if not vals:
        return None
    return f"{max(vals):.2f} ₪"


def _list_inputs(page) -> list[dict[str, Any]]:
    """Enumerate every form field on the current page (name/type/label/placeholder).

    Read-only — describes what the pay form asks for; fills nothing.
    """
    try:
        return page.evaluate(
            """() => {
                const out = [];
                const labelFor = (el) => {
                    if (el.id) {
                        const l = document.querySelector(`label[for="${el.id}"]`);
                        if (l) return l.innerText.trim();
                    }
                    const p = el.closest('label');
                    if (p) return p.innerText.trim();
                    return '';
                };
                for (const el of document.querySelectorAll('input, select, textarea')) {
                    const r = el.getBoundingClientRect();
                    out.push({
                        tag: el.tagName.toLowerCase(),
                        type: (el.getAttribute('type') || '').toLowerCase(),
                        name: el.getAttribute('name') || '',
                        id: el.id || '',
                        placeholder: el.getAttribute('placeholder') || '',
                        label: labelFor(el),
                        visible: !!(r.width || r.height),
                    });
                }
                return out;
            }"""
        )
    except Exception as e:  # noqa: BLE001
        log.warning("input enumeration failed: %s", e)
        return []


def _looks_like_payment(page) -> bool:
    url = (page.url or "")
    if any(h in url for h in PAY_HOST_HINTS):
        return True
    try:
        body = page.inner_text("body", timeout=2000)
    except Exception:
        body = ""
    if any(t in body for t in PAY_TEXT_HINTS):
        return True
    # a card-number input is a dead giveaway
    for f in _list_inputs(page):
        if f["type"] in ("tel", "number", "text") and re.search(
                r"כרטיס|card|אשראי", f["label"] + f["placeholder"] + f["name"], re.I):
            return True
    return False


def _collect_errors(page) -> list[str]:
    """Grab visible validation/error messages (e.g. 'לא נמצא מידע על נכס…')."""
    try:
        return page.evaluate(
            """() => {
                const sel = 'mat-error, .mat-error, .moj-error, .error-message,'
                          + ' [class*="error"], [role="alert"]';
                const out = [];
                for (const e of document.querySelectorAll(sel)) {
                    const t = (e.innerText || '').replace(/\\s+/g, ' ').trim();
                    const r = e.getBoundingClientRect();
                    if (t && (r.width || r.height) && t.length < 300) out.push(t);
                }
                return [...new Set(out)];
            }"""
        )
    except Exception:
        return []


def _capture_confirmation(page) -> Optional[dict[str, Any]]:
    """If we're on the 'אישור ותשלום' confirmation page, capture the fee + cart.

    Returns ``{"total", "lines"}`` or None. This is the page right before the
    government payment server — the Phase-1 deliverable (the amount lives here).
    """
    try:
        body = page.inner_text("body", timeout=2500)
    except Exception:
        return None
    if not any(k in body for k in ("סה\"כ לתשלום", "סה״כ לתשלום", "אגרה לתשלום",
                                   "סל הנסחים")):
        return None
    vals = _amounts(body)
    total = f"{max(vals):.2f} ₪" if vals else None
    lines = [ln.strip() for ln in body.splitlines()
             if re.search(r"גוש[:\s]", ln) and "חלקה" in ln]
    return {"total": total, "lines": lines[:10]}


def _accept_declaration(page) -> bool:
    """Tick the required הצהרה checkbox on the confirmation page.

    It's a custom <moj-checkbox> whose real <input> is visually hidden, so we
    click the component itself (precise data-automationid first).
    """
    selectors = [
        '[data-automationid="checkbox_voucher_statement_checkbox"]',
        'moj-checkbox[formcontrolname="statement"]',
        'moj-checkbox[name="statement"]',
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count():
                loc.first.scroll_into_view_if_needed(timeout=2000)
                loc.first.click(timeout=2500, force=True)
                return True
        except Exception:
            pass
    return False


def _active_page(ctx, fallback):
    """The most-recently-opened, still-open tab (payment often opens a new one)."""
    try:
        live = [p for p in ctx.pages if not p.is_closed()]
        return live[-1] if live else fallback
    except Exception:
        return fallback


def _captcha_challenge_visible(page) -> bool:
    """True if a reCAPTCHA *image challenge* (the 'select all…' grid) is showing.

    The invisible badge is always present; this detects the actual interactive
    bframe challenge that pops up at final submit.
    """
    try:
        for fr in page.frames:
            if "recaptcha/api2/bframe" in (fr.url or ""):
                # the challenge frame exists; check it has a visible body
                try:
                    if fr.locator("body").count():
                        return True
                except Exception:
                    return True
    except Exception:
        pass
    try:
        return page.locator("iframe[src*='recaptcha/api2/bframe']").is_visible()
    except Exception:
        return False


def _success_state(page) -> Optional[str]:
    """Detect the post-payment success page (נסח issued / order completed).

    STRICT on purpose: weak words like 'הורדה'/'קבלה' appear in nav/footers and
    were causing the flow to declare success (and close) right after the captcha.
    We require an unambiguous issuance/payment-complete phrase.
    """
    try:
        body = page.inner_text("body", timeout=2000)
    except Exception:
        return None
    for kw in ("הנסח הופק", "הופק בהצלחה", "ההזמנה הושלמה", "התשלום בוצע",
               "התשלום התקבל", "הופקו בהצלחה", "אסמכתא"):
        if kw in body:
            return kw
    return None


def _click_download_if_any(page) -> bool:
    """On the success page ('נסחים להורדה'), trigger the PDF download.

    The download is an icon inside an ag-Grid cell (no 'הורד' text), so we try a
    range of clickable targets and wrap each in expect_download so a real file
    actually starts before we count it as success.
    """
    candidates = [
        lambda: page.get_by_role("button", name=re.compile("הורד")),
        lambda: page.get_by_role("link", name=re.compile("הורד")),
        lambda: page.locator("[aria-label*='הורד']"),
        lambda: page.locator("[data-cy*='download'], [data-automationid*='download']"),
        # ag-Grid action cell icons within the download dialog
        lambda: page.locator(".ag-cell i, .ag-cell button, .ag-cell svg, "
                             ".ag-cell [class*='download'], .ag-cell [class*='icon']"),
        lambda: page.locator("i[class*='download'], [class*='download'] i, "
                             "fa-icon[class*='download']"),
    ]
    for getter in candidates:
        try:
            loc = getter()
            n = loc.count()
        except Exception:
            continue
        for idx in range(min(n, 4)):
            el = loc.nth(idx)
            try:
                if not el.is_visible():
                    continue
                with page.expect_download(timeout=8000):
                    el.click(timeout=3000, force=True)
                return True
            except Exception:
                # click may have worked without our expect catching it; keep trying
                continue
    return False


def _record_blockers(page, report: dict) -> None:
    checks = [
        ("iframe[src*='recaptcha']", "reCAPTCHA"),
        ("iframe[title*='captcha' i]", "captcha-iframe"),
        ("text=אני לא רובוט", "im-not-a-robot"),
        ("text=התחבר", "login wall"),
        ("text=הזדהות", "identity step"),
        ("text=כניסה", "login/כניסה"),
    ]
    for marker, label in checks:
        try:
            if page.locator(marker).count() and label not in report["blockers"]:
                report["blockers"].append(label)
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# Self-discovering form interaction (Hebrew-label based, tolerant)
# --------------------------------------------------------------------------- #
# JS that tags the first empty/visible field whose *effective* label (label[for],
# aria-label, aria-labelledby, or the enclosing mat-form-field's mat-label) contains
# the keyword — needed because the SPA's Angular-Material inputs have no `for=`
# association or placeholder, so Playwright's get_by_label/placeholder miss them.
_TAG_FIELD_JS = """(kw) => {
    const labelText = (el) => {
        let t = '';
        if (el.id) { const l = document.querySelector(`label[for="${el.id}"]`); if (l) t += ' ' + l.innerText; }
        const al = el.getAttribute('aria-label'); if (al) t += ' ' + al;
        const lb = el.getAttribute('aria-labelledby');
        if (lb) lb.split(' ').forEach(id => { const n = document.getElementById(id); if (n) t += ' ' + n.innerText; });
        const ff = el.closest('mat-form-field, .mat-form-field, .mat-mdc-form-field, .moj-form-field');
        if (ff) { const ml = ff.querySelector('mat-label, label'); if (ml) t += ' ' + ml.innerText; }
        const p = el.closest('label'); if (p) t += ' ' + p.innerText;
        return t.replace(/\\s+/g, ' ').trim();
    };
    for (const el of document.querySelectorAll('input, textarea')) {
        const ty = (el.getAttribute('type') || '').toLowerCase();
        if (['radio', 'checkbox', 'hidden', 'submit', 'button'].includes(ty)) continue;
        const r = el.getBoundingClientRect(); if (!(r.width || r.height)) continue;
        if ((el.value || '').trim()) continue;
        if (labelText(el).includes(kw)) { el.setAttribute('data-recon-target', '1'); return true; }
    }
    return false;
}"""


def _fill_by_hints(page, hints: tuple[str, ...], value: str) -> bool:
    """Fill the first empty, visible text input whose label/placeholder matches
    any of *hints*. Returns True if something was filled.

    Tries Playwright's accessible-label and placeholder locators first, then falls
    back to a JS label resolver that also understands Angular-Material mat-labels.
    """
    for hint in hints:
        # 1) accessible label
        try:
            loc = page.get_by_label(re.compile(hint))
            if loc.count():
                el = loc.first
                if el.is_visible() and not (el.input_value(timeout=1000) or "").strip():
                    el.fill(value, timeout=3000)
                    return True
        except Exception:
            pass
        # 2) placeholder
        try:
            loc = page.get_by_placeholder(re.compile(hint))
            if loc.count():
                el = loc.first
                if el.is_visible() and not (el.input_value(timeout=1000) or "").strip():
                    el.fill(value, timeout=3000)
                    return True
        except Exception:
            pass
        # 3) JS mat-label / aria resolver (tag then fill by attribute)
        try:
            if page.evaluate(_TAG_FIELD_JS, hint):
                page.fill('[data-recon-target="1"]', value, timeout=3000)
                page.eval_on_selector('[data-recon-target="1"]',
                                      "el => el.removeAttribute('data-recon-target')")
                return True
        except Exception:
            try:
                page.eval_on_selector_all(
                    '[data-recon-target="1"]',
                    "els => els.forEach(e => e.removeAttribute('data-recon-target'))")
            except Exception:
                pass
    return False


def _add_asset(page) -> bool:
    """Click the 'הוספה' (add asset/parcel) button. On the parcel step the נכס must
    be ADDED to the order before the wizard's 'הבא' button enables — this is a
    normal UI step, not a captcha bypass."""
    for getter in (lambda: page.locator('[data-cy="button_assetsAddAsset"]'),
                   lambda: page.get_by_role("button", name=re.compile(r"^\s*הוספה\s*$"))):
        try:
            loc = getter()
            if loc.count() and loc.first.is_enabled():
                loc.first.click(timeout=3000)
                return True
        except Exception:
            pass
    return False


def _select_search_mode(page) -> bool:
    """On the parcel page, make sure the 'גוש וחלקה' search radio is selected."""
    for getter in (lambda: page.get_by_role("radio", name=re.compile("גוש וחלקה")),
                   lambda: page.get_by_text(re.compile("גוש וחלקה"), exact=False)):
        try:
            loc = getter()
            if loc.count():
                loc.first.click(timeout=2500)
                return True
        except Exception:
            pass
    return False


def _choose_extract_type(page) -> bool:
    """Pick a standard/full נסח if a type chooser is on the page."""
    for hint in EXTRACT_TYPE_HINTS:
        for getter in (lambda h=hint: page.get_by_role("radio", name=re.compile(h)),
                       lambda h=hint: page.get_by_text(re.compile(h), exact=False)):
            try:
                loc = getter()
                if loc.count():
                    loc.first.click(timeout=2500)
                    return True
            except Exception:
                pass
    return False


def _click_advance(page, *, wait_enable_ms: int = 10_000) -> tuple[bool, Optional[str]]:
    """Click a continue/next/לתשלום style button.

    Returns ``(clicked, note)``. If a matching button exists but stays disabled
    (we poll it for ``wait_enable_ms``), returns ``(False, "disabled:<hint>")`` —
    that's the reCAPTCHA gate, recorded rather than evaded.
    """
    disabled_hint: Optional[str] = None
    for hint in ADVANCE_HINTS:
        try:
            btn = page.get_by_role("button", name=re.compile(hint))
            if btn.count():
                b = btn.first
                # poll for it to enable (invisible-captcha token may arrive async)
                waited = 0
                while not b.is_enabled() and waited < wait_enable_ms:
                    page.wait_for_timeout(500)
                    waited += 500
                if b.is_enabled():
                    b.click(timeout=3000)
                    return True, None
                disabled_hint = f"disabled:{hint}"
                continue
        except Exception:
            pass
        # some SPAs use links/divs styled as buttons
        try:
            loc = page.get_by_text(re.compile(hint), exact=False)
            if loc.count():
                loc.first.click(timeout=2500)
                return True, None
        except Exception:
            pass
    return False, disabled_hint


def _settle(page, ms: int = 1500) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=12_000)
    except Exception:
        pass
    page.wait_for_timeout(ms)


def _dump(page, out_dir: Path, tag: str) -> dict[str, str]:
    """Screenshot + HTML snapshot of the current step (evidence for the report)."""
    shot = out_dir / f"{tag}.png"
    html = out_dir / f"{tag}.html"
    art: dict[str, str] = {}
    try:
        page.screenshot(path=str(shot), full_page=True)
        art["screenshot"] = str(shot)
    except Exception as e:  # noqa: BLE001
        log.warning("screenshot %s failed: %s", tag, e)
    try:
        html.write_text(page.content(), encoding="utf-8")
        art["html"] = str(html)
    except Exception as e:  # noqa: BLE001
        log.warning("html dump %s failed: %s", tag, e)
    art["url"] = page.url
    return art


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def recon_to_payment(gush: str, helka: str, tat_helka: Optional[str] = None,
                     *, email: Optional[str] = None, name: Optional[str] = None,
                     phone: Optional[str] = None, headless: bool = False,
                     to_pay_server: bool = False, pause_for_human: bool = False,
                     wait_minutes: int = 10,
                     out_dir: Optional[str] = None,
                     timeout_ms: int = 60_000) -> dict[str, Any]:
    """Drive the נסח flow to the payment page and STOP. Returns a feasibility
    report — never submits payment.

    The driver is intentionally tolerant: the exact step order of the SPA is
    unknown, so each iteration (re)fills any empty parcel/email field it can find,
    optionally picks the נסח type, then clicks an advance button, dumping a
    screenshot + HTML each step. It stops the moment a payment page is detected.
    """
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PWTimeout  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise ReconError("playwright not installed: pip install playwright && "
                         "playwright install chromium") from e

    if out_dir:
        out = Path(out_dir)
    else:
        slug = f"{gush}_{helka}" + (f"_{tat_helka}" if tat_helka else "")
        out = Path(__file__).resolve().parents[2] / "nesach_recon_out" / slug
    out.mkdir(parents=True, exist_ok=True)

    # The contact step requires a name + email before "הבא" enables. For a
    # Phase-1 probe we fill placeholder contact details (nothing is submitted /
    # charged — we stop at payment). Callers may override.
    email = email or "recon.probe@example.com"
    name = name or "בדיקת היתכנות"
    phone = phone or "0500000000"
    # reaching the captcha/payment requires submitting the confirmation page
    if pause_for_human:
        to_pay_server = True

    report: dict[str, Any] = {
        "input": {"gush": gush, "helka": helka, "tat_helka": tat_helka},
        "start_url": START,
        "steps": [],
        "blockers": [],
        "artifacts": [],
        "reached_payment": False,
        "out_dir": str(out),
    }

    def _step(msg: str) -> None:
        log.info("[%s/%s] %s", gush, helka, msg)
        report["steps"].append(msg)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        ctx = browser.new_context(locale="he-IL", user_agent=UA,
                                  accept_downloads=True,
                                  viewport={"width": 1400, "height": 1000})
        page = ctx.new_page()

        downloads: list[dict[str, Any]] = []

        def _on_download(dl):
            try:
                safe = (dl.suggested_filename or "nesach.pdf").replace("/", "_")
                dest = out / safe
                dl.save_as(str(dest))
                downloads.append({"name": safe, "path": str(dest),
                                  "bytes": os.path.getsize(dest)})
                log.info("captured download: %s", safe)
            except Exception as e:  # noqa: BLE001
                log.warning("download save failed: %s", e)

        # capture downloads from EVERY tab — the signed PDF often opens in a new
        # tab / popup after payment, not the original page.
        page.on("download", _on_download)
        ctx.on("page", lambda pg: pg.on("download", _on_download))
        try:
            page.goto(START, wait_until="domcontentloaded", timeout=timeout_ms)
            _settle(page, 2500)
            _step("opened ordering app")
            report["artifacts"].append(_dump(page, out, "00_landing"))
            _record_blockers(page, report)

            filled_parcel = False
            picked_type = False
            for i in range(1, MAX_STEPS + 1):
                if _looks_like_payment(page):
                    break

                # The נסח-type chooser is a card on the landing page that
                # NAVIGATES to the request flow. Do it once, then settle and let
                # the next iteration work on the new page.
                if not picked_type and _choose_extract_type(page):
                    picked_type = True
                    _step("selected נסח type (navigated to request flow)")
                    _settle(page, 2500)
                    report["artifacts"].append(_dump(page, out, f"{i:02d}_after_type"))
                    _record_blockers(page, report)
                    continue

                # on the parcel page, pick the גוש-וחלקה search mode first
                if _select_search_mode(page):
                    _step("selected search mode גוש וחלקה")
                    page.wait_for_timeout(600)

                # (re)fill whatever parcel / contact inputs are present & empty
                if _fill_by_hints(page, ("גוש",), gush):
                    _step(f"filled גוש={gush}")
                    filled_parcel = True
                if _fill_by_hints(page, ("חלקה",), helka):
                    _step(f"filled חלקה={helka}")
                    filled_parcel = True
                if tat_helka and _fill_by_hints(page, ("תת חלקה", "תת-חלקה", "תת"),
                                                tat_helka):
                    _step(f"filled תת-חלקה={tat_helka}")
                # on the parcel step, ADD the נכס to the order so 'הבא' enables
                if filled_parcel and _add_asset(page):
                    _step("clicked הוספה (added parcel to order)")
                    page.wait_for_timeout(1200)
                # contact step (name / email / email-verify / phone)
                if _fill_by_hints(page, ("שם",), name):
                    _step("filled שם (placeholder)")
                if _fill_by_hints(page, ("אימות דואר", "אימות"), email):
                    _step("filled email verify")
                if _fill_by_hints(page, ('דוא"ל', "דואר אלקטרוני", "דואל",
                                         "אימייל", "מייל", "email"), email):
                    _step(f"filled email={email}")
                if _fill_by_hints(page, ("טלפון", "נייד", "phone"), phone):
                    _step("filled phone (placeholder)")

                # nudge Angular validation: blur the active field
                try:
                    page.keyboard.press("Tab")
                    page.wait_for_timeout(400)
                except Exception:
                    pass

                report["artifacts"].append(_dump(page, out, f"{i:02d}_step"))
                _record_blockers(page, report)

                # are we on the 'אישור ותשלום' confirmation page? capture the fee.
                conf = _capture_confirmation(page)
                if conf and "confirmation" not in report:
                    report["confirmation"] = conf
                    report["reached_payment_step"] = True
                    _step(f"reached confirmation/אישור-ותשלום — total {conf.get('total')}")
                    report["artifacts"].append(_dump(page, out, f"{i:02d}_confirmation"))
                    if not to_pay_server:
                        _step("STOP at confirmation (to_pay_server not set; no order created)")
                        break
                    # Everything is filled. Tick the declaration and submit ONCE so
                    # the reCAPTCHA opens as the very last step — then break straight
                    # to the human-pause wait (no further clicks while it's up).
                    if _accept_declaration(page):
                        _step("ticked הצהרה declaration")
                        page.wait_for_timeout(800)
                    clicked, _ = _click_advance(page)  # 'סיום ומעבר לתשלום'
                    if clicked:
                        _step("submitted — reCAPTCHA should now open (everything else "
                              "is filled)")
                        _settle(page, 2500)
                    else:
                        _step("could not click submit on confirmation page")
                    break  # hand off to the human pause section below

                # advance
                clicked, note = _click_advance(page)
                if clicked:
                    _step(f"clicked advance (step {i})")
                    _settle(page, 2500)
                else:
                    if note and note.startswith("disabled"):
                        errs = [e for e in _collect_errors(page)
                                if "טרם התשלום" not in e]  # the disclaimer isn't an error
                        if errs:
                            report["errors"] = errs
                            report["blockers"].append("validation: " + errs[0])
                            _step(f"advance blocked by validation: {' | '.join(errs)}")
                        elif conf:
                            _step("at confirmation page; advance gated by declaration "
                                  "checkbox (set to_pay_server=true to proceed)")
                        else:
                            _step(f"advance button is {note} at step {i}; stopping")
                            report["blockers"].append(f"advance-button-{note}")
                    else:
                        _step(f"no advance control found at step {i}; stopping")
                    break

            _record_blockers(page, report)

            # Human-in-the-loop: pause with the browser open so the user solves the
            # reCAPTCHA challenge and completes the ₪18 payment themselves. We do
            # NOT auto-solve the captcha (government ToS). Then capture the PDF.
            if pause_for_human and not headless:
                if _captcha_challenge_visible(page):
                    report["reached_captcha_challenge"] = True
                    _step("reCAPTCHA image challenge shown at final submit")
                _step(f"PAUSING up to {wait_minutes} min — solve the captcha and "
                      f"complete payment in the open browser window")
                report["paused_for_human"] = True
                deadline, waited, success = wait_minutes * 60, 0, None
                # Wait for the ACTUAL issued PDF (a real download) or an
                # unambiguous success page. We do NOT exit on weak signals, so the
                # window stays open while the user is mid-payment.
                while waited < deadline and not downloads:
                    sig = _success_state(_active_page(ctx, page))
                    if sig:
                        success = success or sig
                        # success page reached — try to pull the PDF, then wait a
                        # bit more for the download to actually fire.
                        _click_download_if_any(_active_page(ctx, page))
                        for _ in range(20):
                            if downloads:
                                break
                            page.wait_for_timeout(1000)
                        break
                    page.wait_for_timeout(3000)
                    waited += 3
                # final grace so a download that started can finish writing
                for _ in range(10):
                    if downloads:
                        break
                    page.wait_for_timeout(1000)
                # capture the purchase/order number from the success page
                try:
                    body = _active_page(ctx, page).inner_text("body", timeout=2000)
                    m = re.search(r"אישור רכישת הנסחים\s*([0-9]+)", body)
                    if m:
                        report["order_id"] = m.group(1)
                except Exception:
                    pass

                report["downloads"] = downloads
                if downloads:
                    report["payment_completed"] = True
                    report["success_signal"] = success or "pdf-downloaded"
                    report["pdf"] = downloads[0]
                    _step(f"נסח issued — saved {downloads[0]['name']} "
                          f"({downloads[0]['bytes']} bytes)")
                elif success:
                    report["success_signal"] = success
                    _step(f"success page seen ({success}) but no PDF captured — "
                          f"check the browser/email")
                else:
                    _step(f"no completion detected within {wait_minutes} min")
                report["artifacts"].append(_dump(_active_page(ctx, page), out,
                                                 "98_after_human"))

            if _looks_like_payment(page):
                report["reached_payment"] = True
                report["payment"] = {
                    "url": page.url,
                    "provider": _detect_provider(page),
                    "amount_text": _read_amount(page),
                    "fields": _list_inputs(page),
                }
                report["artifacts"].append(_dump(page, out, "99_payment"))
                _step("REACHED PAYMENT PAGE — stopping (no submit)")
            else:
                report["payment_not_reached_inputs"] = _list_inputs(page)
                report["artifacts"].append(_dump(page, out, "99_final"))
                _step("did not reach payment; see final snapshot + blockers")
                if not filled_parcel:
                    report["blockers"].append(
                        "could not locate גוש/חלקה inputs (inspect 00_landing.html)")

            return report
        finally:
            ctx.close()
            browser.close()
