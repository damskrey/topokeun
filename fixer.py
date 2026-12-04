# -*- coding: utf-8 -*-
"""Fix planning/applying for multipart, gap and overlap errors.

Geometry work is done in the layer's own CRS, on the real vertices of the
features, so results share exact vertices with their neighbours. Nothing is
written until apply_plan(); it runs in one edit command (single undo step) on
the layer's edit buffer.
"""
import itertools

from qgis.core import (
    Qgis, QgsCoordinateTransform, QgsFeature, QgsFeatureRequest, QgsGeometry, QgsProject,
    QgsPointXY, QgsSpatialIndex, QgsVectorDataProvider, QgsWkbTypes,
)

from . import checker, profile as prof
from .checker import POLY, LINE, POINT, _gtype, _ok, _is_kind, _parts, _polys_only
import logging

_log = logging.getLogger(__name__)


class Plan:
    """What a fix intends to do (nothing is changed until applied)."""

    def __init__(self):
        self.modify = {}      # fid -> new geometry
        self.add = []         # dict(geom, source=fid|None, attr_mode='copy'|'empty')
        self.delete = []      # fids
        self.preview = []     # geometries to highlight on the map while previewing
        self.notes = []
        self.warnings = []

    def is_empty(self):
        return not (self.modify or self.add or self.delete)

    def describe(self, layer, profile):
        lines = ["%d feature(s) modified, %d added, %d deleted."
                 % (len(self.modify), len(self.add), len(self.delete))]
        if self.add:
            try:
                a = self.add[0]
                src = layer.getFeature(a["source"]) if a["source"] is not None else None
                f = prof.make_feature(layer, fit_geometry(layer, a["geom"]), src,
                                      profile, a["attr_mode"])
                bad = prof.not_null_problems(layer, f)
                if bad:
                    self.warnings.append(
                        "NOT NULL field(s) would be empty in new features: %s "
                        "(set a Copy/Default/Expression rule for them)" % ", ".join(bad))
            except Exception as ex:
                self.warnings.append("Attribute rules problem: %s" % ex)
        for n in self.notes[:40]:
            lines.append("  - " + n)
        if len(self.notes) > 40:
            lines.append("  ... %d more" % (len(self.notes) - 40))
        for w in self.warnings:
            lines.append("WARNING: " + w)
        return lines


# ------------------------------------------------------------------ helpers
ZM_NOISE = 1e-9      # |Z/M| below this is floating-point noise (e.g. 8e-15), not a real value


def _zm_trivial(layer):
    """True when every Z/M of the layer is 0, NaN, floating-point noise (|v| < 1e-9)
    or a NoData placeholder (|v| >= 1e10, e.g. -1.79e308), i.e. resetting them to 0
    loses nothing."""
    hz = QgsWkbTypes.hasZ(layer.wkbType())
    hm = QgsWkbTypes.hasM(layer.wkbType())
    for f in layer.getFeatures():
        g = f.geometry()
        if g is None or g.isNull():
            continue
        ag = g.constGet()
        if ag is None:
            continue
        for v in ag.vertices():
            vals = []
            if hz:
                vals.append(v.z())
            if hm:
                vals.append(v.m())
            for x in vals:
                if x == x and ZM_NOISE <= abs(x) < 1e10:
                    return False
    return True


def fix_blocker(layer):
    """None if fixes can run on this layer, else the reason why not."""
    try:
        wt = layer.wkbType()
        if (QgsWkbTypes.hasZ(wt) or QgsWkbTypes.hasM(wt)) and not _zm_trivial(layer):
            return ("Layer has real Z/M values: fixes would reset them to 0, so they are "
                    "not available. Remove Z/M first (Drop M/Z values) or fix a copy.")
        if layer.readOnly():
            return "Layer is read-only."
        caps = layer.dataProvider().capabilities()
        need = QgsVectorDataProvider.Capability.ChangeGeometries | QgsVectorDataProvider.Capability.AddFeatures
        if (caps & need) != need:
            return "This data source does not allow adding/changing features."
    except Exception as ex:
        return "Cannot check the layer: %s" % ex
    return None


def fit_geometry(layer, geom):
    """Make a geometry match the layer's single/multi storage type."""
    g = QgsGeometry(geom)
    wt = layer.wkbType()
    try:                                  # match the layer's Z/M dimensions (value 0)
        ag = g.get()
        ag.dropZValue()
        ag.dropMValue()
        if QgsWkbTypes.hasZ(wt):
            ag.addZValue(0.0)
        if QgsWkbTypes.hasM(wt):
            ag.addMValue(0.0)
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    multi = QgsWkbTypes.isMultiType(wt)
    if multi and not g.isMultipart():
        g.convertToMultiType()
    elif not multi and g.isMultipart() and len(g.asGeometryCollection()) == 1:
        g.convertToSingleType()
    return g


class Metric:
    """Area/length in metres, whatever the layer CRS."""

    def __init__(self, layer):
        crs = checker.metric_crs_for(layer)
        self.xf = None
        if crs != layer.crs():
            self.xf = QgsCoordinateTransform(layer.crs(), crs, QgsProject.instance())

    def geom(self, g):
        g2 = QgsGeometry(g)
        if self.xf is not None:
            g2.transform(self.xf)
        return g2

    def area(self, g):
        return self.geom(g).area()

    def length(self, g):
        return self.geom(g).length()


_SERIAL = itertools.count(1)


class EditSession:
    """Start editing if needed and wrap the changes in one undoable command."""

    def __init__(self, layer, name):
        self.layer, self.name = layer, name

    def __enter__(self):
        if not self.layer.isEditable() and not self.layer.startEditing():
            raise RuntimeError("Could not start editing the layer.")
        # unique text per command, so the dock can tell fix #3 from a later fix
        self.name = "%s #%d" % (self.name, next(_SERIAL))
        self.layer.beginEditCommand(self.name)
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.layer.endEditCommand()
        else:
            self.layer.destroyEditCommand()
        return False


def apply_plan(layer, plan, profile, name="Topokeun fix"):
    """Apply a plan to the layer edit buffer (one undo step)."""
    with EditSession(layer, name):
        for fid, geom in plan.modify.items():
            g = fit_geometry(layer, geom)
            if not layer.changeGeometry(fid, g):
                raise RuntimeError("Could not change the geometry of feature %s." % fid)
            prof.recalc_after_change(layer, fid, g, profile)
        for a in plan.add:
            src = layer.getFeature(a["source"]) if a["source"] is not None else None
            f = prof.make_feature(layer, fit_geometry(layer, a["geom"]), src,
                                  profile, a["attr_mode"])
            if not layer.addFeature(f):
                raise RuntimeError("Could not add a new feature.")
        for fid in plan.delete:
            if not layer.deleteFeature(fid):
                raise RuntimeError("Could not delete feature %s." % fid)


def describe_feature(layer, fid, profile, max_fields=3):
    """Short human text for a feature: FID plus a few attribute values."""
    f = layer.getFeature(fid)
    if not f.isValid():
        return "FID %s" % fid
    pr = (profile or {}).get("priority", {})
    names = []
    if pr.get("mode") == "field" and pr.get("field"):
        names.append(pr["field"])
    pks = set(layer.primaryKeyAttributes())
    for idx, fld in enumerate(layer.fields()):
        if len(names) >= max_fields:
            break
        if idx in pks or fld.name() in names:
            continue
        v = prof.nz(f.attribute(idx))
        if v is not None and len(str(v)) <= 30:
            names.append(fld.name())
    parts = []
    for n in names[:max_fields]:
        v = prof.nz(f[n]) if layer.fields().indexOf(n) >= 0 else None
        parts.append("%s=%s" % (n, "" if v is None else v))
    return "FID %s" % fid + ((" (" + ", ".join(parts) + ")") if parts else "")


# ------------------------------------------------------------------ multipart
def _size_area(part):
    """Size of a polygon part: its area."""
    return part.area()


def _size_length(part):
    """Size of a line part: its length."""
    return part.length()


def _size_none(_part):
    """Parts of other geometry types have no size."""
    return 0


def plan_multipart(layer, errors):
    """Multipart -> single part. Parts that touch/overlap (polygons) or connect
    end to end (lines) are merged back into one geometry; the rest is split:
    the biggest part keeps the original feature, the others become new features
    that copy its attributes."""
    plan = Plan()
    seen = set()
    for e in errors:
        fid = e["a"]
        if fid in seen:
            continue
        seen.add(fid)
        f = layer.getFeature(fid)
        if not f.isValid() or not _ok(f.geometry()):
            plan.warnings.append("FID %s: feature not found." % fid)
            continue
        g = QgsGeometry(f.geometry())
        parts = g.asGeometryCollection() if g.isMultipart() else [g]
        if len(parts) <= 1:
            continue
        gt = _gtype(g)
        try:
            if gt == POLY:
                merged = _polys_only(QgsGeometry.unaryUnion(parts))
                pieces = _parts(merged) if merged is not None else parts
                size = _size_area
            elif gt == LINE:
                merged = g.mergeLines()
                pieces = ([p for p in _parts(merged) if _is_kind(p, LINE)]
                          if _ok(merged) else parts)
                size = _size_length
            else:
                pieces = parts
                size = _size_none
        except Exception as ex:
            plan.warnings.append("FID %s skipped: %s" % (fid, ex))
            continue
        if not pieces:
            plan.warnings.append("FID %s skipped: no valid parts." % fid)
            continue
        if len(pieces) == 1:
            plan.modify[fid] = pieces[0]
            plan.notes.append("FID %s: %d connected parts merged into one." % (fid, len(parts)))
            continue
        pieces = sorted(pieces, key=size, reverse=True)
        plan.modify[fid] = pieces[0]
        for p in pieces[1:]:
            plan.add.append({"geom": p, "source": fid, "attr_mode": "copy"})
        plan.notes.append("FID %s: split into %d features (largest part keeps the FID)."
                          % (fid, len(pieces)))
    return plan


# ------------------------------------------------------------------ gaps
def _exact_gap(gap, geoms):
    """Rebuild the gap from the real neighbour vertices (hole of their union)
    so it fits them exactly. Falls back to the detected geometry."""
    if not geoms:
        return gap, False
    try:
        union = QgsGeometry.unaryUnion(geoms)
        pt = gap.pointOnSurface()
        for poly in _parts(union):
            if not _is_kind(poly, POLY):
                continue
            for ring in poly.asPolygon()[1:]:
                hole = QgsGeometry.fromPolygonXY([ring])
                if hole.contains(pt):
                    return hole, True
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    return gap, False


def plan_gaps(layer, errors, profile):
    """Gap -> new polygon (empty / neighbour attributes) or merged into the
    neighbour that shares the longest boundary (optionally only below an area)."""
    plan = Plan()
    opts = profile.get("gap", {})
    mode = opts.get("mode", "create")
    attrs_mode = "copy" if opts.get("attrs") == "neighbor" else "empty"
    merge_below = float(opts.get("merge_below", 0.0) or 0.0)
    tol = checker.meters_to_layer_units(layer, 0.05)
    n_new = n_merge = n_skip = 0
    for e in errors:
        if e.get("hull"):
            # Outer gap from the convex-hull method: already exact (hull - union), so
            # skip the neighbour search (thousands of polygons, huge outline).
            label = "outer gap %.0f m2" % e["size"]
            if mode == "merge" or (merge_below > 0 and e["size"] <= merge_below):
                n_skip += 1
                plan.notes.append("%s: cannot be merged into one neighbour - skipped "
                                  "(use 'Create a new polygon')." % label)
                continue
            g_new = QgsGeometry(e["geom"])
            plan.preview.append(g_new)
            plan.add.append({"geom": g_new, "source": None, "attr_mode": "empty"})
            n_new += 1
            plan.notes.append("%s -> new polygon (empty attributes)." % label)
            continue
        gap = QgsGeometry(e["geom"])
        rect = gap.boundingBox()
        rect.grow(tol)
        nbrs = []
        for f in layer.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
            g = plan.modify.get(f.id())
            if g is None:
                g = f.geometry()
            if _is_kind(g, POLY):
                nbrs.append((f.id(), QgsGeometry(g)))
        exact, is_exact = _exact_gap(gap, [g for _, g in nbrs])
        plan.preview.append(exact)
        ring = exact.convertToType(LINE, True)
        # neighbour sharing the longest boundary with the gap (ties: lowest FID)
        shared_len = []
        for fid, g in nbrs:
            try:
                shared = ring.intersection(g.buffer(tol, 2)) if _ok(ring) else None
                ln = shared.length() if _ok(shared) else 0.0
            except Exception:
                ln = 0.0
            if ln > 0:
                shared_len.append((-round(ln, 12), fid))
        best = min(shared_len)[1] if shared_len else None
        use_merge = mode == "merge" or (merge_below > 0 and e["size"] <= merge_below)
        label = "gap %.3f m2" % e["size"]
        if use_merge:
            if best is None:
                n_skip += 1
                plan.notes.append("%s: no neighbour shares a boundary - skipped." % label)
                continue
            target = plan.modify.get(best)
            if target is None:
                target = next(g for fid, g in nbrs if fid == best)
            merged = _polys_only(QgsGeometry.unaryUnion([target, exact]))
            if merged is None or len(_parts(merged)) != 1:
                n_skip += 1
                plan.notes.append("%s: could not merge cleanly into FID %s - skipped." % (label, best))
                continue
            plan.modify[best] = merged
            n_merge += 1
            plan.notes.append("%s merged into FID %s%s." % (label, best, "" if is_exact else " (approximate edge)"))
        else:
            plan.add.append({"geom": exact, "source": best if attrs_mode == "copy" else None,
                             "attr_mode": attrs_mode})
            n_new += 1
            plan.notes.append("%s -> new polygon (%s)%s." % (
                label, "attributes from FID %s" % best if (attrs_mode == "copy" and best is not None)
                else "empty attributes", "" if is_exact else ", approximate edge"))
    plan.notes.insert(0, "%d new polygon(s), %d merged, %d skipped." % (n_new, n_merge, n_skip))
    return plan


