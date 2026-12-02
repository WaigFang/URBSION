# Task: walking-isochrone accessibility analysis of cool spaces in Sion (Switzerland)

You are working in this folder. Read this whole file first, then plan, then build and test.
Work step by step, run the code yourself, and check every output. Never invent data: if a
file, column or value is missing, say so and tell me what to download.

## 1. Context
University project (EPFL, course URB-401, urban heat islands). Research question:
"How can Sion reduce urban heat exposure through green and blue infrastructure, while
addressing the changing needs of vulnerable populations throughout the day?"
I want to know **who can walk to a cool space without risk to their health**, by age group,
with a **walking speed that I choose** (not a hidden default speed of a routing API),
following the real pedestrian paths (streets, footpaths, stairs).
Analysis area: the municipality of Sion only (clip results to the commune; build the street
network with a 500 m margin so paths at the edge are not cut).
All distances in a projected CRS: EPSG:2056 (LV95). GeoJSON files are WGS84 (EPSG:4326): reproject.

## 2. Input files (folder `data/`)
- `Sion_limite_communale.gpkg` (layer `tlm_hoheitsgebiet`): commune boundary.
- `pop_totale_Sion.gpkg` and `pop_vulnerable_Sion.gpkg`: STATPOP hectares, 1012 cells,
  columns RELI, E_KOORD, N_KOORD, BBTOT (total), BBMTOT, BBWTOT, POP_VUL, POP_VUL_POURCENT.
  Values below 3 are set to 3 by the statistics office (privacy). **No age classes in these files.**
- `variables_STATPOP.xlsx`: list of STATPOP variables (read it; the full hectare STATPOP file
  has 5-year age classes). If a file with age classes is present in `data/` (e.g. a csv with
  columns like B25BM01..., BBM01..BBW19), use it and join on RELI. If not, run the analysis with
  BBTOT and POP_VUL only, and clearly tell me that the age groups under 25 / 25-54 / 55+
  need the full STATPOP file (I will download it).
- `fraicheur_outdoor.geojson` (128 points = centres of OSM objects; leisure=park/garden or
  untagged): outdoor cool spaces. The geometry is only a centre, so re-download the real
  polygons from OSM with osmnx using the `@id` column (way/relation ids) or by tags, keep parks
  of at least 3000 m2, and check what the 62 untagged objects are (water, fountains?). Drop
  private or tiny gardens when you can tell.
- `fraicheur_indoor_gratuit.geojson` (12 points): free indoor places (libraries, malls,
  community centres). Opening hours are NOT modelled; report this limitation.
- `fraicheur_indoor_payant.geojson` (361 points, mostly swimming pools and sports): paid
  places. Do NOT use as default cool spaces; keep as an optional scenario only.
- `lieu_jour_pop_vulnerable.geojson` (37 points): daytime places of vulnerable people:
  schools (20), childcare (6), social facilities (5), clinics (4), hospitals (2).
- `acclimatasion.qgz`: our QGIS project (only for reference, do not modify).
- `reference_old_scripts/`: my earlier scripts (`sion_acces_frais.py`,
  `sion_isochrones_api.py`). They relied on public routing APIs and did not work well.
  You may reuse ideas but write a cleaner, tested solution.

## 3. Method (build this, no external routing API)
1. Download the pedestrian network with osmnx (`network_type="walk"`) for the commune plus
   500 m, project to EPSG:2056. Keep the largest connected component and report how many nodes
   and edges were dropped. Treat all edges as walkable in both directions.
