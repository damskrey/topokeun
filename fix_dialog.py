# -*- coding: utf-8 -*-
"""Dialogs for the fixes: multipart, gaps, overlap review and the settings
(attribute rules + overlap priority)."""
import json

from qgis.PyQt.QtCore import Qt, QEvent, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QRadioButton,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
    QScrollArea, QFrame, QListWidget, QListWidgetItem, QSplitter,
)
from qgis.core import (
    QgsCoordinateTransform, QgsGeometry, QgsPointXY, QgsProject, QgsSettings,
    QgsWkbTypes,
)
from qgis.gui import QgsRubberBand

from . import checker, fixer, profile as prof
from .highlight import Highlighter
from . import ui_prefs
import logging

_log = logging.getLogger(__name__)

GEOM_KEY = "Topokeun/geom/"


def run_dialog(dlg):
    return (getattr(dlg, "exec_", None) or dlg.exec)()


def place_dialog(dlg, key, w, h, main=None):
    """Restore the size/position the user left it at; otherwise open small, at the
    right edge of the QGIS window (away from the map centre)."""
    try:
        geom = QgsSettings().value(GEOM_KEY + key, None)
        if geom is not None and dlg.restoreGeometry(geom):
            return
    except Exception:
        _log.debug("Ignored error", exc_info=True)
    dlg.resize(w, h)
    try:
        if main is not None:
            g = main.geometry()
            dlg.move(max(g.left(), g.right() - w - 12), g.top() + 70)
    except Exception:
        _log.debug("Ignored error", exc_info=True)


def remember_dialog(dlg, key):
    try:
        QgsSettings().setValue(GEOM_KEY + key, dlg.saveGeometry())
    except Exception:
        _log.debug("Ignored error", exc_info=True)


def zoom_closer(iface, layer, error, factor=2.0):
    """Double-click on an error: centre on it and zoom `factor` times closer (repeatable;
    factor < 1 zooms out). The centre is the error's representative point, which lies
    ON the error, so a long thin sliver is not lost in the middle of its bounding box.
    Returns the new scale denominator."""
    canvas = iface.mapCanvas()
    xf = QgsCoordinateTransform(
        layer.crs(), canvas.mapSettings().destinationCrs(), QgsProject.instance())
    canvas.setCenter(xf.transform(QgsPointXY(error["x"], error["y"])))
    canvas.zoomScale(ui_prefs.next_scale(canvas.scale(), factor))
    canvas.refresh()
    return canvas.scale()


def zoom_to(iface, layer, geom, flash=True):
    """Zoom the map to an error. How tight is a display preference (Settings tab).
    Tiny errors and points go to a fixed close scale instead of staying far away."""
    canvas = iface.mapCanvas()
    g = QgsGeometry(geom)
    g.transform(QgsCoordinateTransform(
        layer.crs(), canvas.mapSettings().destinationCrs(), QgsProject.instance()))
    rect = g.boundingBox()
    pad, min_scale = ui_prefs.zoom_params()
    if ui_prefs.grow_for_zoom(rect, pad, canvas.mapUnitsPerPixel()):
        canvas.setExtent(rect)
        try:
            if canvas.scale() < min_scale:        # tiny error: do not zoom absurdly far in
                canvas.zoomScale(min_scale)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
    else:                                          # a point: centre on it at the close scale
        canvas.setCenter(rect.center())
        try:
            canvas.zoomScale(min_scale)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
    canvas.refresh()
    if flash:
        try:
            canvas.flashGeometries([geom], layer.crs())
        except Exception:
            _log.debug("Ignored error", exc_info=True)


POLICY_ITEMS = [("Copy from source", "copy"), ("Empty", "null"),
                ("Default of the layer", "default"), ("Expression", "expr")]
PRIORITY_ITEMS = [
    ("No rule (decide manually)", "none"),
    ("Field value order", "field"),
    ("Expression (smaller number wins)", "expr"),
    ("Larger feature wins", "larger"),
    ("Smaller feature wins", "smaller"),
]


