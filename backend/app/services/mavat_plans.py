"""
mavat_plans.py — helpers over a captured mavat plan JSON.

The actual fetching/downloading is browser-driven (see mavat_resolver.py),
because every mavat data/download call needs a per-action reCAPTCHA token.
This module just turns the ``/SV4/1?mid=`` JSON that the resolver captures into
a human-readable document inventory + manifest.

Real document arrays in the SV4 response (verified on רג/1489):
  rsInstructions  -> תקנון / הוראות
  rsTasrit        -> תשריט
  rsPlanDocs / rsPlanDocsAdd / rsPlanDocsGen -> נספחים & general docs
  rsPubDocs       -> נוסחי פרסום
  rsMeetingsDocs  -> מסמכי ישיבות
Doc objects use DOC_NAME + FILE_TYPE, with id under ATTACHMENT_ID and/or
ENTITY_DOC_ID / PLAN_ENTITY_DOC_NUM.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("mavat_plans")

DOC_ARRAY_KEYS = (
    "rsInstructions", "rsTasrit", "rsPlanDocs", "rsPlanDocsAdd",
    "rsPlanDocsGen", "rsPubDocs", "rsMeetingsDocs",
)


def _doc_id(item: dict) -> Any:
    for k in ("ATTACHMENT_ID", "ENTITY_DOC_ID", "ID"):
        if item.get(k) not in (None, ""):
            return item[k]
    return None


def extract_documents(plan_json: Any) -> list[dict[str, Any]]:
    """Return a normalized inventory: {section, name, id, edn, file_type}."""
    docs: list[dict[str, Any]] = []
    if not isinstance(plan_json, dict):
        return docs
    for section in DOC_ARRAY_KEYS:
        arr = plan_json.get(section)
        if not isinstance(arr, list):
            continue
        for it in arr:
            if not isinstance(it, dict):
                continue
            did = _doc_id(it)
            if did is None:
                continue
            docs.append({
                "section": section,
                "name": (it.get("DOC_NAME") or it.get("LUT_DOC_NAME") or "").strip(),
                "id": did,
                "edn": it.get("PLAN_ENTITY_DOC_NUM") or it.get("ENTITY_DOC_ID") or "",
                "file_type": (it.get("FILE_TYPE") or "").strip(),
            })
    return docs


def write_manifest(out_dir: str, plan_number: str, mid: str | int,
                   files: list[dict[str, Any]],
                   plan_json: Any | None = None) -> dict[str, Any]:
    """Persist manifest.json next to the downloaded zips."""
    manifest = {
        "plan_number": plan_number,
        "mid": str(mid),
        "output_dir": str(out_dir),
        "count": len(files),
        "files": files,
        "documents": extract_documents(plan_json) if plan_json is not None else [],
    }
    Path(out_dir, "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest
