"""
nesach_store.py — shared persistence helpers for issued נסחים.

Used by both the נסח API and the dossier orchestrator so the cache/lookup/save
logic lives in one place.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.nesach import Nesach

OUT_ROOT = Path(__file__).resolve().parents[2] / "nesach_recon_out"


def slug(gush: str, helka: str, tat: Optional[str]) -> str:
    return f"{gush}_{helka}" + (f"_{tat}" if tat else "")


def to_dict(n: Nesach) -> dict[str, Any]:
    url = f"/nesach-files/{n.slug}/{n.pdf_name}" if n.pdf_name else None
    return {
        "id": str(n.id), "project_id": str(n.project_id) if n.project_id else None,
        "gush": n.gush, "helka": n.helka, "tat_helka": n.tat_helka,
        "status": n.status, "fee": n.fee, "email": n.email,
        "pdf_name": n.pdf_name, "pdf_url": url, "pdf_bytes": n.pdf_bytes,
        "issued_at": n.issued_at.isoformat() if n.issued_at else None,
    }


def lookup(db: Session, gush: str, helka: str, tat: Optional[str]) -> Optional[Nesach]:
    stmt = (select(Nesach)
            .where(Nesach.gush == gush, Nesach.helka == helka,
                   Nesach.tat_helka == tat, Nesach.status == "issued")
            .order_by(Nesach.issued_at.desc()))
    return db.execute(stmt).scalars().first()


def list_for_parcel(db: Session, gush: str, helka: str) -> list[Nesach]:
    """Every issued נסח for this גוש/חלקה — across all תת-חלקות."""
    stmt = (select(Nesach)
            .where(Nesach.gush == gush, Nesach.helka == helka,
                   Nesach.status == "issued")
            .order_by(Nesach.tat_helka.asc().nulls_first(), Nesach.issued_at.desc()))
    return list(db.execute(stmt).scalars().all())


def on_disk(n: Nesach) -> bool:
    return bool(n.pdf_path and os.path.isfile(n.pdf_path))


def upsert_pdf(db: Session, gush: str, helka: str, tat: Optional[str], data: bytes,
               name: str, *, fee=None, email=None, order_id=None,
               project_id=None) -> Nesach:
    """Save a נסח PDF to disk and upsert its DB row (one per parcel)."""
    dest_dir = OUT_ROOT / slug(gush, helka, tat)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe = name.replace("/", "_").replace("\\", "_")
    dest = dest_dir / safe
    dest.write_bytes(data)

    n = lookup(db, gush, helka, tat)
    if n:
        n.pdf_name, n.pdf_path, n.pdf_bytes = safe, str(dest), len(data)
        n.status = "issued"
        if fee:
            n.fee = fee
        if email:
            n.email = email
        if project_id:
            n.project_id = project_id
    else:
        n = Nesach(gush=gush, helka=helka, tat_helka=tat, status="issued",
                   fee=fee, email=email, project_id=project_id,
                   pdf_name=safe, pdf_path=str(dest), pdf_bytes=len(data),
                   report={"order_id": order_id})
        db.add(n)
    db.commit()
    db.refresh(n)
    return n
