#!/usr/bin/env python3
"""
Carte des espaces extérieurs minéralisés de Sion (candidats "îlots de chaleur").

Principe : places, parkings de surface, cours d'école, terrains de sport durs...
= surfaces extérieures scellées, auxquelles on RETIRE bâtiments, végétation et eau.
Ce sont des zones de CHALEUR POTENTIELLE (proxy de surface), pas une mesure de
température. À valider avec NDVI (option) et avec la carte meteoblue.

Usage (sur votre ordinateur, avec accès internet) :
    pip install geopandas osmnx rasterstats
    python sion_espaces_mineraux.py --donnees donnees_projet --out sion_espaces_mineraux.gpkg
    # option : ajouter un raster NDVI d'été (Sentinel-2, EPSG:2056 ou autre)
    python sion_espaces_mineraux.py --donnees donnees_projet --ndvi ndvi_sion.tif

Sortie : GeoPackage EPSG:2056 (LV95), couches :
    espaces_mineraux_candidats   polygones, classe, surface, population autour
    (optionnel) hectares_exposition   cellules de 100 m avec la surface minérale
"""
import argparse
import warnings
from pathlib import Path

import geopandas as gpd
import pandas as pd

CRS = 2056
MIN_AREA_M2 = 300          # on ignore les petites surfaces
SLIVER_M = 1.5             # nettoyage des lamelles après soustraction
NDVI_MAX_MINERAL = 0.20    # NDVI moyen sous ce seuil = surface peu végétalisée
POP_RADIUS_M = 100         # rayon pour compter les habitants autour

# --- Ce qu'on considère comme surface extérieure scellée (candidats) --------
SEALED_SURFACES = {"asphalt", "concrete", "paved", "paving_stones", "sett",
                   "tartan", "rubber", "metal", "concrete:plates", "compacted",
                   "fine_gravel", "gravel"}

TAGS_CANDIDATES = {
    "place": ["square"],
    "highway": ["pedestrian"],            # seulement si area=yes (filtré plus bas)
    "amenity": ["parking", "marketplace", "school", "kindergarten",
                "college", "university"],
    "leisure": ["pitch", "playground", "track"],
    "landuse": ["railway", "retail", "commercial", "industrial", "construction",
                "brownfield"],
}
# --- Ce qu'on retire -------------------------------------------------------
TAGS_BUILDINGS = {"building": True}
TAGS_VEGETATION = {
    "landuse": ["grass", "meadow", "forest", "orchard", "vineyard", "farmland",
                "village_green", "recreation_ground", "cemetery", "allotments"],
    "natural": ["wood", "scrub", "grassland", "heath", "wetland", "tree"],
    "leisure": ["park", "garden", "golf_course", "nature_reserve"],
}
TAGS_WATER = {"natural": ["water"], "waterway": ["riverbank", "dock"],
              "landuse": ["basin", "reservoir"]}


def _is_poly(gdf):
    return gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()


def classify(row):
    """Classe fonctionnelle + confiance (le 'résiduel' est moins sûr)."""
    g = row
    if g.get("place") == "square" or (g.get("highway") == "pedestrian"):
        return "place_pietonne", "haute"
    if g.get("amenity") == "marketplace":
        return "marche", "haute"
    if g.get("amenity") == "parking":
        if g.get("parking") in ("multi-storey", "underground", "rooftop"):
            return None, None            # pas une surface extérieure au sol
        return "parking_surface", "haute"
    if g.get("leisure") in ("pitch", "playground", "track"):
        surf = str(g.get("surface", "")).lower()
        return ("terrain_sport_ou_jeux_dur", "haute") if surf in SEALED_SURFACES \
            else ("terrain_sport_ou_jeux", "moyenne")
    if g.get("amenity") in ("school", "kindergarten", "college", "university"):
        return "cour_ecole_residuelle", "moyenne"
    if g.get("landuse") in ("railway", "retail", "commercial", "industrial",
                            "construction", "brownfield"):
        return "zone_activite_residuelle", "basse"
    return "autre", "basse"


