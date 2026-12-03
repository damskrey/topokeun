# -*- coding: utf-8 -*-
import datetime
import hashlib
import os

from qgis.PyQt.QtCore import Qt, QEvent, QItemSelectionModel, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QDockWidget, QWidget, QVBoxLayout, QFormLayout, QLabel, QDoubleSpinBox,
    QCheckBox, QPushButton, QProgressBar, QTableWidget, QTableWidgetItem,
    QAbstractItemView, QApplication, QHBoxLayout, QHeaderView, QFileDialog,
    QInputDialog, QComboBox, QLineEdit, QTabWidget, QScrollArea, QGroupBox,
    QToolButton, QFrame, QSizePolicy, QSplitter,
)
from qgis.core import (
    QgsProject, QgsMapLayerProxyModel, QgsCoordinateTransform, QgsGeometry,
    QgsSettings, QgsApplication, QgsMessageLog, Qgis, QgsFeatureRequest,
    QgsFeature, QgsRectangle,
)
from qgis.gui import QgsMapLayerComboBox

from . import checker, exporter, exceptions, fixer, verify, recheck, ui_prefs
from .task import CheckTask
from .fix_dialog import FixDialog, zoom_to, zoom_closer
from .highlight import Highlighter
import logging

_log = logging.getLogger(__name__)

# (key, label, layer kinds, default, tooltip)
CHECKS = [
    ("duplicates", "Must Be Disjoint", ("point",), True,
     "Points must not coincide with other points (distance <= tolerance)."),
    ("l_overlap", "Must Not Overlap", ("line",), True,
     "Line segments must not overlap other lines."),
    ("l_intersect", "Must Not Intersect", ("line",), True,
     "Lines must not cross or touch other lines except end-to-end "
     "(T-junctions are also allowed when that option is checked)."),
    ("l_self_int", "Must Not Self-Intersect", ("line",), True,
     "A line must not cross or touch itself (closed rings are fine)."),
    ("l_self_ov", "Must Not Self-Overlap", ("line",), True,
     "A line must not overlap part of itself (e.g. doubling back)."),
    ("l_pseudo", "Must Not Have Pseudo Nodes", ("line",), True,
     "Points where only 2 line ends meet (no branching), or a ring whose "
     "ends meet each other."),
    ("l_single", "Must Be Single Part", ("line",), True,
     "Line features must not be multipart."),
    ("l_dangles", "Must Not Have Dangles", ("line",), True,
     "Both ends of a line must connect to another line."),
    ("overlaps", "Must Not Overlap", ("poly",), True,
     "Polygons must not overlap."),
    ("gaps", "Must Not Have Gaps", ("poly",), True,
     "No gaps between polygons (pick an AOI layer to also catch gaps "
     "along the edge)."),
]
EXTRA = [
    ("t_ok", "Treat T-junctions as connected (Dangles & Intersect)", ("line",), True,
     "A line end that stops on the body of another line is not reported as a "
     "dangle or intersection. Uncheck if the network must be end-to-end."),
    ("x_hull_gaps", "Gaps: open gaps via convex hull + margin (no AOI)",
     ("poly",), True,
     "Detects the open (outer) gap as: convex hull of all polygons, enlarged by the "
     "margin below, minus the polygons. The edge line is the outline of the "
     "polygon blocks. Fast; ignored when an AOI layer / extent AOI is used. "
     "The outer gap is only reported - it cannot be filled by the Fix tool."),
    ("x_extent_aoi", "Gaps: use layer extent as AOI (no AOI layer)",
     ("poly",), False,
     "Detects gaps that are open to the outside (e.g. the strip between two "
     "separate groups of polygons) without drawing an AOI: the area between the "
     "polygons inside their bounding rectangle is reported. Use when the "
     "coverage is rectangular; ignored when an AOI layer is selected."),
]
OPTIONAL = [
    ("x_invalid", "Invalid geometry", ("poly", "line", "point"), False,
     "Report geometries that GEOS considers invalid."),
    ("x_multipart", "Multipart features", ("poly", "point"), False,
     "Report features with more than one part."),
    ("x_outside_aoi", "Points outside AOI", ("point",), False,
     "Requires an AOI layer."),
]


PFX = "Topokeun/"
IDX_ROLE = Qt.ItemDataRole.UserRole          # index into TopologyDock.errors (column 0 item)
SORT_ROLE = Qt.ItemDataRole.UserRole + 2     # numeric sort key


class _NumItem(QTableWidgetItem):
    """Table item that sorts numerically (FID, size)."""

    def __lt__(self, other):
        try:
            return float(self.data(SORT_ROLE)) < float(other.data(SORT_ROLE))
        except (TypeError, ValueError):
            return super().__lt__(other)


KEY_POPPED = "Topokeun/results_popped"
KEY_GEOM = "Topokeun/results_geometry"


class _ResultsDock(QDockWidget):
    """Separate dock that holds the whole Results page (filters, table, buttons)."""
    closed = pyqtSignal()

    def __init__(self, parent):
        super().__init__("Topology results", parent)
        self.setObjectName("TopokeunResultsDock")
        self.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)

    def closeEvent(self, ev):
        self.closed.emit()
        super().closeEvent(ev)


