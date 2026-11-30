"""
vision_extract.py — read per-plot values off the SCANNED הוראות PDF with Claude.

The הוראות / תשריט / נספחים PDFs are scans with NO text layer (verified: all 33
pages of רג/1489 הוראות return empty get_text()). So:

  * fitz (PyMuPDF) renders pages to PNG  — replaces poppler (Windows-friendly,
    already a project dependency).
  * Claude Opus 4.8 vision is BOTH the page-locator and the value-reader — we
    skip Hebrew tesseract entirely (it mangles digits; the spec only ever used
    it as a locator, which Claude does better).

Two passes:
  1. locate_table_pages()  — once per plan (cached to disk): which pages hold the
     rights/building table and the land-use table.
  2. extract_plot()        — per plot: render those pages hi-res, ask Claude for
     this ONE plot's values as JSON-or-null (never guess).
"""
from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any, Optional

import fitz  # pymupdf

log = logging.getLogger("vision_extract")

MODEL = "claude-opus-4-8"

# Rich schema matching the real MAVAT rights table: שטחי-בניה splits into
# מעל/מתחת הכניסה הקובעת, each with עיקרי/שרות, plus a סה"כ. Capturing the split
# (instead of a flat main/service) is what makes the cell mapping line up.
# The שטחי-בניה group has several sub-columns (עיקרי/שרות, sometimes split
# מעל/מתחת, plus סה"כ). Instead of guessing fixed slots (which mis-assigns when
# the model assumes עיקרי>שרות), we ask for the sub-column HEADERS and the row's
# cell VALUES in the SAME positional order, then sum by label in code.
PLOT_SCHEMA = {
    "orientation_ok": "true|false — are the Hebrew headers upright/readable "
                      "(NOT upside-down or mirrored)",
    "found": "true|false — a row with this exact תא-שטח was located",
    "area_sqm": "number|null — גודל מגרש (NOT the plot number)",
    "build_headers": "array of the שטחי-בניה sub-column labels (e.g. \"עיקרי\", "
                     "\"שרות\", \"סה\\\"כ\") in the exact order you read them",
    "build_values": "array of THIS row's שטחי-בניה cell numbers, SAME order and "
                    "length as build_headers (read positionally, do not reorder)",
    "building_pct": "number|null — אחוזי בניה כוללים %",
    "coverage_pct": "number|null — תכסית %",
    "units": "number|null — מספר יח\"ד",
    "density": "number|null — צפיפות יח\"ד לדונם",
    "height_m": "number|null — גובה מבנה (מטר)",
    "floors": "number|null — מספר קומות",
    "building_line": "string|null — קו בנין",
    "uses": "string|null — שימוש",
}


def _client():
    from anthropic import Anthropic
    return Anthropic()  # ANTHROPIC_API_KEY from env / .env


def _png(doc: fitz.Document, page_index: int, dpi: int, rotation: int = 0) -> bytes:
    mat = fitz.Matrix(dpi / 72, dpi / 72)
    if rotation:
        mat = mat.prerotate(rotation)
    return doc[page_index].get_pixmap(matrix=mat).tobytes("png")


def _img_block(png: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64",
            "media_type": "image/png", "data": base64.b64encode(png).decode()}}


