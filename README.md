# Sion isochrones: project folder for Claude Code

1. Install Python 3.10+ (QGIS is NOT needed to run the analysis, only to view the results).
2. Open a terminal in this folder, then start Claude Code (`claude`).
3. Paste: "Read PROMPT.md and do everything it asks."
4. When finished, open `output/sion_accessibility.gpkg` in QGIS (EPSG:2056).

Included: projets_Sion.gpkg (11 green-space projects already built by the city).

Missing on our side: the full STATPOP hectare file with age classes (needed to split
under 25 / 25-54 / 55+). See variables_STATPOP.xlsx for the variable names.

## Running without internet access (e.g. Claude Code on the web)
Export the walking network from QGIS (QuickOSM, key `highway`, no motorways, clipped to the
commune + 500 m, EPSG:2056) as `data/roads_walk.gpkg`. The script then needs no download.
