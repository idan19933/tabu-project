"""
nesach.py — נסח טאבו (Land Registry extract) endpoints.

  GET  /api/nesach?gush=&helka=&tat_helka=     -> cached נסח from DB (if any)
  GET  /api/nesach/list                        -> all stored נסחים
  GET  /api/nesach/recon?gush=&helka=...        -> drive the ordering flow.
       Default: fill everything and STOP at the ₪ confirmation page (no charge).
       pause_for_human=true (headed): you solve the captcha + pay; the issued PDF
       is captured and PERSISTED to the DB so next time it's served from cache.

The on-disk PDFs live under backend/nesach_recon_out/<slug>/ and are served at
/nesach-files/<slug>/<name>. The DB row (table `nesachim`) records the parcel,
fee, issue date and the PDF path.
"""
from __future__ import annotations

import logging
import os

from fastapi import (APIRouter, Depends, File, Form, HTTPException, Query,
                     UploadFile)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models.nesach import Nesach
from app.services import nesach_mail, nesach_recon as recon, nesach_store as store

log = logging.getLogger("nesach")
router = APIRouter()

# shared persistence helpers (also used by the dossier orchestrator)
_slug = store.slug
_to_dict = store.to_dict
_lookup = store.lookup
_upsert_pdf = store.upsert_pdf


@router.get("")
@router.get("/")
def get_cached(gush: str = Query(...), helka: str = Query(...),
               tat_helka: str | None = Query(None), db: Session = Depends(get_db)):
    """Return the stored נסח for this parcel (with a download URL), or cached=false."""
    n = _lookup(db, gush, helka, tat_helka)
    if not n:
        return {"cached": False, "gush": gush, "helka": helka, "tat_helka": tat_helka}
    # verify the file is still on disk
    on_disk = bool(n.pdf_path and os.path.isfile(n.pdf_path))
    return {"cached": True, "on_disk": on_disk, **_to_dict(n)}


