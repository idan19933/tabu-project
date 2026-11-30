"""
plans.py — מינהל-התכנון נספחים endpoints.

  GET  /api/plans/{plan_number}             resolve plan -> mid + doc inventory
  POST /api/plans/{plan_number}/appendices  download every section zip

Files land under  settings.PLANS_OUTPUT_DIR / <sanitized-plan-number> /  plus a
manifest.json. Plan numbers contain "/", URL-encoded as %2F by the caller and
captured here with a :path converter.

Both endpoints drive a real (reCAPTCHA-passing) browser, so they are slow
(seconds) and must run on a host that reaches mavat + google reCAPTCHA with
``playwright install chromium`` done.
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

from app.config import settings
from app.services import mavat_plans as mp
from app.services import mavat_resolver as resolver
from app.services import plan_analyzer as analyzer

log = logging.getLogger("plans")
router = APIRouter()


def _plan_dir(plan_number: str) -> Path:
    safe = plan_number.replace("/", "_").replace("\\", "_").strip()
    d = Path(settings.PLANS_OUTPUT_DIR).resolve() / safe
    d.mkdir(parents=True, exist_ok=True)
    return d


def _existing_plan_dir(plan_number: str) -> str:
    safe = plan_number.replace("/", "_").replace("\\", "_").strip()
    d = Path(settings.PLANS_OUTPUT_DIR).resolve() / safe
    if not d.exists():
        raise HTTPException(status_code=404,
                            detail=f"plan '{plan_number}' not downloaded yet "
                                   f"(POST /appendices first)")
    return str(d)


# --- Analyzer routes (declared BEFORE the resolve catch-all) --------------
@router.get("/{plan_number:path}/plots/{num}")
def analyze_plot(plan_number: str, num: str,
                 vision: bool = Query(True), refresh: bool = Query(False)):
    """Full per-plot extraction: deterministic SHP + (optional) Claude vision."""
    plan_dir = _existing_plan_dir(plan_number)
    try:
        return analyzer.analyze_plot(plan_dir, num, use_vision=vision,
                                     refresh=refresh)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"analyze error: {e}")


@router.get("/{plan_number:path}/plots")
def list_plots(plan_number: str):
    """Deterministic list of every plot from the shapefile (instant, no vision)."""
    plan_dir = _existing_plan_dir(plan_number)
    try:
        return {"plan_number": plan_number, "plots": analyzer.list_plots(plan_dir)}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"shp error: {e}")


@router.get("/{plan_number:path}")
def resolve_plan(plan_number: str, headless: bool = Query(True)):
    """Resolve the plan number to its mavat internal id + document inventory."""
    try:
        res = resolver.resolve_plan(plan_number, headless=headless)
    except resolver.ResolveError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"resolve error: {e}")

    docs = mp.extract_documents(res.get("plan_json"))
    return {
        "plan_number": plan_number,
        "mid": res["mid"],
        "doc_count": len(docs),
        "documents": docs,
    }


@router.post("/{plan_number:path}/appendices")
def fetch_appendices(plan_number: str, headless: bool = Query(True)):
    """Download every נספח (as per-section zips) and return the manifest."""
    out_dir = _plan_dir(plan_number)
    try:
        res = resolver.download_appendices(plan_number, str(out_dir), headless=headless)
    except resolver.ResolveError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mavat error: {e}")

    return mp.write_manifest(str(out_dir), plan_number, res["mid"], res["files"])
