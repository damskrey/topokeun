# -*- coding: utf-8 -*-
"""Topology check logic for polygons, lines and points (no UI)."""
import math
import time

from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry,
    QgsProject, QgsSpatialIndex, QgsFeature, QgsWkbTypes, QgsVectorLayer,
    QgsField, QgsCategorizedSymbolRenderer, QgsRendererCategory, QgsSymbol,
    QgsRectangle, QgsPointXY, Qgis, QgsUnitTypes, QgsFeatureRequest,
)
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QColor
import logging

_log = logging.getLogger(__name__)

POLY = QgsWkbTypes.GeometryType.PolygonGeometry
LINE = QgsWkbTypes.GeometryType.LineGeometry
POINT = QgsWkbTypes.GeometryType.PointGeometry


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- helpers
def layer_kind(layer):
    k = QgsWkbTypes.geometryType(layer.wkbType())
    if k == POLY:
        return "poly"
    if k == LINE:
        return "line"
    if k == POINT:
        return "point"
    return None


def _gtype(g):
    return QgsWkbTypes.geometryType(g.wkbType())


def _ok(g):
    return g is not None and not g.isNull() and not g.isEmpty()


def _is_kind(g, kind):
    return _ok(g) and _gtype(g) == kind


def _parts(g):
    if not _ok(g):
        return []
    if g.isMultipart():
        return g.asGeometryCollection()
    return [g]


def _polys_only(g):
    """Keep polygon parts only (drop lines/points produced by geometry ops)."""
    if not _ok(g):
        return None
    if _is_kind(g, POLY):
        return g
    parts = [p for p in _parts(g) if _is_kind(p, POLY)]
    if not parts:
        return None
    return QgsGeometry.collectGeometry(parts)


def _is_real_poly(geom, tol, min_area):
    """Luas >= min_area dan tidak setipis sliver (buffer -tol/2 tidak kosong)."""
    if geom.area() < min_area:
        return False
    if tol > 0:
        b = geom.buffer(-tol / 2.0, 4)
        if b is None or b.isNull() or b.isEmpty():
            return False
    return True


def _meters_unit():
    try:
        return Qgis.DistanceUnit.Meters
    except AttributeError:
        return QgsUnitTypes.DistanceUnit.DistanceMeters


def _is_metric_projected(crs):
    """True for a projected CRS in metres that keeps distances usable
    (Web Mercator is excluded: it inflates distances away from the equator)."""
    try:
        if crs.isGeographic():
            return False
        if crs.authid() in ("EPSG:3857", "EPSG:900913"):
            return False
        if crs.projectionAcronym().lower() == "merc":
            return False
        return crs.mapUnits() == _meters_unit()
    except Exception:
        return False


