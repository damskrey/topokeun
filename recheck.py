# -*- coding: utf-8 -*-
"""Local re-check of an edited area (no full re-run).

Used after a fix and after manual edits. Two jobs:
  1. existing errors near the edit are verified one by one (verify.py):
     solved ones become 'fixed', 'fixed' ones that are back become active again;
  2. the rules are run on the few features around the edit, to find errors the
     edit CREATED (e.g. extending a dangle can make a new intersection).

Exact for rules that only look at what touches the error (dangle, pseudo node,
intersect, overlap, duplicate, ...): every feature touching the edited area is
loaded whole, so nothing near it is missing. Gaps need the whole layer, so they
are NOT re-detected here (run the full check for gaps).
"""
import math

from qgis.core import QgsFeatureRequest, QgsPointXY, QgsRectangle

from . import checker
from .verify import Verifier

# errors that belong to one feature as a whole, wherever on it they are drawn
PER_FEATURE = {"multipart", "invalid", "self_intersect", "self_overlap"}


def _same(old, new, rad):
    if math.hypot(old["x"] - new["x"], old["y"] - new["y"]) <= rad:
        return True
    try:
        og, ng = old["geom"], new["geom"]
        return og.boundingBox().intersects(ng.boundingBox()) and og.intersects(ng)
    except Exception:
        return False


def recheck_region(layer, errors, rect, fids, opts, tol_m, min_area, min_len_m,
                   aoi_layer=None, t_ok=False, max_feats=20000):
    """rect: bounding box (layer CRS) of everything that was edited, or None.
    fids: ids of the edited features. Returns a dict:
    solved / reappeared / added (lists of error dicts) and too_big (bool)."""
    out = dict(solved=[], reappeared=[], added=[], too_big=False)

    def units(m):
        return checker.meters_to_layer_units(layer, m)

    rad = units(max(tol_m * 10.0, 0.01))
    inner = None
    if rect is not None:
        inner = QgsRectangle(rect)
        inner.grow(units(max(1.0, tol_m * 20.0)))

    # ---- 1) verify the existing errors around the edit
    v = Verifier(layer, tol_m, min_len_m, t_ok)
    for e in errors:
        if e.get("exception"):
            continue
        hit = e["a"] in fids or (e["b"] is not None and e["b"] in fids)
        if not hit and inner is not None:
            hit = inner.intersects(e["geom"].boundingBox())
        if not hit:
            continue
        r = v.resolved(e)
        if e.get("fixed"):
            if r is False:
                out["reappeared"].append(e)
        elif r is True:
            out["solved"].append(e)

    if inner is None:
        return out

    # ---- 2) run the rules around the edit to find NEW errors
    outer = QgsRectangle(inner)
    outer.grow(units(max(tol_m * 20.0, 0.05)))
    n = 0
    for _f in layer.getFeatures(QgsFeatureRequest().setFilterRect(outer)):
        n += 1
        if n > max_feats:
            out["too_big"] = True
            return out
    opts = dict(opts)
    opts["gaps"] = False                # needs the whole layer
    job = checker.prepare_job(
        layer, aoi_layer=aoi_layer, tol=tol_m, min_area=min_area, min_len=min_len_m,
        opts=opts, selected_only=False, extent_aoi=False, hull_margin=0.0,
        rect=outer)
    found = checker.compute(job, None)

    index = {}
    for e in errors:
        index.setdefault((e["type"], e["a"], e["b"]), []).append(e)
    reapp = {id(e) for e in out["reappeared"]}
    for ne in found:
        if ne["type"] == "gap":
            continue
        inside = inner.contains(QgsPointXY(ne["x"], ne["y"]))
        if not inside and not (ne["type"] in PER_FEATURE and ne["a"] in fids):
            continue            # near the border of the loaded area: not reliable
        match = None
        for old in index.get((ne["type"], ne["a"], ne["b"]), []):
            if _same(old, ne, rad):
                match = old
                break
        if match is not None and not match.get("fixed"):
            # the rules still report it: it is NOT solved, whatever verify said
            out["solved"] = [e for e in out["solved"] if e is not match]
        if match is None:
            out["added"].append(ne)
        elif match.get("fixed") and id(match) not in reapp:
            out["reappeared"].append(match)
            reapp.add(id(match))
    return out
