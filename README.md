# Topokeun - Topology Checker & Fixer

Topology checker and fixer plugin for QGIS. An alternative to the built-in
QGIS Topology Checker, with tolerance, minimum size and sliver filtering to
avoid false positives.

## Features

- Detects topology errors and fixes them directly from the plugin.
- Analysis runs in a metric CRS (automatic UTM for geographic layers), so
  tolerance and minimum sizes are in meters.
- Tolerance, minimum size and sliver filtering to reduce false positives.
- Export detected errors and highlight them on the map canvas.

## Supported rules

| Geometry | Rules |
|----------|-------|
| Points   | Must Be Disjoint |
| Lines    | Overlap, Intersect, Self-Intersect, Self-Overlap, Pseudo Nodes, Single Part, Dangles |
| Polygons | Overlap, Gaps |

## Requirements

- QGIS 3.16 or newer

## Installation

**From the QGIS Plugin Manager** (after it is published):

1. Open `Plugins > Manage and Install Plugins`.
2. Tick "Show also experimental plugins" in Settings.
3. Search for "Topokeun" and click Install.

**Manual installation:**

1. Download this repository as a ZIP.
2. Extract it and rename the folder to `topokeun`.
3. Copy the folder into your QGIS plugins directory:
   - Windows: `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins`
   - Linux: `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins`
   - macOS: `~/Library/Application Support/QGIS/QGIS3/profiles/default/python/plugins`
4. Restart QGIS and enable the plugin in the Plugin Manager.

## Usage

1. Open the Topokeun panel from the QGIS menu or toolbar.
2. Choose the layer and the topology rules to check.
3. Set tolerance and minimum size if needed, then run the check.
4. Review the detected errors, then fix them or export the results.

## Issues

Report bugs or request features at
https://github.com/damskrey/topokeun/issues

## Author

Damar Galih Maulida

## License

This plugin is released under the GNU General Public License v3.0.
See the [LICENSE](LICENSE) file.
