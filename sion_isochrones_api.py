#!/usr/bin/env python3
"""
Isochrones de marche autour des espaces frais de Sion, via une API gratuite.

Pour chaque profil (3 classes d'âge x scénario normal / canicule), on calcule la
distance maximale de marche (vitesse x temps toléré, plafonnée à 1 km, voir
sion_acces_frais.py : AGES, SCENARIOS, DMAX_M), puis on demande à une API
d'isochrones la zone atteignable à pied sur le réseau OSM depuis les espaces frais.

APIs possibles (--api) :
  valhalla  (défaut) serveur public d'OpenStreetMap (FOSSGIS), sans clé, usage raisonnable
  ors       OpenRouteService : clé gratuite sur https://openrouteservice.org/dev/#/signup

On utilise des isochrones en DISTANCE le long du réseau : cela permet de donner à chaque
profil sa propre distance (vitesse x temps) avec n'importe quelle API.

Fichiers nécessaires (dans le même dossier) :
  sion_acces_frais.py   (hypothèses âges / scénarios, chargement de la population)
  donnees_projet/Sion_limite_communale.gpkg, donnees_projet/pop_vulnerable_Sion.gpkg
  (recommandé) --statpop fichier STATPOP complet avec classes d'âge

Exemples :
  python sion_isochrones_api.py --donnees donnees_projet --out resultats_iso
  python sion_isochrones_api.py --api ors --ors-key MA_CLE --types parc,bois,fountain
"""
import argparse
import hashlib
import json
import time
import warnings
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import requests
from shapely.geometry import Point, shape
from shapely.ops import unary_union

import sion_acces_frais as base

CRS = 2056
VALHALLA_URL = "https://valhalla1.openstreetmap.de/isochrone"
ORS_URL = "https://api.openrouteservice.org/v2/isochrones/foot-walking"

# --- Définition des espaces frais (à discuter dans le rapport) -------------
TYPES_DEFAUT = ["parc", "fountain", "library"]
TYPES_POSSIBLES = ["parc", "bois", "eau", "fountain", "drinking_water", "library"]
PARC_MIN_M2 = 3000        # surface minimale d'un parc / bois
EAU_MIN_M2 = 2000         # surface minimale d'un plan d'eau
PAS_ENTREE_M = 150        # un point d'entrée tous les 150 m le long du bord...
MAX_ENTREES = 8           # ...au maximum 8 par espace
DEDOUBLONNAGE_M = 40      # points à moins de 40 m : un seul


class ErreurRequete(Exception):
    pass


