"""
plan_analyzer.py — turn a downloaded plan folder into structured per-מגרש data.

Combines the deterministic shapefile read (geometry / land-use / area / building
lines) with Claude-vision reading of the scanned הוראות table (rights / floors /
height / uses). The SHP is always authoritative for geometry-derived facts; the
vision layer fills the rights table the SHP can't carry.

Per-plot results are cached to ``<plan>/<num>.analysis.json`` (vision costs
tokens) so repeated requests are free.
"""
from __future__ import annotations

import json
import logging
import os
import zipfile
from typing import Any, Optional

from app.services import shp_reader, vision_extract

log = logging.getLogger("plan_analyzer")


def _read_pdf_from_zip(plan_dir: str, keyword: str) -> Optional[bytes]:
    """Return the bytes of the first PDF inside the plan's <keyword> zip."""
    for f in os.listdir(plan_dir):
        if f.lower().endswith(".zip") and keyword in f:
            z = zipfile.ZipFile(os.path.join(plan_dir, f))
            for n in z.namelist():
                if n.lower().endswith(".pdf"):
                    return z.read(n)
    return None


# §8.5 land-use -> use-clause keywords (kept for future clause-page targeting)
def land_use_to_clause_keywords(mavat_name: str) -> list[str]:
    m = mavat_name or ""
    if "מגורים" in m:
        return ["מגורים"]
    if "מסחר" in m or "תעסוקה" in m:
        return ["מסחר ותעסוקה", "מסחר", "תעסוקה"]
    if "מבנים ומוסדות ציבור" in m or "מוסדות ציבור" in m:
        return ["מבנים ומוסדות ציבור", "מוסדות ציבור"]
    if "דרך" in m:
        return ["דרך"]
    if "ציבורי פתוח" in m or "שצ" in m:
        return ["שטח ציבורי פתוח", 'שצ"פ']
    return [m] if m else []


def list_plots(plan_dir: str) -> list[dict[str, Any]]:
    """Deterministic: every plot from the SHP (no vision, instant)."""
    plots = shp_reader.load_plots(plan_dir)
    return [{"plot": p["plot"], "land_use": p["land_use"],
             "area_sqm": p["area_sqm"], "mavat_code": p["mavat_code"]}
            for p in sorted(plots.values(), key=lambda x: x["plot"])]


def analyze_plot(plan_dir: str, plot_num: str, *, use_vision: bool = True,
                 refresh: bool = False) -> dict[str, Any]:
    cache = os.path.join(plan_dir, f"{plot_num.replace('/', '_')}.analysis.json")
    if not refresh and os.path.exists(cache):
        try:
            return json.load(open(cache, encoding="utf-8"))
        except Exception:
            pass

    plots = shp_reader.load_plots(plan_dir)
    base = plots.get(plot_num)
    if not base:
        raise KeyError(f"plot {plot_num} not in MVT_PLAN")

    lines = shp_reader.building_lines_for(plan_dir, base["geometry"])
    result: dict[str, Any] = {
        "plot": base["plot"],
        "land_use": base["land_use"],
        "mavat_code": base["mavat_code"],
        "area_sqm": base["area_sqm"],                 # SHP geometry (truth)
        "area_sqm_table": None,                       # rights-table cell (vision)
        "rights": {"main_sqm": None, "service_sqm": None, "total_building": None,
                   "building_pct": None, "coverage_pct": None,
                   "breakdown": None},
        "floors": None,
        "height_m": None,
        "units": None,
        "uses": None,
        "building_lines": {
            "rule": None,
            "geometry_types": sorted({l["type"] for l in lines}),
            "geometry": lines,
        },
        "sources": {"shp": "MVT_PLAN/MVT_ARC", "horaot_pages": []},
    }

    if use_vision:
        pdf = _read_pdf_from_zip(plan_dir, "הוראות")
        # Always run vision when we have a הוראות PDF: it renders pages to images
        # regardless of any text layer. (Don't gate on pages_are_scanned — some
        # plans have a text cover page that makes it skip, leaving AI fields null
        # even though the rights-TABLE pages are scanned images.)
        if pdf:
            loc_cache = os.path.join(plan_dir, "_horaot_pages.json")
            loc = vision_extract.locate_table_pages(pdf, cache_path=loc_cache)
            # rights table holds the numeric row; land-use (ייעוד) already comes
            # from the SHP, so we don't need those pages for the numbers.
            pages = sorted(loc.get("rights_table", []))
            try:
                v = vision_extract.extract_plot(pdf, pages, plot_num,
                                                base["land_use"],
                                                rotation=loc.get("rotation", 0))
                # sum the שטחי-בניה cells by label (עיקרי/שרות/סה"כ) — robust to
                # column order and the מעל/מתחת split
                s = vision_extract.summarize_build(v.get("build_headers"),
                                                   v.get("build_values"))
                result["area_sqm_table"] = v.get("area_sqm")
                result["rights"] = {
                    "main_sqm": s["main_sqm"],
                    "service_sqm": s["service_sqm"],
                    "total_building": s["total_building"],
                    "building_pct": v.get("building_pct"),
                    "coverage_pct": v.get("coverage_pct"),
                    "breakdown": s["pairs"],   # raw [{header,value}] cells read
                }
                result["floors"] = v.get("floors")
                result["height_m"] = v.get("height_m")
                result["units"] = v.get("units")
                result["uses"] = v.get("uses")
                result["building_lines"]["rule"] = v.get("building_line")
                result["sources"]["horaot_pages"] = pages
                result["sources"]["rotation"] = v.get("_rotation_used")
            except Exception as e:  # noqa: BLE001
                log.error("vision extract failed for plot %s: %s", plot_num, e)
                result["sources"]["vision_error"] = str(e)

    try:
        json.dump(result, open(cache, "w", encoding="utf-8"), ensure_ascii=False,
                  indent=2)
    except Exception:
        pass
    return result
