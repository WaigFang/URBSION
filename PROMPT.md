# Task (simple version): can people walk to a cool space? Sion agglomeration

## The idea
Cool spaces are the **destinations**. For each type of person we fix the maximum distance X
they can walk. Walking outside is limited in a heatwave, so X depends on the person and on
the situation:

    X = min(1000 m, walking speed x time the person can stay outside)

We compute, along the real pedestrian network, the zone from which a cool space can be
reached within X. A populated hectare is **reached** if its centroid is inside that zone
(network distance to the nearest cool space <= X), otherwise **not reached**. We count the
residents reached and not reached, per profile.

## Profiles (all values in `config.yaml`; sources in `sources_speeds.bib`)
| Profile | Speed | Normal day | Heatwave |
|---|---|---|---|
| adult (20-59) | 5.0 km/h (1.39 m/s) | cap 1000 m (12 min) | 10 min outside -> X = 833 m |
| 55+ | 4.3 km/h (1.2 m/s) | cap 1000 m (14 min) | 7 min outside -> X = 504 m |
Sources and honesty notes (put them in `config.yaml` comments and in the README):
- Adult speed: Bohannon & Andrews (2011) report 1.31-1.43 m/s for ages 20-59.
- 55+ speed: the same meta-analysis gives about 1.24-1.34 m/s (60-69), 1.13-1.26 m/s (70-79)
  and about 0.95 m/s (80+); Webb et al. (2017) predict about 0.9-1.0 m/s for ages 60-80 in a
  UK cohort. We use 1.2 m/s as a central value and run 1.0 m/s as a sensitivity variant.
- Heatwave: summer vs winter walking speed differs by only ~0.03 m/s (Obuchi et al., 2021),
  so we keep the speed unchanged in the heatwave and reduce only the **time outside**.
- Time outside, adult = 10 min: the duration studied by Li et al. (2023), who found that about
  35% of the produced heat accumulated within 10 min of walking above 28 C. This is a
  studied duration, not a medical limit.
- Time outside, 55+ = 7 min: **our assumption** (no source with a number was found). Always
  run a sensitivity table with 5, 7, 10 and 15 min for both profiles.
Easy to add profiles (children, etc.): one line each (speed, time outside normal, time
outside heatwave, cap). Print the X of every profile in the logs. Also output rings of 250,
500, 750 and 1000 m so any other X can be read afterwards.

## Analysis area
The municipality of Sion only (`data/Sion_limite_communale.gpkg`). Build the street network
on the commune plus a 500 m margin so paths at the edge are not cut, but report results for the
commune only, clipped to its boundary. Cool spaces just outside the commune but within the
margin can be used as destinations (flag them `outside_commune`).

## Data (folder `data/`)
- Destinations: `fraicheur_outdoor.geojson` (parks and gardens, centres only: fetch the true
  polygons from OSM using `@id`, keep >= 3000 m2, check the untagged ones), the free indoor
  places in `fraicheur_indoor_gratuit.geojson`, and the 11 city projects in
  `projets_Sion.gpkg` (all counted as cool spaces; dedupe against OSM parks). Do NOT use
  `fraicheur_indoor_payant.geojson` (swimming pools etc.) by default.
  For each park use entry points on its outline (every ~150 m, at most 8), not its centre.
- Population: `pop_totale_Sion.gpkg` and `pop_vulnerable_Sion.gpkg` (STATPOP hectares,
  EPSG:2056, columns RELI, E_KOORD, N_KOORD, BBTOT, POP_VUL; values < 3 are set to 3).
  They cover Sion (1012 hectares).
  There are no age classes in these files: for the 55+ profile use POP_VUL and say so.
- Streets: if `data/roads_walk.gpkg` exists (EPSG:2056, `highway` field), build the graph
  from it (no download). Otherwise download with osmnx (`network_type="walk"`); if that fails
  because there is no internet access, stop and tell me.
- `reference_old_scripts/` and `PROMPT_old_long.md` are older material, optional.

## Method
1. Build a walking graph (edge cost = length in metres, both directions), keep the largest
   connected component, report nodes/edges.
2. Snap destinations and hectare centroids to the network (add the snapping distance to the path).
3. Multi-source Dijkstra from all destinations: distance from each hectare to its nearest
   cool space.
4. For each profile: reached if distance <= X. Count residents reached / not reached (total
   and POP_VUL), globally and .
5. Isochrone polygons per profile: reachable network (including partial edges) within X of any
   destination, buffered ~25 m, dissolved, clipped to the analysis area.

## Outputs (folder `output/`)
- `sion_accessibility.gpkg` (EPSG:2056): `destinations`, `isochrones` (profile, scenario,
  X_m, area_ha), `hectares` (distance to nearest cool space, reached_<profile>, residents not reached).
- `summary.csv`: per profile and scenario, : X, residents, reached, not reached, %.
- `maps/*.png`: for each profile, isochrone in green, hectares not reached in red, destinations.
- `README_results.md`: parameters used, number of destinations/nodes/edges, limitations.

## Checks to run and show
- Synthetic test: on a small line graph, an isochrone of 500 m reaches exactly the nodes at <= 500 m.
- Real data: for one park, the farthest edge in its 533 m zone is about 533 m away along the
  network, and the 1000 m zone contains the 500 m zone.
- Number of destinations: tens to a few hundred, not thousands.
- Residents reached + not reached = total residents in the file; outputs in EPSG:2056.

## Limitations to state
Constant speed (no slope, shade or temperature along the route); speeds and times outside are
assumptions; indoor opening hours are not modelled; OSM may be incomplete; hectares are aggregated.

## Optional phase 2 (only after phase 1 is validated)
Daytime places (`lieu_jour_pop_vulnerable.geojson`: schools -> children, care homes and clinics
-> 55+), and the effect of the city projects (residents who gain access thanks to each project,
and access by year 2015-2025 using the `année` field).
