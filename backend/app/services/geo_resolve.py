"""
geo_resolve.py — address/parcel → {gush, helka, point} for the dossier pipeline.

Sync wrappers over the existing async GovMap/Nominatim geo service so the (sync,
threadpool-run) dossier orchestrator can call them simply. Returns the parcel
point in BOTH WGS84 (lat/lon, for maps) and ITM/EPSG:2039 (x/y, for point-in-plot
tests against the MAVAT SHP which is in ITM).

  resolve_parcel(gush, helka)  -> point from gush/helka (GovMap WFS centroid)
  resolve_address(address)     -> gush/helka from a free-text address
                                  (Nominatim geocode → GovMap WFS reverse)
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import httpx

from app.services import parcel_locator as pl

log = logging.getLogger("geo_resolve")

GOVMAP_WFS_URL = pl.GOVMAP_WFS_URL


def _run(coro):
    """Run a coroutine from sync code, even if a loop is already running."""
    try:
        return asyncio.run(coro)
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()


def to_itm(lat: float, lon: float) -> list[float]:
    """WGS84 (lat,lon) → ITM/EPSG:2039 (x,y)."""
    from pyproj import Transformer
    tr = Transformer.from_crs("EPSG:4326", "EPSG:2039", always_xy=True)
    x, y = tr.transform(lon, lat)  # always_xy → input is (lon, lat)
    return [x, y]


def resolve_parcel(gush: str, helka: str, tat: Optional[str] = None) -> dict[str, Any]:
    """Point for a known gush/helka (GovMap WFS, Nominatim fallback)."""
    res = _run(pl.locate_parcel(gush, helka))
    if not res or not res.get("center"):
        raise ValueError(f"could not locate parcel {gush}/{helka}")
    lat, lon = res["center"]
    return {
        "gush": str(gush), "helka": str(helka), "tat": str(tat) if tat else None,
        "point_wgs84": [lat, lon], "point_itm": to_itm(lat, lon),
        "display_name": res.get("display_name", ""), "source": res.get("source"),
    }


def _s(v) -> str:
    return str(int(v)) if isinstance(v, float) else str(v)


async def _parcel_at_point(lat: float, lon: float) -> Optional[dict[str, Any]]:
    """Reverse: which parcel contains (lat,lon)?

    GovMap's open WFS has spatial CQL disabled, so we fetch parcels in a small
    BBOX in the layer's NATIVE ITM (EPSG:2039) and do point-in-polygon locally.
    (4326 BBOX/CQL silently return nothing; only the ITM BBOX works.) Returns the
    matched parcel + a representative ITM point inside it.
    """
    from shapely.geometry import Point, shape
    x, y = to_itm(lat, lon)
    pt = Point(x, y)
    d = 150  # metres
    bbox = f"{x - d},{y - d},{x + d},{y + d},EPSG:2039"
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.get(GOVMAP_WFS_URL, params={
                "service": "WFS", "version": "1.1.0", "request": "GetFeature",
                "typeName": "opendata:PARCEL_ALL", "outputFormat": "application/json",
                "srsName": "EPSG:2039", "BBOX": bbox, "maxFeatures": "200",
            })
            if resp.status_code != 200:
                return None
            feats = resp.json().get("features", [])
        except Exception as e:  # noqa: BLE001
            log.warning("reverse WFS BBOX failed: %s", e)
            return None
    for f in feats:
        try:
            geom = shape(f["geometry"])
            if geom.contains(pt):
                p = f.get("properties", {})
                g, h = p.get("GUSH_NUM"), p.get("PARCEL")
                if g and h:
                    rp = geom.representative_point()
                    return {"gush": _s(g), "helka": _s(h),
                            "point_itm": [rp.x, rp.y]}
        except Exception:
            continue
    return None


def resolve_address(address: str) -> dict[str, Any]:
    """Free-text address → gush/helka/point. Nominatim geocode then GovMap reverse.

    Best-effort: address geocoding is approximate; for exact work pass gush/helka.
    """
    geo = _run(pl._try_nominatim(address, None))
    if not geo or not geo.get("center"):
        raise ValueError(f"could not geocode address: {address!r}")
    lat, lon = geo["center"]
    parcel = _run(_parcel_at_point(lat, lon))
    if not parcel:
        raise ValueError(
            f"geocoded {address!r} to {lat:.5f},{lon:.5f} but GovMap returned no "
            f"parcel there — pass gush/helka explicitly")
    # use the matched parcel's representative point (guaranteed inside) for the
    # plan point-in-polygon step
    return {
        "gush": parcel["gush"], "helka": parcel["helka"], "tat": None,
        "point_wgs84": [lat, lon],
        "point_itm": parcel.get("point_itm") or to_itm(lat, lon),
        "display_name": geo.get("display_name", address), "source": "nominatim+govmap",
    }
