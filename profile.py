# -*- coding: utf-8 -*-
"""Per-layer fix profile: what to do with each attribute of new/changed
features, how to choose a winner in an overlap, and gap options.

Nothing here is tied to particular field names: defaults are derived from the
layer's own configuration (primary key, unique constraints, default values).
"""
import json

from qgis.core import (
    NULL, QgsDistanceArea, QgsExpression, QgsExpressionContext,
    QgsExpressionContextUtils, QgsFeature, QgsFieldConstraints, QgsFields,
    QgsProject, QgsVectorLayerUtils,
)
from qgis.PyQt.QtCore import QVariant
import logging

_log = logging.getLogger(__name__)

SCOPE = "Topokeun"
POLICIES = ("copy", "null", "default", "expr")
PRIORITY_MODES = ("none", "field", "expr", "larger", "smaller")


def nz(v):
    """QVariant/NULL -> None."""
    if v is None:
        return None
    if isinstance(v, QVariant) and v.isNull():
        return None
    try:
        if v == NULL:
            return None
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    return v


def _constraint(layer, idx, name):
    """True if the field has the given constraint ('Unique' or 'NotNull')."""
    try:
        flag = getattr(QgsFieldConstraints, "Constraint" + name, None)
        if flag is None:
            flag = getattr(QgsFieldConstraints.Constraint, name)
        return bool(layer.fieldConstraints(idx) & flag)
    except Exception:
        return False


def _is_virtual(layer, idx):
    try:
        return layer.fields().fieldOrigin(idx) == QgsFields.FieldOrigin.OriginExpression
    except Exception:
        return False


def default_rule(layer, idx):
    """Sensible starting rule for one field, from the layer configuration."""
    policy, recalc = "copy", False
    try:
        prov_default = bool(layer.dataProvider().defaultValueClause(idx))
    except Exception:
        prov_default = False
    pks = set(layer.primaryKeyAttributes())
    if idx in pks or prov_default or _constraint(layer, idx, "Unique"):
        policy = "default"      # let the provider / constraints generate it
    try:
        dd = layer.defaultValueDefinition(idx)
        if dd.isValid() and dd.applyOnUpdate():
            policy, recalc = "default", True   # e.g. an area/length column
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    return {"policy": policy, "expr": "", "recalc": recalc}


def default_profile(layer):
    fields = {}
    for idx, fld in enumerate(layer.fields()):
        fields[fld.name()] = default_rule(layer, idx)
    return {
        "version": 1,
        "fields": fields,
        "priority": {"mode": "none", "field": "", "values": [], "expr": ""},
        "gap": {"mode": "create", "attrs": "empty", "merge_below": 0.0},
    }


def merge_profile(base, data):
    """Overlay a saved/imported profile on the defaults (unknown fields ignored)."""
    if not isinstance(data, dict):
        return base
    for name, r in (data.get("fields") or {}).items():
        if name in base["fields"] and isinstance(r, dict):
            pol = r.get("policy", "copy")
            base["fields"][name] = {
                "policy": pol if pol in POLICIES else "copy",
                "expr": str(r.get("expr", "") or ""),
                "recalc": bool(r.get("recalc", False)),
            }
    p = data.get("priority")
    if isinstance(p, dict):
        mode = p.get("mode", "none")
        base["priority"] = {
            "mode": mode if mode in PRIORITY_MODES else "none",
            "field": str(p.get("field", "") or ""),
            "values": [str(v) for v in (p.get("values") or [])],
            "expr": str(p.get("expr", "") or ""),
        }
    g = data.get("gap")
    if isinstance(g, dict):
        try:
            mb = float(g.get("merge_below", 0.0))
        except (TypeError, ValueError):
            mb = 0.0
        base["gap"] = {
            "mode": "merge" if g.get("mode") == "merge" else "create",
            "attrs": "neighbor" if g.get("attrs") == "neighbor" else "empty",
            "merge_below": mb,
        }
    return base


def _key(layer):
    return "profile/" + layer.id()