class TopologyDock(QDockWidget):
    def __init__(self, iface, parent=None):
        super().__init__("Topokeun - Topology Checker", parent)
        self.iface = iface
        self.errors = []
        self.src_layer = None
        self._cancel = False
        self.boxes = {}   # key -> (checkbox, layer kinds)
        self.store = exceptions.ExceptionStore()
        self.undo_stack = []      # [("mark", batch) | ("restore", [ids])]
        self.result_layers = {}
        self.last_meta = {}
        self._task = None         # running CheckTask (keep a reference!)
        self._run_layer = None    # layer being checked by the running task
        self._fix_dlg = None      # open (non-modal) fix dialog
        self._gap_hl = None       # highlight of the selected gaps' polygons
        self._hl_hidden = False   # right-click hid the highlight (selection + zoom untouched)
        self._hl_hint_shown = False
        self._undo_stack = None   # undo stack of the checked layer (for Undo/Redo fix)
        self._undo_layer_id = None
        self._src_id = None
        self._syncing = False     # guard for table <-> map selection sync
        self._connected = set()   # result layers whose selectionChanged is hooked
        self._exc_layer = None    # exceptions table opened in QGIS by this plugin
        self._exc_src = None      # source layer name that table belongs to
        self._fix_entries = []    # [{index, errs, active}] fixes verified locally (see _on_fix_applied)
        self._sync_changed = False
        self._hooked_layer = None
        self._res_dock = None     # separate results window (created on first pop-out)
        self._placeholder = None  # tab shown in the plugin while results are popped out
        self._popped = False
        self._table_pos = 0
        self._dirty_rect = None   # bounding box of the edits not yet re-checked
        self._dirty_fids = set()
        self._wide = False        # side-by-side layout (table left, controls right)
        self._split = None
        self._right = None
        self._base_title = "Topokeun - Topology Checker"
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.setInterval(120)
        self._layout_timer.timeout.connect(self._auto_layout)

        w = QWidget()
        root = QVBoxLayout(w)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # ---- header: always visible (layer, AOI, Run, progress, status)
        self._root = root
        hdr = QWidget()
        hl = QVBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        self._header = hdr
        head = QFormLayout()
        head.setContentsMargins(0, 0, 0, 0)
        self.cmb_layer = QgsMapLayerComboBox()
        self.cmb_layer.setFilters(QgsMapLayerProxyModel.Filter.HasGeometry)
        head.addRow("Layer:", self.cmb_layer)

        self.lbl_aoi = QLabel("AOI layer (optional):")
        self.cmb_aoi = QgsMapLayerComboBox()
        self.cmb_aoi.setFilters(QgsMapLayerProxyModel.Filter.PolygonLayer)
        self.cmb_aoi.setAllowEmptyLayer(True)
        self.cmb_aoi.setCurrentIndex(0)
        self.cmb_aoi.setToolTip(
            "Polygons: gaps are measured against the AOI (catches edge gaps).\n"
            "Lines: line ends on the AOI boundary are not dangles.\n"
            "Points: used by the 'Points outside AOI' check.")
        head.addRow(self.lbl_aoi, self.cmb_aoi)
        hl.addLayout(head)

        btns = QHBoxLayout()
        self.btn_run = QPushButton("Run")
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        btns.addWidget(self.btn_run, 2)
        btns.addWidget(self.btn_cancel, 1)
        hl.addLayout(btns)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setFixedHeight(16)
        hl.addWidget(self.bar)
        self.lbl = QLabel("")
        self.lbl.setWordWrap(True)
        hl.addWidget(self.lbl)
        root.addWidget(hdr)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        # ================= tab 1: Settings (scrolls if the dock is short)
        sp_page = QWidget()
        lay = QVBoxLayout(sp_page)
        lay.setContentsMargins(6, 6, 6, 6)
        form = QFormLayout()

        self.sp_tol = QDoubleSpinBox()
        self.sp_tol.setDecimals(4)
        self.sp_tol.setRange(0, 1000)
        self.sp_tol.setValue(0.001)
        self.sp_tol.setSuffix(" m")
        self.sp_tol.setToolTip("Distance tolerance: sliver width (polygons), "
                               "connection distance (lines), coincidence "
                               "distance (points).")
        form.addRow("Tolerance:", self.sp_tol)

        self.lbl_area = QLabel("Minimum error area:")
        self.sp_area = QDoubleSpinBox()
        self.sp_area.setDecimals(6)
        self.sp_area.setRange(0, 1e9)
        self.sp_area.setValue(0)
        self.sp_area.setSuffix(" m²")
        form.addRow(self.lbl_area, self.sp_area)

        self.lbl_openw = QLabel("Open-gap max width:")
        self.sp_openw = QDoubleSpinBox()
        self.sp_openw.setDecimals(3)
        self.sp_openw.setRange(0, 1e6)
        self.sp_openw.setValue(0)
        self.sp_openw.setSpecialValueText("off (enclosed gaps only)")
        self.sp_openw.setSuffix(" m")
        self.sp_openw.setToolTip(
            "Also report gaps that are NOT enclosed - e.g. the strip between two "
            "separate groups of polygons - when narrower than this width.\n"
            "Off = only gaps surrounded by polygons (same as ArcMap/QGIS).\n"
            "Ignored when an AOI layer is selected (the AOI already catches them).\n"
            "Narrow bays on the outer boundary are reported too, so keep it small.")
        form.addRow(self.lbl_openw, self.sp_openw)

        self.lbl_hullm = QLabel("Open-gap hull margin:")
        self.sp_hullm = QDoubleSpinBox()
        self.sp_hullm.setDecimals(3)
        self.sp_hullm.setRange(0.01, 1e5)
        self.sp_hullm.setValue(5.0)
        self.sp_hullm.setSuffix(" m")
        self.sp_hullm.setToolTip("Outward margin of the convex hull used for open gaps.")
        form.addRow(self.lbl_hullm, self.sp_hullm)

        self.lbl_len = QLabel("Minimum overlap length:")
        self.sp_len = QDoubleSpinBox()
        self.sp_len.setDecimals(4)
        self.sp_len.setRange(0, 1e9)
        self.sp_len.setValue(0.001)
        self.sp_len.setSuffix(" m")
        form.addRow(self.lbl_len, self.sp_len)
        lay.addLayout(form)

        disp = QFormLayout()
        disp.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        self.cmb_hl = QComboBox()
        for text, key in (("Normal", "normal"), ("Thick", "thick"), ("Extra thick", "xthick")):
            self.cmb_hl.addItem(text, key)
        self.cmb_hl.setCurrentIndex(
            max(0, self.cmb_hl.findData(ui_prefs.get("hl", ui_prefs.DEFAULT_HL))))
        self.cmb_hl.setToolTip("Thickness of the red highlight drawn on the map for the "
                               "selected errors (screen pixels, so thin slivers stay visible).")
        self.cmb_hl.currentIndexChanged.connect(self._on_display_pref)
        self.cmb_hlcolor = QComboBox()
        for text, key in (("Cyan", "cyan"), ("Lime", "lime"), ("Magenta", "magenta"),
                          ("White", "white")):
            self.cmb_hlcolor.addItem(text, key)
        self.cmb_hlcolor.setCurrentIndex(
            max(0, self.cmb_hlcolor.findData(ui_prefs.get("hlcolor", ui_prefs.DEFAULT_HLCOLOR))))
        self.cmb_hlcolor.setToolTip("Colour of the highlight of the selected errors (always on a "
                                    "dark casing). Pick one that differs from your layers.")
        self.cmb_hlcolor.currentIndexChanged.connect(self._on_display_pref)
        self.cmb_zoom = QComboBox()
        for text, key in (("Wide", "wide"), ("Normal", "normal"), ("Close", "close")):
            self.cmb_zoom.addItem(text, key)
        self.cmb_zoom.setCurrentIndex(
            max(0, self.cmb_zoom.findData(ui_prefs.get("zoom", ui_prefs.DEFAULT_ZOOM))))
        self.cmb_zoom.setToolTip("How tightly the map zooms to an error you select in the table. "
                                 "Tiny errors and points always go to at least 1:100 - 1:500.")
        self.cmb_zoom.currentIndexChanged.connect(self._on_display_pref)
        disp.addRow("Highlight thickness:", self.cmb_hl)
        disp.addRow("Highlight colour:", self.cmb_hlcolor)
        disp.addRow("Zoom to error:", self.cmb_zoom)
        hint = QLabel("Tip: right-click a row in the results table to hide the highlight "
                      "(the zoom stays); left-click the row to show it again.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        disp.addRow(hint)
        lay.addLayout(disp)

        self.grp_rules = QGroupBox("Topology rules")
        gl = QVBoxLayout(self.grp_rules)
        self._rule_keys = []
        for key, label, kinds, default, tip in CHECKS + EXTRA:
            cb = QCheckBox(label)
            cb.setChecked(default)
            cb.setToolTip(tip)
            gl.addWidget(cb)
            self.boxes[key] = (cb, kinds)
            self._rule_keys.append(key)
        lay.addWidget(self.grp_rules)

        self.grp_extra = QGroupBox("Additional checks")
        gl2 = QVBoxLayout(self.grp_extra)
        self._extra_keys = []
        for key, label, kinds, default, tip in OPTIONAL:
            cb = QCheckBox(label)
            cb.setChecked(default)
            cb.setToolTip(tip)
            gl2.addWidget(cb)
            self.boxes[key] = (cb, kinds)
            self._extra_keys.append(key)
        self.chk_sel = QCheckBox("Selected features only")
        gl2.addWidget(self.chk_sel)
        lay.addWidget(self.grp_extra)

        self.chk_reuse = QCheckBox("Reuse exceptions saved in earlier sessions")
        self.chk_reuse.setToolTip(
            "Off (default): every new session or reloaded layer starts with no "
            "exceptions. On: exceptions saved in the project's exceptions file "
            "are applied again (matched by layer name, rule, FID and location).")
        self.chk_reuse.toggled.connect(self._on_reuse_toggled)
        lay.addWidget(self.chk_reuse)
        lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(sp_page)
        self._tab_settings = scroll
        self.tabs.addTab(scroll, "Settings")

        # ================= tab 2: Results (the table gets all spare height)
        res = QWidget()
        rl = QVBoxLayout(res)
        self._res_layout = rl
        rl.setContentsMargins(4, 6, 4, 4)
        rl.setSpacing(5)

        self.btn_popout = QToolButton()
        self.btn_popout.setText("Pop out")
        self.btn_popout.setToolTip(
            "Move the results TABLE into its own window: drag it anywhere, "
            "float it, or dock it under the map. Filters and buttons stay here.")
        self.btn_popout.clicked.connect(self.toggle_results_window)

        # --- filters (apply to table AND result layers on the map)
        fw = QWidget()
        fl = QVBoxLayout(fw)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(5)
        self._filters = fw
        self._fl = fl
        frow = QHBoxLayout()
        self.cmb_rule = QComboBox()
        self.cmb_rule.addItem("All rules", None)
        self.cmb_rule.setToolTip("Show only one rule's errors.")
        self.sp_minsize = QDoubleSpinBox()
        self.sp_minsize.setDecimals(3)
        self.sp_minsize.setRange(0, 1e9)
        self.sp_minsize.setSpecialValueText("any size")
        self.sp_minsize.setPrefix("size >= ")
        self.sp_minsize.setToolTip("Hide errors smaller than this (area in m2 "
                                   "for polygons, length in m for lines; "
                                   "point errors have no size).")
        frow.addWidget(self.cmb_rule, 1)
        frow.addWidget(self.sp_minsize, 1)
        frow.addWidget(self.btn_popout)
        fl.addLayout(frow)

        self.ed_search = QLineEdit()
        self.ed_search.setPlaceholderText("Search FID / note")
        self.ed_search.setClearButtonEnabled(True)
        fl.addWidget(self.ed_search)

        self.cmb_gapview = QComboBox()
        self.cmb_gapview.addItem("Open gaps drawn as edge lines (ArcGIS style)", "edges")
        self.cmb_gapview.addItem("Open gaps drawn as polygons", "polygons")
        self.cmb_gapview.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_gapview.setMinimumContentsLength(12)
        self.cmb_gapview.setToolTip(
            "Display only. An open gap (one that reaches the outside) is ONE error "
            "either way: selecting, exceptions and fixes always use its polygon, "
            "and the polygon is highlighted when you select it.")
        self.cmb_gapview.currentIndexChanged.connect(lambda *_: self._refresh())
        fl.addWidget(self.cmb_gapview)

        show_row = QHBoxLayout()
        self.chk_show_exc = QCheckBox("Show exceptions")
        self.chk_show_exc.toggled.connect(lambda _: self._refresh())
        show_row.addWidget(self.chk_show_exc)

        self.chk_show_fixed = QCheckBox("Show fixed")
        self.chk_show_fixed.setToolTip(
            "Errors solved by a fix stay in the list (greyed, no map marker) "
            "until the next full Run.")
        self.chk_show_fixed.toggled.connect(lambda _: self._refresh())
        show_row.addWidget(self.chk_show_fixed)
        show_row.addStretch(1)
        fl.addLayout(show_row)

        edit_row = QHBoxLayout()
        self.btn_recheck = QPushButton("Re-check edits")
        self.btn_recheck.setToolTip(
            "Re-check only the area you edited (manual edits, undo/redo): solved "
            "errors are marked fixed, errors your edits created are added. "
            "Gaps are not re-detected locally - use Run for those.")
        self.btn_recheck.setEnabled(False)
        self.btn_recheck.clicked.connect(lambda: self._flush_dirty())
        self.chk_auto = QCheckBox("Auto")
        self.chk_auto.setToolTip("Re-check automatically a moment after each edit.")
        self.chk_auto.toggled.connect(self._on_auto_toggled)
        edit_row.addWidget(self.btn_recheck, 1)
        edit_row.addWidget(self.chk_auto)
        fl.addLayout(edit_row)
        rl.addWidget(fw)
        # where each filter widget lives in the tabbed layout: (layout, position, stretch)
        self._f_home = [(self.cmb_rule, frow, 0, 1), (self.sp_minsize, frow, 1, 1),
                        (self.btn_popout, frow, 2, 0), (self.ed_search, fl, 1, 0),
                        (self.cmb_gapview, fl, 2, 0), (self.chk_show_exc, show_row, 0, 0),
                        (self.chk_show_fixed, show_row, 1, 0), (self.btn_recheck, edit_row, 0, 1),
                        (self.chk_auto, edit_row, 1, 0)]

        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.timeout.connect(lambda: self._flush_dirty())

        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(300)
        self._filter_timer.timeout.connect(self._refresh)
        self.cmb_rule.currentIndexChanged.connect(lambda *_: self._refresh())
        self.sp_minsize.valueChanged.connect(lambda *_: self._filter_timer.start())
        self.ed_search.textChanged.connect(lambda *_: self._filter_timer.start())

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["Rule", "FID A", "FID B", "Size", "Note", "Status"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)     # every column is user-resizable
        for col, wd in ((0, 72), (1, 52), (2, 52), (3, 90), (4, 260), (5, 110)):
            self.table.setColumnWidth(col, wd)
        hh.setStretchLastSection(True)     # Status fills the free space; drag any edge to resize
        hh.setMinimumSectionSize(34)
        hh.setSectionsClickable(True)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)   # widen Note/Status beyond the dock
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(22)
        self.table.setMinimumHeight(140)
        self.table.setSortingEnabled(True)   # click a header to sort
        rl.addWidget(self.table, 1)          # stretch: table takes the free space

        ap = QWidget()
        al = QVBoxLayout(ap)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(5)
        self._actions_panel = ap
        fix_row = QHBoxLayout()
        self.btn_fix = QPushButton("Fix selected errors…")
        self.btn_fix.setToolTip(
            "Auto-fix the errors selected in the table or on the map "
            "(multipart, gaps, overlaps). Nothing changes until you confirm.")
        self.btn_undo_fix = QPushButton("Undo fix")
        self.btn_redo_fix = QPushButton("Redo fix")
        fix_row.addWidget(self.btn_fix, 2)
        fix_row.addWidget(self.btn_undo_fix, 1)
        fix_row.addWidget(self.btn_redo_fix, 1)
        grp_fix = QGroupBox("Fixes")
        grp_fix.setLayout(fix_row)
        al.addWidget(grp_fix)

        exc_row = QHBoxLayout()
        self.btn_mark = QPushButton("Mark as exception")
        self.btn_mark.setToolTip(
            "Acts on the rows selected in the table AND the features selected "
            "on the map in the TopoCheck result layers.")
        self.btn_restore = QPushButton("Restore")
        self.btn_undo = QPushButton("Undo exception")
        self.btn_undo.setToolTip(
            "Undo the last Mark as exception / Restore action. "
            "(Fixes to the layer are undone with 'Undo fix'.)")
        self.btn_undo_fix.setToolTip("Undo the last fix applied to the layer.")
        exc_row.addWidget(self.btn_mark, 2)
        exc_row.addWidget(self.btn_restore, 1)
        exc_row.addWidget(self.btn_undo, 1)
        grp_exc = QGroupBox("Exceptions")
        grp_exc.setLayout(exc_row)
        al.addWidget(grp_exc)
        self._recheck_timer = QTimer(self)
        self._recheck_timer.setSingleShot(True)
        self._recheck_timer.timeout.connect(self._do_recheck)

        # --- collapsible: export + exceptions table (used less often)
        self.btn_more = QToolButton()
        self.btn_more.setText("Export / exceptions table")
        self.btn_more.setCheckable(True)
        self.btn_more.setAutoRaise(True)
        self.btn_more.setArrowType(Qt.ArrowType.RightArrow)
        self.btn_more.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        al.addWidget(self.btn_more)
        more = QFrame()
        ml = QVBoxLayout(more)
        ml.setContentsMargins(14, 0, 0, 0)
        ml.setSpacing(4)
        exp_row = QHBoxLayout()
        self.btn_export = QPushButton("Export errors…")
        self.chk_inc_exc = QCheckBox("Include exceptions")
        exp_row.addWidget(self.btn_export)
        exp_row.addWidget(self.chk_inc_exc)
        ml.addLayout(exp_row)
        self.chk_exp_filtered = QCheckBox("Export only what the filter shows")
        ml.addWidget(self.chk_exp_filtered)
        self.chk_exp_edges = QCheckBox("Also export gap edge lines (extra layer)")
        ml.addWidget(self.chk_exp_edges)
        self.btn_open_exc = QPushButton("Open exceptions table")
        ml.addWidget(self.btn_open_exc)
        more.setVisible(False)
        al.addWidget(more)
        al.addStretch(1)
        rl.addWidget(ap)

        def _toggle_more(on):
            more.setVisible(on)
            self.btn_more.setArrowType(Qt.ArrowType.DownArrow if on else Qt.ArrowType.RightArrow)
        self.btn_more.toggled.connect(_toggle_more)

        # The page scrolls when the dock is short, so opening the export section
        # never raises the dock's minimum height (which pushed the whole QGIS
        # window past the screen edge).
        res_scroll = QScrollArea()
        res_scroll.setWidgetResizable(True)
        res_scroll.setFrameShape(QFrame.Shape.NoFrame)
        res_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        res_scroll.setWidget(res)
        self._tab_results = res_scroll
        self.tabs.addTab(res_scroll, "Results")

        self.btn_mark.clicked.connect(self.mark_selected)
        self.btn_restore.clicked.connect(self.restore_selected)
        self.btn_undo.clicked.connect(self.undo_last)
        self.btn_open_exc.clicked.connect(self.open_exceptions)
        self.btn_fix.clicked.connect(self.fix_selected)
        self.btn_undo_fix.clicked.connect(self.undo_fix)
        self.btn_redo_fix.clicked.connect(self.redo_fix)
        self.btn_export.clicked.connect(self.export)
        self._update_buttons()

        self.setWidget(w)
        self.btn_run.clicked.connect(self.run)
        self.btn_cancel.clicked.connect(self._on_cancel)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.viewport().installEventFilter(self)
        self._load_settings()
        self._connect_settings()
        self.cmb_layer.layerChanged.connect(self._update_ui)
        self._update_ui()
        if QgsSettings().value(KEY_POPPED, False, type=bool):
            QTimer.singleShot(0, self.pop_out_results)

    # ------------------------------------------- results in their own window
    def toggle_results_window(self):
        if self._popped:
            self.dock_back_results()
        else:
            self.pop_out_results()

    # ------------------------------------------------------ adaptive layout
    def _want_wide(self):
        """Wide and short (docked under the map) -> side by side; otherwise tabs.
        Hysteresis keeps it from flipping back and forth near the limit."""
        w, h = self.width(), self.height()
        if self._wide:
            return not (w < 700 or w < 1.1 * h)
        return w >= 900 and w >= 1.4 * h

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        self._layout_timer.start()

    def _auto_layout(self):
        want = self._want_wide()
        if want != self._wide:
            self._set_wide(want)

    def _arrange_filters(self, wide):
        """Filters on two compact rows (wide) or the five stacked rows (tabs)."""
        for wdg, lay, _pos, _st in self._f_home:       # take everything out of its row
            lay.removeWidget(wdg)
        if wide:
            if getattr(self, "_row_a", None) is None:
                self._row_a, self._row_b = QHBoxLayout(), QHBoxLayout()
                self._filters_wide = QWidget()
                v = QVBoxLayout(self._filters_wide)
                v.setContentsMargins(0, 0, 0, 0)
                v.setSpacing(5)
                v.addLayout(self._row_a)
                v.addLayout(self._row_b)
            for wdg, st in ((self.cmb_rule, 1), (self.sp_minsize, 1), (self.ed_search, 3),
                            (self.btn_popout, 0)):
                self._row_a.addWidget(wdg, st)
            for wdg, st in ((self.cmb_gapview, 2), (self.chk_show_exc, 0), (self.chk_show_fixed, 0),
                            (self.btn_recheck, 1), (self.chk_auto, 0)):
                self._row_b.addWidget(wdg, st)
            self._res_layout.removeWidget(self._filters)
            self._filters.hide()
            self._res_layout.insertWidget(0, self._filters_wide)
            self._filters_wide.show()
        else:
            if getattr(self, "_row_a", None) is not None:
                for wdg, _p, _s2, _st in self._f_home:
                    self._row_a.removeWidget(wdg)
                    self._row_b.removeWidget(wdg)
                self._res_layout.removeWidget(self._filters_wide)
                self._filters_wide.hide()
            for wdg, lay, pos, st in self._f_home:     # back to the original rows, original order
                lay.insertWidget(pos, wdg, st)
            self._res_layout.insertWidget(0, self._filters)
            self._filters.show()
        for wdg, *_ in self._f_home:
            wdg.show()

    def _set_wide(self, wide):
        """Rearrange the existing widgets (nothing is rebuilt, so every connection,
        selection and filter stays as it is)."""
        root = self._root
        if wide:
            for page in (self._tab_settings, self._tab_results):
                i = self.tabs.indexOf(page)
                if i >= 0:
                    self.tabs.removeTab(i)
            root.removeWidget(self._header)
            root.removeWidget(self.tabs)
            self.tabs.hide()
            first = self._split is None
            if first:
                self._split = QSplitter(Qt.Orientation.Horizontal)
                self._split.setChildrenCollapsible(False)
                self._right = QWidget()
                rv = QVBoxLayout(self._right)
                rv.setContentsMargins(0, 0, 0, 0)
                rv.setSpacing(6)
                self._right_lay = rv
                self._right_tabs = QTabWidget()
                self._act_scroll = QScrollArea()
                self._act_scroll.setWidgetResizable(True)
                self._act_scroll.setFrameShape(QFrame.Shape.NoFrame)
                self._act_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._res_layout.removeWidget(self._actions_panel)
            self._act_scroll.setWidget(self._actions_panel)
            self._actions_panel.show()
            self._right_tabs.addTab(self._act_scroll, "Actions")
            self._right_tabs.addTab(self._tab_settings, "Settings")
            self._arrange_filters(True)
            self._right_lay.addWidget(self._header)
            self._right_lay.addWidget(self._right_tabs, 1)
            self._split.insertWidget(0, self._tab_results)     # filters + table: left
            self._split.insertWidget(1, self._right)           # run, actions, settings: right
            self._tab_results.setMinimumWidth(360)
            self._right.setMinimumWidth(330)
            for wdg in (self._header, self._right_tabs, self._tab_results, self._right):
                wdg.show()
            root.addWidget(self._split, 1)
            self._split.show()
            if first:
                total = max(self.width(), 900)
                self._split.setSizes([int(total * 0.60), int(total * 0.40)])
        else:
            if self._split is not None:
                root.removeWidget(self._split)
                self._split.hide()
                self._right_lay.removeWidget(self._header)
                for page in (self._act_scroll, self._tab_settings):
                    i = self._right_tabs.indexOf(page)
                    if i >= 0:
                        self._right_tabs.removeTab(i)
                self._right_lay.removeWidget(self._right_tabs)
                self._act_scroll.takeWidget()
                self._res_layout.addWidget(self._actions_panel)   # back under the table
                self._actions_panel.show()
            self._arrange_filters(False)
            root.addWidget(self._header)
            self._header.show()
            self.tabs.addTab(self._tab_settings, "Settings")
            self.tabs.addTab(self._tab_results, "Results")
            root.addWidget(self.tabs, 1)
            self.tabs.show()
            self._tab_results.setMinimumWidth(0)
            self.tabs.setCurrentWidget(self._tab_results)
        self._wide = wide
        self._set_results_title(self._active_count())

    def _make_placeholder(self):
        lbl = QLabel("The table is shown in a separate window.\n"
                     "Click 'Dock back' to bring it here.")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setWordWrap(True)
        return lbl

    def pop_out_results(self):
        """Only the table moves to its own window; filters and buttons stay here."""
        if self._popped:
            return
        rl = self._res_layout
        idx = rl.indexOf(self.table)
        if idx < 0:
            return
        if self._res_dock is None:
            self._res_dock = _ResultsDock(self.iface.mainWindow())
            self._res_dock.closed.connect(lambda: self.dock_back_results())
            self.iface.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self._res_dock)
        if self._placeholder is None:
            self._placeholder = self._make_placeholder()
        self._table_pos = idx
        rl.removeWidget(self.table)
        rl.insertWidget(idx, self._placeholder, 1)
        self._placeholder.show()
        self._res_dock.setWidget(self.table)
        self.table.show()
        self._res_dock.setFloating(True)
        geo = QgsSettings().value(KEY_GEOM)
        restored = False
        if geo:
            try:
                restored = bool(self._res_dock.restoreGeometry(geo))
            except Exception:
                restored = False
        if not restored:
            self._res_dock.resize(560, 320)
        self._res_dock.show()
        self._res_dock.raise_()
        self._popped = True
        self.btn_popout.setText("Dock back")
        QgsSettings().setValue(KEY_POPPED, True)
        self._set_results_title(self._active_count())

    def dock_back_results(self, persist=True):
        if not self._popped:
            return
        self._popped = False
        d, t, rl = self._res_dock, self.table, self._res_layout
        try:
            if d.isFloating():
                QgsSettings().setValue(KEY_GEOM, d.saveGeometry())
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        try:
            t.setParent(None)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        rl.removeWidget(self._placeholder)
        self._placeholder.hide()
        rl.insertWidget(min(self._table_pos, rl.count()), t, 1)
        t.show()
        d.hide()
        self.btn_popout.setText("Pop out")
        if persist:
            QgsSettings().setValue(KEY_POPPED, False)

    def _active_count(self):
        return sum(1 for e in self.errors
                   if not e.get("exception") and not e.get("fixed"))

    def _set_results_title(self, n):
        i = self.tabs.indexOf(self._tab_results)
        if i >= 0:
            self.tabs.setTabText(i, "Results (%d)" % n if n else "Results")
        # side-by-side layout has no tabs: show the count in the dock title instead
        self.setWindowTitle("%s  (%d)" % (self._base_title, n) if (self._wide and n)
                            else self._base_title)
        if self._res_dock is not None:
            self._res_dock.setWindowTitle("Topology results (%d)" % n if n
                                          else "Topology results")

    def _show_results(self):
        if not self._wide:
            self.tabs.setCurrentWidget(self._tab_results)
        if self._popped and self._res_dock is not None:
            self._res_dock.show()
            self._res_dock.raise_()

    def reveal_results(self):
        """Called when the plugin dock is shown again."""
        if self._popped and self._res_dock is not None:
            self._res_dock.show()

    def closeEvent(self, ev):
        if self._popped and self._res_dock is not None:
            self._res_dock.hide()      # the results window follows the plugin dock
        super().closeEvent(ev)

    def cleanup_results(self):
        """On plugin unload: put the page back and remove the extra dock."""
        if self._res_dock is None:
            return
        try:
            self.dock_back_results(persist=False)
            self.iface.removeDockWidget(self._res_dock)
            self._res_dock.deleteLater()
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        self._res_dock = None

    # ------------------------------------------------------ settings
    def _on_display_pref(self, *_):
        ui_prefs.set_pref("hl", self.cmb_hl.currentData())
        ui_prefs.set_pref("hlcolor", self.cmb_hlcolor.currentData())
        ui_prefs.set_pref("zoom", self.cmb_zoom.currentData())
        self._update_gap_highlight()          # redraw with the new thickness

    def _load_settings(self):
        s = QgsSettings()
        self.sp_tol.setValue(s.value(PFX + "tol", self.sp_tol.value(), type=float))
        self.sp_area.setValue(s.value(PFX + "area", self.sp_area.value(), type=float))
        self.sp_len.setValue(s.value(PFX + "len", self.sp_len.value(), type=float))
        self.sp_openw.setValue(s.value(PFX + "openw", self.sp_openw.value(), type=float))
        self.sp_hullm.setValue(s.value(PFX + "hullm", self.sp_hullm.value(), type=float))
        self.cmb_gapview.blockSignals(True)
        self.cmb_gapview.setCurrentIndex(
            max(0, self.cmb_gapview.findData(s.value(PFX + "gapview", "edges", type=str))))
        self.cmb_gapview.blockSignals(False)
        for key, (cb, _) in self.boxes.items():
            cb.setChecked(s.value(PFX + "chk/" + key, cb.isChecked(), type=bool))

    def _save_settings(self, *_):
        s = QgsSettings()
        s.setValue(PFX + "tol", self.sp_tol.value())
        s.setValue(PFX + "area", self.sp_area.value())
        s.setValue(PFX + "len", self.sp_len.value())
        s.setValue(PFX + "openw", self.sp_openw.value())
        s.setValue(PFX + "hullm", self.sp_hullm.value())
        s.setValue(PFX + "gapview", self.cmb_gapview.currentData())
        for key, (cb, _) in self.boxes.items():
            s.setValue(PFX + "chk/" + key, cb.isChecked())

    def _connect_settings(self):
        for sp in (self.sp_tol, self.sp_area, self.sp_len, self.sp_openw, self.sp_hullm):
            sp.valueChanged.connect(self._save_settings)
        self.cmb_gapview.currentIndexChanged.connect(self._save_settings)
        for cb, _ in self.boxes.values():
            cb.toggled.connect(self._save_settings)

    def _aoi_key(self, layer):
        raw = "%s|%s" % (QgsProject.instance().fileName(), layer.name())
        return PFX + "aoi/" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _restore_aoi(self, layer):
        """Remember the AOI chosen for each layer (per project)."""
        if layer is None:
            return
        lid = QgsSettings().value(self._aoi_key(layer), "", type=str)
        self.cmb_aoi.setLayer(QgsProject.instance().mapLayer(lid) if lid else None)

    # -------------------------------------------------------------
    def _update_ui(self, *_):
        layer = self.cmb_layer.currentLayer()
        kind = checker.layer_kind(layer) if layer is not None else None
        for key, (cb, kinds) in self.boxes.items():
            cb.setVisible(kind in kinds)
        self.grp_rules.setVisible(any(kind in self.boxes[k][1] for k in self._rule_keys))
        self.grp_extra.setVisible(True)   # always has 'Selected features only'
        self.lbl_area.setVisible(kind == "poly")
        self.sp_area.setVisible(kind == "poly")
        self.cmb_gapview.setVisible(kind == "poly")
        self.lbl_openw.setVisible(kind == "poly")
        self.sp_openw.setVisible(kind == "poly")
        self.lbl_hullm.setVisible(kind == "poly")
        self.sp_hullm.setVisible(kind == "poly")
        self.lbl_len.setVisible(kind == "line")
        self.sp_len.setVisible(kind == "line")
        self._restore_aoi(layer)
        self._sync_exc_table()

    def _on_cancel(self):
        self._cancel = True
        if self._task is not None:
            self._task.cancel()
            self.lbl.setText("Cancelling…")

    def _progress(self, pct, text):
        """Progress callback for the main-thread (reading) phase."""
        self.bar.setValue(int(pct))
        self.lbl.setText(text)
        QApplication.processEvents()
        return not self._cancel

    def _set_running(self, running):
        self.btn_run.setEnabled(not running)
        self.btn_cancel.setEnabled(running)

    def run(self):
        if self._task is not None:
            return
        self.clear_gap_highlight()
        layer = self.cmb_layer.currentLayer()
        if layer is None or checker.layer_kind(layer) is None:
            self.lbl.setText("Select a vector layer (point/line/polygon) first.")
            return
        kind = checker.layer_kind(layer)
        opts = {k: cb.isChecked() for k, (cb, kinds) in self.boxes.items()
                if kind in kinds}
        aoi = self.cmb_aoi.currentLayer()
        QgsSettings().setValue(self._aoi_key(layer), aoi.id() if aoi else "")
        self._save_settings()
        self._cancel = False
        self._run_layer = layer
        self._set_running(True)
        # 1) read geometries on the main thread (QGIS layers are not thread-safe)
        try:
            job = checker.prepare_job(
                layer, aoi_layer=aoi, tol=self.sp_tol.value(),
                min_area=self.sp_area.value(), min_len=self.sp_len.value(),
                opts=opts, selected_only=self.chk_sel.isChecked(),
                progress=self._progress,
                open_gap_width=self.sp_openw.value(),
                extent_aoi=bool(opts.get("x_extent_aoi", False)),
                hull_margin=(self.sp_hullm.value() if opts.get("x_hull_gaps") else 0.0))
        except checker.Cancelled:
            self.lbl.setText("Cancelled.")
            self._set_running(False)
            return
        except Exception as e:
            self.lbl.setText("Error: %s" % e)
            self._set_running(False)
            return
        # 2) heavy computation in a background task
        self.bar.setValue(0)
        task = CheckTask("Topology check: %s" % layer.name(), job)
        task.progressChanged.connect(lambda p: self.bar.setValue(int(p)))
        task.status.connect(self.lbl.setText)
        task.done.connect(self._on_task_done)
        self._task = task
        QgsApplication.taskManager().addTask(task)

    def _on_task_done(self, ok):
        task, self._task = self._task, None
        self._set_running(False)
        if task is None:
            return
        if task.error_msg:
            QgsMessageLog.logMessage(task.error_msg, "Topokeun - Topology Checker",
                                     Qgis.MessageLevel.Critical)
            last = task.error_msg.strip().splitlines()[-1]
            self.lbl.setText("Error: %s (details in the Log Messages panel)" % last)
            return
        if task.cancelled or task.isCanceled() or not ok:
            self.lbl.setText("Cancelled.")
            return
        layer = self._run_layer
        try:
            layer_id = layer.id()
        except RuntimeError:
            self.lbl.setText("The checked layer was removed while the check ran.")
            return
        if self._src_id != layer_id:
            self.result_layers = {}
            self.undo_stack = []
        self._src_id = layer_id
        self.src_layer = layer
        self._hook_undo(layer)
        self.errors = task.errors
        self.last_meta = dict(
            tol=self.sp_tol.value(),
            checked_at=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self.undo_stack = []
        self._fix_entries = []      # a full check is the new truth
        self._reset_dirty()
        self._reload_and_refresh()
        self._show_results()

    # ----------------------------------------------------- exceptions
    def _prep_store(self):
        """Point the store at the checked layer's own exception table."""
        self.store.refresh_path()
        if self.src_layer is not None:
            self.store.set_source(self.src_layer.name())

    def _reload_and_refresh(self, msg=None):
        self._prep_store()
        try:
            self.store.load()
        except Exception as e:
            msg = "Could not read exceptions: %s" % e
        if self.src_layer is not None:
            self.store.annotate(self.errors, self.src_layer)
        self._rebuild_rule_combo()
        self._refresh(msg)

    def _passes(self, e):
        """Table/map filter (rule, minimum size, text search)."""
        rule = self.cmb_rule.currentData()
        if rule and e["type"] != rule:
            return False
        if e["size"] < self.sp_minsize.value():
            return False
        q = self.ed_search.text().strip().lower()
        if q:
            hay = " ".join(str(x) for x in (
                e["type"], "" if e["a"] is None else e["a"],
                "" if e["b"] is None else e["b"], e["note"],
                e.get("exc_reason") or ""))
            if q not in hay.lower():
                return False
        return True

    def _visible(self):
        show = self.chk_show_exc.isChecked()
        show_fixed = self.chk_show_fixed.isChecked()
        for i, e in enumerate(self.errors):
            e["_idx"] = i
        return [(i, e) for i, e in enumerate(self.errors)
                if (show_fixed or not e.get("fixed"))
                and (show or not e.get("exception")) and self._passes(e)]

    def _rebuild_rule_combo(self):
        keep = self.cmb_rule.currentData()
        counts = {}
        for e in self.errors:
            if e.get("fixed"):
                continue
            counts[e["type"]] = counts.get(e["type"], 0) + 1
        self.cmb_rule.blockSignals(True)
        self.cmb_rule.clear()
        self.cmb_rule.addItem("All rules", None)
        for t in sorted(counts):
            self.cmb_rule.addItem("%s (%d)" % (t, counts[t]), t)
        i = self.cmb_rule.findData(keep)
        self.cmb_rule.setCurrentIndex(i if i >= 0 else 0)
        self.cmb_rule.blockSignals(False)

    def _refresh(self, msg=None):
        vis = self._visible()
        self._fill_table(vis)
        if self.src_layer is not None:
            self.result_layers = checker.sync_layers(
                self.src_layer, [e for _, e in vis], self.result_layers,
                self.cmb_gapview.currentData())
            for lyr in self.result_layers.values():
                if lyr.id() not in self._connected:
                    lyr.selectionChanged.connect(self._on_map_selection_changed)
                    self._connected.add(lyr.id())
        active = {}
        n_exc = n_fixed = 0
        for e in self.errors:
            if e.get("fixed"):
                n_fixed += 1
            elif e.get("exception"):
                n_exc += 1
            else:
                active[e["type"]] = active.get(e["type"], 0) + 1
        if active:
            summary = "Found: " + ", ".join("%s=%d" % kv for kv in active.items())
        else:
            summary = "No errors found."
        if n_exc:
            summary += " | exceptions: %d" % n_exc
        if n_fixed:
            summary += " | fixed: %d" % n_fixed
        total_active = sum(active.values())
        shown_active = sum(1 for _, e in vis
                           if not e.get("exception") and not e.get("fixed"))
        if shown_active != total_active:
            summary += " | shown: %d of %d" % (shown_active, total_active)
        self.lbl.setText((msg + "  " if msg else "") + summary)
        if getattr(self, "tabs", None) is not None:
            self._set_results_title(total_active)
        self._update_buttons()
        self._update_gap_highlight()

    def _update_buttons(self):
        sel = self._selected_errors()
        n_act = sum(1 for e in sel if not e.get("exception"))
        n_exc = sum(1 for e in sel if e.get("exception"))
        self.btn_mark.setText("Mark as exception (%d)" % n_act if n_act
                              else "Mark as exception")
        self.btn_restore.setText("Restore (%d)" % n_exc if n_exc else "Restore")
        self.btn_undo.setEnabled(bool(self.undo_stack))
        self.btn_mark.setEnabled(bool(self.errors))
        self.btn_restore.setEnabled(bool(self.errors))
        self.btn_export.setEnabled(bool(self.errors))
        self.btn_fix.setEnabled(bool(self.errors))
        self._update_undo_buttons()

    # ------------------------------------------- selection (table + map)
    def _row_err_idx(self, r):
        item = self.table.item(r, 0)
        if item is None:
            return None
        v = item.data(IDX_ROLE)
        return int(v) if v is not None else None

    def _table_idx(self):
        rows = {i.row() for i in self.table.selectionModel().selectedRows()}
        out = {self._row_err_idx(r) for r in rows}
        out.discard(None)
        return out

    def _map_idx(self):
        idx = set()
        for lyr in self.result_layers.values():
            try:
                if not checker._alive(lyr):
                    continue
                for f in lyr.selectedFeatures():
                    try:
                        idx.add(int(f["err_id"]))
                    except (TypeError, ValueError):
                        _log.debug("Ignored error", exc_info=True)
            except RuntimeError:
                _log.debug("Ignored error", exc_info=True)
        return idx

    def _selected_errors(self):
        idx = self._table_idx() | self._map_idx()
        return [self.errors[i] for i in sorted(idx) if i < len(self.errors)]

    def _select_rows_for(self, idx_set):
        model = self.table.model()
        sm = self.table.selectionModel()
        sm.clearSelection()
        first = None
        for r in range(self.table.rowCount()):
            if self._row_err_idx(r) in idx_set:
                sm.select(model.index(r, 0),
                          QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
                if first is None:
                    first = r
        if first is not None:
            self.table.scrollTo(model.index(first, 0))

    def _push_selection_to_map(self, idx_set):
        if self._hl_hidden:
            idx_set = set()             # highlight hidden by right-click: keep the layers unselected
        for lyr in self.result_layers.values():
            try:
                if not checker._alive(lyr):
                    continue
                ids = []
                for f in lyr.getFeatures():
                    try:
                        if int(f["err_id"]) in idx_set:
                            ids.append(f.id())
                    except (TypeError, ValueError):
                        _log.debug("Ignored error", exc_info=True)
                lyr.selectByIds(ids)
            except RuntimeError:
                _log.debug("Ignored error", exc_info=True)

    def _on_map_selection_changed(self, *args):
        if self._syncing:
            return
        snd = self.sender()
        if snd is not None and snd not in self.result_layers.values():
            return
        self._hl_hidden = False
        self._syncing = True
        try:
            self._select_rows_for(self._map_idx())
        finally:
            self._syncing = False
        self._update_buttons()
        self._update_gap_highlight()
        self._follow_selection()

    def mark_selected(self):
        errs = [e for e in self._selected_errors() if not e.get("exception")]
        if not errs:
            self.lbl.setText("Select one or more active errors in the table first.")
            return
        reason, ok = QInputDialog.getText(
            self, "Mark as exception", "Reason (optional):")
        if not ok:
            return
        try:
            self._prep_store()
            batch = self.store.add(self.src_layer, errs, reason.strip())
        except Exception as e:
            self.lbl.setText("Could not save exceptions: %s" % e)
            return
        self.undo_stack.append(("mark", batch))
        self._reload_and_refresh("Marked %d as exception." % len(errs))

    def restore_selected(self):
        errs = [e for e in self._selected_errors() if e.get("exception")]
        if not errs:
            self.lbl.setText("Tick 'Show exceptions' and select exception rows to restore.")
            return
        ids = [e["exc_item"]["id"] for e in errs]
        try:
            self._prep_store()
            self.store.set_restored(ids, True)
        except Exception as e:
            self.lbl.setText("Could not restore: %s" % e)
            return
        self.undo_stack.append(("restore", ids))
        self._reload_and_refresh("Restored %d." % len(ids))

    def undo_last(self):
        if not self.undo_stack:
            return
        kind, payload = self.undo_stack.pop()
        try:
            self._prep_store()
            if kind == "mark":
                self.store.delete_batch(payload)
                msg = "Undid exception marking."
            else:
                self.store.set_restored(payload, False)
                msg = "Undid restore."
        except Exception as e:
            self.lbl.setText("Undo failed: %s" % e)
            return
        self._reload_and_refresh(msg)

    def _exc_alive(self):
        if self._exc_layer is None:
            return False
        try:
            return QgsProject.instance().mapLayer(self._exc_layer.id()) is not None
        except RuntimeError:
            return False

    def _apply_exc_filter(self):
        """Show only this session's exceptions unless 'reuse' is ticked."""
        if self._exc_alive():
            try:
                self._exc_layer.setSubsetString(self.store.subset_filter())
            except RuntimeError:
                _log.debug("Ignored error", exc_info=True)

    def _on_reuse_toggled(self, checked):
        self.store.reuse_saved = bool(checked)
        self._apply_exc_filter()
        if self.errors:
            self._reload_and_refresh(
                "Reusing saved exceptions." if checked else "Exceptions limited to this session.")

    def _close_exc_layer(self):
        if self._exc_alive():
            try:
                if not self._exc_layer.isEditable():
                    QgsProject.instance().removeMapLayer(self._exc_layer.id())
            except RuntimeError:
                _log.debug("Ignored error", exc_info=True)
        self._exc_layer = None
        self._exc_src = None

    def _open_exc_for(self, layer):
        self.store.refresh_path()
        self.store.set_source(layer.name())
        self.store.ensure()
        self._exc_layer = self.iface.addVectorLayer(
            self.store._uri(), "Topology exceptions - %s" % layer.name(), "ogr")
        self._exc_src = layer.name()
        self._apply_exc_filter()

    def _sync_exc_table(self):
        """If an exceptions table is open, make it follow the selected layer."""
        if self._exc_layer is None:
            return
        if not self._exc_alive():
            self._exc_layer = None
            return
        layer = self.cmb_layer.currentLayer()
        if layer is None or layer.name() == self._exc_src:
            return
        try:
            self._close_exc_layer()
            self._open_exc_for(layer)
        except Exception as e:
            self.lbl.setText("Cannot switch exceptions table: %s" % e)

    def fix_selected(self):
        if self.src_layer is None or not self.errors:
            return
        if self._task is not None and self._fix_dlg is None:
            self.lbl.setText("Wait for the running check to finish.")
            return
        sel = [e for e in self._selected_errors()
               if not e.get("exception") and not e.get("fixed")]
        if self._fix_dlg is not None:
            # dialog already open: it follows the selection by itself; just bring it forward
            if self._fix_dlg.has_review():
                self.lbl.setText("Finish or close the overlap review first.")
            else:
                self._fix_dlg.sync_selection()
            self._fix_dlg.raise_()
            self._fix_dlg.activateWindow()
            return
        if not sel:
            self.lbl.setText("Select the errors to fix in the table or on the map first.")
            return
        layer = self.src_layer
        dlg = FixDialog(self.iface, layer, sel, self.iface.mainWindow(),
                        provider=self._fix_candidates)
        dlg.setWindowModality(Qt.WindowModality.NonModal)      # the map stays usable while fixing
        dlg.applied.connect(lambda lyr=layer, d=dlg: self._on_fix_applied(lyr, list(d.errors)))
        dlg.finished.connect(lambda _r, d=dlg, lyr=layer: self._on_fix_closed(d, lyr))
        self._fix_dlg = dlg
        dlg.show()
        dlg.raise_()

    def _fix_candidates(self):
        """The errors the Fix window may work on: what is selected right now."""
        return [e for e in self._selected_errors()
                if not e.get("exception") and not e.get("fixed")]

    def _follow_selection(self):
        """Keep an open Fix window in step with the selection (before and after a fix)."""
        dlg = self._fix_dlg
        if dlg is not None:
            dlg.sync_selection()

    # ------------------------------------------------- undo / redo of fixes
    def _hook_undo(self, layer):
        """Follow the undo stack of the checked layer so the buttons stay current."""
        if self._undo_layer_id == layer.id():
            return
        try:
            if self._undo_stack is not None:
                self._undo_stack.indexChanged.disconnect(self._update_undo_buttons)
                self._undo_stack.indexChanged.disconnect(self._on_undo_index)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        try:
            if self._hooked_layer is not None:
                self._hooked_layer.afterCommitChanges.disconnect(self._on_layer_committed)
                self._hooked_layer.afterRollBack.disconnect(self._on_layer_rolled_back)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        for sig, slot in self._edit_signals(self._hooked_layer):
            try:
                sig.disconnect(slot)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        self._hooked_layer = None
        self._reset_dirty()
        try:
            layer.afterCommitChanges.connect(self._on_layer_committed)
            layer.afterRollBack.connect(self._on_layer_rolled_back)
            self._hooked_layer = layer
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        for sig, slot in self._edit_signals(layer):
            try:
                sig.connect(slot)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        try:
            self._undo_stack = layer.undoStack()
            self._undo_stack.indexChanged.connect(self._update_undo_buttons)
            self._undo_stack.indexChanged.connect(self._on_undo_index)
            self._undo_layer_id = layer.id()
        except Exception:
            self._undo_stack, self._undo_layer_id = None, None
        self._update_undo_buttons()

    def _update_undo_buttons(self, *_):
        layer = self.src_layer
        if layer is None:
            self.btn_undo_fix.setEnabled(False)
            self.btn_redo_fix.setEnabled(False)
            return
        can_u, ut, can_r, rt = fixer.undo_info(layer)
        self.btn_undo_fix.setEnabled(can_u)
        self.btn_redo_fix.setEnabled(can_r)
        self.btn_undo_fix.setToolTip(
            "Undo: %s" % ut if can_u else
            "Nothing to undo (this only undoes Topokeun fixes; "
            "use QGIS Edit > Undo for other edits)")
        self.btn_redo_fix.setToolTip("Redo: %s" % rt if can_r else "Nothing to redo")

    def undo_fix(self):
        self._sync_changed = False
        if self.src_layer is not None and fixer.undo_fix(self.src_layer):
            self.iface.mapCanvas().refresh()
            self._flush_dirty("Fix undone. ")

    def redo_fix(self):
        self._sync_changed = False
        if self.src_layer is not None and fixer.redo_fix(self.src_layer):
            self.iface.mapCanvas().refresh()
            self._flush_dirty("Fix redone. ")

    # ---------------------------------- local verification of fixes (no re-run)
    def _on_fix_applied(self, layer, cands):
        """A fix was written: test ONLY the errors it targeted, using the few
        features around each one, and mark the solved ones as fixed. The map
        markers of solved errors disappear; nothing else is recomputed."""
        if layer is not self.src_layer:
            return
        try:
            idx = layer.undoStack().index()
        except Exception:
            idx = None
        # a new fix cancels the redo branch of the undo stack: forget undone fixes
        self._fix_entries = [en for en in self._fix_entries if en["active"]]
        cands = [e for e in cands if not e.get("fixed") and not e.get("exception")]
        t_ok = bool(self.boxes["t_ok"][0].isChecked()) if "t_ok" in self.boxes else False
        try:
            solved, present, unknown = verify.verify_errors(
                layer, cands, self.sp_tol.value(), self.sp_len.value(), t_ok)
        except Exception as ex:
            self._flush_dirty("Fix applied, but could not verify it locally (%s). "
                              "Press Run to re-check." % ex)
            return
        for e in solved:
            e["fixed"] = True
        if solved and idx is not None:
            try:
                text = layer.undoStack().text(idx - 1)
            except Exception:
                text = None
            self._fix_entries.append(dict(index=idx, errs=solved, active=True, text=text))
        msg = "Fix applied: %d of %d error(s) solved" % (len(solved), len(cands))
        left = len(present) + len(unknown)
        if left:
            msg += ", %d still present (or could not be verified)" % left
        self._flush_dirty(msg + ". ")      # also look for errors the fix created

    # ------------------------------------ tracking edits for local re-checks
    def _edit_signals(self, layer):
        if layer is None:
            return []
        try:
            return [(layer.geometryChanged, self._on_geom_changed),
                    (layer.featureAdded, self._on_feat_added),
                    (layer.featureDeleted, self._on_feat_deleted)]
        except Exception:
            return []

    def _reset_dirty(self):
        self._dirty_rect = None
        self._dirty_fids = set()
        try:
            self._dirty_timer.stop()
            self._update_recheck_button()
        except Exception:
            _log.debug("Ignored error", exc_info=True)

    def _update_recheck_button(self):
        n = len(self._dirty_fids)
        self.btn_recheck.setText("Re-check edits (%d)" % n if n else "Re-check edits")
        self.btn_recheck.setEnabled(bool(n) and self.src_layer is not None)

    def _original_geom(self, layer, fid):
        """Geometry as stored in the provider (before the edit buffer)."""
        if fid < 0:
            return None
        try:
            it = layer.dataProvider().getFeatures(QgsFeatureRequest(fid))
            f = QgsFeature()
            if it.nextFeature(f):
                return f.geometry()
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        return None

    def _mark_dirty(self, fid, *geoms):
        layer = self._hooked_layer
        if layer is None or layer is not self.src_layer:
            return
        self._dirty_fids.add(fid)
        for g in geoms:
            try:
                if g is not None and not g.isNull() and not g.isEmpty():
                    bb = QgsRectangle(g.boundingBox())
                    if self._dirty_rect is None:
                        self._dirty_rect = bb
                    else:
                        self._dirty_rect.combineExtentWith(bb)
            except Exception:
                _log.debug("Ignored error", exc_info=True)
        self._update_recheck_button()
        if self.chk_auto.isChecked():
            self._dirty_timer.start(700)       # wait until the edits stop

    def _on_geom_changed(self, fid, geom):
        layer = self._hooked_layer
        if layer is not None:
            self._mark_dirty(fid, geom, self._original_geom(layer, fid))

    def _on_feat_added(self, fid):
        layer = self._hooked_layer
        if layer is None:
            return
        try:
            g = layer.getFeature(fid).geometry()
        except Exception:
            g = None
        self._mark_dirty(fid, g)

    def _on_feat_deleted(self, fid):
        layer = self._hooked_layer
        if layer is not None:
            self._mark_dirty(fid, self._original_geom(layer, fid))

    def _on_auto_toggled(self, on):
        if on and self._dirty_fids:
            self._dirty_timer.start(700)

    def _flush_dirty(self, prefix=""):
        """Re-check ONLY the edited area (no full run): verify the errors there,
        find the errors the edits created, update list + markers."""
        self._dirty_timer.stop()
        layer = self.src_layer
        rect, fids = self._dirty_rect, set(self._dirty_fids)
        if layer is None or (rect is None and not fids):
            if prefix:
                self._reload_and_refresh(prefix.strip())
            return
        if self._task is not None:           # a full check is running: try later
            self._dirty_timer.start(700)
            return
        self._reset_dirty()
        kind = checker.layer_kind(layer)
        opts = {k: cb.isChecked() for k, (cb, kinds) in self.boxes.items()
                if kind in kinds}
        t_ok = bool(opts.get("t_ok", False))
        try:
            res = recheck.recheck_region(
                layer, self.errors, rect, fids, opts, self.sp_tol.value(),
                self.sp_area.value(), self.sp_len.value(),
                aoi_layer=self.cmb_aoi.currentLayer(), t_ok=t_ok)
        except Exception as ex:
            QgsMessageLog.logMessage("Local re-check failed: %s" % ex,
                                     "Topokeun - Topology Checker", Qgis.MessageLevel.Warning)
            self._reload_and_refresh(prefix + "Local re-check failed (%s) - press Run." % ex)
            return
        for e in res["solved"]:
            e["fixed"] = True
        for e in res["reappeared"]:
            e["fixed"] = False
        self.errors.extend(res["added"])
        bits = []
        if res["solved"]:
            bits.append("%d solved" % len(res["solved"]))
        if res["added"]:
            bits.append("%d new" % len(res["added"]))
        if res["reappeared"]:
            bits.append("%d back" % len(res["reappeared"]))
        msg = prefix + "Edited area re-checked: " + (", ".join(bits) if bits else "no change")
        if res["too_big"]:
            msg += " (area too large to search for new errors - press Run)"
        elif kind == "poly" and opts.get("gaps"):
            msg += " (gaps are not re-detected locally)"
        self._reload_and_refresh(msg + ".")

    def _on_undo_index(self, *_):
        """Undo/redo of a fix (from any button or Ctrl+Z): flip the 'fixed' flag
        of the errors that fix solved. Nothing is recomputed."""
        layer = self.src_layer
        if layer is None or not self._fix_entries:
            return
        try:
            stack = layer.undoStack()
            if stack.count() == 0:       # stack cleared by save/rollback: handled below
                return
            now = stack.index()
        except Exception:
            return
        changed = None
        for en in self._fix_entries:
            should = now >= en["index"]
            if should and not en["active"] and en.get("text") is not None \
                    and stack.text(en["index"] - 1) != en["text"]:
                continue        # a different command took its place: that fix is gone
            if should != en["active"]:
                for e in en["errs"]:
                    e["fixed"] = should
                en["active"] = should
                changed = "Fix redone" if should else "Fix undone"
        if changed:
            self._sync_changed = True
            self._reload_and_refresh(changed + " - list and markers updated (no re-check).")

    def _on_layer_committed(self, *_):
        # edits saved: the fixes are permanent, the undo stack is gone. Features
        # added in the edit buffer got their real ids now, so errors that point
        # at the temporary (negative) ids are re-detected around their location.
        self._fix_entries = []
        self._reset_dirty()
        stale = [e for e in self.errors
                 if (e["a"] is not None and e["a"] < 0)
                 or (e["b"] is not None and e["b"] < 0)]
        if not stale:
            return
        rect = None
        for e in stale:
            bb = QgsRectangle(e["geom"].boundingBox())
            if rect is None:
                rect = bb
            else:
                rect.combineExtentWith(bb)
        gone = {id(e) for e in stale}
        self.errors = [e for e in self.errors if id(e) not in gone]
        self._dirty_rect, self._dirty_fids = rect, set()
        self._flush_dirty("Edits saved. ")

    def _on_layer_rolled_back(self, *_):
        # edits discarded: every fix is gone, its errors are back
        self._reset_dirty()
        restored = False
        for en in self._fix_entries:
            if en["active"]:
                for e in en["errs"]:
                    e["fixed"] = False
                restored = True
        self._fix_entries = []
        if restored:
            self._reload_and_refresh("Edits discarded - fixed errors are back in the list.")

    def _schedule_recheck(self, msg):
        """Re-run the check once, shortly after the last undo/redo click."""
        self.lbl.setText("%s - re-checking…" % msg)
        self._recheck_timer.start(700)

    def _do_recheck(self):
        if self._task is not None:        # a check is running: try again a bit later
            self._recheck_timer.start(700)
            return
        layer = self.src_layer
        if layer is None:
            return
        try:
            self.cmb_layer.setLayer(layer)
            self.run()
        except RuntimeError:
            _log.debug("Ignored error", exc_info=True)

    def _on_fix_closed(self, dlg, layer):
        self._fix_dlg = None    # solved errors were already marked when the fix was applied

    def open_exceptions(self):
        layer = self.cmb_layer.currentLayer()
        if layer is None:
            self.lbl.setText("Select a layer first.")
            return
        try:
            if self._exc_alive() and self._exc_src == layer.name():
                self.iface.setActiveLayer(self._exc_layer)
            else:
                self._close_exc_layer()
                self._open_exc_for(layer)
        except Exception as e:
            self.lbl.setText("Cannot open exceptions table: %s" % e)
            return
        self.lbl.setText("Exceptions for '%s' (file: %s)" % (layer.name(), self.store.path))

    # ---------------------------------------------------------- export
    def export(self):
        if not self.errors or self.src_layer is None:
            self.lbl.setText("Nothing to export - run a check first.")
            return
        path, flt = QFileDialog.getSaveFileName(
            self, "Export errors", "",
            "GeoPackage (*.gpkg);;Shapefile - for ArcMap (*.shp);;CSV (*.csv)")
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext not in (".gpkg", ".shp", ".csv"):
            ext = (".shp" if "Shapefile" in flt else
                   ".csv" if "CSV" in flt else ".gpkg")
            path += ext
        fmt = {".gpkg": "gpkg", ".shp": "shp", ".csv": "csv"}[ext]
        try:
            errs = [e for e in self.errors if not e.get("fixed")]
            if self.chk_exp_filtered.isChecked():
                errs = [e for e in errs if self._passes(e)]
            msg = exporter.export_errors(
                path, fmt, self.src_layer, errs,
                self.chk_inc_exc.isChecked(), self.last_meta,
                include_edges=self.chk_exp_edges.isChecked())
        except Exception as e:
            self.lbl.setText("Export failed: %s" % e)
            return
        self.lbl.setText(msg)

    def _fill_table(self, vis):
        """vis: [(index in self.errors, error)]."""
        self._syncing = True
        t = self.table
        t.setUpdatesEnabled(False)
        t.setSortingEnabled(False)     # keep insertion order while filling
        t.setRowCount(0)
        t.setRowCount(len(vis))
        grey = QBrush(QColor(128, 128, 128))
        for r, (i, e) in enumerate(vis):
            size = ("%.4f %s" % (e["size"], e["unit"])) if e["size"] > 0 else ""
            status = ""
            if e.get("fixed"):
                status = "fixed"
            elif e.get("exception"):
                status = "exception" + (": %s" % e["exc_reason"] if e.get("exc_reason") else "")
            items = [
                QTableWidgetItem(e["type"]),
                _NumItem("" if e["a"] is None else str(e["a"])),
                _NumItem("" if e["b"] is None else str(e["b"])),
                _NumItem(size),
                QTableWidgetItem(e["note"]),
                QTableWidgetItem(status),
            ]
            items[0].setData(IDX_ROLE, i)
            items[1].setData(SORT_ROLE, -1 if e["a"] is None else e["a"])
            items[2].setData(SORT_ROLE, -1 if e["b"] is None else e["b"])
            items[3].setData(SORT_ROLE, e["size"])
            for c, it in enumerate(items):
                if e.get("exception") or e.get("fixed"):
                    it.setForeground(grey)
                if it.text():
                    it.setToolTip(it.text())   # full text when a cell is elided
                t.setItem(r, c, it)
        t.setSortingEnabled(True)      # re-applies the header's sort order
        t.setUpdatesEnabled(True)
        self._syncing = False

    def _update_gap_highlight(self):
        """Draw the selected errors on the map with thick strokes (halo + core) so even
        a sliver 1 mm wide is visible; for a handful of errors also a marker that
        stays the same size on screen, to find a tiny one. (Name kept: used from
        several places.)"""
        if self._gap_hl is None:
            self._gap_hl = Highlighter(self.iface.mapCanvas())
        self._gap_hl.clear()
        if self.src_layer is None or self._hl_hidden:
            return
        sel = [e for e in self._selected_errors() if e.get("geom") is not None]
        if not sel or len(sel) > 100:
            return
        markers = [(e["x"], e["y"]) for e in sel] if len(sel) <= 12 else None
        if not self._hl_hint_shown:
            self._hl_hint_shown = True
            self._status("Tip: right-click a row in the results table to hide the highlight.", 8000)
        self._gap_hl.show([e["geom"] for e in sel], self.src_layer,
                          QColor(255, 0, 0, 255), QColor(255, 0, 0, 55),
                          markers=markers, use_prefs=True)

    # ----------------------------------------------- hide / show the highlight
    def eventFilter(self, obj, ev):
        """Right-click on the results table hides the highlight. The click is swallowed,
        so the selection (and with it the zoom to the error) does not change."""
        if obj is self.table.viewport():
            t = ev.type()
            if t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                     QEvent.Type.MouseButtonDblClick) and ev.button() == Qt.MouseButton.RightButton:
                if t == QEvent.Type.MouseButtonPress:
                    self._hide_highlight()
                return True
            if t == QEvent.Type.ContextMenu:
                return True
        return super().eventFilter(obj, ev)

    def _status(self, text, ms=5000):
        try:
            self.iface.statusBarIface().showMessage(text, ms)
        except Exception:
            _log.debug("Ignored error", exc_info=True)

    def _hide_highlight(self):
        """Remove the highlight from the map (the rubber bands AND the yellow selection of
        the result layers) without touching the table selection or the map extent."""
        self._hl_hidden = True
        self.clear_gap_highlight()
        self._syncing = True            # removing the layer selection must not reach the table
        try:
            for lyr in self.result_layers.values():
                try:
                    if checker._alive(lyr):
                        lyr.removeSelection()
                except RuntimeError:
                    _log.debug("Ignored error", exc_info=True)
        finally:
            self._syncing = False
        self._status("Highlight hidden - left-click a row to show it again.")

    def _on_cell_clicked(self, _row, _col):
        """Left-click: if the highlight was hidden, show it again (no zoom, no new selection)."""
        if not self._hl_hidden:
            return
        self._hl_hidden = False
        self._syncing = True
        try:
            self._push_selection_to_map(self._table_idx())
        finally:
            self._syncing = False
        self._update_gap_highlight()

    def clear_gap_highlight(self):
        if self._gap_hl is not None:
            self._gap_hl.clear()

    def _on_double_click(self, row, _col):
        """Click = zoom to the error; double-click = zoom in closer (again and again);
        Shift+double-click = back out."""
        if self.src_layer is None:
            return
        idx = self._row_err_idx(row)
        if idx is None or idx >= len(self.errors):
            return
        zoom_out = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
        try:
            scale = zoom_closer(self.iface, self.src_layer, self.errors[idx],
                                0.5 if zoom_out else 2.0)
            self.iface.statusBarIface().showMessage(
                "Zoom 1:%d  -  double-click again to zoom closer, "
                "Shift+double-click to zoom out" % round(scale), 5000)
        except Exception:
            _log.debug("Ignored error", exc_info=True)

    def _on_select(self):
        if self._syncing:
            return
        self._hl_hidden = False         # a new selection draws its highlight again
        self._syncing = True
        try:
            self._push_selection_to_map(self._table_idx())
        finally:
            self._syncing = False
        self._update_buttons()
        self._update_gap_highlight()
        self._follow_selection()
        rows = self.table.selectionModel().selectedRows()
        if not rows or self.src_layer is None:
            return
        idx = self._row_err_idx(rows[0].row())
        if idx is None or idx >= len(self.errors):
            return
        e = self.errors[idx]
        zoom_to(self.iface, self.src_layer, e["geom"], flash=True)
