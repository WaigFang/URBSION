#!/usr/bin/env python3
"""
Accessibilité piétonne aux espaces frais à Sion, par groupe d'âge, en été.

Pour chaque hectare (STATPOP) : temps de marche jusqu'à l'espace frais le plus
proche sur le réseau piéton OpenStreetMap, pour 3 classes d'âge (-25, 25-54, 55+)
et 2 scénarios (normal, canicule). Chaque profil a une vitesse, un temps toléré
dehors et une distance maximale (1 km par défaut). Option : effet de la pente (Tobler).

Entrées (voir README.md) :
  --donnees DOSSIER   contient Sion_limite_communale.gpkg et pop_vulnerable_Sion.gpkg
  --statpop FICHIER   (recommandé) fichier BFS d'origine avec les classes d'âge
                      BBM01-19 / BBW01-19 (.gpkg ou .csv), clé RELI
  --dem FICHIER       (option) MNT en EPSG:2056, ex. swissALTI3D, pour la pente
  --temp FICHIER      (option) GeoTIFF de température (meteoblue) pour le croisement
  --cool FICHIER      (option) points d'espaces frais ajoutés à la main (gpkg)

Sorties dans --out (dossier) :
  acces_frais.gpkg    couches : hectares_acces, espaces_frais, isochrones
  resume.csv          part de population hors d'atteinte, par groupe
  cartes/*.png        cartes prêtes pour la présentation

HYPOTHÈSES À JUSTIFIER dans le rapport : vitesses, ralentissement, temps max,
définition des espaces frais. Les valeurs ci-dessous sont des hypothèses de
départ, pas des valeurs mesurées pour Sion. Testez des variantes.
"""
import argparse
import math
import warnings
from pathlib import Path

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
from shapely.geometry import Point

CRS = 2056

# ---------------------------------------------------------------------------
# HYPOTHÈSES (à modifier ici) : ce sont des valeurs de départ, PAS des mesures.
# À justifier avec la littérature dans le rapport, puis à tester en variantes.
#
# Principe : pour chaque classe d'âge et chaque scénario (normal / canicule),
#   vitesse  = vitesse normale de la classe x coefficient de vitesse du scénario
#   temps    = temps maximal toléré dehors dans ce scénario (minutes)
#   distance = vitesse x temps, plafonnée à DMAX_M (1 km par défaut)
# Le budget retenu est le plus petit des deux : min(temps toléré, DMAX_M / vitesse).
# ---------------------------------------------------------------------------
DMAX_M = 1000   # distance maximale de marche vers un espace frais, en mètres

# Classes d'âge STATPOP : 01 = 0-4 ans, 02 = 5-9, ... 19 = 90 ans et +
AGES = {
    "moins25": dict(classes=range(1, 6),   v=1.35),   # 0-24 ans   (v : m/s, plat, temps normal)
    "25_54":   dict(classes=range(6, 12),  v=1.30),   # 25-54 ans
    "55plus":  dict(classes=range(12, 20), v=1.10),   # 55 ans et +
}
SCENARIOS = {
    # coef_vitesse : multiplie la vitesse normale ; tmax : minutes tolérées dehors
    "normal":   dict(coef_vitesse={"moins25": 1.00, "25_54": 1.00, "55plus": 1.00},
                     tmax={"moins25": 30, "25_54": 30, "55plus": 30}),
    "canicule": dict(coef_vitesse={"moins25": 0.95, "25_54": 0.90, "55plus": 0.80},
                     tmax={"moins25": 20, "25_54": 15, "55plus": 10}),
}


def construire_profils(dmax=DMAX_M):
    """Un profil par classe d'âge et par scénario (ex. '55plus_canicule')."""
    profils = {}
    for sc, cfg_sc in SCENARIOS.items():
        for g, cfg in AGES.items():
            v = cfg["v"] * cfg_sc["coef_vitesse"][g]
            tmax = min(cfg_sc["tmax"][g], dmax / v / 60)          # minutes
            profils[f"{g}_{sc}"] = dict(v=v, chaleur=1.0, tmax=tmax,
                                        dmax_m=round(v * tmax * 60),
                                        base=g, scenario=sc)
    return profils


SEUILS_MIN = [5, 10, 15]          # classes de temps pour les cartes
SNAP_MAX_M = 150                  # au-delà, l'hectare est trop loin du réseau
PARC_MIN_M2 = 2000                # taille minimale d'un parc/bois pris en compte
EAU_MIN_M2 = 500                  # taille minimale d'un plan d'eau
PAS_BORD_M = 40                   # un point d'entrée tous les 40 m le long du bord