def _parse_json(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("```", 2)[1] if "```" in t[3:] else t.strip("`")
        t = t.removeprefix("json").strip()
    # be lenient: grab the outermost {...}
    a, b = t.find("{"), t.rfind("}")
    if a != -1 and b != -1:
        t = t[a:b + 1]
    return json.loads(t)


def pages_are_scanned(pdf_bytes: bytes) -> bool:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    sample = "".join(doc[i].get_text() for i in range(min(5, doc.page_count)))
    return len(sample.strip()) < 20


# --------------------------------------------------------------------------
# Pass 1 — locate the table pages (cached per plan)
# --------------------------------------------------------------------------
def locate_table_pages(pdf_bytes: bytes, cache_path: Optional[str] = None,
                       locate_dpi: int = 100) -> dict[str, list[int]]:
    """Return {'rights_table': [1-based pages], 'landuse_table': [...]}.
    Cached to ``cache_path`` (JSON) so the multi-image pass runs once per plan."""
    if cache_path and os.path.exists(cache_path):
        try:
            return json.load(open(cache_path, encoding="utf-8"))
        except Exception:
            pass

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    blocks: list[dict] = []
    for i in range(doc.page_count):
        blocks.append({"type": "text", "text": f"page {i + 1}:"})
        blocks.append(_img_block(_png(doc, i, locate_dpi)))
    blocks.append({"type": "text", "text": (
        "These are the scanned pages of an Israeli תב\"ע (plan regulations).\n"
        "Identify the pages (by the 'page N' labels above) that contain:\n"
        " - rights_table: the plot building-rights table — headed something like "
        "'טבלת זכויות והוראות בנייה', with columns like תא שטח / שטח / עיקרי / "
        "שירות / תכסית / קומות / גובה.\n"
        " - landuse_table: the land-use table 'טבלת יעודי קרקע' (תא שטח -> ייעוד).\n"
        " - rotation: degrees to rotate the rights-table page so its text is "
        "upright/readable (these wide tables are usually printed sideways): "
        "one of 0, 90, 180, 270.\n"
        "Return ONLY JSON: {\"rights_table\": [page numbers], "
        "\"landuse_table\": [page numbers], \"rotation\": 0}. "
        "Empty list if absent.")})

    r = _client().messages.create(model=MODEL, max_tokens=400,
                                  messages=[{"role": "user", "content": blocks}])
    text = "".join(b.text for b in r.content if b.type == "text")
    result = _parse_json(text)
    result = {"rights_table": result.get("rights_table") or [],
              "landuse_table": result.get("landuse_table") or [],
              "rotation": int(result.get("rotation") or 0)}
    if cache_path:
        try:
            json.dump(result, open(cache_path, "w", encoding="utf-8"),
                      ensure_ascii=False)
        except Exception:
            pass
    return result


# --------------------------------------------------------------------------
# Pass 2 — read ONE plot's values off the located pages
# --------------------------------------------------------------------------
def _num(x):
    return x if isinstance(x, (int, float)) else None


def summarize_build(headers, values) -> dict:
    """Sum the שטחי-בניה cells by their label: עיקרי -> main, שרות/שירות ->
    service, סה"כ -> total. Robust to column order / מעל-מתחת splits because it
    groups by header, not by position."""
    main = service = total = None
    pairs = []
    if isinstance(headers, list) and isinstance(values, list):
        for h, val in zip(headers, values):
            if not isinstance(val, (int, float)):
                continue
            hs = str(h)
            pairs.append({"header": hs, "value": val})
            if "סה" in hs:                       # סה"כ
                total = val
            elif "עיקרי" in hs:
                main = (main or 0) + val
            elif "שרות" in hs or "שירות" in hs:
                service = (service or 0) + val
    return {"main_sqm": main, "service_sqm": service,
            "total_building": total, "pairs": pairs}


def _accept(d: dict) -> bool:
    """Accept a read only if it's upright (orientation_ok), found an area, and
    the עיקרי+שרות cells sum to the stated סה"כ — which rejects wrong rotations
    and row-drift."""
    if not d or _num(d.get("area_sqm")) is None:
        return False
    if d.get("orientation_ok") is False:   # upside-down → mirrored columns, reject
        return False
    s = summarize_build(d.get("build_headers"), d.get("build_values"))
    tot = s["total_building"]
    parts = (s["main_sqm"] or 0) + (s["service_sqm"] or 0)
    if tot and parts:
        return abs(parts - tot) <= max(50, 0.02 * tot)
    return True   # no total to cross-check — accept on a found area


def _extract_once(doc, pages, plot_num, land_use, read_dpi, rotation):
    blocks = [_img_block(_png(doc, p - 1, read_dpi, rotation))
              for p in pages if 1 <= p <= doc.page_count]
    blocks.append({"type": "text", "text": (
        f"Scan(s) of the building-rights table (טבלת זכויות והוראות בנייה) of an "
        f"Israeli תב\"ע. Rows are plots (תא שטח). The שטחי-בניה (מ\"ר) column group "
        f"has several sub-columns — typically עיקרי and שרות (sometimes each split "
        f"מעל/מתחת הכניסה הקובעת) plus a סה\"כ. Other columns: גודל מגרש, אחוזי "
        f"בניה כוללים %, תכסית %, מספר יח\"ד, צפיפות, גובה, מספר קומות, קו בנין. "
        f"Hebrew is RTL.\n"
        f"FIRST check orientation: if the Hebrew header text is upside-down or "
        f"mirrored, set orientation_ok=false and stop — a misrotated image mirrors "
        f"the columns.\n"
        f"Find the SINGLE row where תא שטח == '{plot_num}' (land-use '{land_use}'). "
        f"For the שטחי-בניה group, output build_headers (the sub-column labels) and "
        f"build_values (this row's matching cell numbers) in the SAME positional "
        f"order — read each cell by its COLUMN POSITION, do NOT reorder and do NOT "
        f"assume עיקרי is larger than שרות. The values must sum to the סה\"כ cell.\n"
        f"Return ONLY JSON for this schema; null/empty for blanks, do NOT guess:\n"
        f"{json.dumps(PLOT_SCHEMA, ensure_ascii=False)}")})
    r = _client().messages.create(model=MODEL, max_tokens=1200,
                                  messages=[{"role": "user", "content": blocks}])
    text = "".join(b.text for b in r.content if b.type == "text")
    try:
        return _parse_json(text)
    except Exception:
        return {}


def extract_plot(pdf_bytes: bytes, pages: list[int], plot_num: str,
                 land_use: str, read_dpi: int = 330,
                 rotation: int = 0) -> dict[str, Any]:
    """Read THIS plot's rights row. Tries the located rotation first, then the
    other cardinal rotations until the read passes the sum-check (the locate
    pass's rotation guess is unreliable — e.g. it says 90 where 270 is right)."""
    empty = {k: None for k in PLOT_SCHEMA}
    if not pages:
        return empty
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    tried, best = [], empty
    for rot in [rotation, (rotation + 180) % 360, 270, 90, 180, 0]:
        if rot in tried:
            continue
        tried.append(rot)
        data = _extract_once(doc, pages, plot_num, land_use, read_dpi, rot)
        norm = {k: data.get(k) for k in PLOT_SCHEMA}
        if _accept(norm):
            norm["_rotation_used"] = rot
            return norm
        if _num(norm.get("area_sqm")) is not None:
            best = norm                      # keep a found-but-unverified read
    return best