def metric_crs_for(layer):
    """CRS in metres used for the analysis. A metric projected layer CRS is used
    as is; anything else (geographic, feet, Web Mercator...) is analysed in a
    local transverse Mercator centred on the data, so tolerances are metres."""
    crs = layer.crs()
    if _is_metric_projected(crs):
        return crs
    try:
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        c = QgsCoordinateTransform(crs, wgs, QgsProject.instance()).transform(
            layer.extent().center())
        proj = ("+proj=tmerc +lat_0=%.8f +lon_0=%.8f +k=1 +x_0=0 +y_0=0 "
                "+datum=WGS84 +units=m +no_defs" % (c.y(), c.x()))
        try:
            local = QgsCoordinateReferenceSystem.fromProj(proj)
        except AttributeError:
            local = QgsCoordinateReferenceSystem()
            local.createFromProj4(proj)
        if local.isValid():
            return local
        zone = max(1, min(60, int((c.x() + 180) // 6) + 1))
        epsg = (32600 if c.y() >= 0 else 32700) + zone
        return QgsCoordinateReferenceSystem("EPSG:%d" % epsg)
    except Exception:
        return crs


def meters_to_layer_units(layer, meters):
    """Convert a distance in metres to the layer CRS units."""
    crs = layer.crs()
    try:
        if crs.isGeographic():
            return meters / 111320.0
        return meters * QgsUnitTypes.fromUnitToUnitFactor(_meters_unit(), crs.mapUnits())
    except Exception:
        return meters


def _load_geoms(layer, selected_only, xf, prog=None, lo=0, hi=100, extent_out=None,
                rect=None):
    if rect is not None:        # only the features around `rect` (layer CRS)
        feats = layer.getFeatures(QgsFeatureRequest().setFilterRect(rect))
        total = 1
    else:
        feats = layer.getSelectedFeatures() if selected_only else layer.getFeatures()
        total = layer.selectedFeatureCount() if selected_only else layer.featureCount()
    out = {}
    for i, f in enumerate(feats):
        if prog is not None and i % 2000 == 0:
            if not prog(lo + (hi - lo) * i / float(max(total, 1)), "Reading features…"):
                raise Cancelled()
        g = f.geometry()
        if not _ok(g):
            continue
        if extent_out is not None:      # extent of the features in the layer CRS
            bb = g.boundingBox()
            if extent_out[0] is None:
                extent_out[0] = QgsRectangle(bb)
            else:
                extent_out[0].combineExtentWith(bb)
        g = QgsGeometry(g)
        try:
            ag = g.constGet()
            if ag is not None and ag.hasCurvedSegments():
                g.convertToStraightSegment()
            g.get().dropZValue()
            g.get().dropMValue()
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        if xf is not None:
            g.transform(xf)
        out[f.id()] = g
    return out


def _chunked_union(geoms, prog, lo=20, hi=38, text="Merging geometries…"):
    """unaryUnion in spatially coherent chunks: shorter native calls, so
    progress/cancel stay responsive and the UI thread is blocked less."""
    geoms = [g for g in geoms if _ok(g)]
    if not geoms:
        return None
    if len(geoms) <= 64:
        return QgsGeometry.unaryUnion(geoms)
    geoms.sort(key=lambda g: g.boundingBox().center().x())
    chunks = [geoms[i:i + 500] for i in range(0, len(geoms), 500)]
    total = len(chunks) + max(1, len(chunks) // 7) + 1
    done, cur = 0, []
    for ch in chunks:
        if not prog(lo + (hi - lo) * done / float(total), text):
            raise Cancelled()
        u = QgsGeometry.unaryUnion(ch)
        if _ok(u):
            cur.append(u)
        done += 1
    while len(cur) > 1:
        nxt = []
        for i in range(0, len(cur), 8):
            if not prog(lo + (hi - lo) * min(done, total) / float(total), text):
                raise Cancelled()
            u = QgsGeometry.unaryUnion(cur[i:i + 8])
            if _ok(u):
                nxt.append(u)
            done += 1
        cur = nxt
    return cur[0] if cur else None


def _near_any(p, pts, tol):
    return any(p.distance(q) <= tol for q in pts)


def _rep_point(g):
    """Representative point of an error geometry (used to match exceptions)."""
    try:
        if _gtype(g) == POINT:
            return g.asMultiPoint()[0] if g.isMultipart() else g.asPoint()
        rp = g.pointOnSurface()
        if not _ok(rp):
            rp = g.centroid()
        return rp.asPoint()
    except Exception:
        c = g.boundingBox().center()
        return QgsPointXY(c.x(), c.y())


def _at_vertex(g, p, tol):
    try:
        res = g.closestVertex(p)
        d2 = res[-1]
        return d2 >= 0 and math.sqrt(d2) <= tol
    except Exception:
        return False


# ---------------------------------------------------------------- polygon
def _miter_buffer(g, d):
    """Buffer with mitre joins (so a closing keeps right-angle corners exact)."""
    try:
        return g.buffer(d, 4, Qgis.EndCapStyle.Round, Qgis.JoinStyle.Miter, 5.0)
    except (AttributeError, TypeError):
        return g.buffer(d, 4, QgsGeometry.EndCapStyle.CapRound, QgsGeometry.JoinStyle.JoinStyleMiter, 5.0)


def find_open_gaps_hull(union, margin, tol, min_area):
    """Open (outer) gaps with the convex-hull method:
    expanded hull = buffer(convexHull(union), margin);
    gap = expanded hull - union. Pieces touching the hull outline are 'open'
    (pieces that do not are enclosed holes, reported by the hole search).
    The edge line is simply the inner rings of that piece (= outline of the
    polygon blocks); its outer ring is the hull outline and is dropped.
    No tolerance buffers, no per-polygon work: a handful of GEOS calls."""
    out = []
    hull = union.convexHull()
    if not _ok(hull):
        return out
    expanded = _polys_only(hull.buffer(margin, 8))
    if not _ok(expanded):
        return out
    hull_bnd = expanded.convertToType(LINE, True)
    if not _ok(hull_bnd):
        return out
    gap = _polys_only(expanded.difference(union))
    eng = None
    try:                        # prepared outline: fast test against huge pieces
        eng = QgsGeometry.createGeometryEngine(hull_bnd.constGet())
        eng.prepareGeometry()
    except Exception:
        eng = None
    for part in _parts(gap):
        if not _is_kind(part, POLY) or not _is_real_poly(part, tol, min_area):
            continue
        try:
            touches = (eng.intersects(part.constGet()) if eng is not None
                       else part.distance(hull_bnd) <= max(tol, 1e-9))
        except Exception:
            touches = part.distance(hull_bnd) <= max(tol, 1e-9)
        if not touches:
            continue            # enclosed piece: already reported as a hole
        rings = [r for r in part.asPolygon()[1:] if len(r) >= 2]
        edge = QgsGeometry.fromMultiPolylineXY(rings) if rings else None
        out.append({"geom": part, "kind": "open", "edge": edge, "hull": True})
    return out


def find_gaps(union, aoi, tol, min_area, open_w=0.0, hull_margin=0.0):
    """Gaps between polygons -> [{'geom': polygon, 'kind': 'enclosed' | 'open'}].

    enclosed : a void completely surrounded by polygons (a hole of the union)
    open     : a void that reaches the outside
    - with an AOI: AOI minus the union; a piece touching the AOI boundary is
      'open', any other piece is 'enclosed';
    - without: the holes of the union are 'enclosed'; with open_w > 0, strips
      narrower than open_w that are not holes (found with a morphological
      closing of the union) are 'open'."""
    out = []
    if aoi is not None:
        bnd = aoi.convertToType(LINE, True)
        gap = _polys_only(aoi.difference(union))
        for part in _parts(gap):
            if _is_kind(part, POLY) and _is_real_poly(part, tol, min_area):
                touches = _ok(bnd) and part.distance(bnd) <= max(tol, 1e-9)
                out.append({"geom": part, "kind": "open" if touches else "enclosed"})
        return out

    holes = []
    for poly in _parts(union):
        if not _is_kind(poly, POLY):
            continue
        for ring in poly.asPolygon()[1:]:
            holes.append(QgsGeometry.fromPolygonXY([ring]))
    for h in holes:
        if _is_real_poly(h, tol, min_area):
            out.append({"geom": h, "kind": "enclosed"})

    if hull_margin > 2 * tol:
        out.extend(find_open_gaps_hull(union, hull_margin, tol, min_area))
        return out

    if open_w > 2 * tol:
        r = open_w / 2.0
        closed = _miter_buffer(_miter_buffer(union, r), -r)
        if _ok(closed):
            hole_idx = QgsSpatialIndex()
            for i, h in enumerate(holes):
                f = QgsFeature(i)
                f.setGeometry(h)
                hole_idx.addFeature(f)
            rem = _polys_only(closed.difference(union))
            for p in _parts(rem):
                if not _is_kind(p, POLY):
                    continue
                pt = p.pointOnSurface()
                if _ok(pt) and any(holes[i].contains(pt)
                                   for i in hole_idx.intersects(pt.boundingBox())):
                    continue    # inside an enclosed gap: already reported as such
                if _is_real_poly(p, tol, min_area):
                    out.append({"geom": p, "kind": "open"})
    return out


def _clip(g, rect):
    try:
        return g.clipped(rect)
    except Exception:
        return g.intersection(QgsGeometry.fromRect(rect))


class _GapEdges:
    """For a gap polygon: the part of its outline that runs along the boundaries
    of the neighbouring polygons (the 'edge line' ArcGIS reports), plus the FIDs
    of those polygons. The artificial parts of the outline (AOI / closing
    bridge) are not included."""

    def __init__(self, geoms, tol, union=None, aoi=None):
        self.geoms = geoms
        self.tol = max(tol, 0.001) * 2.0
        # Polygon sides that lie ON the AOI boundary. The gap polygon (AOI minus
        # union) has no outline there (zero width), so these sides were never
        # found by the ring-based search below -> incomplete red lines.
        self.aoi_lines = self._aoi_coincident(union, aoi)
        # Complete outline: exterior ring of every union part (a connected block of
        # polygons). An open gap is reported with the WHOLE exterior outline of the
        # blocks it touches, not only the stretches that face the gap itself.
        self.ext_idx = QgsSpatialIndex()
        self.ext_rings = []
        if union is not None:
            try:
                for poly in _parts(union):
                    if not _is_kind(poly, POLY):
                        continue
                    ring = poly.asPolygon()[0]
                    if len(ring) < 3:
                        continue
                    pg = QgsGeometry.fromPolylineXY(ring)
                    i = len(self.ext_rings)
                    self.ext_rings.append((poly, pg))
                    f = QgsFeature(i)
                    f.setGeometry(poly)
                    self.ext_idx.addFeature(f)
            except Exception:
                self.ext_rings = []

        self.idx = QgsSpatialIndex()
        for fid, g in geoms.items():
            f = QgsFeature(fid)
            f.setGeometry(g)
            self.idx.addFeature(f)
        self.cache = {}
        self._blk = {}

    def _block_of(self, fid):
        """Index of the union part (block) that contains polygon `fid`, cached.
        One cheap point-to-polygon distance per FID, instead of a
        polygon-to-polygon distance (gap vs the whole block) per gap."""
        if fid in self._blk:
            return self._blk[fid]
        res = None
        try:
            p = self.geoms[fid].vertexAt(0)
            x, y = p.x(), p.y()
            pt = QgsGeometry.fromPointXY(QgsPointXY(x, y))
            rect = QgsRectangle(x - self.tol, y - self.tol, x + self.tol, y + self.tol)
            for i in self.ext_idx.intersects(rect):
                if self.ext_rings[i][0].distance(pt) <= self.tol:
                    res = i
                    break
        except Exception:
            res = None
        self._blk[fid] = res
        return res

    def _exterior_for(self, fids, used_blocks=None):
        """Exterior outlines of the blocks that the given FIDs belong to
        (blocks already handed to an earlier gap are skipped)."""
        out = []
        if not self.ext_rings:
            return out
        seen = set()
        for fid in fids:
            i = self._block_of(fid)
            if i is None or i in seen:
                continue
            seen.add(i)
            if used_blocks is not None:
                if i in used_blocks:
                    continue
                used_blocks.add(i)
            out.append((i, QgsGeometry(self.ext_rings[i][1])))
        return out

    def _aoi_coincident(self, union, aoi):
        """Outer/inner boundary lines of the union that run along the AOI boundary,
        merged into maximal chains."""
        if union is None or aoi is None:
            return []
        try:
            ubnd = union.convertToType(LINE, True)
            abnd = aoi.convertToType(LINE, True)
            if not _ok(ubnd) or not _ok(abnd):
                return []
            near = ubnd.intersection(abnd.buffer(self.tol, 2))
            if not _ok(near):
                return []
            lines = [p for p in _parts(near) if _is_kind(p, LINE)]
            if not lines:
                return []
            merged = QgsGeometry.unaryUnion(lines).mergeLines()
            if not _ok(merged):
                merged = QgsGeometry.unaryUnion(lines)
            return [p for p in _parts(merged)
                    if _is_kind(p, LINE) and p.length() > self.tol]
        except Exception:
            return []

    def _add_aoi_sides(self, lines, used=None):
        """Add the AOI-coincident chains that connect (touch) the edge lines found
        so far; repeat until nothing new attaches (chains can touch each other at
        corners). `used` (set of chain indexes) makes every chain go to ONE gap only.
        The 'front' (buffer of the lines) is built once, tested with a prepared
        geometry and then only extended with what was added."""
        if not self.aoi_lines or not lines:
            return lines
        pending = [(i, p) for i, p in enumerate(self.aoi_lines)
                   if used is None or i not in used]
        if not pending:
            return lines
        front = QgsGeometry.unaryUnion(lines).buffer(self.tol, 2)
        grew = True
        while grew and pending:
            grew = False
            if not _ok(front):
                break
            fbox = front.boundingBox()
            fbox.grow(self.tol * 2)
            eng = None
            try:
                eng = QgsGeometry.createGeometryEngine(front.constGet())
                eng.prepareGeometry()
            except Exception:
                eng = None
            rest, added = [], []
            for i, p in pending:
                if not fbox.intersects(p.boundingBox()):
                    rest.append((i, p))
                    continue
                try:
                    if eng is not None:
                        near = eng.intersects(p.buffer(self.tol, 2).constGet())
                    else:
                        near = p.distance(front) <= self.tol
                except Exception:
                    near = p.distance(front) <= self.tol
                if near:
                    lines.append(p)
                    added.append(p)
                    if used is not None:
                        used.add(i)
                    grew = True
                else:
                    rest.append((i, p))
            pending = rest
            if added:
                extra = QgsGeometry.unaryUnion(added).buffer(self.tol, 2)
                if _ok(extra):
                    comb = front.combine(extra)
                    if _ok(comb):
                        front = comb
        return lines

    def _boundary(self, fid):
        if fid not in self.cache:
            b = self.geoms[fid].convertToType(LINE, True)
            self.cache[fid] = b if _ok(b) else None
        return self.cache[fid]

    @staticmethod
    def _ring_pieces(ring, n=32):
        """Split the gap outline into short pieces (n vertices, shared end
        vertex). Every geometry operation below then only sees a LOCAL piece
        of the outline, so the cost grows with the outline length instead of
        (outline length x number of polygons inside its bounding box)."""
        out = []
        for part in _parts(ring):
            if not _is_kind(part, LINE):
                continue
            pts = part.asPolyline()
            if len(pts) < 2:
                continue
            for s in range(0, len(pts) - 1, n - 1):
                seg = pts[s:s + n]
                if len(seg) < 2:
                    break
                out.append(QgsGeometry.fromPolylineXY(seg))
        return out

    def for_gap(self, gap, kind="open", used_blocks=None, used_aoi=None):
        """-> (edge MultiLineString or None, sorted list of FIDs).

        The edge is the stretch of polygon boundary facing the gap, plus (open
        gaps) the whole exterior outline of the blocks it touches. used_blocks /
        used_aoi remember which outlines were already given to an earlier gap, so
        every outline is stored ONCE; later gaps keep only their own facing edges."""
        ring = gap.convertToType(LINE, True)
        if not _ok(ring):
            return None, []
        tol = self.tol
        lines, flen = [], {}
        for pg in self._ring_pieces(ring):
            rect = pg.boundingBox()
            rect.grow(tol * 2)
            for fid in self.idx.intersects(rect):
                gb = self._boundary(fid)
                if gb is None:
                    continue
                local = _clip(gb, rect)
                if not _ok(local):
                    continue
                seg = pg.intersection(local.buffer(tol, 2))
                if not _ok(seg):
                    continue
                for p in _parts(seg):
                    if _is_kind(p, LINE):
                        lines.append(p)
                        flen[fid] = flen.get(fid, 0.0) + p.length()
        fids = sorted(f for f, ln in flen.items() if ln > tol)
        if kind == "open" and fids:
            for i, outline in self._exterior_for(fids, used_blocks):
                lines.append(outline)
        if not lines:
            return None, []
        lines = self._add_aoi_sides(lines, used_aoi)
        edge = QgsGeometry.unaryUnion(lines)
        merged = edge.mergeLines()
        if _ok(merged):
            edge = merged
        parts = [p for p in _parts(edge) if _is_kind(p, LINE) and p.length() > tol]
        if not parts:
            return None, fids
        edge = QgsGeometry.collectGeometry(parts)
        if not edge.isMultipart():
            edge.convertToMultiType()
        return edge, fids


def find_poly_overlaps(geoms, tol, min_area, prog):
    idx = QgsSpatialIndex()
    for fid, g in geoms.items():
        f = QgsFeature(fid)
        f.setGeometry(g)
        idx.addFeature(f)
    res = []
    n = len(geoms)
    for i, (fid, g) in enumerate(geoms.items()):
        if i % 50 == 0 and not prog(40 + int(50.0 * i / max(n, 1)), "Checking overlaps…"):
            raise Cancelled()
        for other in idx.intersects(g.boundingBox()):
            if other <= fid:
                continue
            inter = _polys_only(g.intersection(geoms[other]))
            for part in _parts(inter):
                if _is_kind(part, POLY) and _is_real_poly(part, tol, min_area):
                    res.append((fid, other, part))
    return res


# ---------------------------------------------------------------- line
def _line_parts(geoms):
    """[(fid, linestring_geom, start, end)] for each line part."""
    parts = []
    for fid, g in geoms.items():
        pls = g.asMultiPolyline() if g.isMultipart() else [g.asPolyline()]
        for pl in pls:
            if len(pl) < 2:
                continue
            parts.append((fid, QgsGeometry.fromPolylineXY(pl), pl[0], pl[-1]))
    return parts


def _parts_index(parts):
    idx = QgsSpatialIndex()
    for i, (fid, pg, s, e) in enumerate(parts):
        f = QgsFeature(i)
        f.setGeometry(pg)
        idx.addFeature(f)
    return idx


def find_dangles(parts, aoi_boundary, tol, t_ok, prog):
    """Must Not Have Dangles."""
    idx = _parts_index(parts)
    out = []
    r = max(tol, 1e-6)
    n = len(parts)
    for i, (fid, pg, s, e) in enumerate(parts):
        if i % 100 == 0 and not prog(30 + int(20.0 * i / max(n, 1)), "Checking dangles…"):
            raise Cancelled()
        if s.distance(e) <= tol:      # closed ring has no free end
            continue
        for pt in (s, e):
            ptg = QgsGeometry.fromPointXY(pt)
            if aoi_boundary is not None and aoi_boundary.distance(ptg) <= tol:
                continue              # ends on the AOI boundary: not a dangle
            rect = QgsRectangle(pt.x() - r, pt.y() - r, pt.x() + r, pt.y() + r)
            connected = False
            for j in idx.intersects(rect):
                if j == i:
                    continue
                _, pgj, sj, ej = parts[j]
                if t_ok:
                    if pgj.distance(ptg) <= tol:
                        connected = True
                        break
                elif pt.distance(sj) <= tol or pt.distance(ej) <= tol:
                    connected = True
                    break
            if not connected:
                out.append((fid, ptg))
    return out


def find_pseudo_nodes(parts, tol, prog):
    """Must Not Have Pseudo Nodes: a point where exactly 2 line ends meet
    (including a ring whose ends meet each other) with no third line touching."""
    ends = []
    for i, (fid, pg, s, e) in enumerate(parts):
        ends.append((i, s))
        ends.append((i, e))
    cell = max(tol, 1e-6)

    def key(p):
        return (int(p.x() // cell), int(p.y() // cell))

    grid = {}
    for k, (pi, p) in enumerate(ends):
        grid.setdefault(key(p), []).append(k)
    idx = _parts_index(parts)
    seen, out = set(), []
    r = max(tol, 1e-6)
    n = len(ends)
    for k, (pi, p) in enumerate(ends):
        if k % 200 == 0 and not prog(50 + int(15.0 * k / max(n, 1)), "Checking pseudo nodes…"):
            raise Cancelled()
        if k in seen:
            continue
        cluster, stack = [k], [k]
        seen.add(k)
        while stack:
            a = stack.pop()
            pa = ends[a][1]
            cx, cy = key(pa)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for b in grid.get((cx + dx, cy + dy), []):
                        if b in seen:
                            continue
                        if pa.distance(ends[b][1]) <= tol:
                            seen.add(b)
                            cluster.append(b)
                            stack.append(b)
        if len(cluster) != 2:
            continue
        members = {ends[c][0] for c in cluster}
        pg_pt = QgsGeometry.fromPointXY(p)
        rect = QgsRectangle(p.x() - r, p.y() - r, p.x() + r, p.y() + r)
        touched = False
        for j in idx.intersects(rect):
            if j in members:
                continue
            if parts[j][1].distance(pg_pt) <= tol:
                touched = True
                break
        if not touched:
            out.append((parts[pi][0], pg_pt))
    return out


def find_self_issues(parts, tol, min_len, do_int, do_ov, prog):
    """Must Not Self-Intersect (points) and Must Not Self-Overlap (lines).
    Compares the segments within a single line."""
    ints, ovs, seen = [], [], set()
    n_parts = len(parts)
    for pi, (fid, pg, s, e) in enumerate(parts):
        if pi % 50 == 0 and not prog(65 + int(10.0 * pi / max(n_parts, 1)), "Checking self-intersect/self-overlap…"):
            raise Cancelled()
        pl = pg.asPolyline()
        n = len(pl) - 1
        if n < 2:
            continue
        closed = s.distance(e) <= tol
        segs = [QgsGeometry.fromPolylineXY([pl[k], pl[k + 1]]) for k in range(n)]
        idx = None
        if n > 12:
            idx = QgsSpatialIndex()
            for k, sg in enumerate(segs):
                f = QgsFeature(k)
                f.setGeometry(sg)
                idx.addFeature(f)
        for i, sg in enumerate(segs):
            cands = (range(i + 1, n) if idx is None
                     else idx.intersects(sg.boundingBox()))
            for j in cands:
                if j <= i:
                    continue
                inter = sg.intersection(segs[j])
                for part in _parts(inter):
                    if not _ok(part):
                        continue
                    k = _gtype(part)
                    if k == LINE:
                        if do_ov and part.length() >= min_len:
                            ovs.append((fid, part))
                    elif k == POINT and do_int:
                        p = part.asPoint()
                        if j == i + 1 and p.distance(pl[i + 1]) <= tol:
                            continue          # ordinary shared vertex
                        if closed and i == 0 and j == n - 1 and p.distance(s) <= tol:
                            continue          # closed ring
                        key = (pi, round(p.x(), 3), round(p.y(), 3))
                        if key in seen:
                            continue
                        seen.add(key)
                        ints.append((fid, part))
    return ints, ovs


def find_line_intersections(geoms, ends, tol, min_len, t_ok, do_int, do_ov, prog):
    """Must Not Intersect (points) and Must Not Overlap (lines) between features.
    Touching is only allowed end-to-end (and at T-junctions when t_ok)."""
    idx = QgsSpatialIndex()
    for fid, g in geoms.items():
        f = QgsFeature(fid)
        f.setGeometry(g)
        idx.addFeature(f)
    out = []
    n = len(geoms)
    for i, (fid, g) in enumerate(geoms.items()):
        if i % 50 == 0 and not prog(75 + int(20.0 * i / max(n, 1)), "Checking intersect/overlap between lines…"):
            raise Cancelled()
        for other in idx.intersects(g.boundingBox()):
            if other <= fid:
                continue
            inter = g.intersection(geoms[other])
            for part in _parts(inter):
                if not _ok(part):
                    continue
                k = _gtype(part)
                if k == POINT and do_int:
                    p = part.asPoint()
                    a_end = _near_any(p, ends[fid], tol)
                    b_end = _near_any(p, ends[other], tol)
                    if a_end and b_end:
                        continue
                    if t_ok and (a_end or b_end):
                        continue
                    out.append(("intersect", fid, other, 0.0, "", part))
                elif k == LINE and do_ov:
                    L = part.length()
                    if L >= min_len:
                        out.append(("line_overlap", fid, other, L, "m", part))
    return out


# ---------------------------------------------------------------- point
def find_duplicate_points(geoms, tol, prog):
    pts = []
    for fid, g in geoms.items():
        for p in (g.asMultiPoint() if g.isMultipart() else [g.asPoint()]):
            pts.append((fid, p))
    cell = max(tol, 1e-6)
    grid = {}
    for i, (fid, p) in enumerate(pts):
        grid.setdefault((int(p.x() // cell), int(p.y() // cell)), []).append(i)
    out = []
    n = len(pts)
    for i, (fid, p) in enumerate(pts):
        if i % 500 == 0 and not prog(30 + int(60.0 * i / max(n, 1)), "Checking disjoint points…"):
            raise Cancelled()
        cx, cy = int(p.x() // cell), int(p.y() // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((cx + dx, cy + dy), []):
                    if j <= i:
                        continue
                    if p.distance(pts[j][1]) <= tol:
                        out.append((fid, pts[j][0], QgsGeometry.fromPointXY(p)))
    return out


def find_points_outside(geoms, aoi, tol, prog):
    eng = QgsGeometry.createGeometryEngine(aoi.constGet())
    eng.prepareGeometry()
    out = []
    n = len(geoms)
    for i, (fid, g) in enumerate(geoms.items()):
        if i % 500 == 0 and not prog(30 + int(60.0 * i / max(n, 1)), "Checking points outside AOI…"):
            raise Cancelled()
        for p in (g.asMultiPoint() if g.isMultipart() else [g.asPoint()]):
            pg = QgsGeometry.fromPointXY(p)
            if eng.intersects(pg.constGet()):
                continue
            if aoi.distance(pg) > tol:
                out.append((fid, pg))
    return out


# ---------------------------------------------------------------- driver
def prepare_job(layer, aoi_layer=None, tol=0.001, min_area=0.0, min_len=0.001,
                opts=None, selected_only=False, progress=None, open_gap_width=0.0,
                extent_aoi=False, hull_margin=0.0, rect=None):
    """Main-thread part: read the layer(s) into plain geometries so the heavy
    part can run in a background thread without touching QGIS layers."""
    prog = progress or (lambda p, t: True)
    kind_name = layer_kind(layer)
    if kind_name is None:
        raise RuntimeError("Layer has no point/line/polygon geometry")
    project = QgsProject.instance()
    mcrs = metric_crs_for(layer)
    to_m = back = None
    if mcrs != layer.crs():
        to_m = QgsCoordinateTransform(layer.crs(), mcrs, project)
        back = QgsCoordinateTransform(mcrs, layer.crs(), project)
    ext = [None]
    raw = _load_geoms(layer, selected_only, to_m, prog, 0, 100, extent_out=ext,
                      rect=rect)
    aoi_geoms = None
    if aoi_layer is None and extent_aoi and kind_name == "poly" and ext[0] is not None:
        # no AOI layer: use the rectangle spanned by the features (layer CRS)
        rect = QgsGeometry.fromRect(ext[0])
        if to_m is not None:
            rect.transform(to_m)
        aoi_geoms = [rect]
    if aoi_layer is not None:
        xf = None
        if aoi_layer.crs() != mcrs:
            xf = QgsCoordinateTransform(aoi_layer.crs(), mcrs, project)
        aoi_geoms = [g for g in _load_geoms(aoi_layer, False, xf).values()
                     if _is_kind(g, POLY)]
    return dict(kind_name=kind_name, raw=raw, aoi_geoms=aoi_geoms, back=back,
                tol=tol, min_area=min_area, min_len=min_len,
                open_w=open_gap_width, hull_margin=hull_margin, opts=dict(opts or {}))


def compute(job, progress=None):
    """Heavy part (safe to run in a worker thread): returns the error list."""
    opts = job["opts"]
    tol, min_area, min_len = job["tol"], job["min_area"], job["min_len"]
    kind = {"poly": POLY, "line": LINE, "point": POINT}[job["kind_name"]]
    back, raw = job["back"], job["raw"]
    prog = progress or (lambda p, t: True)

    def o(key, default=True):
        return bool(opts.get(key, default))

    def to_layer_crs(g):
        g = QgsGeometry(g)
        if back is not None:
            g.transform(back)
        return g

    errors = []

    def add(etype, a, b, size, unit, note, geom, extra=None):
        g = to_layer_crs(geom)
        pt = _rep_point(g)
        e = dict(type=etype, a=a, b=b, size=size, unit=unit,
                 note=note, geom=g, x=pt.x(), y=pt.y())
        for k, v in (extra or {}).items():
            e[k] = to_layer_crs(v) if isinstance(v, QgsGeometry) else v
        errors.append(e)

    if not raw:
        return errors

    aoi_cache = []

    def load_aoi():
        if not aoi_cache:
            ag = job["aoi_geoms"]
            aoi_cache.append(_chunked_union(ag, prog, 30, 33) if ag else None)
        return aoi_cache[0]

    # --- cek generik: multipart + invalid
    geoms = {}
    for fid, g in raw.items():
        mp_key = "l_single" if kind == LINE else "x_multipart"
        if o(mp_key, False) and g.isMultipart():
            n_parts = len(g.asGeometryCollection())
            if n_parts > 1:
                add("multipart", fid, None, g.area() if kind == POLY else (
                    g.length() if kind == LINE else 0.0),
                    "m2" if kind == POLY else ("m" if kind == LINE else ""),
                    "multipart (%d parts)" % n_parts, g)
        if not g.isGeosValid():
            if o("x_invalid", False):
                found = False
                try:
                    for e in g.validateGeometry():
                        add("invalid", fid, None, 0.0, "", e.what(),
                            QgsGeometry.fromPointXY(e.where()))
                        found = True
                except Exception:
                    _log.debug("Ignored error", exc_info=True)
                if not found:
                    add("invalid", fid, None, 0.0, "", "invalid geometry",
                        g.centroid())
            if kind == POLY:
                g = _polys_only(g.makeValid())
                if g is None:
                    continue
            else:
                continue
        if _is_kind(g, kind):
            geoms[fid] = g
    if not prog(20, "Preparing…"):
        raise Cancelled()

    # --- POLIGON
    if kind == POLY:
        if o("gaps"):
            t0 = time.perf_counter()
            union = _chunked_union(list(geoms.values()), prog, 20, 36)
            aoi = load_aoi()
            t_union = time.perf_counter() - t0
            if not prog(37, "Checking gaps…"):
                raise Cancelled()
            if union is not None:
                t0 = time.perf_counter()
                gaps = find_gaps(union, aoi, tol, min_area, job.get("open_w", 0.0),
                                 job.get("hull_margin", 0.0))
                t_gaps = time.perf_counter() - t0
                t0 = time.perf_counter()
                edges = (_GapEdges(geoms, tol, union, aoi)
                         if any(g_.get("edge") is None for g_ in gaps) else None)
                t_init = time.perf_counter() - t0
                # The biggest gaps are handled first and take each shared outline
                # (block outline, AOI chain) ONCE; the others keep only the edges
                # that face them. Result: no outline is copied once per gap.
                order = sorted(range(len(gaps)), key=lambda k: -gaps[k]["geom"].area())
                used_blocks, used_aoi = set(), set()
                info = {}
                t0 = time.perf_counter()
                last = 0.0
                for n, i in enumerate(order):
                    now = time.perf_counter()
                    if now - last > 0.2:
                        last = now
                        if not prog(37 + int(3.0 * n / len(gaps)),
                                    "Finding gap edges… %d/%d" % (n, len(gaps))):
                            raise Cancelled()
                    if gaps[i].get("edge") is not None:      # hull method: ready
                        info[i] = (gaps[i]["edge"], [])
                        continue
                    try:
                        info[i] = edges.for_gap(gaps[i]["geom"], gaps[i]["kind"],
                                                used_blocks, used_aoi)
                    except Exception:
                        import traceback
                        try:
                            from qgis.core import QgsMessageLog
                            QgsMessageLog.logMessage(traceback.format_exc(),
                                                     "Topokeun - Topology Checker")
                        except Exception:
                            _log.debug("Ignored error", exc_info=True)
                        info[i] = (None, [])
                try:
                    from qgis.core import QgsMessageLog
                    QgsMessageLog.logMessage(
                        "gap timing: union %.2fs | find_gaps %.2fs (%d gaps) | "
                        "edge index %.2fs | gap edges %.2fs | open=%d enclosed=%d | "
                        "gaps without edge line: %d"
                        % (t_union, t_gaps, len(gaps), t_init,
                           time.perf_counter() - t0,
                           sum(1 for g_ in gaps if g_["kind"] == "open"),
                           sum(1 for g_ in gaps if g_["kind"] != "open"),
                           sum(1 for v in info.values() if v[0] is None)),
                        "Topokeun - Topology Checker")
                except Exception:
                    _log.debug("Ignored error", exc_info=True)
                for i, gd in enumerate(gaps):
                    gp, kind = gd["geom"], gd["kind"]
                    edge, faces = info[i]
                    what = (("open gap: outside area (convex hull + %g m margin)"
                             % job.get("hull_margin", 0.0)) if gd.get("hull") else
                            "open gap (reaches the outside)" if kind == "open"
                            else "enclosed gap (surrounded by polygons)")
                    if faces:
                        what += "; edges of FID " + ", ".join(str(f) for f in faces[:6])
                        if len(faces) > 6:
                            what += ", ..."
                    add("gap", None, None, gp.area(), "m2", what, gp,
                        extra={"kind": kind, "edge": edge, "faces": faces,
                                "hull": bool(gd.get("hull"))})
        if o("overlaps"):
            for a, b, gp in find_poly_overlaps(geoms, tol, min_area, prog):
                add("overlap", a, b, gp.area(), "m2", "overlapping polygons", gp)

    # --- GARIS
    elif kind == LINE:
        parts = _line_parts(geoms)
        ends = {}
        for fid, pg, s_, e_ in parts:
            ends.setdefault(fid, []).extend([s_, e_])
        if o("l_dangles"):
            aoi = load_aoi()
            bnd = None
            if aoi is not None:
                bnd = aoi.convertToType(LINE, True)
                if not _ok(bnd):
                    bnd = None
            for fid, pt in find_dangles(parts, bnd, tol, o("t_ok"), prog):
                add("dangle", fid, None, 0.0, "", "dangling line end", pt)
        if o("l_pseudo"):
            for fid, pt in find_pseudo_nodes(parts, tol, prog):
                add("pseudo_node", fid, None, 0.0, "",
                    "pseudo node: only 2 line ends meet here", pt)
        if o("l_self_int") or o("l_self_ov"):
            ints, ovs = find_self_issues(parts, tol, min_len,
                                         o("l_self_int"), o("l_self_ov"), prog)
            for fid, pt in ints:
                add("self_intersect", fid, None, 0.0, "",
                    "line crosses/touches itself", pt)
            for fid, ln in ovs:
                add("self_overlap", fid, None, ln.length(), "m",
                    "line overlaps itself", ln)
        if o("l_intersect") or o("l_overlap"):
            for etype, a_, b_, size, unit, g in find_line_intersections(
                    geoms, ends, tol, min_len, o("t_ok"),
                    o("l_intersect"), o("l_overlap") or o("l_intersect"), prog):
                note = ("lines intersect/touch (not end-to-end)"
                        if etype == "intersect" else "overlapping line segments")
                add(etype, a_, b_, size, unit, note, g)

    # --- TITIK
    else:
        if o("duplicates"):
            for a, b, pt in find_duplicate_points(geoms, tol, prog):
                add("duplicate", a, b, 0.0, "", "coincident points (not disjoint)", pt)
        if o("x_outside_aoi", False):
            aoi = load_aoi()
            if aoi is not None:
                for fid, pt in find_points_outside(geoms, aoi, tol, prog):
                    add("outside_aoi", fid, None, 0.0, "", "point outside AOI", pt)

    prog(100, "Done")
    return errors


def run_checks(layer, aoi_layer=None, tol=0.001, min_area=0.0, min_len=0.001,
               opts=None, selected_only=False, progress=None, open_gap_width=0.0,
               extent_aoi=False, hull_margin=0.0):
    """Synchronous convenience wrapper (prepare + compute)."""
    job = prepare_job(layer, aoi_layer, tol, min_area, min_len, opts,
                      selected_only, progress, open_gap_width, extent_aoi, hull_margin)
    return compute(job, progress)


# ---------------------------------------------------------------- output
COLORS = {
    "gap": (255, 0, 0), "overlap": (0, 90, 255), "multipart": (255, 200, 0),
    "invalid": (255, 140, 0), "dangle": (220, 0, 200),
    "intersect": (255, 0, 0), "pseudo_node": (255, 120, 0),
    "self_overlap": (0, 120, 160),
    "self_intersect": (130, 0, 200), "line_overlap": (0, 90, 255),
    "duplicate": (0, 190, 200), "outside_aoi": (0, 160, 60),
    "exception": (128, 128, 128),
}
SPEC = {POLY: ("MultiPolygon", "polygon"), LINE: ("MultiLineString", "line"),
        POINT: ("Point", "point")}
BASE_FIELDS = [
    ("type", QVariant.String), ("fid_a", QVariant.LongLong),
    ("fid_b", QVariant.LongLong), ("size", QVariant.Double),
    ("unit", QVariant.String), ("note", QVariant.String),
    ("kind", QVariant.String),
    ("exception", QVariant.Int), ("reason", QVariant.String),
]


def shape_of(e, mode="polygons"):
    """Geometry used to DRAW an error. mode 'edges': an open gap is drawn as the
    edge lines along its neighbours (ArcGIS style); everything else, and every
    mode 'polygons' request, uses the error's own geometry. The error stays ONE
    object: fixes, exceptions and exports always work from e['geom']."""
    if mode == "edges" and e.get("type") == "gap" and e.get("kind") == "open" \
            and _ok(e.get("edge")):
        return e["edge"]
    return e["geom"]


def group_errors(errors, mode="polygons"):
    groups = {POLY: [], LINE: [], POINT: []}
    for e in errors:
        groups[_gtype(shape_of(e, mode))].append(e)
    return groups


def _features(vl, gt, items, extra_vals, mode="polygons"):
    names = vl.fields().names()
    feats = []
    for e in items:
        g = QgsGeometry(shape_of(e, mode))
        if gt != POINT and not g.isMultipart():
            g.convertToMultiType()
        vals = dict(type=e["type"], fid_a=e["a"], fid_b=e["b"],
                    size=round(e["size"], 6), unit=e["unit"], note=e["note"],
                    kind=e.get("kind") or "",
                    exception=1 if e.get("exception") else 0,
                    reason=e.get("exc_reason") or "")
        vals["err_id"] = e.get("_idx")   # only used by on-map result layers
        vals.update(extra_vals or {})
        f = QgsFeature(vl.fields())
        f.setGeometry(g)
        f.setAttributes([vals.get(n) for n in names])
        feats.append(f)
    return feats


def make_memory_layer(src, gt, items, name, extra_fields=(), extra_vals=None, mode="polygons"):
    gname = SPEC[gt][0]
    vl = QgsVectorLayer(gname, name, "memory")
    vl.setCrs(src.crs())
    pr = vl.dataProvider()
    pr.addAttributes([QgsField(n, t) for n, t in list(BASE_FIELDS) + list(extra_fields)])
    vl.updateFields()
    pr.addFeatures(_features(vl, gt, items, extra_vals, mode))
    vl.updateExtents()
    return vl


def _renderer(vl, gt, types):
    cats = []
    for t in sorted(types):
        r, g_, b = COLORS.get(t, (255, 0, 0))
        sym = QgsSymbol.defaultSymbol(vl.geometryType())
        if gt == POLY:
            sym.setColor(QColor(r, g_, b, 110))
            try:        # a solid, thick outline: a thin sliver polygon still shows as a line
                sl = sym.symbolLayer(0)
                sl.setStrokeColor(QColor(r, g_, b, 255))
                sl.setStrokeWidth(0.6)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        else:
            sym.setColor(QColor(r, g_, b))
            if gt == POINT:
                sym.setSize(4)
            else:
                sym.setWidth(0.9)
        cats.append(QgsRendererCategory(t, sym, t))
    other = QgsSymbol.defaultSymbol(vl.geometryType())
    other.setColor(QColor(128, 128, 128, 120))
    cats.append(QgsRendererCategory("", other, "other"))
    return QgsCategorizedSymbolRenderer(
        "if(\"exception\" = 1, 'exception', \"type\")", cats)


def _cat(e):
    return "exception" if e.get("exception") else e["type"]


def _alive(lyr):
    try:
        return QgsProject.instance().mapLayer(lyr.id()) is not None
    except RuntimeError:
        return False


def sync_layers(src, errors, existing=None, gap_view="polygons"):
    """Create/update one result layer per geometry type. Returns {gt: layer}.
    gap_view 'edges' draws open gaps as edge lines instead of polygons."""
    existing = existing or {}
    groups = group_errors(errors, gap_view)
    out = {}
    for gt in (POLY, LINE, POINT):
        items = groups[gt]
        lyr = existing.get(gt)
        if lyr is not None and _alive(lyr):
            pr = lyr.dataProvider()
            pr.deleteFeatures(lyr.allFeatureIds())
            if items:
                pr.addFeatures(_features(lyr, gt, items, None, gap_view))
            lyr.updateExtents()
            lyr.setRenderer(_renderer(lyr, gt, {_cat(e) for e in items}))
            lyr.triggerRepaint()
            out[gt] = lyr
        elif items:
            vl = make_memory_layer(
                src, gt, items, "TopoCheck %s - %s" % (src.name(), SPEC[gt][1]),
                extra_fields=[("err_id", QVariant.Int)], mode=gap_view)
            vl.setRenderer(_renderer(vl, gt, {_cat(e) for e in items}))
            QgsProject.instance().addMapLayer(vl)
            out[gt] = vl
    return out
