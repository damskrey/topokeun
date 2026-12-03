# -*- coding: utf-8 -*-


def classFactory(iface):
    from .plugin import BetterTopologyPlugin
    return BetterTopologyPlugin(iface)