@router.post("/import")
def import_nesach(
    gush: str = Form(...),
    helka: str = Form(...),
    tat_helka: str | None = Form(None),
    fee: str | None = Form(None),
    email: str | None = Form(None),
    order_id: str | None = Form(None),
    project_id: str | None = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """Import an already-issued נסח PDF (e.g. the one emailed after payment) into
    the system, so it shows up and is served from cache — no re-ordering/charge."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are supported")
    n = _upsert_pdf(db, gush, helka, tat_helka, file.file.read(), file.filename,
                    fee=fee, email=email, order_id=order_id, project_id=project_id)
    return {"imported": True, **_to_dict(n)}


@router.post("/fetch-email")
def fetch_from_email(
    gush: str = Query(...),
    helka: str = Query(...),
    tat_helka: str | None = Query(None),
    project_id: str | None = Query(None),
    wait_minutes: int = Query(10, description="how long to wait for the email"),
    db: Session = Depends(get_db),
):
    """If the נסח is already stored → present it. Otherwise wait for the emailed
    PDF (this may take a few minutes), grab it, store it and attach it to the
    project."""
    cached = _lookup(db, gush, helka, tat_helka)
    if cached:
        return {"source": "cache", "cached": True, **_to_dict(cached)}
    try:
        hit = nesach_mail.fetch_nesach_pdf(
            gush, helka, tat_helka,
            host=settings.NESACH_IMAP_HOST, user=settings.NESACH_IMAP_USER,
            password=settings.NESACH_IMAP_PASS, wait_minutes=wait_minutes,
        )
    except nesach_mail.MailError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not hit:
        raise HTTPException(status_code=404,
                            detail=f"no נסח email found for {gush}/{helka} within "
                                   f"{wait_minutes} min")
    n = _upsert_pdf(db, gush, helka, tat_helka, hit["data"], hit["name"],
                    email=settings.NESACH_IMAP_USER, project_id=project_id)
    return {"source": "email", "cached": False, "mail_subject": hit.get("subject"),
            **_to_dict(n)}


@router.get("/list")
def list_nesachim(db: Session = Depends(get_db)):
    rows = db.execute(select(Nesach).order_by(Nesach.issued_at.desc())).scalars().all()
    return {"count": len(rows), "nesachim": [_to_dict(n) for n in rows]}


@router.get("/recon")
def recon_to_payment(
    gush: str = Query(..., description="גוש"),
    helka: str = Query(..., description="חלקה"),
    tat_helka: str | None = Query(None, description="תת-חלקה (apartment), optional"),
    email: str | None = Query(None, description="recipient email, optional"),
    headless: bool = Query(False, description="run Chromium headless (default visible)"),
    to_pay_server: bool = Query(
        False, description="tick the הצהרה declaration and proceed to the gov "
                           "payment server (stops before card entry)."),
    pause_for_human: bool = Query(
        False, description="human-in-the-loop: auto-fill everything, keep the headed "
                           "browser open so YOU solve the reCAPTCHA and pay. Captures "
                           "and PERSISTS the signed PDF."),
    wait_minutes: int = Query(20, description="how long to wait for the human (pause mode)"),
    mail_wait_minutes: int = Query(8, description="how long to wait for the emailed PDF"),
    name: str | None = Query(None, description="applicant name (real one when paying)"),
    project_id: str | None = Query(None, description="link the נסח to this project"),
    db: Session = Depends(get_db),
):
    """Order a נסח. If it's already in the system → present it (no charge). Else
    drive the flow (human-in-the-loop pays + solves the captcha), then WAIT for the
    emailed PDF, store it and attach it to the project."""
    # 1) already in the system → just present it
    cached = _lookup(db, gush, helka, tat_helka)
    if cached:
        if project_id and not cached.project_id:
            cached.project_id = project_id
            db.commit()
        return {"already_in_system": True, "source": "cache", **_to_dict(cached)}

    # 2) drive the ordering flow (read-only unless pause_for_human pays)
    try:
        report = recon.recon_to_payment(
            gush=gush, helka=helka, tat_helka=tat_helka,
            email=email, name=name, headless=headless,
            to_pay_server=to_pay_server, pause_for_human=pause_for_human,
            wait_minutes=wait_minutes,
        )
    except recon.ReconError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"recon error: {e}")

    # 3) if the browser captured the PDF directly, store it
    if report.get("payment_completed") and report.get("downloads"):
        pdf = report["downloads"][0]
        data = None
        try:
            with open(pdf["path"], "rb") as fh:
                data = fh.read()
        except Exception:
            pass
        if data:
            n = _upsert_pdf(db, gush, helka, tat_helka, data, pdf["name"],
                            fee=(report.get("confirmation") or {}).get("total"),
                            email=email, order_id=report.get("order_id"),
                            project_id=project_id)
            report["nesach"] = _to_dict(n)
            report["pdf_url"] = report["nesach"]["pdf_url"]
            return report

    # 4) PDF goes to the mailbox — wait for it (may take a few minutes), grab + link
    if report.get("reached_payment_step") and pause_for_human \
            and settings.NESACH_IMAP_USER:
        report["waiting_for_email"] = True
        try:
            hit = nesach_mail.fetch_nesach_pdf(
                gush, helka, tat_helka,
                host=settings.NESACH_IMAP_HOST, user=settings.NESACH_IMAP_USER,
                password=settings.NESACH_IMAP_PASS, wait_minutes=mail_wait_minutes,
            )
        except nesach_mail.MailError as e:
            report["mail_error"] = str(e)
            hit = None
        if hit:
            n = _upsert_pdf(db, gush, helka, tat_helka, hit["data"], hit["name"],
                            fee=(report.get("confirmation") or {}).get("total"),
                            email=settings.NESACH_IMAP_USER,
                            order_id=report.get("order_id"), project_id=project_id)
            report["nesach"] = _to_dict(n)
            report["pdf_url"] = report["nesach"]["pdf_url"]
            report["source"] = "email"

    return report