# ------------------------------------------------------------------ overlaps
class OverlapModel:
    """Atomic faces of the overlapping polygons (noded boundaries polygonized).
    Faces covered by 2+ features inside the selected errors are 'pieces' the user
    assigns; every other face stays with the features covering it."""

    def __init__(self, layer):
        self.layer = layer
        self.metric = Metric(layer)
        self.pieces = []      # dict(id, geom, owners, area)
        self.own = {}         # fid -> faces it always keeps
        self.orig = {}        # fid -> original geometry (layer CRS)
        self.warnings = []

    def plan(self, decisions):
        """decisions: {piece_id: owner fid}. Returns (modify, delete, warnings)."""
        changed = set()
        for p in self.pieces:
            d = decisions.get(p["id"])
            if d is None:
                continue
            for f in p["owners"]:
                if f != d:
                    changed.add(f)
        modify, delete, warn = {}, [], []
        for fid in sorted(changed):
            faces = list(self.own.get(fid, []))
            for p in self.pieces:
                if fid in p["owners"]:
                    d = decisions.get(p["id"])
                    if d is None or d == fid:
                        faces.append(p["geom"])
            g = _polys_only(QgsGeometry.unaryUnion(faces)) if faces else None
            if g is None:
                delete.append(fid)
                continue
            if len(_parts(g)) > 1:
                warn.append("FID %s would become multipart." % fid)
            modify[fid] = g
        return modify, delete, warn


def build_overlap_model(layer, errors):
    model = OverlapModel(layer)
    tol = checker.meters_to_layer_units(layer, 0.01)
    # group overlap errors into clusters of features that overlap each other
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in errors:
        parent[find(e["a"])] = find(e["b"])
    clusters = {}
    for e in errors:
        clusters.setdefault(find(e["a"]), []).append(e)

    for cl_errs in clusters.values():
        fids = set()
        for e in cl_errs:
            fids.update((e["a"], e["b"]))
        geoms = {}
        for fid in fids:
            f = layer.getFeature(fid)
            if not f.isValid() or not _is_kind(f.geometry(), POLY):
                model.warnings.append("FID %s skipped (missing or not a polygon)." % fid)
                continue
            g = QgsGeometry(f.geometry())
            if not g.isGeosValid():
                g = _polys_only(g.makeValid())
                if g is None:
                    model.warnings.append("FID %s skipped (invalid geometry)." % fid)
                    continue
            geoms[fid] = g
        if len(geoms) < 2:
            continue
        model.orig.update(geoms)
        lines = []
        for g in geoms.values():
            ln = g.convertToType(LINE, True)
            if _ok(ln):
                lines.append(ln)
        noded = QgsGeometry.unaryUnion(lines)
        faces = [p for p in _parts(QgsGeometry.polygonize([noded]))
                 if _is_kind(p, POLY)]
        err_union = QgsGeometry.unaryUnion([QgsGeometry(e["geom"]) for e in cl_errs])
        err_zone = err_union.buffer(tol * 5, 4) if _ok(err_union) else None
        for face in faces:
            pt = face.pointOnSurface()
            if not _ok(pt):
                continue
            cover = [fid for fid, g in geoms.items() if g.contains(pt)]
            if not cover:
                continue
            if len(cover) >= 2 and err_zone is not None and err_zone.contains(pt):
                model.pieces.append({
                    "id": len(model.pieces), "geom": face,
                    "owners": sorted(cover), "area": model.metric.area(face)})
            else:
                for fid in cover:
                    model.own.setdefault(fid, []).append(face)
    model.pieces.sort(key=lambda p: -p["area"])
    for i, p in enumerate(model.pieces):
        p["id"] = i
    return model


def suggest_owner(model, piece, profile):
    """Winner among a piece's owners by the profile's priority rule, or None
    (no rule, a tie, or an owner without a usable value)."""
    layer = model.layer
    pr = profile.get("priority", {})
    mode = pr.get("mode", "none")
    owners = piece["owners"]
    if mode == "none":
        return None
    score = {}
    try:
        if mode == "field":
            order = [str(v).strip().lower() for v in pr.get("values", [])]
            fld = pr.get("field", "")
            if layer.fields().indexOf(fld) < 0:
                return None
            for fid in owners:
                v = prof.nz(layer.getFeature(fid)[fld])
                s = "" if v is None else str(v).strip().lower()
                if s not in order:
                    return None          # unlisted value: do not guess
                score[fid] = order.index(s)
        elif mode == "expr":
            for fid in owners:
                v = prof.eval_expr(layer, pr.get("expr", ""), layer.getFeature(fid))
                v = prof.nz(v)
                if v is None:
                    return None
                score[fid] = float(v)
        elif mode in ("larger", "smaller"):
            for fid in owners:
                a = model.metric.area(model.orig[fid])
                score[fid] = -a if mode == "larger" else a
        else:
            return None
    except Exception:
        return None
    best = min(score.values())
    winners = [f for f, s in score.items() if abs(s - best) <= 1e-9 * max(1.0, abs(best))]
    return winners[0] if len(winners) == 1 else None


