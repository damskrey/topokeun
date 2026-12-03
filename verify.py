# -*- coding: utf-8 -*-
"""Local verification of individual errors after a fix.

Instead of re-running the whole check (slow on big layers), every error that
the fix was meant to solve is re-tested ON ITS OWN, using only the few features
around it (read from the live layer, so the edit buffer is included).

Each test answers: True = solved, False = still there, None = cannot tell.
Everything works in the layer's own CRS (tolerances are converted from metres).
"""
from qgis.core import QgsFeatureRequest, QgsGeometry, QgsRectangle

from . import checker
from .checker import _ok, _polys_only

FRAC = 0.02          # a gap/overlap with <= 2 % of its original area left counts as solved


def _noprog(pct, text):
    return True


def _ends(g):
    """Start and end point of every part of a line geometry."""
    out = []
    pls = g.asMultiPolyline() if g.isMultipart() else [g.asPolyline()]
    for pl in pls:
        if len(pl) >= 2:
            out.extend([pl[0], pl[-1]])
    return out


def _point_of(g):
    return g.asMultiPoint()[0] if g.isMultipart() else g.asPoint()


class Verifier:
    def __init__(self, layer, tol_m, min_len_m, t_ok=False):
        self.layer = layer
        self.tol = checker.meters_to_layer_units(layer, tol_m)
        self.min_len = checker.meters_to_layer_units(layer, min_len_m)
        # radius used to say "this is still the same error" (>= 1 cm)
        self.rad = checker.meters_to_layer_units(layer, max(tol_m * 10.0, 0.01))
        self.t_ok = bool(t_ok)
        self._cache = {}

    # ------------------------------------------------------------ access
    def geom(self, fid):
        """Current geometry of a feature, or None when it is gone/empty."""
        if fid is None:
            return None
        if fid not in self._cache:
            g = None
            f = self.layer.getFeature(fid)
            if f.isValid():
                gg = f.geometry()
                if _ok(gg):
                    g = QgsGeometry(gg)
            self._cache[fid] = g
        return self._cache[fid]

    def near(self, rect):
        """[(fid, geometry)] of the features whose bbox touches `rect`."""
        req = QgsFeatureRequest().setFilterRect(rect)
        out = []
        for f in self.layer.getFeatures(req):
            g = f.geometry()
            if _ok(g):
                out.append((f.id(), QgsGeometry(g)))
        return out

    def _rect_around(self, g, grow):
        r = QgsRectangle(g.boundingBox())
        r.grow(grow)
        return r

    @staticmethod
    def _poly(g):
        if g.isGeosValid():
            return g
        return _polys_only(g.makeValid())

    # ------------------------------------------------------------- tests
    def resolved(self, e):
        try:
            fn = getattr(self, "_t_" + e["type"], None)
            return fn(e) if fn else None
        except Exception:
            return None

    def _t_multipart(self, e):
        g = self.geom(e["a"])
        return g is None or len(g.asGeometryCollection()) <= 1

    def _t_invalid(self, e):
        g = self.geom(e["a"])
        return g is None or g.isGeosValid()

    def _tiny(self, rem, area0):
        if not _ok(rem):
            return True
        if area0 > 0 and rem.area() <= FRAC * area0:
            return True
        try:
            return not _ok(rem.buffer(-self.tol, 2))      # only slivers thinner than the tolerance
        except Exception:
            return False

    def _t_gap(self, e):
        gap = e["geom"]
        area0 = gap.area()
        if area0 <= 0:
            return None
        polys = []
        for _fid, g in self.near(self._rect_around(gap, self.tol * 2)):
            p = self._poly(g)
            if p is not None:
                polys.append(p)
        if not polys:
            return False
        rem = gap.difference(QgsGeometry.unaryUnion(polys))
        return self._tiny(rem, area0)

    def _t_overlap(self, e):
        ga, gb = self.geom(e["a"]), self.geom(e["b"])
        if ga is None or gb is None:
            return True
        ga, gb = self._poly(ga), self._poly(gb)
        if ga is None or gb is None:
            return True
        return self._tiny(ga.intersection(gb), e["geom"].area())

    def _t_dangle(self, e):
        g = self.geom(e["a"])
        if g is None:
            return True
        pt = _point_of(e["geom"])
        if not any(p.distance(pt) <= self.tol for p in _ends(g)):
            return True                      # the end was moved / trimmed / extended
        pg = QgsGeometry.fromPointXY(pt)     # still there: fine if it now touches another line
        for fid, og in self.near(self._rect_around(pg, self.tol * 2)):
            if fid != e["a"] and og.distance(pg) <= self.tol:
                return True
        return False

    def _t_pseudo_node(self, e):
        if self.geom(e["a"]) is None:
            return True
        pt = _point_of(e["geom"])
        pg = QgsGeometry.fromPointXY(pt)
        n = 0
        for _fid, og in self.near(self._rect_around(pg, self.tol * 2)):
            n += sum(1 for p in _ends(og) if p.distance(pt) <= self.tol)
        return n != 2

    def _t_self_intersect(self, e):
        g = self.geom(e["a"])
        if g is None:
            return True
        parts = checker._line_parts({e["a"]: g})
        ints, _ = checker.find_self_issues(parts, self.tol, self.min_len, True, False, _noprog)
        pt = _point_of(e["geom"])
        return not any(_point_of(p).distance(pt) <= self.rad for _f, p in ints)

    def _t_self_overlap(self, e):
        g = self.geom(e["a"])
        if g is None:
            return True
        parts = checker._line_parts({e["a"]: g})
        _, ovs = checker.find_self_issues(parts, self.tol, self.min_len, False, True, _noprog)
        return not any(ln.distance(e["geom"]) <= self.rad for _f, ln in ovs)

    def _pair_lines(self, e):
        ga, gb = self.geom(e["a"]), self.geom(e["b"])
        if ga is None or gb is None:
            return True
        ends = {e["a"]: _ends(ga), e["b"]: _ends(gb)}
        res = checker.find_line_intersections(
            {e["a"]: ga, e["b"]: gb}, ends, self.tol, self.min_len, self.t_ok,
            e["type"] == "intersect", e["type"] == "line_overlap", _noprog)
        return not any(r[0] == e["type"] and r[5].distance(e["geom"]) <= self.rad
                       for r in res)

    _t_intersect = _pair_lines
    _t_line_overlap = _pair_lines

    def _t_duplicate(self, e):
        ga, gb = self.geom(e["a"]), self.geom(e["b"])
        if ga is None or gb is None:
            return True
        return _point_of(ga).distance(_point_of(gb)) > self.tol

    def _t_outside_aoi(self, e):
        # the fix deletes these points; a point that is still there is still outside
        return self.geom(e["a"]) is None


def verify_errors(layer, errors, tol_m, min_len_m, t_ok=False):
    """Returns (solved, still_there, unknown) as lists of error dicts."""
    v = Verifier(layer, tol_m, min_len_m, t_ok)
    solved, present, unknown = [], [], []
    for e in errors:
        r = v.resolved(e)
        (solved if r is True else present if r is False else unknown).append(e)
    return solved, present, unknown
