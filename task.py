# -*- coding: utf-8 -*-
"""Background task: runs the heavy part of a topology check off the UI thread."""
import traceback

from qgis.core import QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from . import checker


class CheckTask(QgsTask):
    status = pyqtSignal(str)   # progress text (emitted from the worker thread)
    done = pyqtSignal(bool)    # emitted on the main thread when finished

    def __init__(self, description, job):
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.job = job
        self.errors = []
        self.error_msg = None
        self.cancelled = False

    def run(self):
        def prog(pct, text):
            if self.isCanceled():
                return False
            self.setProgress(float(pct))
            self.status.emit(text)
            return True

        try:
            self.errors = checker.compute(self.job, prog)
            return True
        except checker.Cancelled:
            self.cancelled = True
            return False
        except Exception:
            self.error_msg = traceback.format_exc()
            return False

    def finished(self, result):   # main thread
        self.job = None           # release the geometry copies
        self.done.emit(bool(result))