# ------------------------------------------------------------------ undo / redo
FIX_PREFIX = "Topokeun"     # every fix command's name starts with this


# ------------------------------------------------------------------ lines / points
def _tol(layer, m=0.02):
    """Matching distance for 'the same place' (layer units)."""
    return max(checker.meters_to_layer_units(layer, m), 1e-12)


def _cur(layer, plan, fid):
    """Current geometry of a feature, including changes already in the plan."""
    g = plan.modify.get(fid)
    if g is not None:
        return QgsGeometry(g)
    f = layer.getFeature(fid)
    return QgsGeometry(f.geometry()) if f.isValid() and _ok(f.geometry()) else None


def _polylines(g):
    return [list(p) for p in (g.asMultiPolyline() if g.isMultipart() else [g.asPolyline()])
            if len(p) >= 2]


def _from_polylines(parts):
    return (QgsGeometry.fromPolylineXY(parts[0]) if len(parts) == 1
            else QgsGeometry.fromMultiPolylineXY(parts))


def _same_attrs(layer, fa, fb, fields=None):
    """True when two features agree on the chosen fields (names). With no list
    given, every real non-key field is compared."""
    if fields is not None:
        for name in fields:
            i = layer.fields().indexOf(name)
            if i >= 0 and fa.attribute(i) != fb.attribute(i):
                return False
        return True
    pks = set(layer.primaryKeyAttributes())
    for i in range(len(layer.fields())):
        if i in pks or prof._is_virtual(layer, i):
            continue
        if fa.attribute(i) != fb.attribute(i):
            return False
    return True


def _diff_fields(layer, fa, fb, fields):
    return [n for n in fields if layer.fields().indexOf(n) >= 0
            and fa.attribute(n) != fb.attribute(n)]


def _split_polyline(pl, pts, tol):
    """Cut a polyline at the given points -> list of polylines (in order)."""
    n = len(pl)
    cum = [0.0]
    for i in range(1, n):
        cum.append(cum[-1] + pl[i - 1].distance(pl[i]))
    total = cum[-1]
    cuts = []
    for p in pts:
        for i in range(n - 1):
            a, b = pl[i], pl[i + 1]
            segl = cum[i + 1] - cum[i]
            if segl <= 0:
                continue
            t = ((p.x() - a.x()) * (b.x() - a.x()) + (p.y() - a.y()) * (b.y() - a.y())) / (segl * segl)
            t = max(0.0, min(1.0, t))
            q = QgsPointXY(a.x() + t * (b.x() - a.x()), a.y() + t * (b.y() - a.y()))
            if q.distance(p) <= tol:
                cuts.append((cum[i] + t * segl, i, q))
    cuts.sort(key=lambda c: c[0])
    use = []
    for c in cuts:
        if c[0] <= tol or c[0] >= total - tol:
            continue                      # at an end: nothing to split
        if use and c[0] - use[-1][0] <= tol:
            continue                      # same place as the previous cut
        use.append(c)
    if not use:
        return [pl]

    def clean(pts_):
        out = [pts_[0]]
        for q in pts_[1:]:
            if q.distance(out[-1]) > 1e-12:
                out.append(q)
        return out

    pieces, cur, last = [], [pl[0]], 0
    for along, i, q in use:
        for k in range(last + 1, i + 1):
            cur.append(pl[k])
        cur.append(q)
        pieces.append(clean(cur))
        cur, last = [q], i
    for k in range(last + 1, n):
        cur.append(pl[k])
    pieces.append(clean(cur))
    return [p for p in pieces if len(p) >= 2]


def _apply_pieces(layer, plan, fid, pieces, what):
    """Longest piece keeps the FID, the others become new features (attributes
    copied from it)."""
    met = Metric(layer)
    pieces = sorted(pieces, key=lambda p: met.length(p), reverse=True)
    plan.modify[fid] = pieces[0]
    for p in pieces[1:]:
        plan.add.append({"geom": p, "source": fid, "attr_mode": "copy"})
    plan.notes.append("FID %s: %s -> %d lines (the longest keeps the FID)."
                      % (fid, what, len(pieces)))


def plan_dangles(layer, errors, opts):
    """Dangling line ends: snap them to the nearest other line, or delete short
    dangling lines.  opts: mode 'snap'|'delete', dist (m), add_vertex (bool),
    max_len (m)."""
    plan = Plan()
    mode = opts.get("mode", "snap")
    tol = _tol(layer)
    met = Metric(layer)
    n_ok = n_skip = 0
    if mode == "delete":
        max_len = float(opts.get("max_len", 1.0))
        for fid in sorted({e["a"] for e in errors}):
            g = _cur(layer, plan, fid)
            if g is None or fid in plan.delete:
                continue
            L = met.length(g)
            if L <= max_len:
                plan.delete.append(fid)
                plan.preview.append(g)
                plan.notes.append("FID %s: dangling line of %.3f m deleted." % (fid, L))
                n_ok += 1
            else:
                n_skip += 1
                plan.notes.append("FID %s: %.3f m is longer than %.3f m - kept." % (fid, L, max_len))
        plan.notes.insert(0, "%d deleted, %d kept." % (n_ok, n_skip))
        return plan

    dist = checker.meters_to_layer_units(layer, float(opts.get("dist", 1.0)))
    add_vertex = bool(opts.get("add_vertex", True))
    for e in errors:
        fid = e["a"]
        pt = e["geom"].asPoint()
        own = _cur(layer, plan, fid)
        if own is None:
            continue
        rect = QgsGeometry.fromPointXY(pt).boundingBox()
        rect.grow(dist)
        best = None                                   # (sqr dist, fid, point, after vertex)
        for f in layer.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
            if f.id() == fid or f.id() in plan.delete:
                continue
            g = _cur(layer, plan, f.id())
            if g is None or not _is_kind(g, LINE):
                continue
            sq, mp, after, _side = g.closestSegmentWithContext(pt, 0.0)   # epsilon 0: the default 1e-8 is in map units = ~11 m for degrees
            if sq >= 0 and sq <= dist * dist and (best is None or sq < best[0]):
                best = (sq, f.id(), mp, after)
        if best is None:
            n_skip += 1
            plan.notes.append("FID %s: no line within %.3f m - skipped."
                              % (fid, float(opts.get("dist", 1.0))))
            continue
        _sq, tfid, mp, after = best
        target = _cur(layer, plan, tfid)
        # move the dangling end
        parts, moved = _polylines(own), False
        for pl in parts:
            for k in (0, -1):
                if pl[k].distance(pt) <= tol:
                    pl[k] = QgsPointXY(mp)
                    moved = True
        if not moved:
            n_skip += 1
            plan.notes.append("FID %s: end not found - skipped." % fid)
            continue
        plan.modify[fid] = _from_polylines(parts)
        if add_vertex:
            try:
                v0, v1 = target.vertexAt(after - 1), target.vertexAt(after)
                if (QgsPointXY(v0).distance(mp) > tol and QgsPointXY(v1).distance(mp) > tol):
                    t2 = QgsGeometry(target)
                    if t2.insertVertex(mp.x(), mp.y(), after):
                        plan.modify[tfid] = t2
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        n_ok += 1
        plan.notes.append("FID %s: end snapped to FID %s (%.3f m)."
                          % (fid, tfid, met.length(QgsGeometry.fromPolylineXY([pt, QgsPointXY(mp)]))))
    plan.preview = [plan.modify[k] for k in plan.modify]
    plan.notes.insert(0, "%d snapped, %d skipped." % (n_ok, n_skip))
    return plan


