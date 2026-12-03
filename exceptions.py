# -*- coding: utf-8 -*-
"""Persistent topology exceptions, one GeoPackage table per checked layer.

File: <project>_topology_exceptions.gpkg (next to the .qgz); table:
exceptions_<layer name>. Exceptions of one layer are never mixed with another.
"""
import datetime
import math
import os
import re
import uuid

from qgis.core import (
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsFeature, QgsFeatureRequest, QgsField, QgsGeometry, QgsPointXY,
    QgsProject, QgsVectorLayer, NULL,
)
from qgis.PyQt.QtCore import QVariant

from . import checker, exporter
import logging

_log = logging.getLogger(__name__)

LEGACY = "exceptions"      # single shared table used by v0.4.0
FIELDS = [
    ("src_layer", QVariant.String), ("rule", QVariant.String),
    ("fid_a", QVariant.LongLong), ("fid_b", QVariant.LongLong),
    ("x", QVariant.Double), ("y", QVariant.Double), ("crs", QVariant.String),
    ("reason", QVariant.String), ("marked_at", QVariant.String),
    ("restored", QVariant.Int), ("restored_at", QVariant.String),
    ("batch", QVariant.String), ("session", QVariant.String),
    ("layer_id", QVariant.String),
]


def table_name(layer_name):
    safe = re.sub(r"[^0-9A-Za-z_]+", "_", layer_name or "").strip("_")[:50] or "layer"
    return "exceptions_" + safe


def _nz(v):
    if v is None or (isinstance(v, QVariant) and v.isNull()) or v == NULL:
        return None
    return v


def _g(f, name):
    """Attribute by name; None when the field does not exist (old tables)."""
    try:
        return _nz(f[name])
    except (KeyError, IndexError):
        return None


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def default_path():
    fn = QgsProject.instance().fileName()
    if fn and os.path.isabs(fn) and os.path.isdir(os.path.dirname(fn)):
        return os.path.splitext(fn)[0] + "_topology_exceptions.gpkg"
    d = os.path.join(QgsApplication.qgisSettingsDirPath(), "topokeun")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "exceptions.gpkg")


