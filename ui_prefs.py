# -*- coding: utf-8 -*-
"""Display preferences: how thick the map highlights are and how far to zoom to an error.

Stored with QgsSettings, so they survive restarts and are shared by every window
(dock, fix dialog, overlap review). Change them in the Settings tab.
"""
from qgis.core import QgsSettings
import logging

_log = logging.getLogger(__name__)

PFX = "Topokeun/ui/"

# (core stroke px, halo stroke px) of the highlight drawn on the map
HIGHLIGHT = {"normal": (3, 7), "thick": (5, 12), "xthick": (8, 18)}
# (padding around the error as a fraction of its size, closest scale denominator)
ZOOM = {"wide": (1.0, 500.0), "normal": (0.3, 200.0), "close": (0.1, 100.0)}
# Selection highlight colours as RGBA: (bright core, dark casing under it, light fill).
# A dark casing under a bright core shows on ANY background, and none of these is one of
# the rule colours of the result layers (red, blue, orange, ...), so a selected error
# never blends into the layer it belongs to.
HL_COLORS = {
    "cyan":    ((0, 229, 255, 255), (0, 0, 0, 215), (0, 229, 255, 60)),
    "lime":    ((120, 255, 0, 255), (0, 0, 0, 215), (120, 255, 0, 60)),
    "magenta": ((255, 0, 255, 255), (0, 0, 0, 215), (255, 0, 255, 60)),
    "white":   ((255, 255, 255, 255), (0, 0, 0, 230), (255, 255, 255, 70)),
}
DEFAULT_HLCOLOR = "cyan"
DEFAULT_HL = "thick"
DEFAULT_ZOOM = "normal"


def get(key, default):
    try:
        return str(QgsSettings().value(PFX + key, default, type=str))
    except Exception:
        return default


def set_pref(key, value):
    try:
        QgsSettings().setValue(PFX + key, value)
    except Exception:
        _log.debug("Ignored error", exc_info=True)


def highlight_px():
    return HIGHLIGHT.get(get("hl", DEFAULT_HL), HIGHLIGHT[DEFAULT_HL])


def highlight_colors():
    return HL_COLORS.get(get("hlcolor", DEFAULT_HLCOLOR), HL_COLORS[DEFAULT_HLCOLOR])


def zoom_params():
    return ZOOM.get(get("zoom", DEFAULT_ZOOM), ZOOM[DEFAULT_ZOOM])


def grow_for_zoom(rect, pad, units_per_pixel):
    """Pad `rect` (the error's bounding box) for the zoom. Returns True when the
    error has an extent, False for a point (zero size)."""
    m = max(rect.width(), rect.height())
    if m > 0:
        rect.grow(m * pad)
        return True
    return False


MIN_SCALE = 2.0      # double-click never zooms closer than 1:2


def next_scale(current, factor):
    """Scale denominator after zooming `factor` times closer (factor < 1 zooms out)."""
    target = current / factor
    return max(target, MIN_SCALE) if factor > 1 else target
