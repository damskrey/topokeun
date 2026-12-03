# -*- coding: utf-8 -*-
import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction
from qgis.core import QgsApplication
import logging

_log = logging.getLogger(__name__)


class TopokeunPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.dock = None

    def initGui(self):
        path = os.path.join(os.path.dirname(__file__), "icon.png")
        icon = QIcon(path) if os.path.exists(path) else \
            QgsApplication.getThemeIcon("/mActionCheckGeometry.svg")
        self.action = QAction(icon, "Topokeun - Topology Checker",
                              self.iface.mainWindow())
        self.action.triggered.connect(self.show_dock)
        self.iface.addPluginToVectorMenu("&Topokeun - Topology Checker", self.action)
        self.iface.addVectorToolBarIcon(self.action)

    def show_dock(self):
        if self.dock is None:
            from .dock import TopologyDock
            self.dock = TopologyDock(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.dock.show()
        self.dock.raise_()
        self.dock.reveal_results()

    def unload(self):
        self.iface.removePluginVectorMenu("&Topokeun - Topology Checker", self.action)
        self.iface.removeVectorToolBarIcon(self.action)
        if self.dock is not None:
            try:
                self.dock.clear_gap_highlight()
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            try:
                self.dock.cleanup_results()
            except Exception:
                _log.debug("Ignored error", exc_info=True)
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