def process(candidates, buildings, vegetation, water, commune,
            pop=None, ndvi_path=None):
    """Coeur de l'analyse (sans accès réseau, testable)."""
    commune = commune.to_crs(CRS)
    cand = _is_poly(candidates.to_crs(CRS))
    # highway=pedestrian n'est une surface que si c'est un polygone (déjà filtré)
    cls = cand.apply(classify, axis=1, result_type="expand")
    cand["classe"], cand["confiance"] = cls[0], cls[1]
    cand = cand[cand["classe"].notna()].copy()
    cand = cand[["classe", "confiance", "geometry"]]

    # zone à retirer : bâtiments + végétation + eau
    remove = []
    for g in (buildings, vegetation, water):
        if g is not None and len(g):
            remove.append(_is_poly(g.to_crs(CRS)).geometry)
    if remove:
        erase = gpd.GeoSeries(pd.concat(remove, ignore_index=True), crs=CRS).union_all()
        cand["geometry"] = cand.geometry.difference(erase)

    cand = gpd.clip(cand, commune)
    # nettoyage : lamelles, petites surfaces
    cand["geometry"] = cand.geometry.buffer(-SLIVER_M).buffer(SLIVER_M)
    cand = cand[~cand.geometry.is_empty].explode(index_parts=False)
    cand["surface_m2"] = cand.geometry.area.round(0)
    cand = cand[cand["surface_m2"] >= MIN_AREA_M2].reset_index(drop=True)

    # NDVI facultatif : confirme que la surface est bien peu végétalisée
    if ndvi_path:
        from rasterstats import zonal_stats
        zs = zonal_stats(cand.geometry, ndvi_path, stats=["mean"], all_touched=True)
        cand["ndvi_moy"] = [z["mean"] for z in zs]
        cand["peu_vegetalise"] = cand["ndvi_moy"] < NDVI_MAX_MINERAL

    # exposition : habitants dans 100 m (population résidente, STATPOP ha)
    hect = None
    if pop is not None:
        pop = pop.to_crs(CRS)
        buf = cand.copy()
        buf["geometry"] = buf.geometry.buffer(POP_RADIUS_M)
        joined = gpd.sjoin(pop[["BBTOT", "POP_VUL", "geometry"]], buf[["geometry"]],
                           predicate="intersects")
        agg = joined.groupby("index_right")[["BBTOT", "POP_VUL"]].sum()
        cand["hab_100m"] = agg["BBTOT"].reindex(cand.index).fillna(0).astype(int)
        cand["vulnerables_100m"] = agg["POP_VUL"].reindex(cand.index).fillna(0).astype(int)
        # surface minérale par hectare (pour croiser avec la température)
        hect = pop[["BBTOT", "POP_VUL", "POP_VUL_POURCENT", "geometry"]].copy()
        inter = gpd.overlay(hect.reset_index()[["index", "geometry"]],
                            cand[["geometry"]], how="intersection")
        inter["a"] = inter.geometry.area
        hect["mineral_m2"] = inter.groupby("index")["a"].sum().reindex(hect.index).fillna(0).round(0)
        hect["mineral_pct"] = (hect["mineral_m2"] / 10000 * 100).round(1)

    # score simple et lisible (0-100) : taille x confiance
    w = {"haute": 1.0, "moyenne": 0.7, "basse": 0.4}
    size = (cand["surface_m2"] / cand["surface_m2"].quantile(0.95)).clip(upper=1)
    cand["score"] = (100 * size * cand["confiance"].map(w)).round(0)
    return cand, hect


def fetch_osm(commune_poly_wgs84):
    import osmnx as ox
    ox.settings.timeout = 300
    get = lambda tags: ox.features_from_polygon(commune_poly_wgs84, tags)
    return (get(TAGS_CANDIDATES), get(TAGS_BUILDINGS),
            get(TAGS_VEGETATION), get(TAGS_WATER))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--donnees", default="donnees_projet")
    ap.add_argument("--out", default="sion_espaces_mineraux.gpkg")
    ap.add_argument("--ndvi", default=None, help="raster NDVI d'été (optionnel)")
    a = ap.parse_args()
    d = Path(a.donnees)
    commune = gpd.read_file(d / "Sion_limite_communale.gpkg").to_crs(CRS)
    pop = gpd.read_file(d / "pop_vulnerable_Sion.gpkg")
    poly = commune.to_crs(4326).geometry.union_all()
    cand, bld, veg, wat = fetch_osm(poly)
    # highway=pedestrian : on garde seulement les polygones (area=yes)
    out, hect = process(cand, bld, veg, wat, commune, pop, a.ndvi)
    out.to_file(a.out, layer="espaces_mineraux_candidats", driver="GPKG")
    if hect is not None:
        hect.to_file(a.out, layer="hectares_exposition", driver="GPKG")
    print(f"{len(out)} surfaces, {out.surface_m2.sum()/1e4:.1f} ha -> {a.out}")


if __name__ == "__main__":
    warnings.filterwarnings("ignore", category=UserWarning)
    main()
