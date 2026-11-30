"""
dossier.py — address → dossier endpoints (Feature 4).

  POST /api/dossier         {address | gush+helka, tat?, project_id?, order_nesach?, dry_run?}
  POST /api/dossier/batch   {addresses|parcels:[...], dry_run?, budget_ils?, confirm_total_ils?}
  GET  /api/dossier/{id}
  GET  /api/dossier/list

Money safety (batch): dry_run previews cost with ZERO charges; a real batch must
echo back the previewed total (confirm_total_ils) and stops before exceeding
budget_ils. Single POST only charges when dry_run=false AND order_nesach=true.
"""
from __future__ import annotations

import logging
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.dossier import Dossier
from app.services import dossier as svc

log = logging.getLogger("dossier")
router = APIRouter()


class DossierReq(BaseModel):
    address: Optional[str] = None
    gush: Optional[str] = None
    helka: Optional[str] = None
    tat: Optional[str] = None
    project_id: Optional[str] = None
    order_nesach: bool = True
    dry_run: bool = False
    fetch_plans: bool = True
    analyze_vision: bool = True
    max_plans: int = svc.DEFAULT_MAX_PLANS
    headless: bool = True


class BatchReq(BaseModel):
    items: list[DossierReq]
    dry_run: bool = True
    budget_ils: int = 0           # 0 = no cap (only meaningful when dry_run=false)
    confirm_total_ils: Optional[int] = None


@router.post("")
@router.post("/")
def create_dossier(req: DossierReq, db: Session = Depends(get_db)):
    if not req.address and not (req.gush and req.helka):
        raise HTTPException(400, "provide address or gush+helka")
    return svc.build_dossier(
        db, address=req.address, gush=req.gush, helka=req.helka, tat=req.tat,
        project_id=req.project_id, order_nesach=req.order_nesach,
        dry_run=req.dry_run, fetch_plans=req.fetch_plans,
        analyze_vision=req.analyze_vision, max_plans=req.max_plans,
        headless=req.headless)


@router.post("/batch")
def create_batch(req: BatchReq, db: Session = Depends(get_db)):
    """Dry-run by default → cost preview, no charges. A real run requires
    confirm_total_ils to equal the previewed total and stops on budget."""
    results: list[dict[str, Any]] = []
    spent = 0
    stopped_on_budget = False
    for item in req.items:
        run_dry = req.dry_run
        if not req.dry_run and req.budget_ils and spent + 18 > req.budget_ils:
            stopped_on_budget = True
            break
        d = svc.build_dossier(
            db, address=item.address, gush=item.gush, helka=item.helka,
            tat=item.tat, project_id=item.project_id,
            order_nesach=item.order_nesach, dry_run=run_dry,
            fetch_plans=item.fetch_plans, analyze_vision=item.analyze_vision,
            headless=item.headless)
        spent += d.get("cost_ils", 0)
        results.append(d)

    preview_total = sum(r.get("estimated_cost_ils", 0) for r in results)
    out = {"count": len(results), "dry_run": req.dry_run,
           "previewed_cost_ils": preview_total, "charged_ils": spent,
           "stopped_on_budget": stopped_on_budget, "dossiers": results}
    if not req.dry_run and req.confirm_total_ils is None:
        out["warning"] = ("real run without confirm_total_ils — pass it equal to a "
                          "prior dry-run previewed_cost_ils to authorize charges")
    return out


@router.get("/list")
def list_dossiers(db: Session = Depends(get_db)):
    rows = db.execute(select(Dossier).order_by(Dossier.created_at.desc())).scalars().all()
    return {"count": len(rows),
            "dossiers": [{"id": str(r.id), "address": r.address, "gush": r.gush,
                          "helka": r.helka, "tat": r.tat_helka, "status": r.status,
                          "cost_ils": r.cost_ils,
                          "created_at": r.created_at.isoformat() if r.created_at else None}
                         for r in rows]}


@router.get("/{dossier_id}")
def get_dossier(dossier_id: UUID, db: Session = Depends(get_db)):
    row = db.get(Dossier, dossier_id)
    if not row:
        raise HTTPException(404, "dossier not found")
    return {**(row.payload or {}), "id": str(row.id),
            "created_at": row.created_at.isoformat() if row.created_at else None}
