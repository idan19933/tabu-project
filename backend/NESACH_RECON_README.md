# נסח טאבו — Phase 1 feasibility probe (recon to payment)

Implements the spec in `nesach_tabu_playwright.md`. Drives the official Land
Registry ordering SPA by גוש/חלקה **up to the payment step and stops** — it never
submits payment.

- Service: `app/services/nesach_recon.py` (self-discovering Playwright driver)
- Endpoint: `app/api/nesach.py` → `GET /api/nesach/recon`
- Evidence per run: screenshots + HTML snapshots under
  `backend/nesach_recon_out/<gush>_<helka>/` and the JSON report.

## Run

```bash
cd backend
./.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8010
#                                                              ^ 8000 is in use
curl "http://127.0.0.1:8010/api/nesach/recon?gush=6122&helka=148&headless=false"
```

`headless=false` (default) opens a visible Chromium — best anti-bot score on a
residential Israeli IP, same finding as the mavat resolver.

## What Phase 1 established (verified)

The flow **is automatable end-to-end up to the payment page**, with **no
reCAPTCHA in the way**. Verified with a real parcel **גוש 6961 / חלקה 95 / תת-חלקה 1**:
the driver reached the **אישור ותשלום** confirmation page and captured the fee
**₪18.00** (`reached_payment_step: true`), then stopped before any payment.

> Earlier note corrected: a first probe with **גוש 6122 / חלקה 148** stalled with
> "הבא" disabled, which was initially mislabeled a reCAPTCHA gate. It was not —
> that parcel simply does not exist ("לא נמצא מידע על נכס…"). The grecaptcha
> badge on the page is the *invisible* v2 kind that auto-resolves; it never
> blocked the flow. The real gates are: valid parcel numbers, and (for a
> condominium) a תת-חלקה, plus the declaration checkbox on the final page.

The driver walks it with no hand-coded selectors:

1. `…/voucher/main` — picks the **"נסח רגיל"** card → navigates to
   `…/voucher/request/regular`.
2. **Contact step** — fills `שם*`, `דואר אלקטרוני*` (+ אימות), `טלפון נייד`;
   the **"הבא"** button enables and we advance. (Placeholder contact details —
   nothing is submitted/charged.)
3. **Parcel step** — selects the **"גוש וחלקה"** search radio and fills
   `גוש*` (`#block14…`), `חלקה*` (`#plot15…`), optional `תת חלקה` (`#subPlot16…`).

### The real gates (none of them reCAPTCHA)

1. **Valid parcel** — a non-existent גוש/חלקה yields "לא נמצא מידע על נכס…" and
   "הוספה" cannot add it, so "הבא" never enables.
2. **תת-חלקה for a condominium** — "הנכס רשום כבית משותף יש להזין תת חלקה".
3. **הוספה (add to cart)** — the parcel must be added before the wizard advances.
4. **הצהרה checkbox** on the אישור-ותשלום page — must be ticked before "לתשלום".

With those satisfied the wizard reaches the confirmation page showing the fee
(**₪18.00** for a standard נסח). The driver stops there by default
(`to_pay_server=false`): no declaration is accepted, no order is created.

Confirmed along the way:
- **No identity login is required** on the גוש/חלקה path — we never logged in.
  (The `התחברות` header button is an optional site-wide control, not a wall.)
- The exact field ids are Angular-Material dynamic (`block14`, `plot15`, …); the
  driver targets them by their Hebrew `mat-label` text, not by id, so it survives
  re-numbering.

### Report shape

```jsonc
{
  "reached_payment": false,
  "steps": [...],                 // human-readable trace
  "blockers": ["reCAPTCHA", "advance-button-disabled (reCAPTCHA gate)"],
  "artifacts": [{ "url", "screenshot", "html" }],   // per-step evidence
  "out_dir": "…/nesach_recon_out/6122_148",
  // present only if a payment page is reached:
  "payment": { "url", "provider", "amount_text", "fields": [...] }
}
```

## The final gate: reCAPTCHA at submit — human-in-the-loop

Clicking **"סיום ומעבר לתשלום"** on the confirmation page triggers a reCAPTCHA
**image challenge** (the "select all…" grid, in a `recaptcha/api2/bframe`
iframe). This is the *only* real captcha in the whole flow, and it fires only at
the last submit. **We do not auto-solve it** — defeating a government site's
anti-bot control is against ToS and out of scope.

Instead, `pause_for_human=true` (headed only) auto-fills the entire flow, clicks
submit, then **keeps the browser open** so a person solves the captcha and
completes the ₪18 payment. It watches for the issued PDF / success page and saves
the signed PDF to the run's `out_dir`.

```bash
# real ₪18 charge — YOU solve the captcha + pay in the window that opens
curl --max-time 700 "http://127.0.0.1:8010/api/nesach/recon?gush=6961&helka=95&tat_helka=1&email=you@example.com&name=<real name>&pause_for_human=true&headless=false"
```

Report adds: `reached_captcha_challenge`, `paused_for_human`,
`payment_completed`, `success_signal`, `downloads:[{name,path,bytes}]`.

For volume without a per-order captcha, use the institutional account (below).

## Phase 2 (separate, gated task — NOT implemented here)

Each live order costs a mandatory state fee (~₪17–18 standard; ₪74 historical;
₪131 centralized). **There is no free נסח.** Before any card-form automation:

1. **Preferred — official institutional / bulk account.** The Rashut offers
   billing arrangements for high-volume users (law firms, surveyors, developers):
   monthly-billed/prepaid, sometimes with an API or a logged-in session that skips
   per-order entry. This is the ToS-clean way to "pay through the server" at scale.
   **Contact:** `*8653` (option 7 → 1), or the Rashut email on the gov.il service
   page `https://www.gov.il/he/service/land_registration_extract`.
2. **Fallback — authenticated session payment** on the government payment server
   using *your own* billing credentials from the backend secret store (never in
   code/logs), behind an explicit `confirm_pay=true` flag, with a per-day cap, a
   dedupe/PDF cache, and every charge logged.

Given Phase 1's finding, Phase 2 must also solve the reCAPTCHA legitimately — one
more reason the institutional account (which typically isn't gated the same way)
is the recommended path.
```