class ExceptionStore:
    def __init__(self):
        self.path = default_path()
        self.src_name = ""
        self.table = None
        self.items = []
        # A "session" lasts until QGIS is restarted / the plugin is reloaded.
        # By default only exceptions made in this session, on this very layer
        # instance, are applied - so a fresh check after reloading starts clean.
        self.session = uuid.uuid4().hex
        self.reuse_saved = False

    def subset_filter(self):
        """Filter for the exceptions table shown in QGIS ('' = show all)."""
        if self.reuse_saved:
            return ""
        return '"session" = \'%s\'' % self.session

    # ------------------------------------------------------------ file
    def refresh_path(self):
        self.path = default_path()

    def set_source(self, layer_name):
        """Select which layer's exception table the store works on."""
        if layer_name != self.src_name:
            self.items = []
        self.src_name = layer_name
        self.table = table_name(layer_name)

    def _uri(self):
        if not self.table:
            raise RuntimeError("No source layer selected")
        return "%s|layername=%s" % (self.path, self.table)

    def _open(self):
        lyr = QgsVectorLayer(self._uri(), self.table, "ogr")
        return lyr if lyr.isValid() else None

    def ensure(self):
        """Create this layer's table if it does not exist yet."""
        exists = os.path.exists(self.path)
        if exists and self._open() is not None:
            self._upgrade_schema()
            return
        mem = QgsVectorLayer("Point?crs=EPSG:4326", self.table, "memory")
        mem.dataProvider().addAttributes([QgsField(n, t) for n, t in FIELDS])
        mem.updateFields()
        exporter.write_layer(mem, self.path, "GPKG", self.table, first=not exists)
        if exists:
            self._migrate_legacy()

    def _upgrade_schema(self):
        """Add columns introduced after v0.4.2 to an existing table."""
        lyr = self._open()
        if lyr is None:
            return
        missing = [QgsField(n, t) for n, t in FIELDS if lyr.fields().indexOf(n) < 0]
        if missing:
            lyr.dataProvider().addAttributes(missing)
            lyr.updateFields()

    def _migrate_legacy(self):
        """Move this layer's rows out of the old shared table (v0.4.0)."""
        legacy = QgsVectorLayer("%s|layername=%s" % (self.path, LEGACY),
                                LEGACY, "ogr")
        if not legacy.isValid():
            return
        expr = '"src_layer" = \'%s\'' % self.src_name.replace("'", "''")
        feats = list(legacy.getFeatures(QgsFeatureRequest().setFilterExpression(expr)))
        dst = self._open()
        if not feats or dst is None:
            return
        new = []
        for f in feats:
            nf = QgsFeature(dst.fields())
            nf.setGeometry(f.geometry())
            for name, _ in FIELDS:
                nf.setAttribute(name, _g(f, name))
            new.append(nf)
        ok, _ = dst.dataProvider().addFeatures(new)
        if ok:
            legacy.dataProvider().deleteFeatures([f.id() for f in feats])

    def _poke(self):
        """Refresh exception layers the user has open in QGIS."""
        target = os.path.normcase(os.path.abspath(self.path))
        for lyr in QgsProject.instance().mapLayers().values():
            try:
                if (isinstance(lyr, QgsVectorLayer) and lyr.providerType() == "ogr"
                        and target in os.path.normcase(lyr.source())
                        and not lyr.isEditable()):
                    lyr.dataProvider().reloadData()
                    lyr.triggerRepaint()
            except Exception:
                _log.debug("Ignored error", exc_info=True)

    # ------------------------------------------------------------ read
    def load(self):
        self.items = []
        if not self.table or not os.path.exists(self.path):
            return
        lyr = self._open()
        if lyr is None:
            return
        for f in lyr.getFeatures():
            self.items.append(dict(
                id=f.id(),
                src_layer=_g(f, "src_layer"), rule=_g(f, "rule"),
                fid_a=_g(f, "fid_a"), fid_b=_g(f, "fid_b"),
                x=_g(f, "x"), y=_g(f, "y"), crs=_g(f, "crs"),
                reason=_g(f, "reason") or "", marked_at=_g(f, "marked_at"),
                restored=bool(_g(f, "restored")), batch=_g(f, "batch"),
                session=_g(f, "session"), layer_id=_g(f, "layer_id")))

    def annotate(self, errors, layer):
        """Set e['exception'] / e['exc_item'] / e['exc_reason'] on each error."""
        radius = checker.meters_to_layer_units(layer, 0.01)
        index = {}
        for it in self.items:
            if it["restored"] or it["src_layer"] != layer.name():
                continue
            if not self.reuse_saved and (it["session"] != self.session
                                         or it["layer_id"] != layer.id()):
                continue      # saved earlier / on a reloaded layer: start fresh
            index.setdefault((it["rule"], it["fid_a"], it["fid_b"]), []).append(it)
        for e in errors:
            e["exception"], e["exc_item"], e["exc_reason"] = False, None, ""
            for it in index.get((e["type"], e["a"], e["b"]), []):
                if it["x"] is None or it["y"] is None:
                    continue
                if math.hypot(it["x"] - e["x"], it["y"] - e["y"]) <= radius:
                    e["exception"], e["exc_item"] = True, it
                    e["exc_reason"] = it["reason"]
                    break

    # ----------------------------------------------------------- write
    def add(self, src_layer, errs, reason):
        """Mark errors as exceptions. Returns the batch id (for undo)."""
        self.ensure()
        lyr = self._open()
        if lyr is None:
            raise RuntimeError("Cannot open %s" % self.path)
        batch, ts = uuid.uuid4().hex, _now()
        tr = QgsCoordinateTransform(
            src_layer.crs(), QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsProject.instance())
        feats = []
        for e in errs:
            f = QgsFeature(lyr.fields())
            f.setGeometry(QgsGeometry.fromPointXY(
                tr.transform(QgsPointXY(e["x"], e["y"]))))
            for k, v in (("src_layer", src_layer.name()), ("rule", e["type"]),
                         ("fid_a", e["a"]), ("fid_b", e["b"]),
                         ("x", e["x"]), ("y", e["y"]),
                         ("crs", src_layer.crs().authid()), ("reason", reason),
                         ("marked_at", ts), ("restored", 0),
                         ("restored_at", ""), ("batch", batch),
                         ("session", self.session),
                         ("layer_id", src_layer.id())):
                f.setAttribute(k, v)
            feats.append(f)
        ok, _ = lyr.dataProvider().addFeatures(feats)
        if not ok:
            raise RuntimeError("Could not write exceptions to %s" % self.path)
        self._poke()
        return batch

    def delete_batch(self, batch):
        lyr = self._open()
        if lyr is None:
            return
        req = QgsFeatureRequest().setFilterExpression('"batch" = \'%s\'' % batch)
        ids = [f.id() for f in lyr.getFeatures(req)]
        if ids:
            lyr.dataProvider().deleteFeatures(ids)
        self._poke()

    def set_restored(self, ids, restored):
        lyr = self._open()
        if lyr is None:
            raise RuntimeError("Cannot open %s" % self.path)
        i_r = lyr.fields().indexOf("restored")
        i_t = lyr.fields().indexOf("restored_at")
        ts = _now() if restored else ""
        changes = {i: {i_r: 1 if restored else 0, i_t: ts} for i in ids}
        if not lyr.dataProvider().changeAttributeValues(changes):
            raise RuntimeError("Could not update %s" % self.path)
        self._poke()