TAGS_POLYGONES = {
    "leisure": ["park", "garden"],
    "landuse": ["forest", "village_green"],
    "natural": ["wood", "water"],
}
TAGS_POINTS = {
    "amenity": ["fountain", "drinking_water", "library"],
}


# ---------------------------------------------------------------------------
# Vitesse selon la pente (fonction de Tobler), normalisée sur le plat
# ---------------------------------------------------------------------------
def tobler(pente):
    """Vitesse (km/h) selon la pente (rapport dh/dx). Plat -> ~5 km/h."""
    return 6.0 * math.exp(-3.5 * abs(pente + 0.05))


def facteur_pente(pente):
    return tobler(pente) / tobler(0.0)


# ---------------------------------------------------------------------------
# Données
# ---------------------------------------------------------------------------
def charger_population(chemin_hect, chemin_statpop=None, profils=None):
    profils = profils or construire_profils()
    pop = gpd.read_file(chemin_hect).to_crs(CRS)
    pop["RELI"] = pop["RELI"].astype("int64")
    if chemin_statpop:
        p = Path(chemin_statpop)
        if p.suffix.lower() == ".gpkg":
            df = pd.DataFrame(gpd.read_file(p).drop(columns="geometry", errors="ignore"))
        else:
            df = pd.read_csv(p, sep=None, engine="python")
        df["RELI"] = df["RELI"].astype("int64")
        cols = ["RELI"] + [c for c in df.columns
                           if c.startswith(("BBM", "BBW")) and c[3:].isdigit()]
        pop = pop.drop(columns=[c for c in cols if c != "RELI" and c in pop.columns]) \
                 .merge(df[cols], on="RELI", how="left")
    avec_ages = all(f"BBM{i:02d}" in pop.columns for i in (1, 12, 19))
    if avec_ages:
        for g, cfg in AGES.items():
            cols = [f"BB{s}{i:02d}" for s in "MW" for i in cfg["classes"]]
            pop[f"pop_{g}"] = pop[cols].fillna(0).sum(axis=1)
        actifs = dict(profils)
        bases = list(AGES)
    else:
        warnings.warn("Pas de classes d'âge : repli sur BBTOT et POP_VUL. "
                      "Fournissez --statpop pour la répartition par âge.")
        pop["pop_55plus"] = pop["POP_VUL"].astype(float)
        pop["pop_25_54"] = (pop["BBTOT"] - pop["POP_VUL"]).clip(lower=0).astype(float)
        actifs = {k: v for k, v in profils.items() if v["base"] in ("55plus", "25_54")}
        bases = ["25_54", "55plus"]
    for k, cfg in actifs.items():
        pop[f"pop_{k}"] = pop[f"pop_{cfg['base']}"]
    pop["pop_total"] = pop[[f"pop_{g}" for g in bases]].sum(axis=1)
    return pop, actifs


ENDPOINTS_OVERPASS = ["https://overpass-api.de/api",
                      "https://overpass.kumi.systems/api",
                      "https://overpass.private.coffee/api"]


def avec_reprises(fonction, *args, essais=8, attente=15):
    """Réessaie une requête OSM (serveurs souvent saturés), en alternant les serveurs."""
    import time
    import osmnx as ox
    derniere = None
    for i in range(essais):
        url = ENDPOINTS_OVERPASS[i % len(ENDPOINTS_OVERPASS)]
        for nom in ("overpass_url", "overpass_endpoint"):   # selon la version d'osmnx
            try:
                setattr(ox.settings, nom, url)
            except Exception:                              # noqa: BLE001
                pass
        try:
            return fonction(*args)
        except Exception as e:                             # noqa: BLE001
            if type(e).__name__ == "InsufficientResponseError":
                return gpd.GeoDataFrame(geometry=[], crs=4326)   # rien trouvé : pas une panne
            derniere = e
            pause = min(attente * (i + 1), 90)
            print(f"  essai {i + 1}/{essais} échoué sur {url} ({str(e)[:60].strip()}...). "
                  f"Nouvel essai dans {pause} s")
            time.sleep(pause)
    raise RuntimeError("Le serveur OpenStreetMap ne répond pas. Réessayez dans quelques "
                       "minutes (il est souvent saturé).") from derniere