def plan_pseudo_nodes(layer, errors, opts):
    """Merge the two lines that meet at a pseudo node into one."""
    plan = Plan()
    tol = _tol(layer)
    met = Metric(layer)
    only_same = bool(opts.get("same_attrs", True))
    fields = opts.get("fields")            # names that must match (None = all fields)
    n_ok = n_skip = 0
    if only_same and fields is not None and not fields:
        plan.notes.append("No field chosen to compare - lines are merged without any attribute check.")
        only_same = False
    for e in errors:
        pt = e["geom"].asPoint()
        rect = QgsGeometry.fromPointXY(pt).boundingBox()
        rect.grow(tol * 2)
        cands = []
        for f in layer.getFeatures(QgsFeatureRequest().setFilterRect(rect)):
            if f.id() in plan.delete:
                continue
            g = _cur(layer, plan, f.id())
            if g is None or not _is_kind(g, LINE):
                continue
            if any(pl[0].distance(pt) <= tol or pl[-1].distance(pt) <= tol
                   for pl in _polylines(g)):
                cands.append((f, g))
        if len(cands) != 2:
            n_skip += 1
            plan.notes.append("Pseudo node at FID %s: %s - skipped." % (
                e["a"], "a ring closing on itself" if len(cands) == 1
                else "%d lines meet here" % len(cands)))
            continue
        (fa, ga), (fb, gb) = cands
        if only_same and not _same_attrs(layer, fa, fb, fields):
            n_skip += 1
            d = _diff_fields(layer, fa, fb, fields) if fields else []
            plan.notes.append("FID %s / %s: %s differ - not merged." % (
                fa.id(), fb.id(), ", ".join(d) if d else "attributes"))
            continue
        merged = QgsGeometry.unaryUnion([ga, gb])
        merged = merged.mergeLines() if _ok(merged) else None
        pieces = _parts(merged) if _ok(merged) else []
        pieces = [p for p in pieces if _is_kind(p, LINE)]
        if len(pieces) != 1:
            n_skip += 1
            plan.notes.append("FID %s / %s: could not merge into one line - skipped."
                              % (fa.id(), fb.id()))
            continue
        keep, drop = (fa, fb) if met.length(ga) >= met.length(gb) else (fb, fa)
        plan.modify[keep.id()] = pieces[0]
        plan.modify.pop(drop.id(), None)
        plan.delete.append(drop.id())
        n_ok += 1
        plan.notes.append("FID %s merged into FID %s." % (drop.id(), keep.id()))
    plan.preview = [g for k, g in plan.modify.items()]
    plan.notes.insert(0, "%d merged, %d skipped." % (n_ok, n_skip))
    return plan


def plan_self_overlap(layer, errors, opts=None):
    """Remove the doubled-back part of a line (dissolve its self-overlap)."""
    plan = Plan()
    multi = QgsWkbTypes.isMultiType(layer.wkbType())
    for fid in sorted({e["a"] for e in errors}):
        g = _cur(layer, plan, fid)
        if g is None:
            continue
        try:
            merged = QgsGeometry.unaryUnion([g])
            merged = merged.mergeLines() if _ok(merged) else None
            pieces = [p for p in _parts(merged) if _is_kind(p, LINE)] if _ok(merged) else []
        except Exception as ex:
            plan.warnings.append("FID %s skipped: %s" % (fid, ex))
            continue
        if not pieces:
            plan.warnings.append("FID %s skipped: nothing left after dissolving." % fid)
            continue
        if len(pieces) == 1 or multi:
            plan.modify[fid] = (pieces[0] if len(pieces) == 1
                                else QgsGeometry.collectGeometry(pieces))
            plan.notes.append("FID %s: self-overlap removed." % fid)
        else:
            _apply_pieces(layer, plan, fid, pieces, "self-overlap removed")
    plan.preview = [g for g in plan.modify.values()] + [a["geom"] for a in plan.add]
    return plan


def plan_intersections(layer, errors, opts=None):
    """Split lines at the intersection points so they meet end to end
    (also splits a line that crosses itself)."""
    plan = Plan()
    tol = _tol(layer)
    cut_pts = {}
    for e in errors:
        pt = e["geom"].asPoint()
        for fid in (e["a"], e["b"]):
            if fid is not None:
                cut_pts.setdefault(fid, []).append(pt)
    for fid in sorted(cut_pts):
        g = _cur(layer, plan, fid)
        if g is None:
            continue
        pieces = []
        for pl in _polylines(g):
            pieces.extend(QgsGeometry.fromPolylineXY(p)
                          for p in _split_polyline(pl, cut_pts[fid], tol))
        if len(pieces) <= 1:
            plan.notes.append("FID %s: intersection is at a line end - nothing to split." % fid)
            continue
        _apply_pieces(layer, plan, fid, pieces, "split at intersections")
    plan.preview = [g for g in plan.modify.values()] + [a["geom"] for a in plan.add]
    return plan


