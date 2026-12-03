# -*- coding: utf-8 -*-
"""Temporary highlights on the QGIS map canvas.

Every geometry is drawn twice: a wide translucent halo under a narrower solid core.
Strokes are in screen pixels, so a polygon only a millimetre thick (a thin overlap or
gap) still shows as a clear coloured line at any zoom. Optional markers (an X that
stays the same size on screen) make a tiny error easy to find.
"""
from qgis.PyQt.QtGui import QColor
from qgis.core import (
    QgsCoordinateTransform, QgsPointXY, QgsProject, QgsWkbTypes,
)
from qgis.gui import QgsRubberBand, QgsVertexMarker

from . import ui_prefs
import logging

_log = logging.getLogger(__name__)

NO_FILL = QColor(0, 0, 0, 0)


def _x_icon():
    try:
        return QgsVertexMarker.IconType.ICON_X
    except AttributeError:
        return QgsVertexMarker.IconType.ICON_X


class Highlighter:
    """Draws geometries on the canvas and removes them reliably."""

    def __init__(self, canvas):
        self.canvas = canvas
        self.rbs = []          # rubber bands and markers (everything we put on the canvas)

    def show(self, geoms, layer, line, fill, width=None, halo=None, markers=None,
             use_prefs=False):
        """geoms are in `layer`'s CRS. width=None -> thickness from the display
        preferences. markers: [(x, y)] in the layer CRS. use_prefs=True -> the
        colours of the chosen highlight scheme (bright core on a dark casing)
        replace line / fill / halo."""
        self.clear()
        core, halo_px = ui_prefs.highlight_px()
        under = QColor(255, 255, 255, 230)     # colour under the marker X
        if use_prefs:
            c_core, c_casing, c_fill = ui_prefs.highlight_colors()
            line, halo, fill = QColor(*c_core), QColor(*c_casing), QColor(*c_fill)
            under = QColor(*c_casing)
        if width is not None:                 # an explicit width still gets a halo
            core, halo_px = width, width + 6
        if halo is None:
            halo = QColor(line.red(), line.green(), line.blue(), 90)
        for g in geoms:
            try:
                gt = QgsWkbTypes.geometryType(g.wkbType())
                extra = 2 if gt != QgsWkbTypes.GeometryType.PolygonGeometry else 0   # lines/points look thinner
                self._band(g, layer, gt, halo, NO_FILL, halo_px + extra)
                self._band(g, layer, gt, line, fill, core + extra)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        if markers:
            self._markers(markers, layer, line, under)

    def _band(self, g, layer, gt, line, fill, width):
        rb = QgsRubberBand(self.canvas, gt)    # polygon / line / point as the geometry is
        rb.setToGeometry(g, layer)
        rb.setColor(line)
        rb.setFillColor(fill)
        rb.setWidth(int(width))
        if gt == QgsWkbTypes.GeometryType.PointGeometry:
            try:
                rb.setIconSize(int(width) * 3)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        self.rbs.append(rb)

    def _markers(self, points, layer, color, under):
        try:
            xf = QgsCoordinateTransform(layer.crs(), self.canvas.mapSettings().destinationCrs(),
                                        QgsProject.instance())
        except Exception:
            return
        for x, y in points:
            # a wider dark X under the bright one, so it stays visible on top of the
            # highlight line (and on any background)
            for pen, size, col in ((6, 22, under), (3, 20, color)):
                try:
                    mk = QgsVertexMarker(self.canvas)
                    mk.setCenter(xf.transform(QgsPointXY(x, y)))
                    mk.setIconType(_x_icon())
                    mk.setIconSize(size)
                    mk.setPenWidth(pen)
                    mk.setColor(col)
                    self.rbs.append(mk)
                except Exception:
                    _log.debug("Ignored error", exc_info=True)

    def clear(self):
        items, self.rbs = self.rbs, []
        try:
            scene = self.canvas.scene()
        except Exception:
            scene = None
        for it in items:        # each step on its own: one failure must not leave the item behind
            try:
                it.hide()
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            try:
                it.reset(QgsWkbTypes.GeometryType.PolygonGeometry)     # rubber bands only
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            try:
                if scene is not None:
                    scene.removeItem(it)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