def construire_reseau(commune, buffer_m=1000):
    import osmnx as ox
    zone = commune.geometry.union_all().buffer(buffer_m)
    poly = gpd.GeoSeries([zone], crs=CRS).to_crs(4326).iloc[0]
    G = avec_reprises(lambda p: ox.graph_from_polygon(p, network_type="walk", simplify=True), poly)
    return ox.project_graph(G, to_crs=CRS)


def charger_espaces_frais(commune, buffer_m=1000, extra_gpkg=None, types=None):
    """Points d'entrée d'espaces frais (OSM) en EPSG:2056."""
    import osmnx as ox
    zone = commune.geometry.union_all().buffer(buffer_m)
    poly = gpd.GeoSeries([zone], crs=CRS).to_crs(4326).iloc[0]
    lignes = []
    get = lambda tags: avec_reprises(lambda p: ox.features_from_polygon(p, tags), poly)
    try:
        polys = get(TAGS_POLYGONES)
        polys = polys.to_crs(CRS) if len(polys) else polys
        polys = polys[polys.geometry.geom_type.isin(["Polygon", "MultiPolygon"])] if len(polys) else polys
        for _, r in polys.iterrows():
            eau = r.get("natural") == "water"
            if r.geometry.area < (EAU_MIN_M2 if eau else PARC_MIN_M2):
                continue
            typ = "eau" if eau else ("bois" if (r.get("natural") == "wood" or r.get("landuse") == "forest") else "parc")
            bord = r.geometry.boundary
            n = max(1, int(bord.length // PAS_BORD_M))
            for k in range(n):
                lignes.append((typ, bord.interpolate(k * bord.length / n)))
    except Exception as e:                                   # noqa: BLE001
        warnings.warn(f"Polygones OSM non récupérés : {e}")
    try:
        pts = get(TAGS_POINTS)
        pts = pts.to_crs(CRS) if len(pts) else pts
        for _, r in pts.iterrows():
            lignes.append((r.get("amenity", "point"), r.geometry.representative_point()))
    except Exception as e:                                   # noqa: BLE001
        warnings.warn(f"Points OSM non récupérés : {e}")
    gdf = gpd.GeoDataFrame(lignes, columns=["type", "geometry"], geometry="geometry", crs=CRS)
    gdf = gdf[gdf.within(zone)].reset_index(drop=True)     # on coupe les bords des grands bois / du Rhône
    if types:
        gdf = gdf[gdf["type"].isin(types)].reset_index(drop=True)
    if extra_gpkg:
        ex = gpd.read_file(extra_gpkg).to_crs(CRS)
        ex["geometry"] = ex.geometry.representative_point()
        ex["type"] = ex.get("type", "ajout_manuel")
        gdf = pd.concat([gdf, ex[["type", "geometry"]]], ignore_index=True)
        gdf = gpd.GeoDataFrame(gdf, geometry="geometry", crs=CRS)
    return gdf


# ---------------------------------------------------------------------------
# Calcul (sans accès réseau : testable)
# ---------------------------------------------------------------------------
def ajouter_pente(G, dem_path):
    import osmnx as ox
    G = ox.elevation.add_node_elevations_raster(G, dem_path)
    G = ox.elevation.add_edge_grades(G, add_absolute=False)
    return G


def calculer_acces(G, pop, froids, groupes, avec_pente=False):
    """Ajoute à `pop` les colonnes min_<g>, ok_<g>, pop_<g>_loin."""
    import osmnx as ox

    # 1) temps de parcours de chaque tronçon, par groupe
    for u, v, k, d in G.edges(keys=True, data=True):
        L = d["length"]
        pente = d.get("grade", 0.0) if avec_pente else 0.0
        pente = max(-0.35, min(0.35, pente))   # évite les pentes aberrantes (bords de MNT)
        f = facteur_pente(pente)
        for g, cfg in groupes.items():
            d[f"t_{g}"] = L / (cfg["v"] * cfg["chaleur"] * f)

    # 2) points -> noeuds du réseau
    nf, df = ox.distance.nearest_nodes(G, froids.geometry.x.values,
                                       froids.geometry.y.values, return_dist=True)
    froids = froids.copy()
    froids["noeud"], froids["dist_noeud"] = nf, df
    cen = pop.geometry.centroid
    no, do = ox.distance.nearest_nodes(G, cen.x.values, cen.y.values, return_dist=True)
    pop = pop.copy()
    pop["noeud"], pop["dist_reseau_m"] = no, do

    # 3) plus court chemin multi-sources, sur le graphe inversé
    #    (le coût obtenu est celui de l'hectare vers l'espace frais, pente comprise)
    Gr = G.reverse(copy=True)
    temps_par_groupe = {}
    for g, cfg in groupes.items():
        S = "__source__"
        Gr.add_node(S)
        meilleur = froids.groupby("noeud")["dist_noeud"].min()
        for n, dist in meilleur.items():
            Gr.add_edge(S, n, **{f"t_{g}": dist / (cfg["v"] * cfg["chaleur"])})
        temps = nx.single_source_dijkstra_path_length(Gr, S, weight=f"t_{g}")
        Gr.remove_node(S)
        temps_par_groupe[g] = temps
        sec = pop["noeud"].map(temps).astype(float)
        sec = sec + pop["dist_reseau_m"] / (cfg["v"] * cfg["chaleur"])
        sec[pop["dist_reseau_m"] > SNAP_MAX_M] = np.nan
        pop[f"min_{g}"] = (sec / 60).round(1)
        pop[f"ok_{g}"] = pop[f"min_{g}"] <= cfg["tmax"]
        pop[f"pop_{g}_loin"] = np.where(pop[f"ok_{g}"], 0, pop[f"pop_{g}"])
    pop.attrs["temps_noeuds"] = temps_par_groupe
    return pop


def isochrones(G, temps_par_groupe, groupes, bandes=(), largeur_m=30):
    """Polygones des zones atteignables à pied depuis un espace frais, par groupe et par durée.

    Une rue est dans l'isochrone si ses deux extrémités sont atteintes dans le temps
    donné ; on l'épaissit de `largeur_m` pour obtenir une surface."""
    import osmnx as ox
    aretes = ox.graph_to_gdfs(G, nodes=False).reset_index()
    lignes = []
    for g, temps in temps_par_groupe.items():
        for b in sorted(set(bandes) | {groupes[g]["tmax"]}):
            ok = {n for n, t in temps.items() if t <= b * 60}
            sel = aretes[aretes["u"].isin(ok) & aretes["v"].isin(ok)]
            if sel.empty:
                continue
            geom = sel.geometry.buffer(largeur_m).union_all()
            lignes.append(dict(profil=g, classe_age=groupes[g].get("base", g),
                               scenario=groupes[g].get("scenario", ""),
                               minutes=round(b, 1),
                               distance_max_m=round(groupes[g]["v"] * b * 60),
                               limite_du_groupe=bool(b == groupes[g]["tmax"]),
                               surface_ha=round(geom.area / 1e4, 1), geometry=geom))
    return gpd.GeoDataFrame(lignes, geometry="geometry", crs=CRS)


def croiser_temperature(pop, temp_path, quantile=0.75):
    from rasterstats import zonal_stats
    zs = zonal_stats(pop.geometry, temp_path, stats=["mean"], all_touched=True)
    pop["temp_moy"] = [z["mean"] for z in zs]
    seuil = pop["temp_moy"].quantile(quantile)
    pop["chaud"] = pop["temp_moy"] >= seuil
    return pop, seuil


def resumer(pop, groupes):
    lignes = []
    for g in groupes:
        tot = pop[f"pop_{g}"].sum()
        loin = pop[f"pop_{g}_loin"].sum()
        l = {"profil": g, "temps_max_min": round(groupes[g]["tmax"], 1),
             "distance_max_m": groupes[g].get("dmax_m"), "population": round(tot),
             "hors_atteinte": round(loin),
             "part_hors_atteinte_%": round(100 * loin / tot, 1) if tot else np.nan,
             "temps_median_min": round(pop[f"min_{g}"].median(), 1)}
        if "chaud" in pop:
            chaud = pop[pop["chaud"]]
            l["pop_zone_chaude_hors_atteinte"] = round(chaud[f"pop_{g}_loin"].sum())
        lignes.append(l)
    return pd.DataFrame(lignes)


# ---------------------------------------------------------------------------
# Cartes
# ---------------------------------------------------------------------------
def cartes(pop, froids, commune, groupes, dossier):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap
    dossier.mkdir(parents=True, exist_ok=True)
    bornes = [0] + SEUILS_MIN + [999]
    cmap = ListedColormap(["#1a9850", "#fee08b", "#f46d43", "#a50026"])
    norm = BoundaryNorm(bornes, cmap.N)
    noms = list(groupes)
    ncols = len({groupes[g].get("base", g) for g in noms})
    nrows = int(np.ceil(len(noms) / ncols))
    xmin, ymin, xmax, ymax = commune.total_bounds
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.5 * ncols, 5.2 * nrows),
                             constrained_layout=True)
    axes = np.atleast_1d(axes).ravel()
    for ax, g in zip(axes, noms):
        pop.plot(column=f"min_{g}", cmap=cmap, norm=norm, ax=ax,
                 missing_kwds=dict(color="#dddddd"), linewidth=0)
        commune.boundary.plot(ax=ax, color="k", linewidth=0.8)
        froids.plot(ax=ax, color="#2166ac", markersize=14, edgecolor="white", linewidth=0.4, zorder=5)
        ax.set_xlim(xmin - 300, xmax + 300)
        ax.set_ylim(ymin - 300, ymax + 300)
        cfg = groupes[g]
        ax.set_title(f"{cfg.get('base', g)} - {cfg.get('scenario', '')}\n"
                     f"limite {cfg['tmax']:.0f} min (~{cfg.get('dmax_m', '')} m)", fontsize=10)
        ax.set_axis_off()
    for ax in axes[len(noms):]:
        ax.set_axis_off()
    fig.suptitle("Minutes de marche vers l'espace frais le plus proche (points bleus)", fontsize=12)
    fig.savefig(dossier / "temps_marche_par_groupe.png", dpi=200)
    plt.close(fig)

    if "chaud" in pop:
        pop = pop.copy()
        cani = [g for g in groupes if groupes[g].get("scenario") == "canicule"] or list(groupes)
        pop["prio"] = sum(pop[f"pop_{g}_loin"] for g in cani) * pop["chaud"]   # scénario canicule
        fig, ax = plt.subplots(figsize=(8, 7))
        pop.plot(column="prio", cmap="Reds", legend=True, ax=ax, linewidth=0,
                 legend_kwds={"label": "habitants hors d'atteinte en zone chaude"})
        commune.boundary.plot(ax=ax, color="k", linewidth=0.8)
        ax.set_title("Priorités : zone chaude, loin d'un espace frais, habitants concernés")
        ax.set_axis_off()
        fig.savefig(dossier / "priorites.png", dpi=200, bbox_inches="tight")
        plt.close(fig)


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--donnees", default="donnees_projet")
    ap.add_argument("--statpop")
    ap.add_argument("--dem")
    ap.add_argument("--temp")
    ap.add_argument("--cool")
    ap.add_argument("--dmax", type=int, default=DMAX_M, help="distance max de marche (m)")
    ap.add_argument("--types", help="types d'espaces frais à garder, séparés par des virgules (parc,bois,eau,fountain,drinking_water,library)")
    ap.add_argument("--out", default="resultats_acces")
    a = ap.parse_args()
    d, out = Path(a.donnees), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    commune = gpd.read_file(d / "Sion_limite_communale.gpkg").to_crs(CRS)
    pop, groupes = charger_population(d / "pop_vulnerable_Sion.gpkg", a.statpop,
                                      construire_profils(a.dmax))
    print("Téléchargement du réseau piéton OSM...")
    G = construire_reseau(commune)
    avec_pente = False
    if a.dem:
        G = ajouter_pente(G, a.dem)
        avec_pente = True
    print("Espaces frais...")
    types = a.types.split(",") if a.types else None
    froids = charger_espaces_frais(commune, extra_gpkg=a.cool, types=types)
    print(f"{len(froids)} points d'entrée d'espaces frais")
    if len(froids) == 0:
        raise SystemExit("ARRÊT : aucun espace frais n'a été récupéré (serveur OSM saturé ?). "
                         "Relancez dans quelques minutes, ou fournissez --cool avec vos points. "
                         "Les résultats auraient été faux (100 % hors d'atteinte).")
    res = calculer_acces(G, pop, froids, groupes, avec_pente)
    seuil = None
    if a.temp:
        res, seuil = croiser_temperature(res, a.temp)
    gpkg = out / "acces_frais.gpkg"
    res.drop(columns=["noeud"]).to_file(gpkg, layer="hectares_acces", driver="GPKG")
    froids.to_file(gpkg, layer="espaces_frais", driver="GPKG")
    iso = isochrones(G, res.attrs["temps_noeuds"], groupes)
    iso.to_file(gpkg, layer="isochrones", driver="GPKG")
    resume = resumer(res, groupes)
    resume.to_csv(out / "resume.csv", index=False)
    cartes(res, froids, commune, groupes, out / "cartes")
    print(resume.to_string(index=False))
    if seuil is not None:
        print(f"Seuil 'zone chaude' (quantile 75 %) : {seuil:.1f} °C")
    print(f"Résultats dans {out}/")


if __name__ == "__main__":
    main()