# ------------------------------------------------------------------ line overlap
def _flat_buffer(g, dist):
    """Buffer with flat ends: it stops exactly where the overlap stops."""
    try:
        return g.buffer(dist, 4, Qgis.EndCapStyle.Flat, Qgis.JoinStyle.Round, 2.0)
    except Exception:
        _log.debug("Flat buffer not available, using a round one", exc_info=True)
        return g.buffer(dist, 4)


def _line_pieces(g, tol):
    """Line parts of a geometry (joined where they continue), slivers dropped."""
    if not _ok(g):
        return []
    try:
        m = g.mergeLines()
        parts = _parts(m) if _ok(m) else _parts(g)
    except Exception:
        _log.debug("Ignored error", exc_info=True)
        parts = _parts(g)
    return [p for p in parts if _is_kind(p, LINE) and p.length() > tol * 2]


_COVERED_TOL_M = 0.08     # a shared stretch this close to a whole line's length IS that line
_LOST_LINE_M = 0.25       # safety net: more line than this vanishing from a plan cancels it


class _GeomIndex:
    """Geometries with a spatial index, so that 'which of them are near this one'
    does not mean looking at all of them (that made big layers quadratic)."""

    def __init__(self):
        self.items = []
        self._idx = QgsSpatialIndex()

    def add(self, geom):
        feature = QgsFeature(len(self.items))
        feature.setGeometry(geom)
        self._idx.addFeature(feature)
        self.items.append(geom)

    def near(self, geom, margin):
        box = geom.boundingBox()
        box.grow(margin)
        return [self.items[i] for i in self._idx.intersects(box)]


def _priority_score(layer, geom, feature, profile, met):
    """Priority of ONE line from the Settings-tab rule (lower wins), or None when the
    line has no usable value (no rule, empty or unlisted value)."""
    rule = (profile or {}).get("priority", {})
    mode = rule.get("mode", "none")
    try:
        if mode == "field":
            order = [str(v).strip().lower() for v in rule.get("values", [])]
            field = rule.get("field", "")
            if layer.fields().indexOf(field) < 0:
                return None
            value = prof.nz(feature[field])
            text = "" if value is None else str(value).strip().lower()
            return float(order.index(text)) if text in order else None
        if mode == "expr":
            value = prof.nz(prof.eval_expr(layer, rule.get("expr", ""), feature))
            return None if value is None else float(value)
        if mode in ("larger", "smaller"):
            size = met.length(geom)
            return -size if mode == "larger" else size
    except Exception:
        _log.debug("Priority value not usable for FID %s", feature.id(), exc_info=True)
    return None


def _owner_key(layer, feature, geom, opts, met):
    """Sort key of a line: the SMALLEST key keeps a stretch that several lines share.
    One key per line, so the order is the same for every pair (no cycles, which could
    remove a stretch from all of its lines). The FID is the last tie-breaker."""
    fid = feature.id()
    length = round(met.length(geom), 6)
    rule = opts.get("owner", "longer")
    if rule == "priority":
        score = _priority_score(layer, geom, feature, opts.get("profile") or {}, met)
        if score is not None:
            return (0, score, -length, fid)        # lines with a usable priority come first
        return (1, 0.0, -length, fid)               # the rest: longer line, then lower FID
    if rule == "lower_fid":
        return (0, 0.0, 0.0, fid)
    return (0, 0.0, -length, fid)                   # "longer"


