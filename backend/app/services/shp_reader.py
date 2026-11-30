"""
shp_reader.py — deterministic per-מגרש extraction from the MAVAT shapefile set.

The 'קבצים דיגיטלים' zip contains a nested '...(SHP).zip' with the MAVAT layers
(MVT_PLAN = plots, MVT_ARC = lines incl. building lines, etc.). The shapefile is
the SOURCE OF TRUTH for geometry-derived facts: plot number, land-use, area, and
building-line geometry — deterministic, no OCR.

Validated against רג/1489 plot 402: NUM=402, MAVAT_NAME=מבנים ומוסדות ציבור,
SHAPE_AREA=4303.36 — matches the ground truth.

Windows note: zip member names are Hebrew in mixed encodings; we never write them
to disk — we read the .shp/.shx/.dbf bytes and hand pyshp in-memory streams.
"""
from __future__ import annotations

import io
import os
import zipfile
from functools import lru_cache
from typing import Any, Optional

import shapefile  # pyshp
from shapely.geometry import shape as _shape, mapping as _mapping

DBF_ENC = "cp1255"  # MAVAT dbf text encoding


# --------------------------------------------------------------------------
# Locating + opening the shapefile layers (all in-memory; no temp files)
# --------------------------------------------------------------------------
def _digital_zip(plan_dir: str) -> str:
    for f in os.listdir(plan_dir):
        if f.lower().endswith(".zip") and ("דיגיטל" in f or "SHP" in f.upper()):
            return os.path.join(plan_dir, f)
    raise FileNotFoundError(f"no 'קבצים דיגיטלים' zip in {plan_dir}")


@lru_cache(maxsize=8)
def _layer_bytes(plan_dir: str) -> dict[str, dict[str, bytes]]:
    """Return {LAYER_NAME: {'shp':..., 'shx':..., 'dbf':...}} read from the
    nested SHP zip. Cached per plan_dir."""
    outer = zipfile.ZipFile(_digital_zip(plan_dir))
    inner_name = next(n for n in outer.namelist() if n.lower().endswith(".zip"))
    inner = zipfile.ZipFile(io.BytesIO(outer.read(inner_name)))
    layers: dict[str, dict[str, bytes]] = {}
    for n in inner.namelist():
        base = n.replace("\\", "/").split("/")[-1]
        stem, _, ext = base.rpartition(".")
        ext = ext.lower()
        if ext in ("shp", "shx", "dbf"):
            layers.setdefault(stem.upper(), {})[ext] = inner.read(n)
    return layers


def _best_encoding(dbf_bytes: bytes) -> str:
    """The MAVAT dbf encoding varies per plan — some are cp1255, some UTF-8
    (e.g. רג/1489=cp1255, רג/1783=utf-8). Pick the one that decodes cleanly."""
    for enc in ("utf-8", DBF_ENC):
        try:
            shapefile.Reader(dbf=io.BytesIO(dbf_bytes), encoding=enc).records()
            return enc
        except UnicodeDecodeError:
            continue
        except Exception:
            return enc          # non-encoding error — encoding is fine
    return DBF_ENC


def _reader(plan_dir: str, layer: str) -> shapefile.Reader:
    parts = _layer_bytes(plan_dir).get(layer.upper())
    if not parts or "shp" not in parts or "dbf" not in parts:
        raise FileNotFoundError(f"layer {layer} missing in SHP set")
    enc = _best_encoding(parts["dbf"])
    return shapefile.Reader(
        shp=io.BytesIO(parts["shp"]),
        dbf=io.BytesIO(parts["dbf"]),
        shx=io.BytesIO(parts["shx"]) if "shx" in parts else None,
        encoding=enc,
        encodingErrors="replace",   # final safety for stray bytes
    )


# --------------------------------------------------------------------------
# MVT_PLAN — every plot's number, land-use, area, geometry
# --------------------------------------------------------------------------
def load_plots(plan_dir: str) -> dict[str, dict[str, Any]]:
    """{plot_num: {plot, land_use, mavat_code, area_sqm, legal_area, geometry(ITM
    GeoJSON), bbox}} for every plot in MVT_PLAN. Plot numbers are STRINGS."""
    sf = _reader(plan_dir, "MVT_PLAN")
    flds = [f[0] for f in sf.fields[1:]]
    out: dict[str, dict[str, Any]] = {}
    for i, rec in enumerate(sf.records()):
        d = dict(zip(flds, list(rec)))
        num = str(d.get("NUM") or "").strip()
        if not num:
            continue
        out[num] = {
            "plot": num,
            "land_use": d.get("MAVAT_NAME") or "",
            "mavat_code": d.get("MAVAT_CODE"),
            "area_sqm": round(float(d.get("SHAPE_AREA") or 0), 1),
            "legal_area": d.get("LEGAL_AREA") or None,   # official cell, may differ
            "geometry": _mapping(_shape(sf.shape(i).__geo_interface__)),  # EPSG:2039
            "bbox": list(sf.shape(i).bbox),
        }
    return out


# --------------------------------------------------------------------------
# MVT_ARC — building lines (NOT plot-tagged; associate by spatial proximity)
# --------------------------------------------------------------------------
def building_lines_for(plan_dir: str, plot_geom: dict,
                       buffer_m: float = 1.0) -> list[dict[str, Any]]:
    """Lines from MVT_ARC (קו בנין / קו בנין עילי / חזית מסחרית) that touch the
    plot polygon. They carry no plot id, so we associate by intersection with the
    buffered plot."""
    poly = _shape(plot_geom).buffer(buffer_m)
    try:
        sf = _reader(plan_dir, "MVT_ARC")
    except FileNotFoundError:
        return []
    flds = [f[0] for f in sf.fields[1:]]
    res: list[dict[str, Any]] = []
    for i, rec in enumerate(sf.records()):
        d = dict(zip(flds, list(rec)))
        name = d.get("MAVAT_NAME") or ""
        if "קו בנין" not in name and "קו בניין" not in name and "חזית" not in name:
            continue
        line = _shape(sf.shape(i).__geo_interface__)
        if line.intersects(poly):
            res.append({"type": name, "geometry": _mapping(line)})
    return res


# --------------------------------------------------------------------------
# Optional ITM(EPSG:2039) -> WGS84 for Leaflet (graceful if pyproj missing)
# --------------------------------------------------------------------------
def to_wgs84(geom: dict) -> Optional[dict]:
    try:
        from pyproj import Transformer
    except ImportError:
        return None
    tr = Transformer.from_crs("EPSG:2039", "EPSG:4326", always_xy=True)
    from shapely.ops import transform as _sh_transform
    return _mapping(_sh_transform(lambda x, y, z=None: tr.transform(x, y), _shape(geom)))