# ---------------------------------------------------------------------------
# 1. Espaces frais (OSM)
# ---------------------------------------------------------------------------
def points_entree(geom):
    bord = geom.boundary
    L = bord.length
    n = int(min(MAX_ENTREES, max(1, L // PAS_ENTREE_M)))
    return [bord.interpolate(k * L / n) for k in range(n)]


def charger_espaces_frais(commune, types, buffer_m=1000, extra_gpkg=None):
    """Retourne (points d'entrée, polygones des espaces) en EPSG:2056."""
    import osmnx as ox
    zone = commune.geometry.union_all().buffer(buffer_m)
    poly = gpd.GeoSeries([zone], crs=CRS).to_crs(4326).iloc[0]
    get = lambda tags: base.avec_reprises(lambda p: ox.features_from_polygon(p, tags), poly)

    tags = {}
    def ajouter(cle, valeurs):
        tags.setdefault(cle, []).extend(valeurs)
    if "parc" in types:
        ajouter("leisure", ["park"]); ajouter("landuse", ["village_green"])
    if "bois" in types:
        ajouter("landuse", ["forest"]); ajouter("natural", ["wood"])
    if "eau" in types:
        ajouter("natural", ["water"])
    points_osm = [t for t in ("fountain", "drinking_water", "library") if t in types]

    entrees, polys = [], []
    if tags:
        g = get(tags)
        if len(g):
            g = g.to_crs(CRS)
            g = g[g.geometry.geom_type.isin(["Polygon", "MultiPolygon"])]
            for _, r in g.iterrows():
                if r.get("natural") == "water":
                    typ = "eau"
                elif r.get("natural") == "wood" or r.get("landuse") == "forest":
                    typ = "bois"
                else:
                    typ = "parc"
                if typ not in types:
                    continue
                if r.geometry.area < (EAU_MIN_M2 if typ == "eau" else PARC_MIN_M2):
                    continue
                polys.append((typ, r.geometry))
                entrees += [(typ, p) for p in points_entree(r.geometry)]
    if points_osm:
        g = get({"amenity": points_osm})
        if len(g):
            g = g.to_crs(CRS)
            for _, r in g.iterrows():
                entrees.append((r.get("amenity", "point"), r.geometry.representative_point()))

    ent = gpd.GeoDataFrame(entrees, columns=["type", "geometry"], geometry="geometry", crs=CRS)
    if extra_gpkg:
        ex = gpd.read_file(extra_gpkg).to_crs(CRS)
        ex["geometry"] = ex.geometry.representative_point()
        ex["type"] = ex["type"] if "type" in ex else "ajout_manuel"
        ent = gpd.GeoDataFrame(pd.concat([ent, ex[["type", "geometry"]]], ignore_index=True),
                               geometry="geometry", crs=CRS)
    ent = ent[ent.within(zone)].copy()
    cle = list(zip((ent.geometry.x // DEDOUBLONNAGE_M).astype(int),
                   (ent.geometry.y // DEDOUBLONNAGE_M).astype(int)))
    ent = ent[~pd.Series(cle, index=ent.index).duplicated()].reset_index(drop=True)
    pol = gpd.GeoDataFrame(polys, columns=["type", "geometry"], geometry="geometry", crs=CRS)
    return ent, pol


# ---------------------------------------------------------------------------
# 2. Appels API (avec réessais, lots adaptatifs, cache)
# ---------------------------------------------------------------------------
def post_json(url, payload, headers=None, essais=5):
    """POST avec réessais. Lève ErreurRequete pour un refus (400)."""
    derniere = None
    for i in range(essais):
        try:
            r = requests.post(url, json=payload, headers=headers or {}, timeout=180)
        except requests.RequestException as e:
            derniere = str(e)
            time.sleep(10 * (i + 1))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code in (429, 502, 503, 504):
            attente = int(r.headers.get("Retry-After", 15 * (i + 1)))
            print(f"    serveur occupé ({r.status_code}), nouvel essai dans {attente} s")
            time.sleep(attente)
            derniere = f"{r.status_code} {r.text[:150]}"
            continue
        raise ErreurRequete(f"{r.status_code} {r.text[:300]}")
    raise RuntimeError(f"L'API ne répond pas : {derniere}")


def construire_requete(api, lonlat, dist_m, cle=None):
    if api == "valhalla":
        return VALHALLA_URL, {
            "locations": [{"lon": x, "lat": y} for x, y in lonlat],
            "costing": "pedestrian",
            "contours": [{"distance": dist_m / 1000.0}],        # km
            "polygons": True, "denoise": 0.2, "generalize": 5,
        }, {}
    if api == "ors":
        return ORS_URL, {
            "locations": [[x, y] for x, y in lonlat],
            "range": [dist_m], "range_type": "distance", "units": "m",
        }, {"Authorization": cle, "Content-Type": "application/json"}
    raise ValueError(api)


def isochrone_union(api, points_2056, dist_m, cle, cache, lot=10, pause=1.0):
    """Union des zones atteignables à `dist_m` mètres à pied depuis tous les points.
    Retourne (polygone, taille de lot acceptée par l'API)."""
    lonlat = [(p.x, p.y) for p in gpd.GeoSeries(points_2056, crs=CRS).to_crs(4326)]
    geoms, i, taille = [], 0, lot
    while i < len(lonlat):
        chunk = lonlat[i:i + taille]
        url, payload, headers = construire_requete(api, chunk, dist_m, cle)
        f = cache / (hashlib.sha1(json.dumps([api, payload], sort_keys=True).encode()).hexdigest() + ".json")
        if f.exists():
            fc = json.loads(f.read_text())
        else:
            try:
                fc = post_json(url, payload, headers)
            except ErreurRequete as e:
                if len(chunk) > 1:                       # limite de lots ? on réduit
                    taille = max(1, len(chunk) // 2)
                    print(f"    refus ({str(e)[:80]}...), lot réduit à {taille}")
                    continue
                warnings.warn(f"point ignoré (non rattachable au réseau ?) : {e}")
                i += 1
                continue
            f.write_text(json.dumps(fc))
            time.sleep(pause)
        for feat in fc.get("features", []):
            if feat.get("geometry"):
                geoms.append(shape(feat["geometry"]))
        i += len(chunk)
        if (i // max(1, taille)) % 10 == 0 or i >= len(lonlat):
            print(f"    {min(i, len(lonlat))}/{len(lonlat)} points traités")
    if not geoms:
        raise RuntimeError("L'API n'a renvoyé aucune isochrone.")
    u = unary_union([g.buffer(0) for g in geoms])
    return gpd.GeoSeries([u], crs=4326).to_crs(CRS).iloc[0], taille


# ---------------------------------------------------------------------------
# 3. Calcul des résultats (sans réseau : testable)
# ---------------------------------------------------------------------------
def calculer(pop, groupes, iso_par_dist, decoupe=None):
    iso_rows = []
    pop = pop.copy()
    cen = pop.geometry.centroid
    for k, cfg in groupes.items():
        d = cfg["dmax_m"]
        geom = iso_par_dist[d]
        ok = cen.within(geom).values
        pop[f"ok_{k}"] = ok
        pop[f"pop_{k}_loin"] = np.where(ok, 0, pop[f"pop_{k}"])
        if decoupe is not None:                      # on ne garde que l'intérieur de la commune
            geom = geom.intersection(decoupe)
        iso_rows.append(dict(profil=k, classe_age=cfg["base"], scenario=cfg["scenario"],
                             distance_max_m=d, minutes=round(cfg["tmax"], 1),
                             surface_ha=round(geom.area / 1e4, 1), geometry=geom))
    iso = gpd.GeoDataFrame(iso_rows, geometry="geometry", crs=CRS)
    lignes = []
    for k, cfg in groupes.items():
        tot, loin = pop[f"pop_{k}"].sum(), pop[f"pop_{k}_loin"].sum()
        lignes.append({"profil": k, "distance_max_m": cfg["dmax_m"],
                       "temps_max_min": round(cfg["tmax"], 1), "population": round(tot),
                       "hors_atteinte": round(loin),
                       "part_hors_atteinte_%": round(100 * loin / tot, 1) if tot else np.nan})
    return pop, iso, pd.DataFrame(lignes)


# ---------------------------------------------------------------------------
# 4. Cartes
# ---------------------------------------------------------------------------
def cartes(pop, iso, polys, entrees, commune, groupes, dossier):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    dossier.mkdir(parents=True, exist_ok=True)
    xmin, ymin, xmax, ymax = commune.total_bounds
    vmax = max(pop[f"pop_{k}_loin"].max() for k in groupes) or 1

    def fond(ax):
        commune.boundary.plot(ax=ax, color="k", linewidth=0.8, zorder=4)
        if len(polys):
            polys.plot(ax=ax, color="#8fd19e", edgecolor="#2e7d32", linewidth=0.4, zorder=3)
        if len(entrees) and not len(polys):
            entrees.plot(ax=ax, color="#2166ac", markersize=10, zorder=5)
        ax.set_xlim(xmin - 300, xmax + 300)
        ax.set_ylim(ymin - 300, ymax + 300)
        ax.set_axis_off()

    # a) un panneau par profil : habitants hors d'atteinte + isochrone
    noms = list(groupes)
    ncols = len({groupes[k]["base"] for k in noms})
    nrows = int(np.ceil(len(noms) / ncols))
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.5 * ncols, 5.2 * nrows),
                             constrained_layout=True)
    axes = np.atleast_1d(axes).ravel()
    for ax, k in zip(axes, noms):
        pop.plot(column=f"pop_{k}_loin", cmap="Reds", vmin=0, vmax=vmax, ax=ax,
                 linewidth=0, zorder=1, edgecolor="none")
        g = iso[iso.profil == k]
        g.plot(ax=ax, facecolor="#1b9e77", alpha=0.22, edgecolor="#1b9e77", linewidth=1.0, zorder=2)
        fond(ax)
        ax.set_title(f"{groupes[k]['base']} - {groupes[k]['scenario']}\n"
                     f"{groupes[k]['dmax_m']} m, {groupes[k]['tmax']:.0f} min", fontsize=10)
    for ax in axes[len(noms):]:
        ax.set_axis_off()
    fig.suptitle("Zone atteignable à pied depuis un espace frais (vert) et habitants hors d'atteinte (rouge)")
    fig.savefig(dossier / "isochrones_par_profil.png", dpi=200)
    plt.close(fig)

    # b) une carte : qui peut arriver où en canicule
    cani = {k: c for k, c in groupes.items() if c["scenario"] == "canicule"} or groupes
    fig, ax = plt.subplots(figsize=(9, 8))
    par_dist = {}
    for k, c in cani.items():
        par_dist.setdefault(c["dmax_m"], []).append(c["base"])
    couleurs = ["#fdae61", "#1a9850", "#2c7bb6", "#d7191c"]
    import matplotlib.patches as mpatches
    legende = []
    for i, d in enumerate(sorted(par_dist, reverse=True)):
        k0 = next(k for k, c in cani.items() if c["dmax_m"] == d)
        iso[iso.profil == k0].plot(ax=ax, facecolor=couleurs[i % 4], alpha=0.35,
                                   edgecolor=couleurs[i % 4], linewidth=1.2, zorder=2 + i)
        legende.append(mpatches.Patch(color=couleurs[i % 4], alpha=0.5,
                                      label=f"{', '.join(par_dist[d])} : {d} m"))
    fond(ax)
    ax.legend(handles=legende, loc="lower left", title="Atteignable à pied (canicule)")
    ax.set_title("Qui peut atteindre un espace frais en canicule, sans dépasser son budget de marche")
    fig.savefig(dossier / "canicule_qui_atteint_ou.png", dpi=200, bbox_inches="tight")
    plt.close(fig)


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--donnees", default="donnees_projet")
    ap.add_argument("--statpop")
    ap.add_argument("--api", choices=["valhalla", "ors"], default="valhalla")
    ap.add_argument("--ors-key")
    ap.add_argument("--types", default=",".join(TYPES_DEFAUT),
                    help=f"types d'espaces frais parmi {TYPES_POSSIBLES}")
    ap.add_argument("--cool", help="gpkg de points ajoutés à la main")
    ap.add_argument("--buffer", type=int, default=0,
                    help="marge autour de la commune (m) pour chercher des espaces frais ; "
                         "0 = seulement dans la commune (défaut)")
    ap.add_argument("--dmax", type=int, default=base.DMAX_M)
    ap.add_argument("--lot", type=int, default=10, help="points par requête")
    ap.add_argument("--out", default="resultats_iso")
    a = ap.parse_args()
    if a.api == "ors" and not a.ors_key:
        raise SystemExit("Pour --api ors, fournissez --ors-key (clé gratuite OpenRouteService).")
    types = [t.strip() for t in a.types.split(",") if t.strip()]
    d, out = Path(a.donnees), Path(a.out)
    (out / "cache_api").mkdir(parents=True, exist_ok=True)

    commune = gpd.read_file(d / "Sion_limite_communale.gpkg").to_crs(CRS)
    profils = base.construire_profils(a.dmax)
    pop, groupes = base.charger_population(d / "pop_vulnerable_Sion.gpkg", a.statpop, profils)
    print("Espaces frais (OSM)...")
    entrees, polys = charger_espaces_frais(commune, types, buffer_m=a.buffer, extra_gpkg=a.cool)
    print(f"{len(entrees)} points d'entrée, {len(polys)} espaces (types : {types})")
    if len(entrees) == 0:
        raise SystemExit("ARRÊT : aucun espace frais trouvé (serveur OSM saturé ?). Relancez plus tard "
                         "ou fournissez --cool.")
    if len(entrees) > 400:
        print("ATTENTION : beaucoup de points ; durcissez la définition (--types) ou les surfaces minimales.")

    distances = sorted({c["dmax_m"] for c in groupes.values()})
    pause = 1.0 if a.api == "valhalla" else 3.5
    iso_par_dist, lot = {}, a.lot
    for dist in distances:
        print(f"Isochrone {dist} m via {a.api}...")
        iso_par_dist[dist], lot = isochrone_union(a.api, entrees.geometry, dist, a.ors_key,
                                                  out / "cache_api", lot=lot, pause=pause)

    res, iso, resume = calculer(pop, groupes, iso_par_dist, decoupe=commune.geometry.union_all())
    gpkg = out / "isochrones_frais.gpkg"
    res.to_file(gpkg, layer="hectares_acces", driver="GPKG")
    iso.to_file(gpkg, layer="isochrones", driver="GPKG")
    entrees.to_file(gpkg, layer="espaces_frais_entrees", driver="GPKG")
    if len(polys):
        polys.to_file(gpkg, layer="espaces_frais_polygones", driver="GPKG")
    resume.to_csv(out / "resume.csv", index=False)
    cartes(res, iso, polys, entrees, commune, groupes, out / "cartes")
    print(resume.to_string(index=False))
    print(f"Résultats dans {out}/")


if __name__ == "__main__":
    main()