def plan_line_overlap(layer, errors, opts):
    """Overlapping segments between two different lines.
    opts: mode 'trim' | 'merge' | 'split';
          owner 'lower_fid' | 'longer' | 'priority' (+ profile);
          same_attrs (bool) / fields: for 'merge', only join lines whose fields match.
      trim  - the shared stretch stays in the owner and is cut out of the other line
              (a line that is fully covered is deleted).
      merge - the two lines become one line (the longer keeps the FID).
      split - every line is cut at the overlap; the shared stretch becomes ONE new
              feature (attributes copied from the owner)."""
    plan = Plan()
    mode = opts.get("mode", "trim")
    tol = _tol(layer)
    met = Metric(layer)
    multi = QgsWkbTypes.isMultiType(layer.wkbType())

    # one entry per pair of lines: the overlapping stretches are collected together
    pairs = {}
    for e in errors:
        if e.get("b") is None or not _ok(e.get("geom")):
            continue
        key = (min(e["a"], e["b"]), max(e["a"], e["b"]))
        pairs.setdefault(key, []).append(e["geom"])

    def feat(fid):
        f = layer.getFeature(fid)
        return f if f.isValid() and _ok(f.geometry()) else None

    if mode == "merge":
        n_ok = n_skip = 0
        for (a, b) in sorted(pairs):
            fa, fb = feat(a), feat(b)
            if fa is None or fb is None or a in plan.delete or b in plan.delete:
                n_skip += 1
                continue
            if opts.get("same_attrs") and not _same_attrs(layer, fa, fb, opts.get("fields")):
                n_skip += 1
                d = _diff_fields(layer, fa, fb, opts.get("fields") or [])
                plan.notes.append("FID %s / %s: %s differ - not merged."
                                  % (a, b, ", ".join(d) if d else "attributes"))
                continue
            ga, gb = _cur(layer, plan, a), _cur(layer, plan, b)
            try:
                merged = QgsGeometry.unaryUnion([ga, gb])
                merged = merged.mergeLines() if _ok(merged) else None
                pieces = [p for p in _parts(merged) if _is_kind(p, LINE)] if _ok(merged) else []
            except Exception as ex:
                n_skip += 1
                plan.warnings.append("FID %s / %s skipped: %s" % (a, b, ex))
                continue
            if len(pieces) != 1:
                n_skip += 1
                plan.notes.append("FID %s / %s: the result is not one line - skipped." % (a, b))
                continue
            keep, drop = (a, b) if met.length(ga) >= met.length(gb) else (b, a)
            plan.modify[keep] = pieces[0]
            plan.modify.pop(drop, None)
            plan.delete.append(drop)
            n_ok += 1
            plan.notes.append("FID %s merged into FID %s." % (drop, keep))
        plan.notes.insert(0, "%d pair(s) merged, %d skipped." % (n_ok, n_skip))
        plan.preview = list(plan.modify.values())
        return plan

    # ---- trim / split: first decide who keeps each shared stretch
    geoms = {}
    cuts = {}          # fid -> overlap areas (flat buffers) to cut out of that line
    shared = []        # (owner, shared stretch) for 'split'
    keys = {}          # fid -> sort key (smallest key keeps a shared stretch)

    def key_of(fid, feature):
        if fid not in keys:
            keys[fid] = _owner_key(layer, feature, geoms[fid], opts, met)
        return keys[fid]

    for (a, b) in sorted(pairs):
        fa, fb = feat(a), feat(b)
        if fa is None or fb is None:
            continue
        geoms[a], geoms[b] = QgsGeometry(fa.geometry()), QgsGeometry(fb.geometry())
        owner, loser = (a, b) if key_of(a, fa) <= key_of(b, fb) else (b, a)
        zone = _flat_buffer(QgsGeometry.collectGeometry(pairs[(a, b)]), tol)
        if not _ok(zone):
            continue
        if mode == "split":
            cuts.setdefault(a, []).append(zone)
            cuts.setdefault(b, []).append(zone)
            for piece in _line_pieces(geoms[owner].intersection(zone), tol):
                shared.append((owner, piece))
            plan.notes.append("FID %s / FID %s: overlap goes to FID %s." % (a, b, owner))
        else:
            cuts.setdefault(loser, []).append(zone)
            plan.notes.append("FID %s / FID %s: overlap stays in FID %s." % (a, b, owner))

    # 'split': every shared stretch exists ONCE
    stretches = []     # [owner, piece, provided_by_existing_line]
    if mode == "split":
        done = _GeomIndex()
        for owner, piece in shared:
            nearby = done.near(piece, tol * 2)
            if nearby:
                piece = piece.difference(_flat_buffer(QgsGeometry.collectGeometry(nearby), tol))
            for part in _line_pieces(piece, tol):
                stretches.append([owner, part, False])
                done.add(part)

    n_del = 0
    for fid in sorted(cuts):
        geom = geoms.get(fid)
        zone = QgsGeometry.unaryUnion(cuts[fid]) if len(cuts[fid]) > 1 else cuts[fid][0]
        try:
            rest = _line_pieces(geom.difference(zone), tol)
        except Exception as ex:
            plan.warnings.append("FID %s skipped: %s" % (fid, ex))
            continue
        if not rest:
            if mode == "split":
                # fully covered. If it IS the shared stretch (a duplicate, or the owner
                # lying inside the other line) keep it as that stretch; else it is replaced
                # by the shared feature and goes away
                whole = met.length(geom)
                provider = [st for st in stretches if st[0] == fid and not st[2]
                            and abs(met.length(st[1]) - whole) <= _COVERED_TOL_M]
                if provider:
                    provider[0][2] = True
                    plan.notes.append("FID %s is the shared stretch itself - kept as it is." % fid)
                    continue
            plan.delete.append(fid)
            n_del += 1
            plan.notes.append("FID %s is fully covered by another line - deleted." % fid)
        elif len(rest) == 1 or multi:
            plan.modify[fid] = rest[0] if len(rest) == 1 else QgsGeometry.collectGeometry(rest)
            plan.notes.append("FID %s: overlap removed." % fid)
        else:
            _apply_pieces(layer, plan, fid, rest, "overlap removed")

    for owner, part, provided in stretches:
        if provided:
            continue
        plan.add.append({"geom": part, "source": owner, "attr_mode": "copy"})
        plan.notes.append("New feature for the shared stretch (%.2f m, attributes of FID %s)."
                          % (met.length(part), owner))
    if n_del:
        plan.warnings.append("%d feature(s) are fully covered by another line and will be deleted."
                             % n_del)

    # ---- safety net: never lose line, and say so if an overlap would remain
    touched = [f for f in geoms]
    final = [g for f, g in plan.modify.items() if f in geoms]
    final += [a["geom"] for a in plan.add]
    final += [geoms[f] for f in touched if f not in plan.modify and f not in plan.delete]
    final += [QgsGeometry(g) for f, g in plan.modify.items() if f not in geoms]
    if touched and final:
        try:
            before = QgsGeometry.unaryUnion([geoms[f] for f in touched])
            after = QgsGeometry.unaryUnion(final).buffer(tol * 3, 4)
            lost = met.length(before.difference(after)) if _ok(after) else 0.0
        except Exception:
            _log.debug("Coverage check skipped", exc_info=True)
            lost = 0.0
        if lost > _LOST_LINE_M:
            safe = Plan()
            safe.warnings.append(
                "Safety check: this fix would remove %.1f m of line from the data, so nothing "
                "was changed. Try another 'Line that keeps the overlap' rule, and please report "
                "this case." % lost)
            return safe
        remaining = 0.0
        index = _GeomIndex()
        for geom in final:
            index.add(geom)
        for i, first in enumerate(final):
            box = first.boundingBox()
            for j in index._idx.intersects(box):
                if j <= i:
                    continue
                for part in _line_pieces(first.intersection(final[j]), tol):
                    remaining += met.length(part)
        if remaining > _COVERED_TOL_M:
            plan.warnings.append("%.2f m of overlap would still remain after this fix." % remaining)
    plan.preview = ([g for g in plan.modify.values()] + [a["geom"] for a in plan.add])
    return plan


def plan_duplicate_points(layer, errors, opts):
    """Coincident points: keep the lowest FID of each group, delete the others."""
    plan = Plan()
    only_same = bool(opts.get("same_attrs", False))
    fields = opts.get("fields")
    if only_same and fields is not None and not fields:
        plan.notes.append("No field chosen to compare - points are deleted without any attribute check.")
        only_same = False
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in errors:
        if e["b"] is None or e["a"] == e["b"]:
            continue
        ra, rb = find(e["a"]), find(e["b"])
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    groups = {}
    for x in list(parent):
        groups.setdefault(find(x), []).append(x)
    n_del = n_skip = 0
    for keep, members in sorted(groups.items()):
        fk = layer.getFeature(keep)
        for fid in sorted(members):
            if fid == keep:
                continue
            f = layer.getFeature(fid)
            if not f.isValid() or not fk.isValid():
                continue
            if f.geometry().isMultipart() and len(f.geometry().asGeometryCollection()) > 1:
                n_skip += 1
                plan.notes.append("FID %s is a multipoint - run the Multipart fix first." % fid)
                continue
            if only_same and not _same_attrs(layer, fk, f, fields):
                n_skip += 1
                d = _diff_fields(layer, fk, f, fields) if fields else []
                plan.notes.append("FID %s differs from FID %s (%s) - kept."
                                  % (fid, keep, ", ".join(d) if d else "attributes"))
                continue
            plan.delete.append(fid)
            plan.preview.append(QgsGeometry(f.geometry()))
            n_del += 1
            plan.notes.append("FID %s deleted (duplicate of FID %s)." % (fid, keep))
    # coincident points inside ONE multipoint feature: keep each location once
    for fid in sorted({e["a"] for e in errors if e["b"] is not None and e["a"] == e["b"]}):
        g = _cur(layer, plan, fid)
        if g is None or not g.isMultipart():
            continue
        tol = _tol(layer)
        uniq = []
        for p in g.asMultiPoint():
            if not any(p.distance(q) <= tol for q in uniq):
                uniq.append(p)
        if len(uniq) < len(g.asMultiPoint()):
            plan.modify[fid] = QgsGeometry.fromMultiPointXY(uniq)
            plan.notes.append("FID %s: repeated points inside the multipoint removed." % fid)
    plan.notes.insert(0, "%d deleted, %d skipped." % (n_del, n_skip))
    return plan


