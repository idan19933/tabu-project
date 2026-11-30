"""
dossier.py — address → dossier orchestrator (Feature 4).

Ties the working features into one parcel-driven pipeline:
  address/parcel → {gush,helka,point}
     ├─ Branch A: נסח טאבו  (cache-first; pay only when explicitly enabled)
     └─ Branch B: תכניות חלות (mavat search → fetch zips → per-plot rights)

Reuses, does not rewrite: geo_resolve, mavat_resolver, plan_analyzer/shp_reader,
nesach_recon/nesach_mail/nesach_store. Everything is best-effort and guarded so a
single flaky step yields a *partial* dossier rather than a 500.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models.dossier import Dossier
from app.services import (geo_resolve as geo, mavat_resolver, nesach_mail,
                          nesach_recon, nesach_store as store, plan_analyzer,
                          shp_reader)

log = logging.getLogger("dossier")

DEFAULT_MAX_PLANS = 5  # bound live fetch time; truncation is reported, never silent


def _fee_ils(fee_text: Optional[str]) -> int:
    m = re.search(r"\d+", fee_text or "")
    return int(m.group(0)) if m else 0


def _plan_dir(plan_number: str) -> Path:
    safe = plan_number.replace("/", "_").replace("\\", "_").strip()
    d = Path(settings.PLANS_OUTPUT_DIR).resolve() / safe
    d.mkdir(parents=True, exist_ok=True)
    return d


def _has_shp(plan_dir: Path) -> bool:
    try:
        shp_reader._digital_zip(str(plan_dir))
        return True
    except Exception:
        return False


def _plan_files(plan_number: str, plan_dir: Path) -> list[dict[str, Any]]:
    """Downloaded plan zips with download URLs (served at /plans-files/<safe>/)."""
    safe = plan_number.replace("/", "_").replace("\\", "_").strip()
    out = []
    for f in sorted(plan_dir.glob("*.zip")):
        out.append({"name": f.name, "bytes": f.stat().st_size,
                    "url": f"/plans-files/{safe}/{f.name}"})
    return out


def plot_at_point(plots: dict, point_itm) -> Optional[str]:
    """The plot polygon (ITM) that contains the parcel point."""
    if not point_itm:
        return None
    try:
        from shapely.geometry import Point, shape
    except Exception:
        return None
    p = Point(point_itm[0], point_itm[1])
    for num, d in plots.items():
        try:
            if shape(d["geometry"]).contains(p):
                return num
        except Exception:
            continue
    return None


def build_dossier(db: Session, *, address: Optional[str] = None,
                  gush: Optional[str] = None, helka: Optional[str] = None,
                  tat: Optional[str] = None, project_id: Optional[str] = None,
                  order_nesach: bool = True, dry_run: bool = False,
                  fetch_plans: bool = True, analyze_vision: bool = True,
                  max_plans: int = DEFAULT_MAX_PLANS, headless: bool = True,
                  store_result: bool = True) -> dict[str, Any]:
    d: dict[str, Any] = {
        "address": address, "parcel": None, "point": None,
        "nesach": None, "nesachim": [], "covering_plans": [], "plans": [],
        "cost_ils": 0, "dry_run": dry_run, "status": "partial", "notes": [],
    }

    # 1) resolve to a parcel + point (ITM for the spatial test) -----------------
    point_itm = None
    if address:
        # an address MUST geocode to a parcel — otherwise we have no גוש/חלקה
        try:
            loc = geo.resolve_address(address)
            gush, helka, tat = loc["gush"], loc["helka"], loc.get("tat") or tat
            point_itm = loc["point_itm"]
            d["point"] = {"itm": point_itm, "wgs84": loc.get("point_wgs84"),
                          "display_name": loc.get("display_name")}
        except Exception as e:  # noqa: BLE001
            d["status"] = "error"
            d["error"] = f"geo: {e}"
            return d
    else:
        # gush/helka given explicitly: geo only pinpoints the plot inside a plan.
        # If GovMap has no parcel there (coverage gap), DON'T fail — the נסח and
        # plan list still work; we just can't auto-pick the plot.
        try:
            loc = geo.resolve_parcel(gush, helka, tat)
            point_itm = loc["point_itm"]
            d["point"] = {"itm": point_itm, "wgs84": loc.get("point_wgs84"),
                          "display_name": loc.get("display_name")}
        except Exception as e:  # noqa: BLE001
            d["notes"].append(f"geo: {e} — parcel not in GovMap; plans won't be "
                              f"pinpointed to a plot, but נסח + plan list still work")
    d["parcel"] = {"gush": gush, "helka": helka, "tat": tat}

    # 2) Branch B — תכניות חלות (free; always run) ------------------------------
    try:
        covering = mavat_resolver.search_by_parcel(gush, helka, headless=headless)
    except Exception as e:  # noqa: BLE001
        covering = []
        d["notes"].append(f"plan search failed: {e}")
    d["covering_plans"] = [c["plan_number"] for c in covering]
    if len(covering) > max_plans:
        d["notes"].append(f"covering plans truncated to {max_plans} of "
                          f"{len(covering)} (max_plans)")
        covering = covering[:max_plans]

    for c in covering:
        plan = c["plan_number"]
        entry: dict[str, Any] = {"number": plan, "mid": c.get("mid"),
                                 "plot_num": None, "plot": None}
        try:
            pdir = _plan_dir(plan)
            if fetch_plans and not _has_shp(pdir) and not _plan_files(plan, pdir):
                try:
                    mavat_resolver.download_appendices(plan, str(pdir),
                                                       headless=headless)
                except Exception as e:  # noqa: BLE001
                    entry["fetch_error"] = str(e)
            entry["files"] = _plan_files(plan, pdir)   # downloaded zips (like plans-ui)

            analyzed = False
            if _has_shp(pdir):
                try:
                    plots = shp_reader.load_plots(str(pdir))
                    pnum = plot_at_point(plots, point_itm)
                    entry["plot_num"] = pnum
                    if pnum:
                        entry["plot"] = plan_analyzer.analyze_plot(
                            str(pdir), pnum, use_vision=analyze_vision)
                        analyzed = True
                    elif not point_itm:
                        entry["note"] = "אין נקודת מגרש (GovMap) — לא ניתן לאתר את המגרש בתוך התכנית"
                    else:
                        entry["note"] = "נקודת החלקה אינה בתוך אף מגרש בתכנית זו"
                    analyzed = analyzed or bool(pnum)
                except Exception as e:  # noqa: BLE001
                    if "MVT_PLAN" in str(e):
                        entry["note"] = ("בתכנית זו אין שכבת מגרשים דיגיטלית (MVT_PLAN) — "
                                         "לא ניתן לחשב זכויות; המסמכים זמינים להורדה")
                    else:
                        entry["error"] = str(e)
            if not analyzed and not entry.get("note") and not entry.get("error"):
                if entry["files"]:
                    entry["note"] = "הורד — אין קובץ מגרשים לניתוח; המסמכים זמינים להורדה"
                elif not fetch_plans:
                    entry["note"] = "לא הורד — סמן 'הורד ונתח את התכניות'"
                elif entry.get("fetch_error"):
                    entry["note"] = "ההורדה נכשלה: " + entry["fetch_error"][:80]
                else:
                    entry["note"] = "אין מסמכים להורדה בתכנית זו (ייתכן תכנית ישנה/שנדחתה)"
        except Exception as e:  # noqa: BLE001
            entry["error"] = str(e)
        d["plans"].append(entry)

    # 3) Branch A — נסח טאבו --------------------------------------------------
    # show EVERY נסח already stored for this גוש/חלקה (all תת-חלקות) so reopening
    # the dossier presents what was bought, and what can still be ordered.
    d["nesachim"] = [{"source": "cache", **store.to_dict(n)}
                     for n in store.list_for_parcel(db, gush, helka)]
    cached = store.lookup(db, gush, helka, tat)
    if cached:
        if project_id and not cached.project_id:
            cached.project_id = project_id
            db.commit()
        d["nesach"] = {"source": "cache", **store.to_dict(cached)}
    elif dry_run:
        d["nesach"] = {"status": "would_order", "estimated_fee_ils": 18,
                       "note": "dry_run — no charge"}
        d["estimated_cost_ils"] = 18
    elif not order_nesach:
        d["nesach"] = {"status": "not_requested"}
    else:
        d["nesach"] = _order_nesach(db, gush, helka, tat, project_id, headless)
        if d["nesach"].get("pdf_url"):
            d["cost_ils"] += _fee_ils(d["nesach"].get("fee"))

    if cached:
        d["cost_ils"] += 0  # already paid previously

    d["status"] = "complete"
    if store_result:
        try:
            row = Dossier(project_id=project_id, address=address, gush=gush,
                          helka=helka, tat_helka=tat, status=d["status"],
                          cost_ils=d["cost_ils"], payload=d)
            db.add(row)
            db.commit()
            db.refresh(row)
            d["id"] = str(row.id)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            d["notes"].append(f"store failed: {e}")
    return d


def _order_nesach(db: Session, gush, helka, tat, project_id, headless) -> dict:
    """Drive the human-in-the-loop נסח order, then grab the emailed PDF + store."""
    try:
        report = nesach_recon.recon_to_payment(
            gush=gush, helka=helka, tat_helka=tat, headless=headless,
            pause_for_human=True, wait_minutes=20)
    except Exception as e:  # noqa: BLE001
        return {"status": "order_failed", "error": str(e)}
    if not report.get("reached_payment_step"):
        return {"status": "not_completed", "report_steps": report.get("steps", [])[-3:]}
    # signed PDF arrives by email — wait for it
    if settings.NESACH_IMAP_USER:
        try:
            hit = nesach_mail.fetch_nesach_pdf(
                gush, helka, tat, host=settings.NESACH_IMAP_HOST,
                user=settings.NESACH_IMAP_USER, password=settings.NESACH_IMAP_PASS,
                wait_minutes=10)
        except Exception as e:  # noqa: BLE001
            return {"status": "paid_no_pdf", "mail_error": str(e),
                    "order_id": report.get("order_id")}
        if hit:
            n = store.upsert_pdf(db, gush, helka, tat, hit["data"], hit["name"],
                                 fee=(report.get("confirmation") or {}).get("total"),
                                 email=settings.NESACH_IMAP_USER,
                                 order_id=report.get("order_id"), project_id=project_id)
            return {"source": "email", **store.to_dict(n)}
    return {"status": "paid_no_pdf", "order_id": report.get("order_id")}
