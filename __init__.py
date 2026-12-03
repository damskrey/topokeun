# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import TopokeunPlugin
    return TopokeunPlugin(iface)