2. Edge cost = length in metres. Walking time = length / speed. No hidden default speed.
3. All parameters in a single config file `config.yaml`, with a comment on each:
   ```
   groups:
     under25: {speed_normal_ms: 1.35, ...}
     age25_54: {speed_normal_ms: 1.30, ...}
     age55plus: {speed_normal_ms: 1.10, ...}
   scenarios:
     normal:   {speed_factor: {under25: 1.00, age25_54: 1.00, age55plus: 1.00}, max_outdoor_min: 30}
     heatwave: {speed_factor: {under25: 0.95, age25_54: 0.90, age55plus: 0.80},
                max_outdoor_min: {under25: 20, age25_54: 15, age55plus: 10}}
   max_distance_m: 1000
   ```
   These numbers are **placeholders (hypotheses)** I will justify with literature later: put
   them in the config, never hard-code them, and print them in the logs.
   Budget per profile: `time = min(max_outdoor_min, max_distance_m / speed)`;
   walkable distance = speed x time (so the 55+ in heatwave = 0.88 m/s x 600 s = 528 m).
   Also output a "distance ladder" with rings at 250, 500, 750 and 1000 m, so that results
   can be read for any speed afterwards.
4. **Night / home analysis.** Origins = hectare centroids (STATPOP). Destinations = cool
   spaces: park entry points (points on the park outline every ~150 m, max 8 per park, snapped
   to the nearest network node), fountains/water points if present, plus free indoor places.
   Compute a multi-source Dijkstra from all destinations (undirected graph) and give each
   hectare its shortest walking distance to a cool space. A hectare is "reached" for a profile
   if its distance <= the profile's walkable distance (snap each centroid to the nearest edge or
   node, and add the snapping distance to the path length). Count residents reached and not
   reached, per profile and per distance ring. Never double count a hectare.
5. **Day / place analysis.** Origins = the 37 daytime places (snapped to the network).
   Profiles: schools and childcare -> under25; social facilities, clinics, hospitals -> 55+
   (state this assumption). For each place compute the shortest distance to the nearest cool
   space and whether it is within the profile's walkable distance, in normal and heatwave
   scenarios. Output a table (place, type, profile, nearest cool space, distance, reached yes/no).
6. Produce isochrone polygons for maps: for each distance (250/500/750/1000 and the profile
   distances), build the set of network edges (and partial edges) within that distance of any
   cool space and turn it into a polygon (buffer of ~25 m around the reachable edges,
   dissolve), clipped to the commune.

## 4. Outputs (folder `output/`)
- `sion_accessibility.gpkg` (EPSG:2056) with layers: `cool_spaces`, `isochrones`
  (fields: profile, scenario, distance_m, minutes, area_ha), `hectares` (distance to nearest
  cool space, reached_<profile>, residents not reached), `day_places` (results table as points).
- `summary.csv`: per profile and scenario: speed, minutes, walkable distance, residents total,
  reached, not reached, share (%).
- `maps/`: PNG maps (commune outline, cool spaces, isochrones, hectares not reached in red, a
  basemap if available offline, otherwise just the street network in light grey).
- `README_results.md`: what was done, the parameters actually used, the number of cool
  spaces, nodes and edges, and the limitations.

## 5. Checks you must run and show me
- A unit test: on a simple synthetic line graph, an isochrone of 500 m reaches exactly the nodes
  at <= 500 m.
- On the real data: pick one park and show that the farthest edge in its 528 m isochrone is
  about 528 m from the park along the network (not as the crow flies), and that the 1000 m
  area contains the 500 m area.
- Print the number of cool-space destinations (expect tens to a few hundred, not thousands).
- Check that the sum of residents reached + not reached equals the commune population in the file.
- Check that all outputs are in EPSG:2056 and clipped to the commune.

## 6. Limitations to state in the README (do not hide them)
Constant speed on the network (no slope, no shade, no real heat exposure along the route);
speeds and tolerated outdoor times are assumptions; indoor places have opening hours that are
not modelled; the OSM inventory of cool spaces may be incomplete; hectares are aggregated
(values < 3 are set to 3).

## 7. How to work
1. Create a virtual environment and install `requirements.txt`. If osmnx cannot download
   (network error), try again, then tell me exactly what failed.
2. Write one clean script `sion_isochrones.py` (plus `config.yaml`), run it, fix errors.
3. Show me the summary table and the map files at the end and list anything you assumed.
4. Do not modify the files in `data/`.
