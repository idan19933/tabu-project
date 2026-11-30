"""
nesach_mail.py — fetch the signed נסח PDF from the mailbox it was emailed to.

The Land Registry emails the signed נסח (the official "original") right after
payment. Capturing it from the browser is flaky (download is an ag-Grid icon, and
the real copy arrives by mail anyway), so this is the reliable channel: poll the
inbox over IMAP, open each recent PDF attachment, and keep the one whose text
matches the requested גוש/חלקה(/תת). Identifying by PDF *content* means we don't
have to hard-code the sender or subject.

Config (in .env): NESACH_IMAP_HOST (default imap.gmail.com), NESACH_IMAP_USER,
NESACH_IMAP_PASS. For Gmail use an App Password (Account → Security → App
passwords; requires 2-step verification).
"""
from __future__ import annotations

import email
import imaplib
import logging
import re
import time
from email.header import decode_header
from typing import Any, Optional

log = logging.getLogger("nesach_mail")


class MailError(RuntimeError):
    pass


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def _n(s: str) -> str:
    """A digit run with no-adjacent-digit guards, tolerant of leading zeros, so
    '1' never matches '2'/'12' and '95' never matches '950'."""
    return r"0*" + re.escape(_digits(s)) + r"(?!\d)"


def _subject_matches(subject: str, gush: str, helka: str, tat: Optional[str]) -> bool:
    """Match the registry email subject, which names the parcel exactly, e.g.
    'צפייה בנסח מקוון לנכס גוש 6961 חלקה 95 תת חלקה 1 [סימוכין ...]'.

    This is authoritative — far safer than scanning the PDF for stray digits
    (which caused a תת-1 נסח to match a תת-2 request, since '2' appears somewhere)."""
    s = re.sub(r"\s+", " ", subject or "")
    # גוש <n> ... חלקה <n> in sequence (the gush# is immediately before חלקה)
    if not re.search(r"גוש\s*" + _n(gush) + r"\D{0,15}חלקה\s*" + _n(helka), s):
        return False
    if tat:
        return bool(re.search(r"תת\s*חלקה\s*" + _n(tat), s))
    # no תת requested → reject sub-parcel נסחים (a different document)
    return not re.search(r"תת\s*חלקה\s*\d", s)


def _pdf_has_parcel(data: bytes, gush: str, helka: str) -> bool:
    """Loose secondary sanity check that the attachment is a נסח for this גוש/חלקה."""
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=data, filetype="pdf")
        text = "".join(p.get_text() for p in doc)
    except Exception:
        return True  # don't block on PDF read failures; subject already matched
    nums = set(re.findall(r"\d+", text))
    return _digits(gush) in nums and _digits(helka) in nums


def _decode(s) -> str:
    if not s:
        return ""
    out = []
    for part, enc in decode_header(s):
        if isinstance(part, bytes):
            try:
                out.append(part.decode(enc or "utf-8", "replace"))
            except Exception:
                out.append(part.decode("utf-8", "replace"))
        else:
            out.append(part)
    return "".join(out)


def _iter_pdf_attachments(msg):
    for part in msg.walk():
        fn = _decode(part.get_filename())
        ctype = part.get_content_type()
        if (fn and fn.lower().endswith(".pdf")) or ctype == "application/pdf":
            try:
                data = part.get_payload(decode=True)
            except Exception:
                data = None
            if data:
                yield (fn or "nesach.pdf"), data


def fetch_nesach_pdf(gush: str, helka: str, tat_helka: Optional[str], *,
                     host: str, user: str, password: str,
                     wait_minutes: int = 10, poll_seconds: int = 15,
                     since_days: int = 1) -> Optional[dict[str, Any]]:
    """Poll the inbox until a נסח PDF matching the parcel arrives (or timeout).

    Returns ``{"name", "data"(bytes), "subject", "from"}`` or None on timeout.
    """
    if not (user and password):
        raise MailError("mailbox not configured: set NESACH_IMAP_USER / "
                        "NESACH_IMAP_PASS in .env (Gmail App Password)")

    deadline = wait_minutes * 60
    waited = 0
    # IMAP SINCE filter is date-only; widen with since_days so 'today' always matches
    from datetime import datetime, timedelta, timezone
    # Date.now is unavailable in workflow scripts but this is a plain service.
    since = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%d-%b-%Y")

    while True:
        try:
            M = imaplib.IMAP4_SSL(host)
            M.login(user, password)
            M.select("INBOX")
            typ, data = M.search(None, f'(SINCE {since})')
            ids = data[0].split() if data and data[0] else []
            # newest first
            for num in reversed(ids):
                typ, msgdata = M.fetch(num, "(RFC822)")
                if typ != "OK" or not msgdata or not msgdata[0]:
                    continue
                msg = email.message_from_bytes(msgdata[0][1])
                subj = _decode(msg.get("Subject"))
                # the subject names the exact parcel — must match before we trust it
                if not _subject_matches(subj, gush, helka, tat_helka):
                    continue
                for fn, raw in _iter_pdf_attachments(msg):
                    if _pdf_has_parcel(raw, gush, helka):
                        frm = _decode(msg.get("From"))
                        log.info("matched נסח '%s' (subj: %s) from %s", fn, subj, frm)
                        M.logout()
                        return {"name": fn, "data": raw, "subject": subj, "from": frm}
            M.logout()
        except imaplib.IMAP4.error as e:
            raise MailError(f"IMAP login/search failed: {e}")
        except Exception as e:  # noqa: BLE001
            log.warning("mail poll error: %s", e)

        if waited >= deadline:
            return None
        time.sleep(poll_seconds)
        waited += poll_seconds
