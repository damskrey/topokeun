# -*- coding: utf-8 -*-
"""Export topology errors to GeoPackage / Shapefile / CSV."""
import csv
import os

from qgis.core import (
    QgsFeature, QgsProject, QgsVectorFileWriter, QgsVectorLayer, QgsField,
)
from qgis.PyQt.QtCore import QVariant

from . import checker


def _enum(owner_name, name):
    owner = getattr(QgsVectorFileWriter, owner_name, None)
    if owner is not None and hasattr(owner, name):
        return getattr(owner, name)
    return getattr(QgsVectorFileWriter, name)


def write_layer(layer, path, driver, layer_name=None, first=True):
    """Write a (memory) layer. first=True overwrites the file, otherwise the
    layer is added/replaced inside an existing file (GeoPackage)."""
    opts = QgsVectorFileWriter.SaveVectorOptions()
    opts.driverName = driver
    opts.fileEncoding = "UTF-8"
    if layer_name:
        opts.layerName = layer_name
    opts.actionOnExistingFile = _enum(
        "ActionOnExistingFile",
        "CreateOrOverwriteFile" if first else "CreateOrOverwriteLayer")
    ctx = QgsProject.instance().transformContext()
    try:
        res = QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, ctx, opts)
    except AttributeError:
        res = QgsVectorFileWriter.writeAsVectorFormatV2(layer, path, ctx, opts)
    err = res[0]
    if err != _enum("WriterError", "NoError"):
        raise RuntimeError(res[1] if len(res) > 1 and res[1] else
                           "Could not write %s (code %s)" % (path, err))


def _summary_layer(errors):
    vl = QgsVectorLayer("None", "summary", "memory")
    pr = vl.dataProvider()
    pr.addAttributes([QgsField("rule", QVariant.String),
                      QgsField("errors", QVariant.Int),
                      QgsField("exceptions", QVariant.Int)])
    vl.updateFields()
    counts = {}
    for e in errors:
        c = counts.setdefault(e["type"], [0, 0])
        if e.get("exception"):
            c[1] += 1
        else:
            c[0] += 1
    feats = []
    for rule, (n, ex) in sorted(counts.items()):
        f = QgsFeature(vl.fields())
        f.setAttributes([rule, n, ex])
        feats.append(f)
    pr.addFeatures(feats)
    return vl


def export_errors(path, fmt, src, errors, include_exceptions, meta, include_edges=False):
    """fmt: 'gpkg' | 'shp' | 'csv'. meta: {'tol': metres, 'checked_at': str}.
    Returns a short status message."""
    rows = [e for e in errors if include_exceptions or not e.get("exception")]
    if not rows:
        raise RuntimeError("Nothing to export (everything is an exception - "
                           "tick 'Include exceptions' to export them).")
    extra_fields = [("src_layer", QVariant.String), ("tol_m", QVariant.Double),
                    ("checked_at", QVariant.String)]
    extra_vals = dict(src_layer=src.name(), tol_m=meta.get("tol"),
                      checked_at=meta.get("checked_at"))
    groups = checker.group_errors(rows)          # polygons: always the real gap shape
    edge_items = []
    if include_edges:
        edge_items = [dict(r, geom=r["edge"]) for r in rows
                      if r["type"] == "gap" and checker._ok(r.get("edge"))]
    names = {checker.POLY: "polygon", checker.LINE: "line",
             checker.POINT: "point"}

    if fmt == "gpkg":
        first = True
        for gt in (checker.POLY, checker.LINE, checker.POINT):
            if not groups[gt]:
                continue
            lname = "errors_" + names[gt]
            vl = checker.make_memory_layer(src, gt, groups[gt], lname,
                                           extra_fields, extra_vals)
            write_layer(vl, path, "GPKG", lname, first)
            first = False
        if edge_items:
            vl = checker.make_memory_layer(src, checker.LINE, edge_items, "gap_edges",
                                           extra_fields, extra_vals)
            write_layer(vl, path, "GPKG", "gap_edges", first)
            first = False
        write_layer(_summary_layer(errors), path, "GPKG", "summary", first)
        return "Exported %d errors to %s" % (len(rows), path)

    if fmt == "shp":
        base = os.path.splitext(path)[0]
        made = []
        for gt in (checker.POLY, checker.LINE, checker.POINT):
            if not groups[gt]:
                continue
            out = "%s_%s.shp" % (base, names[gt])
            vl = checker.make_memory_layer(src, gt, groups[gt], names[gt],
                                           extra_fields, extra_vals)
            write_layer(vl, out, "ESRI Shapefile", None, True)
            made.append(os.path.basename(out))
        if edge_items:
            out = "%s_gap_edges.shp" % base
            vl = checker.make_memory_layer(src, checker.LINE, edge_items, "gap_edges",
                                           extra_fields, extra_vals)
            write_layer(vl, out, "ESRI Shapefile", None, True)
            made.append(os.path.basename(out))
        return "Exported %d errors to %s" % (len(rows), ", ".join(made))

    if fmt == "csv":
        crs = src.crs().authid()
        cols = ["rule", "fid_a", "fid_b", "size", "unit", "note", "x", "y",
                "crs", "src_layer", "tol_m", "checked_at", "exception", "reason"]
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, delimiter=";")
            w.writerow(cols)
            for e in rows:
                w.writerow([
                    e["type"], "" if e["a"] is None else e["a"],
                    "" if e["b"] is None else e["b"], round(e["size"], 6),
                    e["unit"], e["note"], repr(e["x"]), repr(e["y"]), crs,
                    src.name(), meta.get("tol"), meta.get("checked_at"),
                    1 if e.get("exception") else 0, e.get("exc_reason") or ""])
        return "Exported %d errors to %s" % (len(rows), path)

    raise RuntimeError("Unknown export format: %s" % fmt)