def plan_outside_aoi(layer, errors, opts=None):
    """Delete the points that lie outside the AOI."""
    plan = Plan()
    for fid in sorted({e["a"] for e in errors}):
        f = layer.getFeature(fid)
        if not f.isValid():
            continue
        g = f.geometry()
        if g.isMultipart() and len(g.asGeometryCollection()) > 1:
            plan.notes.append("FID %s is a multipoint - run the Multipart fix first." % fid)
            continue
        plan.delete.append(fid)
        plan.preview.append(QgsGeometry(g))
        plan.notes.append("FID %s deleted (outside the AOI)." % fid)
    return plan


# ------------------------------------------------------------------ invalid geometry
def _drop_outside_rings(g):
    """Remove interior rings that lie completely OUTSIDE their polygon's shell (GEOS would
    turn each of them into a new polygon). Rings that only cross the shell are kept: the
    repair subtracts the part that is inside. -> (geometry, [geometry of each dropped ring])"""
    polys = g.asMultiPolygon() if g.isMultipart() else [g.asPolygon()]
    out, dropped = [], []
    for poly in polys:
        if not poly:
            continue
        keep = [poly[0]]
        try:
            shell = QgsGeometry.fromPolygonXY([poly[0]]).makeValid(Qgis.MakeValidMethod.Structure)
        except Exception:
            shell = None
        for ring in poly[1:]:
            hole = QgsGeometry.fromPolygonXY([ring])
            try:
                if shell is not None and _ok(shell) and shell.disjoint(hole.makeValid(Qgis.MakeValidMethod.Structure)):
                    dropped.append(hole)
                    continue
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            keep.append(ring)
        out.append(keep)
    return QgsGeometry.fromMultiPolygonXY(out), dropped


def plan_invalid(layer, errors, opts):
    """Repair invalid polygons with makeValid, method STRUCTURE (the default of the
    Processing 'Fix geometries' tool; PyQGIS' own default would be Linework).
    - rings completely outside their shell are dropped and reported (not made new polygons)
    - lines/points left over by the repair are discarded and reported
    - a multipart result is split (largest part keeps the FID) when opts['split']"""
    plan = Plan()
    met = Metric(layer)
    split = bool(opts.get("split", True))
    n_fixed = n_skip = 0
    seen = set()
    for e in errors:
        fid = e["a"]
        if fid in seen:
            continue
        seen.add(fid)
        f = layer.getFeature(fid)
        if not f.isValid() or not _ok(f.geometry()):
            plan.warnings.append("FID %s: feature not found." % fid)
            n_skip += 1
            continue
        g = QgsGeometry(f.geometry())
        if not _is_kind(g, POLY):
            plan.warnings.append("FID %s skipped: not a polygon." % fid)
            n_skip += 1
            continue
        area0 = met.area(g)
        why = (e.get("note") or "invalid geometry").strip()
        try:
            cleaned, dropped = _drop_outside_rings(g)
            rep = cleaned.makeValid(Qgis.MakeValidMethod.Structure)
        except Exception as ex:
            plan.warnings.append("FID %s skipped: %s" % (fid, ex))
            n_skip += 1
            continue
        pieces = [p for p in _parts(rep) if _is_kind(p, POLY) and not p.isEmpty()] if _ok(rep) else []
        junk = ([p for p in _parts(rep) if not _is_kind(p, POLY)] if _ok(rep) else [])
        if not pieces:
            plan.warnings.append("FID %s skipped: nothing left after the repair." % fid)
            n_skip += 1
            continue
        for h in dropped:
            plan.notes.append("FID %s: ring outside the shell dropped (%.3f m2) - not turned "
                              "into a new polygon." % (fid, met.area(h)))
        if junk:
            plan.notes.append("FID %s: %d leftover line/point part(s) discarded." % (fid, len(junk)))
        pieces.sort(key=lambda p: p.area(), reverse=True)
        area1 = sum(met.area(p) for p in pieces)
        if len(pieces) > 1 and split:
            plan.modify[fid] = pieces[0]
            for p in pieces[1:]:
                plan.add.append({"geom": p, "source": fid, "attr_mode": "copy"})
            result = "split into %d features (largest keeps the FID)" % len(pieces)
        elif len(pieces) > 1:
            plan.modify[fid] = QgsGeometry.collectGeometry(pieces)
            result = "kept as one multipart feature (%d parts)" % len(pieces)
        else:
            plan.modify[fid] = pieces[0]
            result = "repaired"
        plan.notes.append("FID %s (%s): %s, area %.3f -> %.3f m2." % (fid, why, result, area0, area1))
        n_fixed += 1
    plan.preview = [g for g in plan.modify.values()] + [a["geom"] for a in plan.add]
    plan.notes.insert(0, "%d repaired, %d skipped (method: Structure)." % (n_fixed, n_skip))
    return plan


def undo_info(layer):
    """(can_undo, undo_text, can_redo, redo_text) - only for fix commands."""
    try:
        st = layer.undoStack()
        ut, rt = st.undoText(), st.redoText()
        return (st.canUndo() and ut.startswith(FIX_PREFIX), ut,
                st.canRedo() and rt.startswith(FIX_PREFIX), rt)
    except Exception:
        return False, "", False, ""


def undo_fix(layer):
    if undo_info(layer)[0]:
        layer.undoStack().undo()
        return True
    return False


def redo_fix(layer):
    if undo_info(layer)[2]:
        layer.undoStack().redo()
        return True
    return False