def load_profile(layer):
    base = default_profile(layer)
    try:
        txt, ok = QgsProject.instance().readEntry(SCOPE, _key(layer), "")
        if ok and txt:
            merge_profile(base, json.loads(txt))
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    return base


def save_profile(layer, profile):
    return QgsProject.instance().writeEntry(SCOPE, _key(layer), json.dumps(profile))


def rule_for(profile, name):
    r = (profile.get("fields") or {}).get(name)
    if not isinstance(r, dict) or r.get("policy") not in POLICIES:
        return {"policy": "copy", "expr": "", "recalc": False}
    return r


# ------------------------------------------------------------------ expressions
def _context(layer, feature):
    ctx = QgsExpressionContext()
    ctx.appendScopes(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
    if feature is not None:
        ctx.setFeature(feature)
    return ctx


def eval_expr(layer, text, feature):
    """Evaluate a QGIS expression for a feature (area/length use project settings)."""
    exp = QgsExpression(text)
    if exp.hasParserError():
        raise ValueError("Expression error: %s" % exp.parserErrorString())
    proj = QgsProject.instance()
    da = QgsDistanceArea()
    da.setSourceCrs(layer.crs(), proj.transformContext())
    da.setEllipsoid(proj.ellipsoid())
    exp.setGeomCalculator(da)
    exp.setDistanceUnits(proj.distanceUnits())
    exp.setAreaUnits(proj.areaUnits())
    value = exp.evaluate(_context(layer, feature))
    if exp.hasEvalError():
        raise ValueError("Expression error: %s" % exp.evalErrorString())
    return value


# ------------------------------------------------------------------ features
def make_feature(layer, geom, source, profile, attr_mode="copy"):
    """New feature for `layer` honouring the layer's defaults and constraints.

    source    : QgsFeature to copy attributes from (or None)
    attr_mode : 'copy'  -> 'copy' fields take the source values
                'empty' -> 'copy' fields become NULL
    """
    tmp = QgsFeature(layer.fields())
    tmp.setGeometry(geom)
    if source is not None and source.isValid():
        tmp.setAttributes(source.attributes())
    use_src = source is not None and source.isValid() and attr_mode == "copy"
    attrs = {}
    for idx, fld in enumerate(layer.fields()):
        if _is_virtual(layer, idx):
            continue
        r = rule_for(profile, fld.name())
        pol = r["policy"]
        if pol == "copy":
            attrs[idx] = source.attribute(idx) if use_src else NULL
        elif pol == "null":
            attrs[idx] = NULL
        elif pol == "expr":
            attrs[idx] = eval_expr(layer, r["expr"], tmp) if r.get("expr") else NULL
        # 'default': leave out -> default value / sequence of the layer
    return QgsVectorLayerUtils.createFeature(layer, geom, attrs, _context(layer, None))


def recalc_after_change(layer, fid, geom, profile):
    """Recompute 'recalc' fields (e.g. area) of a feature whose geometry changed."""
    feat = QgsFeature(layer.getFeature(fid))
    if not feat.isValid():
        return
    feat.setGeometry(geom)
    for idx, fld in enumerate(layer.fields()):
        if _is_virtual(layer, idx):
            continue
        r = rule_for(profile, fld.name())
        if not r.get("recalc"):
            continue
        if r["policy"] == "expr":
            text = r.get("expr", "")
        else:
            try:
                text = layer.defaultValueDefinition(idx).expression()
            except Exception:
                text = ""
        if not text:
            continue
        layer.changeAttributeValue(fid, idx, eval_expr(layer, text, feat))


def not_null_problems(layer, feature):
    """Names of NOT NULL fields that would be empty in `feature`."""
    out = []
    pks = set(layer.primaryKeyAttributes())
    for idx, fld in enumerate(layer.fields()):
        if idx in pks:
            continue    # generated by the data source
        if _constraint(layer, idx, "NotNull") and nz(feature.attribute(idx)) is None:
            out.append(fld.name())
    return out