# ====================================================================== main
class FixDialog(QDialog):
    applied = pyqtSignal()      # a fix was written to the layer (the dock verifies it locally)

    def __init__(self, iface, layer, errors, parent=None, provider=None):
        super().__init__(parent)
        self.iface, self.layer = iface, layer
        # provider() -> the errors selected RIGHT NOW in the plugin. It is the single
        # source of truth: the dialog re-reads it, so it can never act on a stale list.
        self._provider = provider
        self.did_apply = False
        self._review = None
        self._applied_index = None
        self._hl = Highlighter(iface.mapCanvas())     # preview of the planned gap fills
        self.errors = list(errors)
        self.mp, self.gaps, self.ovs, self.dang, self.pseudo = [], [], [], [], []
        self.selfov, self.inter, self.dup, self.outside = [], [], [], []
        self.lov = []
        self.invalid = []
        self._split_errors(errors)
        self._kind = checker.layer_kind(layer)
        self._actions = []        # (button, list of errors it works on)
        self._tab_counts = []     # (tab title, list of errors) of each fix tab, in tab order
        self.blocker = fixer.fix_blocker(layer)
        self.setWindowTitle("Fix errors - %s" % layer.name())
        place_dialog(self, "fix2", 460, 400, iface.mainWindow())
        self.setMinimumSize(300, 220)

        lay = QVBoxLayout(self)
        self.lbl_info = QLabel(self._info_text())
        self.lbl_info.setWordWrap(True)
        lay.addWidget(self.lbl_info)
        if self.blocker:
            warn = QLabel("<b>%s</b>" % self.blocker)
            warn.setStyleSheet("color: #b00020;")
            warn.setWordWrap(True)
            lay.addWidget(warn)

        self.tabs = QTabWidget()
        # tabs on top, log below, with a draggable divider between them
        self._vsplit = QSplitter(Qt.Orientation.Vertical)
        self._vsplit.setChildrenCollapsible(False)
        lay.addWidget(self._vsplit, 1)
        self._vsplit.addWidget(self.tabs)
        # fix tabs first, the settings last: that is the order you work in
        self._build_multipart_tab()
        if self._kind == "poly":
            self._build_gap_tab()
            self._build_overlap_tab()
            self._build_invalid_tab()
        elif self._kind == "line":
            self._build_dangle_tab()
            self._build_pseudo_tab()
            self._build_selfov_tab()
            self._build_inter_tab()
            self._build_lineov_tab()
        elif self._kind == "point":
            self._build_dup_tab()
            self._build_outside_tab()
        self._build_attr_tab()
        self._goto_first_tab_with_errors()
        self.tabs.currentChanged.connect(lambda *_: self._hl.clear())

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(40)
        self._vsplit.addWidget(self.log)
        self._vsplit.setStretchFactor(0, 3)
        self._vsplit.setStretchFactor(1, 1)
        self._vsplit.setSizes([260, 90])
        self._vsplit.setHandleWidth(10)
        self._vsplit.setStyleSheet(
            "QSplitter::handle:vertical { background: palette(mid); margin: 3px 80px; border-radius: 2px; }")
        self._vsplit.handle(1).setToolTip("Drag up or down to give the log more (or less) room")
        try:                          # restore the divider where the user left it
            st = QgsSettings().value(GEOM_KEY + "fix2_split", None)
            if st is not None:
                self._vsplit.restoreState(st)
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        row = QHBoxLayout()
        self.btn_undo = QPushButton("Undo fix")
        self.btn_redo = QPushButton("Redo fix")
        self.btn_undo.clicked.connect(self._undo)
        self.btn_redo.clicked.connect(self._redo)
        b_save = QPushButton("Save log…")
        b_save.clicked.connect(self._save_log)
        b_close = QPushButton("Close")
        b_close.clicked.connect(self.accept)
        for b in (self.btn_undo, self.btn_redo, b_save):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)

        self._load_widgets(prof.load_profile(layer))
        self._action_buttons = [b for b, _ in self._actions]
        self._buttons_enabled = True
        self._set_actions_enabled(True)
        self._update_undo_buttons()
        try:
            layer.undoStack().indexChanged.connect(self._on_undo_index)
        except Exception:
            _log.debug("Ignored error", exc_info=True)

    @staticmethod
    def _scrolled(w):
        """Tab page inside a scroll area: the dialog can then be shrunk freely
        (the page scrolls) instead of being held open by its tallest tab."""
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setWidget(w)
        return sa

    # ------------------------------------------------------------ tabs
    def _build_multipart_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel(
            "Multipart features become single part.\n"
            "- Parts that touch/overlap (polygons) or join end to end (lines) are "
            "merged back into one geometry.\n"
            "- Otherwise the largest part keeps the original feature; every other "
            "part becomes a new feature with the original attributes (see Settings "
            "for IDs and calculated fields).")
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        row = QHBoxLayout()
        self.btn_mp_prev = QPushButton("Preview")
        self.btn_mp_apply = QPushButton("Apply")
        self.btn_mp_prev.clicked.connect(lambda: self._preview(fixer.plan_multipart(self.layer, self.mp)))
        self.btn_mp_apply.clicked.connect(lambda: self._apply(fixer.plan_multipart(self.layer, self.mp)))
        row.addWidget(self.btn_mp_prev)
        row.addWidget(self.btn_mp_apply)
        v.addLayout(row)
        v.addStretch(1)
        self._actions += [(self.btn_mp_prev, self.mp), (self.btn_mp_apply, self.mp)]
        self._tab_counts.append(("Multipart", self.mp))
        self.tabs.addTab(self._scrolled(w), "Multipart (%d)" % len(self.mp))

    # ------------------------------------------------- line / point tabs
    def _simple_tab(self, title, errs, text, plan_fn, extra=None):
        """Tab = explanation + optional option widgets + Preview / Apply.
        plan_fn() -> Plan (built from the current option values)."""
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        if extra is not None:
            v.addLayout(extra)
        row = QHBoxLayout()
        prev, apply_ = QPushButton("Preview"), QPushButton("Apply")
        prev.clicked.connect(lambda: self._preview(plan_fn()))
        apply_.clicked.connect(lambda: self._apply(plan_fn()))
        row.addWidget(prev)
        row.addWidget(apply_)
        v.addLayout(row)
        v.addStretch(1)
        self._actions += [(prev, errs), (apply_, errs)]
        self._tab_counts.append((title, errs))
        self.tabs.addTab(self._scrolled(w), "%s (%d)" % (title, len(errs)))

    def _field_picker(self, text, default_on):
        """Checkbox + list of the fields that must be equal. -> (layout, chk, list)"""
        box = QVBoxLayout()
        chk = QCheckBox(text)
        chk.setChecked(default_on)
        lst = QListWidget()
        lst.setMaximumHeight(120)
        lst.setToolTip("Tick the field(s) that identify 'the same thing' (e.g. road "
                       "name). Other fields (FID, ObjectID, length...) may differ.")
        pks = set(self.layer.primaryKeyAttributes())
        skip = ("fid", "id", "objectid", "oid", "gid", "uuid", "guid", "shape")
        for i, fld in enumerate(self.layer.fields()):
            if i in pks or prof._is_virtual(self.layer, i):
                continue
            it = QListWidgetItem(fld.name())
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            low = fld.name().lower()
            guess = not fld.isNumeric() and not any(low == k or low.startswith(k + "_")
                                                    for k in skip)
            it.setCheckState(Qt.CheckState.Checked if guess else Qt.CheckState.Unchecked)
            lst.addItem(it)
        lst.setEnabled(default_on)
        chk.toggled.connect(lst.setEnabled)
        box.addWidget(chk)
        box.addWidget(lst)
        return box, chk, lst

    @staticmethod
    def _picked(lst):
        return [lst.item(i).text() for i in range(lst.count())
                if lst.item(i).checkState() == Qt.CheckState.Checked]

    def _build_invalid_tab(self):
        box = QVBoxLayout()
        self.chk_inv_split = QCheckBox("Split a multipart result into separate features")
        self.chk_inv_split.setChecked(True)
        self.chk_inv_split.setToolTip(
            "A repair can turn one polygon into several (e.g. a bow-tie). On: the largest "
            "part keeps the FID and the others become new features with the same attributes.")
        box.addWidget(self.chk_inv_split)
        self._simple_tab(
            "Invalid", self.invalid,
            "Invalid polygons are repaired with makeValid, method Structure (the default of the "
            "Processing 'Fix geometries' tool): rings are made valid first, then holes are "
            "subtracted from shells. A ring that lies completely outside its shell is dropped "
            "and listed in the preview instead of becoming a new polygon. Leftover lines or "
            "points are discarded.",
            lambda: fixer.plan_invalid(self.layer, self.invalid,
                                       dict(split=self.chk_inv_split.isChecked())),
            box)

    def _build_dangle_tab(self):
        box = QVBoxLayout()
        self.rb_dg_snap = QRadioButton("Snap the dangling end to the nearest line")
        self.rb_dg_del = QRadioButton("Delete dangling lines shorter than a length")
        self.rb_dg_snap.setChecked(True)
        box.addWidget(self.rb_dg_snap)
        box.addWidget(self.rb_dg_del)
        f = QFormLayout()
        self.sp_dg_dist = QDoubleSpinBox()
        self.sp_dg_dist.setDecimals(3)
        self.sp_dg_dist.setRange(0.001, 1e6)
        self.sp_dg_dist.setValue(1.0)
        self.sp_dg_dist.setSuffix(" m")
        self.sp_dg_dist.setToolTip("Only lines closer than this are used as snap target.")
        self.chk_dg_vertex = QCheckBox("Add a vertex to the target line (real connection)")
        self.chk_dg_vertex.setChecked(True)
        self.sp_dg_len = QDoubleSpinBox()
        self.sp_dg_len.setDecimals(3)
        self.sp_dg_len.setRange(0.001, 1e6)
        self.sp_dg_len.setValue(1.0)
        self.sp_dg_len.setSuffix(" m")
        f.addRow("Search distance:", self.sp_dg_dist)
        f.addRow("Delete shorter than:", self.sp_dg_len)
        box.addLayout(f)
        box.addWidget(self.chk_dg_vertex)
        self._simple_tab(
            "Dangles", self.dang,
            "A free line end is moved onto the nearest other line within the search "
            "distance. Ends with no line in range are left alone (listed in the preview).",
            lambda: fixer.plan_dangles(self.layer, self.dang, dict(
                mode="delete" if self.rb_dg_del.isChecked() else "snap",
                dist=self.sp_dg_dist.value(), add_vertex=self.chk_dg_vertex.isChecked(),
                max_len=self.sp_dg_len.value())),
            box)

    def _build_pseudo_tab(self):
        box, self.chk_ps_same, self.lst_ps = self._field_picker(
            "Merge only when these fields are equal in both lines:", True)
        self._simple_tab(
            "Pseudo nodes", self.pseudo,
            "The two lines that meet at a pseudo node are merged into one. The longer "
            "line keeps its FID and attributes; the other one is deleted. Only the "
            "ticked fields are compared, so FID / ObjectID / length may differ.",
            lambda: fixer.plan_pseudo_nodes(self.layer, self.pseudo, dict(
                same_attrs=self.chk_ps_same.isChecked(),
                fields=self._picked(self.lst_ps))),
            box)

    def _build_selfov_tab(self):
        self._simple_tab(
            "Self-overlap", self.selfov,
            "The doubled-back part of the line is removed (the line is dissolved and "
            "re-joined).",
            lambda: fixer.plan_self_overlap(self.layer, self.selfov))

    def _build_inter_tab(self):
        self._simple_tab(
            "Intersections", self.inter,
            "Lines are split at each intersection point so they meet end to end "
            "(a line that crosses itself is split there too). The longest piece keeps "
            "the FID; the other pieces become new features with the same attributes. "
            "Overlapping segments between two different lines are not fixed "
            "automatically.",
            lambda: fixer.plan_intersections(self.layer, self.inter))

    def _build_lineov_tab(self):
        box = QVBoxLayout()
        f = QFormLayout()
        self.cmb_lo_mode = QComboBox()
        self.cmb_lo_mode.addItem("Remove the overlap from one line", "trim")
        self.cmb_lo_mode.addItem("Merge the two lines into one", "merge")
        self.cmb_lo_mode.addItem("Cut at the overlap, keep it once as its own line", "split")
        self.cmb_lo_owner = QComboBox()
        self.cmb_lo_owner.addItem("Longer line", "longer")
        self.cmb_lo_owner.addItem("Lower FID", "lower_fid")
        self.cmb_lo_owner.addItem("Overlap priority (Settings tab)", "priority")
        self.cmb_lo_owner.setToolTip(
            "Which line keeps the shared stretch. With 'Overlap priority' a tie or an "
            "unusable value falls back to the longer line.")
        f.addRow("Fix:", self.cmb_lo_mode)
        f.addRow("Line that keeps the overlap:", self.cmb_lo_owner)
        box.addLayout(f)
        fb, self.chk_lo_same, self.lst_lo = self._field_picker(
            "Merge only when these fields are equal in both lines:", True)
        self._lo_merge_box = QWidget()
        self._lo_merge_box.setLayout(fb)
        box.addWidget(self._lo_merge_box)

        def _sync(*_):
            m = self.cmb_lo_mode.currentData()
            self.cmb_lo_owner.setEnabled(m != "merge")
            self._lo_merge_box.setVisible(m == "merge")
        self.cmb_lo_mode.currentIndexChanged.connect(_sync)
        _sync()
        self._simple_tab(
            "Line overlap", self.lov,
            "Two different lines run on top of each other. Choose what to do with the "
            "shared stretch. 'Remove' cuts it out of one line (a line that is fully "
            "covered is deleted); 'Merge' joins both lines into one; 'Cut' keeps the "
            "stretch once as a new feature. Use Preview to see the result first.",
            lambda: fixer.plan_line_overlap(self.layer, self.lov, dict(
                mode=self.cmb_lo_mode.currentData(),
                owner=self.cmb_lo_owner.currentData(),
                profile=self._collect(),
                same_attrs=self.chk_lo_same.isChecked(),
                fields=self._picked(self.lst_lo))),
            box)

    def _build_dup_tab(self):
        box, self.chk_dp_same, self.lst_dp = self._field_picker(
            "Delete only when these fields are equal:", False)
        self._simple_tab(
            "Duplicates", self.dup,
            "Of each group of coincident points the one with the lowest FID is kept; "
            "the others are deleted. Optionally only when the ticked fields match.",
            lambda: fixer.plan_duplicate_points(self.layer, self.dup, dict(
                same_attrs=self.chk_dp_same.isChecked(),
                fields=self._picked(self.lst_dp))),
            box)

    def _build_outside_tab(self):
        self._simple_tab(
            "Outside AOI", self.outside,
            "The points outside the AOI are DELETED. Preview first: this removes features.",
            lambda: fixer.plan_outside_aoi(self.layer, self.outside))

    def _build_gap_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel("Fill each selected gap. The gap shape is rebuilt from the real "
                     "neighbour vertices, so it fits them exactly.")
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        self.rb_create = QRadioButton("Create a new polygon")
        self.rb_merge = QRadioButton("Merge into the neighbour sharing the longest boundary")
        self.rb_create.setChecked(True)
        v.addWidget(self.rb_create)
        v.addWidget(self.rb_merge)
        f = QFormLayout()
        self.cmb_gattrs = QComboBox()
        self.cmb_gattrs.addItem("Empty attributes", "empty")
        self.cmb_gattrs.addItem("From the neighbour with the longest shared boundary", "neighbor")
        self.sp_merge_below = QDoubleSpinBox()
        self.sp_merge_below.setDecimals(3)
        self.sp_merge_below.setRange(0, 1e9)
        self.sp_merge_below.setSuffix(" m2")
        self.sp_merge_below.setSpecialValueText("off")
        self.sp_merge_below.setToolTip("Gaps up to this area are merged into a neighbour "
                                       "instead of becoming new polygons.")
        f.addRow("New polygon:", self.cmb_gattrs)
        f.addRow("Always merge gaps up to:", self.sp_merge_below)
        v.addLayout(f)
        row = QHBoxLayout()
        self.btn_gap_prev = QPushButton("Preview")
        self.btn_gap_apply = QPushButton("Apply")
        self.btn_gap_prev.clicked.connect(lambda: self._preview(self._gap_plan()))
        self.btn_gap_apply.clicked.connect(lambda: self._apply(self._gap_plan()))
        row.addWidget(self.btn_gap_prev)
        row.addWidget(self.btn_gap_apply)
        v.addLayout(row)
        v.addStretch(1)
        self._actions += [(self.btn_gap_prev, self.gaps), (self.btn_gap_apply, self.gaps)]
        self._tab_counts.append(("Gaps", self.gaps))
        self.tabs.addTab(self._scrolled(w), "Gaps (%d)" % len(self.gaps))

    def _build_overlap_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel(
            "Overlaps are split into pieces (the data is not touched yet). For each "
            "piece you choose the feature that keeps it, one by one or by the "
            "priority rule in Settings. Undecided pieces stay as they are.")
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        self.btn_ov_review = QPushButton("Build pieces and review…")
        self.btn_ov_review.clicked.connect(self._open_review)
        v.addWidget(self.btn_ov_review)
        v.addStretch(1)
        self._actions.append((self.btn_ov_review, self.ovs))
        self._tab_counts.append(("Overlaps", self.ovs))
        self.tabs.addTab(self._scrolled(w), "Overlaps (%d)" % len(self.ovs))

    def _build_attr_tab(self):
        w = QWidget()
        v = QVBoxLayout(w)
        lbl = QLabel(
            "Attributes of NEW features (split parts, gap polygons), fields to "
            "recalculate when a geometry changes, and the overlap priority. "
            "Starting values come from the layer's own configuration.")
        lbl.setWordWrap(True)
        v.addWidget(lbl)
        self.tbl = QTableWidget(0, 4)
        self.tbl.setHorizontalHeaderLabels(["Field", "New feature", "Expression", "Recalc"])
        self.tbl.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        names = [f.name() for i, f in enumerate(self.layer.fields())
                 if not prof._is_virtual(self.layer, i)]
        self.tbl.setRowCount(len(names))
        for r, name in enumerate(names):
            it = QTableWidgetItem(name)
            it.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.tbl.setItem(r, 0, it)
            cmb = QComboBox()
            for text, data in POLICY_ITEMS:
                cmb.addItem(text, data)
            ed = QLineEdit()
            ed.setPlaceholderText("e.g. $area")
            cmb.currentIndexChanged.connect(
                lambda _i, c=cmb, e=ed: e.setEnabled(c.currentData() == "expr"))
            self.tbl.setCellWidget(r, 1, cmb)
            self.tbl.setCellWidget(r, 2, ed)
            self.tbl.setCellWidget(r, 3, QCheckBox())
        self.tbl.setMinimumHeight(90)
        v.addWidget(self.tbl, 1)

        g = QGroupBox("Overlap priority (who keeps an overlapping area)")
        f = QFormLayout(g)
        self.cmb_pmode = QComboBox()
        for text, data in PRIORITY_ITEMS:
            self.cmb_pmode.addItem(text, data)
        self.cmb_pfield = QComboBox()
        self.cmb_pfield.addItems(names)
        self.ed_pvalues = QPlainTextEdit()
        self.ed_pvalues.setPlaceholderText("One value per line, highest priority first")
        self.ed_pvalues.setMaximumHeight(60)
        self.ed_pexpr = QLineEdit()
        self.ed_pexpr.setPlaceholderText("Number per feature, e.g. \"rank\"")
        f.addRow("Rule:", self.cmb_pmode)
        f.addRow("Field:", self.cmb_pfield)
        f.addRow("Values in order:", self.ed_pvalues)
        f.addRow("Expression:", self.ed_pexpr)
        self.cmb_pmode.currentIndexChanged.connect(self._sync_priority_widgets)
        v.addWidget(g)

        row = QHBoxLayout()
        for text, slot in (("Save to project", self._save_project),
                           ("Export…", self._export_json),
                           ("Import…", self._import_json),
                           ("Reset", self._reset)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        v.addLayout(row)
        self.tabs.addTab(self._scrolled(w), "Settings")

    # --------------------------------------------------------- profile
    def _sync_priority_widgets(self, *_):
        mode = self.cmb_pmode.currentData()
        self.cmb_pfield.setEnabled(mode == "field")
        self.ed_pvalues.setEnabled(mode == "field")
        self.ed_pexpr.setEnabled(mode == "expr")

    def _load_widgets(self, profile):
        for r in range(self.tbl.rowCount()):
            name = self.tbl.item(r, 0).text()
            rule = prof.rule_for(profile, name)
            cmb = self.tbl.cellWidget(r, 1)
            cmb.setCurrentIndex(max(0, cmb.findData(rule["policy"])))
            ed = self.tbl.cellWidget(r, 2)
            ed.setText(rule.get("expr", ""))
            ed.setEnabled(rule["policy"] == "expr")
            self.tbl.cellWidget(r, 3).setChecked(bool(rule.get("recalc")))
        p = profile.get("priority", {})
        self.cmb_pmode.setCurrentIndex(max(0, self.cmb_pmode.findData(p.get("mode", "none"))))
        i = self.cmb_pfield.findText(p.get("field", ""))
        self.cmb_pfield.setCurrentIndex(max(0, i))
        self.ed_pvalues.setPlainText("\n".join(p.get("values", [])))
        self.ed_pexpr.setText(p.get("expr", ""))
        self._sync_priority_widgets()
        g = profile.get("gap", {})
        if hasattr(self, "rb_create"):          # gap tab exists only for polygon layers
            (self.rb_merge if g.get("mode") == "merge" else self.rb_create).setChecked(True)
            self.cmb_gattrs.setCurrentIndex(max(0, self.cmb_gattrs.findData(g.get("attrs", "empty"))))
            self.sp_merge_below.setValue(float(g.get("merge_below", 0.0) or 0.0))

    def _collect(self):
        fields = {}
        for r in range(self.tbl.rowCount()):
            fields[self.tbl.item(r, 0).text()] = {
                "policy": self.tbl.cellWidget(r, 1).currentData(),
                "expr": self.tbl.cellWidget(r, 2).text().strip(),
                "recalc": self.tbl.cellWidget(r, 3).isChecked(),
            }
        return {
            "version": 1,
            "fields": fields,
            "priority": {
                "mode": self.cmb_pmode.currentData(),
                "field": self.cmb_pfield.currentText(),
                "values": [ln.strip() for ln in self.ed_pvalues.toPlainText().splitlines() if ln.strip()],
                "expr": self.ed_pexpr.text().strip(),
            },
            "gap": ({
                "mode": "merge" if self.rb_merge.isChecked() else "create",
                "attrs": self.cmb_gattrs.currentData(),
                "merge_below": self.sp_merge_below.value(),
            } if hasattr(self, "rb_create") else {}),
        }

    def _save_project(self):
        prof.save_profile(self.layer, self._collect())
        self.log.setPlainText("Profile saved in the project (save the project to keep it).")

    def _export_json(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export profile", "", "JSON (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self._collect(), fh, indent=2, ensure_ascii=False)
        self.log.setPlainText("Profile exported to %s" % path)

    def _import_json(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import profile", "", "JSON (*.json)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._load_widgets(prof.merge_profile(prof.default_profile(self.layer), data))
            self.log.setPlainText("Profile imported (fields that do not exist in this layer are ignored).")
        except Exception as ex:
            self.log.setPlainText("Import failed: %s" % ex)

    def _reset(self):
        self._load_widgets(prof.default_profile(self.layer))
        self.log.setPlainText("Profile reset to the layer's defaults.")

    # ------------------------------------------- error list (re)loading
    def _split_errors(self, errors):
        """Fill the per-type lists IN PLACE (the tabs keep references to them)."""
        groups = [
            (self.mp, ("multipart",)), (self.gaps, ("gap",)), (self.ovs, ("overlap",)),
            (self.dang, ("dangle",)), (self.pseudo, ("pseudo_node",)),
            (self.selfov, ("self_overlap",)), (self.inter, ("intersect", "self_intersect")),
            (self.lov, ("line_overlap",)),
            (self.dup, ("duplicate",)), (self.outside, ("outside_aoi",)),
            (self.invalid, ("invalid",))]
        for lst, types in groups:
            lst[:] = [e for e in errors if e["type"] in types]
        self._n_other = len(errors) - sum(len(lst) for lst, _ in groups)

    def _info_text(self):
        counted = [("multipart", self.mp), ("gap", self.gaps), ("overlap", self.ovs),
                   ("dangle", self.dang), ("pseudo node", self.pseudo),
                   ("self-overlap", self.selfov), ("intersection", self.inter),
                   ("line overlap", self.lov),
                   ("duplicate point", self.dup), ("outside AOI", self.outside),
                   ("invalid geometry", self.invalid)]
        info = "Selected: " + (", ".join("%d %s" % (len(v), n) for n, v in counted if v)
                               or "nothing that can be fixed") + "."
        if self._n_other:
            info += " %d other error(s) cannot be fixed automatically yet." % self._n_other
        return info

    def _goto_first_tab_with_errors(self):
        for i, (_t, errs) in enumerate(self._tab_counts):
            if errs:
                self.tabs.setCurrentIndex(i)
                break

    def has_review(self):
        return self._review is not None

    def is_spent(self):
        """True while the last fix is applied and the buttons wait for new errors."""
        return self._applied_index is not None and self.did_apply

    def set_errors(self, errors):
        """Continue with a new selection without closing the dialog.
        The option widgets keep their values. Returns False when it cannot (review open)."""
        if self._review is not None:
            return False
        if {id(e) for e in errors} == {id(e) for e in self.errors}:
            return True                      # same selection: keep the log as it is
        self.errors = list(errors)
        self._split_errors(errors)
        self._hl.clear()
        self._applied_index = None           # the previous fix is final; start afresh
        self.did_apply = False
        self.lbl_info.setText(self._info_text())
        for i, (title, errs) in enumerate(self._tab_counts):
            self.tabs.setTabText(i, "%s (%d)" % (title, len(errs)))
        self._goto_first_tab_with_errors()
        self._set_actions_enabled(True)
        self.log.setPlainText(
            "New selection loaded. Choose a fix and press Apply." if self.errors else
            "No error selected. Select the errors to fix in the Results table or on the map.")
        return True

    def sync_selection(self):
        """Make the dialog show exactly what is selected in the plugin right now.
        -> True when the list changed. Called on every selection change, when the
        window is activated and just before every Preview / Apply."""
        if self._provider is None or self._review is not None:
            return False
        try:
            sel = list(self._provider())
        except Exception:
            return False
        if self.is_spent() and not sel:
            return False        # a fix was just applied (its rows are now 'fixed'): wait
        if {id(e) for e in sel} == {id(e) for e in self.errors}:
            return False
        return self.set_errors(sel)

    def changeEvent(self, ev):
        super().changeEvent(ev)
        if ev.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.sync_selection()

    # ----------------------------------------------------------- plans
    def _gap_plan(self):
        return fixer.plan_gaps(self.layer, self.gaps, self._collect())

    def _selection_moved(self):
        """True (and the window refreshed) if the selection changed since the plan was built."""
        if self.sync_selection():
            self.log.setPlainText(
                "The selection changed, so this window was refreshed to match it. "
                "Check the counts above, then press Preview / Apply again.")
            return True
        return False

    def _preview(self, plan):
        if self._selection_moved():
            return
        lines = plan.describe(self.layer, self._collect())
        if plan.is_empty():
            lines.append("Nothing to change.")
        self.log.setPlainText("\n".join(lines))
        # show on the map the polygons that would be created / merged
        if plan.preview:
            self._hl.show(plan.preview, self.layer, QColor(0, 130, 0, 255),
                          QColor(0, 200, 0, 110))
        else:
            self._hl.clear()

    def _set_actions_enabled(self, enabled):
        for b, errs in self._actions:
            b.setEnabled(bool(enabled and errs and not self.blocker))

    def _apply(self, plan):
        if self.blocker:
            return
        if self._selection_moved():
            return
        profile = self._collect()
        if plan.is_empty():
            self.log.setPlainText("Nothing to change.\n" + "\n".join(plan.describe(self.layer, profile)))
            return
        lines = plan.describe(self.layer, profile)
        ans = QMessageBox.question(
            self, "Apply fix",
            "%s\n\nThe changes go to the layer's edit buffer: undo with 'Undo fix' "
            "(or Ctrl+Z); nothing is saved until you save the layer edits.\n\nApply?" % lines[0],
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            fixer.apply_plan(self.layer, plan, profile)
        except Exception as ex:
            self.log.setPlainText("FAILED (nothing was changed): %s" % ex)
            return
        self._done(lines)

    def _done(self, lines):
        self._hl.clear()
        self.did_apply = True
        try:
            self._applied_index = self.layer.undoStack().index()
        except Exception:
            self._applied_index = None
        self.iface.mapCanvas().refresh()
        self._set_actions_enabled(False)
        self._update_undo_buttons()
        self.log.setPlainText(
            "APPLIED.\n" + "\n".join(lines) +
            "\n\nThe layer is in edit mode: review it, then save the layer edits. "
            "Use 'Undo fix' to take it back. The solved errors are marked in the "
            "Results list (no full re-check is run).")
        self.applied.emit()

    # ------------------------------------------------------ undo / redo
    def _update_undo_buttons(self):
        can_u, ut, can_r, rt = fixer.undo_info(self.layer)
        self.btn_undo.setEnabled(can_u)
        self.btn_redo.setEnabled(can_r)
        self.btn_undo.setToolTip(ut if can_u else "Nothing to undo (only Topokeun fixes are undone here)")
        self.btn_redo.setToolTip(rt if can_r else "Nothing to redo")

    def _on_undo_index(self, idx):
        self._update_undo_buttons()
        if self._applied_index is None:
            return
        if idx >= self._applied_index:                 # our fix is (again) in place
            self.did_apply = True
            self._set_actions_enabled(False)
        elif idx == self._applied_index - 1:           # our fix was undone: data is as before
            self.did_apply = False
            if not self.blocker:
                self._set_actions_enabled(True)
            self.log.setPlainText("Fix undone. You can apply a different fix.")

    def _undo(self):
        if fixer.undo_fix(self.layer):
            self.iface.mapCanvas().refresh()

    def _redo(self):
        if fixer.redo_fix(self.layer):
            self.iface.mapCanvas().refresh()

    # ---------------------------------------------------------- review
    def _open_review(self):
        if self._selection_moved():
            return
        if self._review is not None:
            self._review.raise_()
            return
        try:
            model = fixer.build_overlap_model(self.layer, self.ovs)
        except Exception as ex:
            self.log.setPlainText("Could not build the overlap pieces: %s" % ex)
            return
        if not model.pieces:
            self.log.setPlainText("No overlap pieces found.\n" + "\n".join(model.warnings))
            return
        dlg = OverlapReviewDialog(self.iface, self.layer, model, self._collect(), self)
        dlg.setWindowModality(Qt.WindowModality.NonModal)      # keep the QGIS map usable meanwhile
        dlg.finished.connect(self._review_closed)
        self._review = dlg
        self.btn_ov_review.setEnabled(False)
        dlg.show()
        dlg.raise_()

    def _review_closed(self, _result):
        dlg, self._review = self._review, None
        if dlg is None:
            return
        dlg.clear_highlights()
        if dlg.did_apply:
            self._done(dlg.summary_lines)
        elif not self.did_apply and not self.blocker:
            self.btn_ov_review.setEnabled(bool(self.ovs))

    def _save_log(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save log", "", "Text (*.txt)")
        if path:
            if not path.lower().endswith(".txt"):
                path += ".txt"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(self.log.toPlainText())

    def done(self, result):
        if self._review is not None:      # never leave the review (and its map highlights) behind
            self._review.reject()
        self._hl.clear()
        remember_dialog(self, "fix2")
        try:
            QgsSettings().setValue(GEOM_KEY + "fix2_split", self._vsplit.saveState())
        except Exception:
            _log.debug("Ignored error", exc_info=True)
        super().done(result)

    def hideEvent(self, event):
        self._hl.clear()
        super().hideEvent(event)


# ================================================================== overlap
YELLOW_FILL, YELLOW_LINE = QColor(255, 235, 0, 150), QColor(190, 160, 0, 255)
RED_FILL, RED_LINE = QColor(255, 40, 0, 150), QColor(170, 0, 0, 255)
CLEAR = QColor(0, 0, 0, 0)
GREEN = QColor(200, 235, 200)


class OverlapReviewDialog(QDialog):
    """Review of overlap pieces, modelled on QGIS' Merge Features.

    1. select a piece (upper table);
    2. select a covering feature (lower table): the map shows all covering
       features in yellow and the selected one, whole, in red; the piece has a
       black outline. TICK 'Keeps' (or double-click the row) to give the piece
       to that feature;
    3. press 'Apply decisions'."""

    def __init__(self, iface, layer, model, profile, parent=None):
        super().__init__(parent)
        self.iface, self.layer, self.model, self.profile = iface, layer, model, profile
        self.canvas = iface.mapCanvas()
        self.rbs = []
        self.did_apply = False
        self.summary_lines = []
        self.decisions = {}
        self._filling = False
        self.suggest = {p["id"]: fixer.suggest_owner(model, p, profile) for p in model.pieces}
        self.fnames = [(i, f.name()) for i, f in enumerate(layer.fields())
                       if not prof._is_virtual(layer, i)]
        self.setWindowTitle("Overlap pieces - %s" % layer.name())
        place_dialog(self, "review", 560, 540, iface.mainWindow())

        lay = QVBoxLayout(self)
        steps = QLabel("<b>1</b> select a piece &rarr; <b>2</b> select a feature below to "
                       "see it on the map, then <b>tick &quot;Keeps&quot;</b> (or double-click it) "
                       "&rarr; <b>3</b> press <b>Apply decisions</b>.")
        steps.setTextFormat(Qt.TextFormat.RichText)
        steps.setWordWrap(True)
        lay.addWidget(steps)
        self.lbl = QLabel("")
        lay.addWidget(self.lbl)
        self.hint = QLabel("")
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #1a5fb4; font-weight: bold;")
        lay.addWidget(self.hint)
        legend = QLabel("Map: yellow = features covering the piece; red = the selected "
                        "feature (whole shape); black outline = the piece.")
        legend.setWordWrap(True)
        lay.addWidget(legend)
        if model.warnings:
            w = QLabel("; ".join(model.warnings[:5]))
            w.setStyleSheet("color: #b00020;")
            w.setWordWrap(True)
            lay.addWidget(w)

        # --- pieces
        self.table = QTableWidget(len(model.pieces), 4)
        self.table.setHorizontalHeaderLabels(["Piece", "Area (m2)", "Goes to", "Rule suggests"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setMinimumHeight(70)
        for r, p in enumerate(model.pieces):
            self.table.setItem(r, 0, QTableWidgetItem(str(p["id"] + 1)))
            self.table.setItem(r, 1, QTableWidgetItem("%.3f" % p["area"]))
            self.table.setItem(r, 2, QTableWidgetItem(""))
            s_fid = self.suggest[p["id"]]
            self.table.setItem(r, 3, QTableWidgetItem("FID %s" % s_fid if s_fid is not None else ""))
            self._refresh_piece_row(p["id"])
        lay.addWidget(self.table, 1)

        # --- candidates of the selected piece (like the Merge Features table)
        lay.addWidget(QLabel("Features covering the selected piece:"))
        self.cand = QTableWidget(0, 2 + len(self.fnames))
        self.cand.setHorizontalHeaderLabels(["Keeps", "FID"] + [n for _, n in self.fnames])
        self.cand.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.cand.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.cand.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.cand.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.cand.setMinimumHeight(90)
        lay.addWidget(self.cand, 1)

        row = QHBoxLayout()
        b_zoom = QPushButton("Zoom to selected feature")
        b_zoom.clicked.connect(self._zoom_candidate)
        self.chk_next = QCheckBox("then go to the next undecided piece")
        self.chk_next.setChecked(True)
        row.addWidget(b_zoom)
        row.addWidget(self.chk_next)
        lay.addLayout(row)

        row = QHBoxLayout()
        self.sp_limit = QDoubleSpinBox()
        self.sp_limit.setDecimals(3)
        self.sp_limit.setRange(0, 1e9)
        self.sp_limit.setSuffix(" m2")
        self.sp_limit.setSpecialValueText("any size")
        self.sp_limit.setPrefix("up to ")
        b_sug = QPushButton("Use rule suggestions")
        b_sug.setToolTip("Decide every undecided piece (up to the size) by the priority rule in Settings")
        b_sug.clicked.connect(self._apply_suggestions)
        b_clr = QPushButton("Clear all")
        b_clr.clicked.connect(self._clear)
        row.addWidget(self.sp_limit)
        row.addWidget(b_sug)
        row.addWidget(b_clr)
        lay.addLayout(row)

        self.out = QPlainTextEdit()
        self.out.setReadOnly(True)
        self.out.setMaximumHeight(55)
        lay.addWidget(self.out)
        row2 = QHBoxLayout()
        self.btn_prev = QPushButton("Preview result")
        self.btn_prev.clicked.connect(self._preview)
        self.btn_apply = QPushButton("Apply decisions (0)")
        self.btn_apply.setDefault(True)
        self.btn_apply.setStyleSheet("font-weight: bold;")
        self.btn_apply.clicked.connect(self._apply)
        b_close = QPushButton("Close")
        b_close.clicked.connect(self.reject)
        row2.addWidget(self.btn_prev)
        row2.addWidget(self.btn_apply)
        row2.addStretch(1)
        row2.addWidget(b_close)
        lay.addLayout(row2)

        self.table.itemSelectionChanged.connect(self._on_piece_selected)
        self.cand.itemSelectionChanged.connect(self._on_cand_selected)
        self.cand.itemChanged.connect(self._on_cand_item_changed)
        self.cand.cellDoubleClicked.connect(lambda r, c: self._tick_row(r))
        self._summary()
        self.table.selectRow(0)         # the biggest piece first

    # ------------------------------------------------------- selection
    def _current_pid(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _owner_at(self, row):
        item = self.cand.item(row, 1)
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def _current_owner(self):
        rows = self.cand.selectionModel().selectedRows()
        return self._owner_at(rows[0].row()) if rows else None

    def _fill_candidates(self, pid):
        p = self.model.pieces[pid]
        chosen = self.decisions.get(pid)
        suggested = self.suggest.get(pid)
        self.cand.setRowCount(len(p["owners"]))
        for r, fid in enumerate(p["owners"]):
            feat = self.layer.getFeature(fid)
            tick = QTableWidgetItem("rule's pick" if (chosen is None and suggested == fid) else "")
            tick.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            tick.setCheckState(Qt.CheckState.Checked if chosen == fid else Qt.CheckState.Unchecked)
            self.cand.setItem(r, 0, tick)
            it = QTableWidgetItem(str(fid))
            it.setData(Qt.ItemDataRole.UserRole, fid)
            self.cand.setItem(r, 1, it)
            for c, (i, _name) in enumerate(self.fnames):
                v = prof.nz(feat.attribute(i)) if feat.isValid() else None
                self.cand.setItem(r, 2 + c, QTableWidgetItem("" if v is None else str(v)[:60]))
            if chosen == fid:
                for c in range(self.cand.columnCount()):
                    self.cand.item(r, c).setBackground(QBrush(GREEN))

    def _select_candidate_row(self, pid):
        """Start on the chosen feature, else the rule's pick, else the first one."""
        owners = self.model.pieces[pid]["owners"]
        pick = self.decisions.get(pid)
        if pick is None:
            pick = self.suggest.get(pid)
        self.cand.selectRow(owners.index(pick) if pick in owners else 0)

    def _on_piece_selected(self):
        pid = self._current_pid()
        if pid is None:
            return
        self._filling = True
        try:
            self._fill_candidates(pid)
            self._select_candidate_row(pid)
        finally:
            self._filling = False
        zoom_to(self.iface, self.layer, self.model.pieces[pid]["geom"], flash=False)
        self._highlight()
        self._update_hint()

    def _on_cand_selected(self):
        if not self._filling:
            self._highlight()

    def _zoom_candidate(self):
        fid = self._current_owner()
        if fid is not None and fid in self.model.orig:
            zoom_to(self.iface, self.layer, self.model.orig[fid], flash=False)

    # ------------------------------------------------------- highlight
    def _band(self, geom, line, fill, width, halo=None):
        if halo is not None:           # a wide light halo under the line keeps it readable
            hb = QgsRubberBand(self.canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
            hb.setToGeometry(geom, self.layer)
            hb.setColor(halo)
            hb.setFillColor(CLEAR)
            hb.setWidth(int(width) + 6)
            self.rbs.append(hb)
        rb = QgsRubberBand(self.canvas, QgsWkbTypes.GeometryType.PolygonGeometry)
        rb.setToGeometry(geom, self.layer)
        rb.setColor(line)
        rb.setFillColor(fill)
        rb.setWidth(int(width))
        self.rbs.append(rb)

    def clear_highlights(self):
        rbs, self.rbs = self.rbs, []
        try:
            scene = self.canvas.scene()
        except Exception:
            scene = None
        for rb in rbs:          # each step on its own: one failure must not leave the item behind
            try:
                rb.hide()
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            try:
                rb.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
            except Exception:
                try:
                    rb.reset()
                except Exception:
                    _log.debug("Ignored error", exc_info=True)
            try:
                if scene is not None:
                    scene.removeItem(rb)
            except Exception:
                _log.debug("Ignored error", exc_info=True)

    def _highlight(self):
        """Covering features in yellow, the selected one in red (drawn after the
        yellow ones so it stays on top), the piece outlined in black."""
        self.clear_highlights()
        pid = self._current_pid()
        if pid is None:
            return
        p = self.model.pieces[pid]
        focus = self._current_owner()
        core, _halo = ui_prefs.highlight_px()
        for f in p["owners"]:
            if f != focus and f in self.model.orig:
                self._band(self.model.orig[f], YELLOW_LINE, YELLOW_FILL, max(2, core - 2))
        if focus in self.model.orig:
            self._band(self.model.orig[focus], RED_LINE, RED_FILL, core)
        # the piece itself (often a thin sliver): thick black line with a white halo
        self._band(p["geom"], QColor(0, 0, 0, 255), CLEAR, core, halo=QColor(255, 255, 255, 190))

    # the highlight lives exactly as long as the dialog is visible
    def showEvent(self, event):
        super().showEvent(event)
        self._highlight()

    def hideEvent(self, event):
        self.clear_highlights()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.clear_highlights()
        super().closeEvent(event)

    def done(self, result):
        self.clear_highlights()
        remember_dialog(self, "review")
        super().done(result)

    # ------------------------------------------------------- decisions
    def _refresh_piece_row(self, pid):
        fid = self.decisions.get(pid)
        self.table.item(pid, 2).setText("FID %s" % fid if fid is not None else "- undecided -")
        brush = QBrush(GREEN) if fid is not None else QBrush()
        for c in range(4):
            self.table.item(pid, c).setBackground(brush)

    def _refresh_current(self):
        pid = self._current_pid()
        if pid is None:
            return
        keep = self._current_owner()
        self._filling = True
        try:
            self._fill_candidates(pid)
            owners = self.model.pieces[pid]["owners"]
            if keep in owners:
                self.cand.selectRow(owners.index(keep))
        finally:
            self._filling = False
        self._highlight()
        self._update_hint()

    def _tick_row(self, row):
        item = self.cand.item(row, 0)
        if item is not None:
            item.setCheckState(Qt.CheckState.Checked)

    def _on_cand_item_changed(self, item):
        if self._filling or item.column() != 0:
            return
        pid = self._current_pid()
        fid = self._owner_at(item.row())
        if pid is None or fid is None:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self.decisions[pid] = fid
            advance = self.chk_next.isChecked()
        elif self.decisions.get(pid) == fid:
            self.decisions.pop(pid, None)
            advance = False
        else:
            return
        self._refresh_piece_row(pid)
        self._summary()
        # rebuild the table after the signal has finished
        QTimer.singleShot(0, lambda: self._after_decision(pid, advance))

    def _after_decision(self, pid, advance):
        if advance:
            nxt = self._next_undecided(pid)
            if nxt is not None:
                self.table.selectRow(nxt)
                return
        self._refresh_current()

    def _next_undecided(self, after):
        n = len(self.model.pieces)
        for k in range(1, n + 1):
            pid = (after + k) % n
            if pid not in self.decisions:
                return pid
        return None

    def _summary(self):
        n = len(self.model.pieces)
        d = len(self.decisions)
        self.lbl.setText("%d piece(s): %d decided, %d undecided (undecided pieces are left "
                         "as they are)." % (n, d, n - d))
        self.btn_apply.setText("Apply decisions (%d)" % d)
        self.btn_apply.setEnabled(d > 0)
        self.btn_prev.setEnabled(d > 0)
        self._update_hint()

    def _update_hint(self):
        pid = self._current_pid()
        n, d = len(self.model.pieces), len(self.decisions)
        if d == n:
            txt = "All pieces are decided - press Apply decisions."
        elif pid is None:
            txt = "Select a piece in the upper table."
        elif pid in self.decisions:
            txt = ("Piece %d goes to FID %s. Untick it to change your mind."
                   % (pid + 1, self.decisions[pid]))
        else:
            txt = ("Select a feature below to see it on the map, then tick 'Keeps' "
                   "(or double-click it) to give piece %d to it." % (pid + 1))
        self.hint.setText(txt)

    def _apply_suggestions(self):
        limit = self.sp_limit.value()
        for p in self.model.pieces:
            s = self.suggest[p["id"]]
            if s is None or p["id"] in self.decisions:
                continue
            if limit > 0 and p["area"] > limit:
                continue
            self.decisions[p["id"]] = s
            self._refresh_piece_row(p["id"])
        self._summary()
        self._refresh_current()

    def _clear(self):
        self.decisions.clear()
        for p in self.model.pieces:
            self._refresh_piece_row(p["id"])
        self._summary()
        self._refresh_current()

    def _preview(self):
        modify, delete, warn = self.model.plan(self.decisions)
        lines = ["%d feature(s) would change, %d would be deleted." % (len(modify), len(delete))]
        if delete:
            lines.append("DELETED (lose all their area): FID " + ", ".join(str(f) for f in delete))
        lines.extend("WARNING: " + w for w in warn)
        self.out.setPlainText("\n".join(lines))

    def _apply(self):
        if not self.decisions:
            self.out.setPlainText("Nothing decided yet: tick 'Keeps' on a feature first.")
            return
        modify, delete, warn = self.model.plan(self.decisions)
        if not modify and not delete:
            self.out.setPlainText("The decisions do not change any feature.")
            return
        msg = "%d feature(s) will change." % len(modify)
        if delete:
            msg += ("\n\n%d feature(s) would lose ALL their area and be DELETED: FID %s"
                    % (len(delete), ", ".join(str(f) for f in delete)))
        if warn:
            msg += "\n\n" + "\n".join(warn)
        msg += "\n\nThe changes go to the layer's edit buffer (undo with 'Undo fix' or Ctrl+Z).\n\nApply?"
        ans = QMessageBox.question(self, "Apply overlap decisions", msg,
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        plan = fixer.Plan()
        plan.modify, plan.delete = modify, delete
        try:
            fixer.apply_plan(self.layer, plan, self.profile,
                             "Topokeun: overlap fix")
        except Exception as ex:
            self.out.setPlainText("FAILED (nothing was changed): %s" % ex)
            return
        self.summary_lines = ["Overlap fix: %d feature(s) changed, %d deleted, %d piece(s) decided, %d left undecided."
                              % (len(modify), len(delete), len(self.decisions),
                                 len(self.model.pieces) - len(self.decisions))]
        self.summary_lines.extend("WARNING: " + w for w in warn)
        self.did_apply = True
        self.accept()
