#!/usr/bin/env python3
"""Indicateur thermique national (30 stations) : mesures en direct de Météo-France et projection du mois.

Moyenne du jour = (Tn + Tx) / 2 dans chaque station, puis moyenne simple des 30 stations.
Usage : python itn.py [--tout]   (--tout refait aussi les fichiers quotidiens, les scores, l'archive et l'image)
"""
import calendar
import csv
import datetime as dt
import io
import json
import math
import os
import sys
import time
from zoneinfo import ZoneInfo

import requests

from commun import (APPRENTI, ENSEMBLES, GOOGLE, HEURE, HORIZON, JOUR, MINI, MODELES, NOMS, STATIONS, TOUS, UTC, anciennes_previsions, apprendre, ecrire_csv,
                    fenetres, juger, lire_csv, melange, moyenne, national, national_prevu, par_station, quotidiens, recette,
                    section_apprentissage)

PARIS = ZoneInfo("Europe/Paris")
DIRECT = "https://public-api.meteofrance.fr/public/DPPaquetObs/v2/paquet/horaire"
PREV = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE = "https://ensemble-api.open-meteo.com/v1/ensemble"
FAMILLES = {"deterministes": ("Déterministes européens", ["ecmwf_ifs", "ecmwf_aifs025_single"]),
            "ensembles": ("Ensembles européens", list(ENSEMBLES))}
# On corrige les trois quarts du biais de chaque station ; au-delà de 5 jours, avec le biais mesuré à 5 jours (test avril-décembre 2026)
PART_BIAIS, ECHEANCE_BIAIS = 0.75, 5
# Les deux années les plus chaudes avant 2026, tracées en fond ; en 2027, 2026 seule
REPERES = {2026: [2022, 2023]}
REPERE_SUIVANT = [2026]
MARGE_ANNEE = 0.1                     # projection annuelle : le 15 décembre, ou dès le 1er si elle est précise à ± 0,1 °C
TOLERANCE = 0.15                      # écart admis entre le direct et les fichiers contrôlés
MOIS = "janvier février mars avril mai juin juillet août septembre octobre novembre décembre".split()
SOCLE = json.load(open("donnees/socle.json", encoding="utf-8")) if os.path.exists("donnees/socle.json") else {}
DECALAGES = SOCLE.get("decalages", {})


# ---------- outils ----------
def nb(x, n=1, signe=False):
    if x is None:
        return "–"
    x = round(x + 0.0, n) + 0.0
    return (f"{x:+.{n}f}" if signe else f"{x:.{n}f}").replace(".", ",").replace("-", "−")


def date_fr(d, annee=False):
    return f"{'1er' if d.day == 1 else d.day} {MOIS[d.month - 1]}" + (f" {d.year}" if annee else "")


def de(mois):
    return ("d'" if mois[0] in "ao" else "de ") + mois


def _normales():
    """Normales quotidiennes lissées, ajustées pour que leur moyenne sur un mois redonne la normale du mois."""
    J = [dt.date(2027, 1, 1) + i * JOUR for i in range(365)]
    N = {d: SOCLE["jours"][f"{d.month:02d}-{d.day:02d}"] for d in J}
    for _ in range(40):
        e = [SOCLE["mensuelles"][m - 1] - moyenne([N[d] for d in J if d.month == m]) for m in range(1, 13)]
        for d in J:
            a = d.month - 1 if d.day >= 15 else d.month - 2   # mois dont le milieu précède
            x = (d.day - 15) / 30.4 if d.day >= 15 else (d.day + 15.4) / 30.4
            N[d] += e[a % 12] * (1 - x) + e[(a + 1) % 12] * x
    return {(d.month, d.day): x for d, x in N.items()}


NORMALES_JOUR = _normales() if SOCLE else {}


def normale(d):
    return NORMALES_JOUR[d.month, min(d.day, 28) if d.month == 2 else d.day]


# ---------- sources ----------
def celsius(t):
    v = round(float(t) - 273.15, 1) if t else None
    return v if v is not None and -45 <= v <= 50 else None


def appel(departement):
    erreur = None
    for _ in range(4):
        try:
            r = requests.get(DIRECT, params={"id-departement": departement.lstrip("0"), "format": "csv"}, timeout=60,
                             headers={"apikey": os.environ.get("METEOFRANCE_CLE", "").strip()})
            if r.status_code in (401, 403):
                raise ValueError("clé Météo-France absente, refusée ou expirée")
            if r.ok:
                return list(csv.DictReader(io.StringIO(r.text), delimiter=";"))
            erreur = r.status_code
        except requests.RequestException as e:
            erreur = type(e).__name__
        time.sleep(20)
    print(f"Département {departement} : erreur {erreur}")
    return []


def mesures(maintenant):
    """{station: {fin de l'heure: (t, mini, maxi)}} sur les 4 derniers jours."""
    M = {n: {} for n in NOMS}
    for s in STATIONS:
        for l in appel(s["departement"]):
            if l["geo_id_insee"].zfill(8) != (s["poste_suivant"] or s["poste"]):
                continue
            t, tn, tx = (celsius(l[c]) for c in ("t", "tn", "tx"))
            # un extrême très éloigné de la température de la même heure est une erreur de mesure
            if t is not None:
                tn, tx = (None if v is not None and abs(v - t) > 15 else v for v in (tn, tx))
            h = dt.datetime.strptime(l["validity_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if h <= maintenant:
                M[s["station"]][h] = (t, tn, tx)
        time.sleep(1.3)   # la clé est partagée avec le suivi des records : 50 demandes par minute au plus
    if sum(bool(v) for v in M.values()) < MINI:
        raise ValueError("trop peu de stations en direct")
    return M


def previsions():
    """{modèle: {station: {heure: température}}}"""
    F = {}
    for url, liste in ((PREV, MODELES), (ENSEMBLE, ENSEMBLES), (ENSEMBLE, GOOGLE), (PREV, APPRENTI)):
        try:
            R = par_station(url, ["temperature_2m"], liste, past_days=3, forecast_days=HORIZON + 2)
            for m in liste:
                F[m] = {n: C.get(f"temperature_2m_{m}", C.get("temperature_2m", {})) for n, C in R.items()}
        except (requests.RequestException, KeyError, ValueError) as e:
            if liste is MODELES:
                raise
            print("Indisponible :", ", ".join(liste.values()), e)
    return F


# ---------- calculs ----------
def extremes(M, d):
    """{station: (tn, tx, heures de Tn, heures de Tx)} d'après les mesures en direct."""
    N, X = fenetres(d)
    res = {}
    for n in NOMS:
        a = [M[n][t][1] for t in N if t in M[n] and M[n][t][1] is not None]
        b = [M[n][t][2] for t in X if t in M[n] and M[n][t][2] is not None]
        res[n] = (min(a) if a else None, max(b) if b else None, len(a), len(b))
    return res


def bilan(E, mois):
    """(moyenne, Tn, Tx, stations) du pays."""
    ok = {n: e for n, e in E.items() if e and e[0] is not None and e[1] is not None}
    tm = national({n: (e[0] + e[1]) / 2 for n, e in ok.items()}, mois, DECALAGES)
    return (None if tm is None else round(tm, 2), *(round(moyenne([e[i] for e in ok.values()]), 1) if ok else None for i in (0, 1)), len(ok))


def journalier(M, Q, anciens, aujourdhui):
    """Valeur de chaque jour : fichiers contrôlés de Météo-France, sinon mesures en direct."""
    D = {dt.date.fromisoformat(r["date"]): r for r in anciens}
    direct = {}
    for k in range(4, 0, -1):
        d = aujourdhui - k * JOUR
        b = bilan({n: e for n, e in extremes(M, d).items() if e[2] >= 23 and e[3] >= 23}, d.month)
        if b[0] is not None:
            direct[d] = b
    officiel = {}
    for d in sorted({d for S in Q.values() for d in S}):
        b = bilan({n: Q[n].get(d) for n in NOMS}, d.month)
        if d < aujourdhui and b[0] is not None:
            officiel[d] = b
    for d in sorted(set(direct) | set(officiel)):
        r = D.get(d, {"date": d.isoformat(), "officiel": "", "direct": "", "ecart": "", "retenu": "", "tn": "", "tx": "", "stations": ""})
        if d in direct:
            r["direct"] = direct[d][0]
        if d in officiel:
            r["officiel"] = officiel[d][0]
        b = officiel.get(d) or (direct[d] if d in direct and r["officiel"] == "" else None)
        if b:
            r["retenu"], r["tn"], r["tx"], r["stations"] = b
        if "" not in (r["officiel"], r["direct"]):
            r["ecart"] = round(float(r["direct"]) - float(r["officiel"]), 2)
        D[d] = r
    return dict(sorted(D.items()))


def biais_stations(P, Q, fin):
    """{modèle: {échéance: {station: biais}}} sur 30 jours."""
    B = {}
    for m in P:
        for k in range(ECHEANCE_BIAIS + 1):
            for n in NOMS:
                e = []
                for d, v in P[m][k].items():
                    o = Q[n].get(d)
                    if d > fin - 30 * JOUR and n in v and o and None not in o:
                        e.append(v[n] - (o[0] + o[1]) / 2)
                if len(e) >= 20:
                    B.setdefault(m, {}).setdefault(str(k), {})[n] = round(moyenne(e), 2)
    return B


def calcul_scores(P, V, aujourdhui):
    """Erreur moyenne et biais de chaque modèle, mois par mois."""
    # De 8 à 10 jours : nos propres prévisions archivées, seules disponibles
    for l in lire_csv("donnees/previsions.csv"):
        d = dt.date.fromisoformat(l["jour"])
        k = (d - dt.date.fromisoformat(l["emission"])).days
        if 8 <= k <= HORIZON and l["modele"] in P:
            P[l["modele"]].setdefault(k, {})[d] = float(l["prevision"])

    def famille(q, k):
        S = [P[m].get(k, {}) for m in q]
        return {d: moyenne([x[d] for x in S]) for d in set.intersection(*map(set, S))}

    lignes = []
    premier = min(d for m in P for S in P[m].values() for d in S)
    mois = sorted({(d.year, d.month) for d in V if dt.date(d.year, d.month, 1) >= premier})
    for nom in [*TOUS, "moyenne", *FAMILLES]:
        for k in range(HORIZON + 1):
            S = P[nom].get(k, {}) if nom in P else melange(P, k) if nom == "moyenne" else famille(FAMILLES[nom][1], k) if nom in FAMILLES else {}
            for a, m in mois:
                e = [x - V[d] for d, x in S.items() if d in V and (d.year, d.month) == (a, m)]
                if e:
                    lignes.append({"mois": f"{a}-{m:02d}", "modele": nom, "echeance": k, "jours": len(e),
                                   "biais": round(moyenne(e), 2), "erreur": round(moyenne([abs(x) for x in e]), 2)})
    return lignes


def jours_prevus(M, F, biais, aujourdhui):
    """{modèle: {jour: indicateur}} : dans chaque station, les heures mesurées remplacent les heures prévues."""
    J = {m: {} for m in F}
    for m in F:
        for k in range(-3, HORIZON + 1):
            d = aujourdhui + k * JOUR
            N, X = fenetres(d)
            B = biais.get(m, {}).get(str(min(max(k, 0), ECHEANCE_BIAIS)), {})
            v = {}
            for n in NOMS:
                c, T, O = PART_BIAIS * B.get(n, 0.0), F[m].get(n, {}), M[n]

                def suite(heures, i):
                    return [O[t][i] if t in O and O[t][i] is not None else T[t] - c if t in T else None for t in heures]

                a, b = suite(N, 1), suite(X, 2)
                if None not in a and None not in b[:12]:
                    v[n] = (min(a) + max(x for x in b if x is not None)) / 2
            x = national(v, d.month, DECALAGES)
            if x is not None:
                J[m][d] = x
    return J


def projection(V, J, part, aujourdhui):
    """Projection du mois en cours par modèle, prévision retenue et fourchette à 80 %."""
    n = calendar.monthrange(aujourdhui.year, aujourdhui.month)[1]
    jours = [aujourdhui.replace(day=i + 1) for i in range(n)]
    ens = {}
    for d in sorted({d for m in J for d in J[m]}):
        q = [J[m][d] for m in recette((d - aujourdhui).days) if d in J.get(m, {})]
        if q:
            ens[d] = moyenne(q)
    trous = [d for d in jours if d < aujourdhui and d not in V and d not in ens]

    def valeur(d, S):
        if d < aujourdhui and d in V:
            return V[d]
        return S.get(d, ens.get(d, normale(d)))

    par = {m: moyenne([valeur(d, J[m]) for d in jours]) for m in J}
    # Incertitude cumulée : erreurs des prévisions, puis variabilité naturelle au-delà de 10 jours
    erreur, liens, e, lien = SOCLE["erreur"], SOCLE["liens"], [], []
    for d in jours:
        k = (d - aujourdhui).days
        if k >= 0:
            e.append(erreur[k] * (part if k == 0 else 1) if k <= HORIZON else max(SOCLE["sigma"][d.month - 1], erreur[-1]))
            lien.append(liens[k] if k < len(liens) else SOCLE["persistance"])
    var = 0.0
    for i in range(len(e)):
        rho = 1.0
        for j in range(i, len(e)):
            var += (1 if i == j else 2) * e[i] * e[j] * rho
            rho *= lien[j]
    marge = 1.28 * math.sqrt(var) / n
    courbe, s = [], 0.0
    for i, d in enumerate(jours):
        s += valeur(d, ens)
        courbe.append(s / (i + 1))
    return {"jours": jours, "ens": ens, "par": par, "centre": courbe[-1], "bas": courbe[-1] - marge, "haut": courbe[-1] + marge,
            "courbe": courbe, "trous": trous, "fini": False,
            # la moyenne finale du mois n'est annoncée que si les prévisions vont jusqu'au dernier jour
            "visible": (jours[-1] - aujourdhui).days <= HORIZON}


def mois_termine(V, premier):
    """Bilan d'un mois complet, au même format que la projection ; None s'il manque un jour."""
    jours = [premier + i * JOUR for i in range(calendar.monthrange(premier.year, premier.month)[1])]
    if any(d not in V for d in jours):
        return None
    m = moyenne([V[d] for d in jours])
    return {"jours": jours, "ens": {}, "par": {}, "centre": m, "bas": m, "haut": m, "trous": [], "fini": True, "visible": True,
            "courbe": [moyenne([V[d] for d in jours[:i + 1]]) for i in range(len(jours))]}


def bilan_annee(V, R, annee, aujourdhui):
    """Écart à la normale depuis le 1er janvier ; projection seulement en fin d'année."""
    J = [d for d in sorted(V) if d.year == annee and d < aujourdhui]
    fin = dt.date(annee, 12, 31)
    courbe, s = [], 0.0
    for i, d in enumerate(J):
        s += V[d] - normale(d)
        courbe.append(s / (i + 1))
    mois = {}
    for d in J:
        mois.setdefault(d.month, []).append(V[d] - normale(d))
    ecarts = {}
    for m, e in mois.items():
        fini = len(e) == calendar.monthrange(annee, m)[1]   # mois terminé : même calcul que dans le tableau
        ecarts[m] = (round(moyenne([V[d] for d in J if d.month == m]), 2) - SOCLE["mensuelles"][m - 1] if fini else moyenne(e), fini)
    B = {"annee": annee, "jours": J, "courbe": courbe, "mois": ecarts,
         "moyenne": moyenne([V[d] for d in J]) if J else None, "complet": bool(J) and J[-1] == fin and len(J) == fin.timetuple().tm_yday, "projection": None}
    n = fin.timetuple().tm_yday
    if not B["complet"] and R and aujourdhui.year == annee and aujourdhui.month == 12:
        avant = [V[d] for d in J if d.month < 12]
        if len(avant) == n - 31:
            centre, marge = (sum(avant) + 31 * R["centre"]) / n, 31 * (R["haut"] - R["bas"]) / 2 / n
            if aujourdhui.day >= 15 or marge <= MARGE_ANNEE:
                suite, t, k = [], s, len(J)
                for d in R["jours"]:
                    if d > J[-1]:
                        k += 1
                        t += R["ens"].get(d, normale(d)) - normale(d)
                        suite.append((d, t / k))
                B["projection"] = {"centre": centre, "marge": marge, "suite": suite}
                if R["visible"]:
                    ecarts[12] = (round(R["centre"], 2) - SOCLE["mensuelles"][11], False)   # décembre projeté, comme l'année
                    B["decembre_projete"] = True
    return B


# ---------- sorties ----------
def image(V, J, R, aujourdhui, fichier="images/itn.png"):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    from signature import signer
    for p in ("Regular", "Bold"):
        fm.fontManager.addfont(f"polices/Inter-{p}.otf")
    plt.rcParams["font.family"] = "Inter"
    noir, gris, rouge = "#1a1a1a", "#666666", "#e34a1c"
    teintes = {"ecmwf_aifs025_single": "#1b9e77", "ecmwf_ifs": "#2a78d6", "icon_global": "#8a5cd1"}
    J1, fin = R["jours"][0], R["jours"][-1]
    x = lambda d: (d - J1).days + 1
    fig = plt.figure(figsize=(16, 9), dpi=120, facecolor="white")
    haut, bas = fig.add_axes([.055, .47, .80, .315]), fig.add_axes([.055, .155, .80, .235])
    obs = []   # jours mesurés, sans interruption depuis le 1er du mois
    for d in R["jours"]:
        if d >= aujourdhui or d not in V:
            break
        obs.append(d)
    suite = obs[-1] + JOUR if obs else J1
    depart = [(x(obs[-1]), V[obs[-1]])] if obs else []
    haut.plot([x(d) for d in R["jours"]], [normale(d) for d in R["jours"]], color="#999", lw=2, ls=(0, (5, 4)), zorder=2, label="Normale")
    for m, nom in ({} if R["fini"] else MODELES).items():
        P = depart + [(x(d), J[m][d]) for d in sorted(J.get(m, {})) if suite <= d <= fin]
        if P:
            haut.plot(*zip(*P), color=teintes[m], lw=1.8, zorder=3, marker="o" if len(P) < 3 else None, label=nom)
    P = depart + [(x(d), R["ens"][d]) for d in sorted(R["ens"]) if suite <= d <= fin]
    if P and not R["fini"]:
        haut.plot(*zip(*P), color=rouge, lw=4, zorder=4, marker="o" if len(P) < 3 else None, label="Projection retenue")
    if obs:
        haut.plot([x(d) for d in obs], [V[d] for d in obs], color=noir, lw=3.2, marker="o", ms=6, zorder=5, label="Mesuré")
    haut.set_title("Indicateur de chaque jour", loc="left", fontsize=17, fontweight="bold", color=noir, pad=30)
    L = dict(zip(*reversed(haut.get_legend_handles_labels())))
    ordre = [q for q in ("Mesuré", "Projection retenue", *MODELES.values(), "Normale") if q in L]
    haut.legend([L[q] for q in ordre], ordre, loc="lower left", bbox_to_anchor=(-.012, .985), ncol=6,
                frameon=False, fontsize=13.5, handlelength=1.3, columnspacing=1.3)
    C, i0 = R["courbe"], len(obs)
    X = list(range(1, len(C) + 1))
    if i0:
        bas.plot(X[:i0], C[:i0], color=noir, lw=3.2, zorder=4)
    norm = SOCLE["mensuelles"][J1.month - 1]
    bas.axhline(norm, color="#999", lw=2, ls=(0, (5, 4)), zorder=2)
    bas.set_title("Moyenne du mois, jour après jour", loc="left", fontsize=17, fontweight="bold", color=noir, pad=10)
    if R["visible"] and not R["fini"]:
        p0 = max(i0 - 1, 0)
        marge = (R["haut"] - R["bas"]) / 2
        pas = max(len(X) - 1 - p0, 1)
        M = [marge * math.sqrt((i - p0) / pas) for i in range(p0, len(X))]
        bas.fill_between(X[p0:], [c - q for c, q in zip(C[p0:], M)], [c + q for c, q in zip(C[p0:], M)], color=rouge, alpha=.16, lw=0)
        bas.plot(X[p0:], C[p0:], color=rouge, lw=3.2, zorder=3)
        xf, yf, teinte, detail = X[-1], C[-1], rouge, f"entre {nb(R['bas'])} et {nb(R['haut'])}"
    elif i0:
        xf, yf, teinte, detail = X[i0 - 1], C[i0 - 1], noir, "moyenne du mois" if R["fini"] else "à ce jour"
    else:
        xf, yf = None, norm + 1
    vus = C if R["visible"] else C[:i0]
    bornes = [norm, *vus]
    if max(bornes) - min(bornes) < 2:   # échelle minimale, pour ne pas exagérer de petits écarts
        milieu = (max(bornes) + min(bornes)) / 2
        bas.set_ylim(milieu - 1.2, milieu + 1.2)
    if xf:
        bas.plot(xf, yf, "o", ms=11, color=teinte, mec="white", mew=2, zorder=5, clip_on=False)
        bas.annotate(f"{nb(yf)} °C", (X[-1], yf), xytext=(18, 4), textcoords="offset points", va="center",
                     fontsize=27, fontweight="bold", color=teinte, annotation_clip=False)
        bas.annotate(detail, (X[-1], yf), xytext=(18, -22), textcoords="offset points",
                     va="center", fontsize=14, color=gris, annotation_clip=False)
    y0, y1 = bas.get_ylim()
    ecart = (norm - yf) / (y1 - y0) * .235 * 9 * 72   # en points, pour éviter que les étiquettes se touchent
    decale = -44 - ecart if -44 < ecart <= -8 else 0 if not -8 < ecart < 30 else 32 - ecart
    bas.annotate(f"normale {nb(norm)}", (X[-1], norm), xytext=(18, decale), textcoords="offset points", va="center",
                 fontsize=14, color=gris, annotation_clip=False)
    for a in (haut, bas):
        a.set_xlim(.5, len(X) + .5)
        a.set_xticks([1, 5, 10, 15, 20, 25, len(X)])
        a.grid(axis="y", color="#e6e6e6")
        a.set_axisbelow(True)
        a.tick_params(length=0, labelsize=14, colors="#555", pad=7)
        a.locator_params(axis="y", nbins=5, integer=True)
        entiers = all(abs(v - round(v)) < 1e-6 for v in a.get_yticks())
        a.yaxis.set_major_formatter(lambda v, _, n=0 if entiers else 1: f"{nb(v, n)}°")
        if i0 and not R["fini"]:
            a.axvline(i0 + .5, color="#bbb", lw=1.2, zorder=1)
        for s in a.spines.values():
            s.set_visible(False)
    haut.set_xticklabels([])
    fig.text(.03, .935, f"Indicateur thermique national : {MOIS[J1.month - 1]} {J1.year}", fontsize=26, fontweight="bold", color=noir)
    if R["fini"]:
        sous = "Bilan du mois complet, comparé à la normale 1991-2020"
    elif obs:
        sous = f"Mesures jusqu'au {date_fr(obs[-1])}, puis " + ("projection jusqu'à la fin du mois" if R["visible"] else "projection à 10 jours")
    else:
        sous = f"Début du mois : projection à 10 jours, au {date_fr(aujourdhui)}"
    fig.text(.03, .892, "Température moyenne de la France, 30 stations. " + sous, fontsize=16.5, color=gris)
    fig.text(.97, .06, "Source : Météo-France" if R["fini"] else "Source : Météo-France ; prévisions CEPMMT, DWD et Google, via Open-Meteo", ha="right",
             fontsize=15, fontweight="bold", color=noir)
    signer(fig, .97, .025, "Réalisation : @MeteoPedagogie", ha="right", fontsize=15, fontweight="bold", color=noir)
    fig.savefig(fichier)
    plt.close(fig)


def moyenne_a_ce_jour(V, aujourdhui):
    """(jours mesurés du mois, leur moyenne, la normale de ces mêmes jours)."""
    d = [q for q in sorted(V) if (q.year, q.month) == (aujourdhui.year, aujourdhui.month) and q < aujourdhui]
    return (d, moyenne([V[q] for q in d]), moyenne([normale(q) for q in d])) if d else ([], None, None)


def image_jours(V, R, aujourdhui):
    """Jour après jour : mesuré, normale, et les 10 jours qui suivent la dernière valeur mesurée."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    from matplotlib import patheffects as contour
    from signature import signer
    for p in ("Regular", "Bold"):
        fm.fontManager.addfont(f"polices/Inter-{p}.otf")
    plt.rcParams["font.family"] = "Inter"
    noir, gris, rouge, bleu, bleu_clair = "#1a1a1a", "#666666", "#e34a1c", "#1f63c4", "#8db4ea"
    dernier = max(d for d in V if d < aujourdhui)
    # toujours depuis le 1er du mois en cours : le mois précédent s'efface dès qu'il est terminé
    debut, fin = aujourdhui.replace(day=1), dernier + 10 * JOUR
    axe = [debut + i * JOUR for i in range((fin - debut).days + 1)]
    x = lambda d: (d - debut).days
    obs, suite = [d for d in axe if d in V and d <= dernier], [d for d in axe if d > dernier and d in R["ens"]]
    fig = plt.figure(figsize=(16, 9), dpi=120, facecolor="white")
    a = fig.add_axes([.055, .17, .80, .555])
    a.plot([x(d) for d in axe], [normale(d) for d in axe], color="#8a8a8a", lw=2.2, ls=(0, (5, 4)), zorder=2, label="Normale 1991-2020")
    lien = obs[-1:]   # la projection part de la dernière valeur du mois, s'il y en a une
    Y = [V[d] for d in lien] + [R["ens"][d] for d in suite]
    XS = [x(d) for d in lien + suite]
    M = [0] * len(lien) + [1.28 * SOCLE["erreur"][min(max((d - aujourdhui).days, 0), HORIZON)] for d in suite]
    a.fill_between(XS, [y - m for y, m in zip(Y, M)], [y + m for y, m in zip(Y, M)], color=rouge, alpha=.10, lw=0, zorder=1, label="Marge d'erreur")
    a.plot(XS, Y, color=rouge, lw=2.4, marker="o", ms=6, zorder=5, label="Jour projeté")
    if obs:
        a.plot([x(d) for d in obs], [V[d] for d in obs], color=noir, lw=2.4, marker="o", ms=6, zorder=6, label="Jour mesuré")
    # moyenne du mois, jour après jour ; elle s'arrête au dernier jour du mois
    C = {d: c for d, c in zip(R["jours"], R["courbe"]) if d <= fin}
    dc = sorted(C)
    vers = [d for d in dc if not obs or d >= obs[-1]]
    a.plot([x(d) for d in vers], [C[d] for d in vers], color=bleu_clair, lw=6, zorder=3, solid_capstyle="round", label="Moyenne du mois, projetée")
    if obs:
        a.plot([x(d) for d in obs], [C[d] for d in obs], color=bleu, lw=6, zorder=4, solid_capstyle="round", label="Moyenne du mois, observée",
               marker="o" if len(obs) == 1 else None, ms=9)
    for i, (d, y) in enumerate(zip(suite, Y[len(lien):]), len(lien)):
        avant, apres = (Y[i - 1] - y) if i else 0, (Y[i + 1] - y) if i + 1 < len(Y) else 0
        if d in C and abs(y - C[d]) > .15:   # le chiffre se place à l'opposé de la courbe bleue
            dessous = y < C[d]
        else:
            dessous = min(avant, apres) > .4 or avant + apres > 3 and min(avant, apres) > -.2
        sens = 1 if avant > 1.5 and apres < 1 else -1 if apres > 1.5 and avant < 1 else 0   # pente forte : on s'écarte de la ligne
        decale = sens * (-16 if dessous else 16)
        a.annotate(nb(y), (x(d), y), xytext=(decale, -13 if dessous else 12), textcoords="offset points", ha="center",
                   va="top" if dessous else "bottom", fontsize=14, fontweight="bold", color=rouge, zorder=8,
                   path_effects=[contour.withStroke(linewidth=4, foreground="white")])
    h, l = a.get_legend_handles_labels()
    ordre = [l.index(t) for t in ("Jour mesuré", "Jour projeté", "Marge d'erreur", "Moyenne du mois, observée", "Moyenne du mois, projetée") if t in l]
    a.legend([h[i] for i in ordre], [l[i] for i in ordre], loc="lower left", bbox_to_anchor=(-.012, 1.0), ncol=5, frameon=False,
             fontsize=14, handlelength=1.5, columnspacing=1.5)
    if obs:
        a.axvline(x(dernier) + .5, color="#bbb", lw=1.2, zorder=1)
    ticks = [d for d in axe if d.day == 1 or (d.day % 5 == 0 and d.day < 30)]
    if debut not in ticks and all((t - debut).days > 1 for t in ticks):
        ticks.insert(0, debut)
    if fin not in ticks and all((fin - t).days > 1 for t in ticks):
        ticks.append(fin)
    abreges = "janv. févr. mars avr. mai juin juil. août sept. oct. nov. déc.".split()
    a.set_xticks([x(d) for d in ticks])
    a.set_xticklabels([f"{'1er' if d.day == 1 else d.day} {abreges[d.month - 1]}" for d in ticks])
    a.set_xlim(-.6, len(axe) - .4)
    a.margins(y=.12)
    a.grid(axis="y", color="#e6e6e6")
    a.set_axisbelow(True)
    a.tick_params(length=0, labelsize=15, colors="#555", pad=8)
    a.locator_params(axis="y", nbins=6, integer=True)
    a.yaxis.set_major_formatter(lambda v, _: f"{nb(v, 0 if abs(v - round(v)) < 1e-6 else 1)}°")
    for z in a.spines.values():
        z.set_visible(False)
    bout, y0, y1 = dc[-1], *a.get_ylim()
    pt = .555 * 9 * 72 / (y1 - y0)   # points par degré
    texte = f"{nb(C[bout])} °C"
    dn = 0
    if bout < fin:   # le mois se termine avant la fin du graphique : un point au bout de la courbe, et la valeur dans le titre
        a.plot(x(bout), C[bout], "o", ms=11, color=bleu, mec="white", mew=2, zorder=7)
    else:
        ecart = (normale(fin) - C[bout]) * pt
        dn = 0 if ecart > 30 or ecart < -46 else 30 - ecart if ecart > -4 else -46 - ecart   # la normale ne touche pas la moyenne
        a.annotate(texte, (x(fin), C[bout]), xytext=(20, 0), textcoords="offset points", va="center", fontsize=25, fontweight="bold",
                   color=bleu, annotation_clip=False)
        a.annotate(f"moyenne au {'1er' if fin.day == 1 else fin.day} {abreges[fin.month - 1]}", (x(fin), C[bout]), xytext=(21, -23),
                   textcoords="offset points", va="center", fontsize=14, color=bleu, annotation_clip=False)
    a.annotate(f"normale : {nb(normale(fin))} °C", (x(fin), normale(fin)), xytext=(21, dn), textcoords="offset points", va="center", fontsize=14,
               color=gris, annotation_clip=False)
    fig.text(.03, .935, "Indicateur thermique national, jour après jour", fontsize=26, fontweight="bold", color=noir)
    fig.text(.03, .892, "Température moyenne de la France, 30 stations. " + (
             f"Mesures jusqu'au {date_fr(dernier)}, puis projection pour les 10 jours suivants" if obs
             else f"Début du mois : projection du {date_fr(debut)} au {date_fr(fin)}"), fontsize=16.5, color=gris)
    jours, m, n = moyenne_a_ce_jour(V, aujourdhui)
    if jours:
        periode = f"Le 1er {MOIS[aujourdhui.month - 1]}" if len(jours) == 1 else f"Du 1er au {jours[-1].day} {MOIS[aujourdhui.month - 1]}"
        fig.text(.03, .832, f"{periode} : {nb(m)} °C en moyenne (normale : {nb(n)} °C)" +
                 (f". Mois entier, projection : {nb(C[bout])} °C" if bout < fin else ""), fontsize=19, fontweight="bold", color=bleu)
    fig.text(.97, .06, "Source : Météo-France ; prévisions CEPMMT, DWD et Google, via Open-Meteo", ha="right", fontsize=15, fontweight="bold", color=noir)
    signer(fig, .97, .025, "Réalisation : @MeteoPedagogie", ha="right", fontsize=15, fontweight="bold", color=noir)
    fig.savefig("images/itn_jours.png")
    plt.close(fig)


def annees_reperes(V, annee, aujourdhui):
    """Bilans des années repères ; leurs valeurs sont calculées une fois, puis gardées dans donnees/reperes.csv."""
    R = {dt.date.fromisoformat(l["date"]): float(l["temperature"]) for l in lire_csv("donnees/reperes.csv")}
    voulues = REPERES.get(annee, REPERE_SUIVANT)
    absentes = [a for a in voulues if not bilan_annee({**R, **V}, None, a, aujourdhui)["complet"]]
    if absentes:
        try:
            Q = quotidiens("previous-1950", dt.date(min(absentes), 1, 1), dt.date(max(absentes), 12, 31))
            for d in sorted({d for S in Q.values() for d in S if d.year in absentes}):
                b = bilan({n: Q[n].get(d) for n in NOMS}, d.month)
                if b[0] is not None:
                    R[d] = b[0]
            ecrire_csv("donnees/reperes.csv", ["date", "temperature"], [{"date": d.isoformat(), "temperature": x} for d, x in sorted(R.items())])
        except (requests.RequestException, ValueError, KeyError) as e:
            print("Années repères indisponibles :", e)
    sortie = [B for a in voulues if (B := bilan_annee({**R, **V}, None, a, aujourdhui))["complet"]]
    print("Années repères :", [(B["annee"], round(B["moyenne"], 2)) for B in sortie])
    return sortie


def image_annee(B, reperes):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    from signature import signer
    for p in ("Regular", "Bold"):
        fm.fontManager.addfont(f"polices/Inter-{p}.otf")
    plt.rcParams["font.family"] = "Inter"
    noir, gris, rouge, bleu = "#1a1a1a", "#666666", "#e34a1c", "#2a78d6"
    an, C, P = B["annee"], B["courbe"], B["projection"]
    n = 366 if calendar.isleap(an) else 365
    q = lambda d: d.timetuple().tm_yday
    debuts = [q(dt.date(an, m, 1)) for m in range(1, 13)] + [n + 1]
    milieux = [(a + b) / 2 for a, b in zip(debuts, debuts[1:])]
    fig = plt.figure(figsize=(16, 9), dpi=120, facecolor="white")
    haut, bas = fig.add_axes([.055, .56, .79, .245]), fig.add_axes([.055, .125, .79, .345])
    # barres mensuelles
    E = {m: e for m, (e, _) in B["mois"].items()}
    haut.axhline(0, color="#999", lw=1.5, zorder=3)
    bornes = (min([0, *E.values()]), max([0, *E.values()]))
    et = max(bornes[1] - bornes[0], 3)
    haut.set_ylim(min(bornes[0], -.25 * et if bornes[0] < 0 else -.05 * et) - .16 * et, max(bornes[1], .5 * et) + .16 * et)
    for m, (e, fini) in B["mois"].items():
        haut.bar(milieux[m - 1], e, width=21, color=rouge if e > 0 else bleu, alpha=1 if fini else .45, zorder=2)
        haut.annotate(nb(e, 1, True), (milieux[m - 1], e), xytext=(0, 5 if e >= 0 else -5), textcoords="offset points", ha="center",
                      va="bottom" if e >= 0 else "top", fontsize=16, fontweight="bold", color=noir)
        if not fini:   # de l'autre côté de la ligne, où il n'y a pas de barre
            haut.annotate("projection" if B.get("decembre_projete") else "à ce jour", (milieux[m - 1], 0), xytext=(0, -6 if e >= 0 else 6),
                          textcoords="offset points", ha="center", va="top" if e >= 0 else "bottom", fontsize=13, color=gris)
    haut.set_yticks([])
    haut.set_xticks(milieux)
    haut.set_xticklabels("janv. févr. mars avr. mai juin juil. août sept. oct. nov. déc.".split())
    # colonne finale : l'année entière, projetée en décembre puis mesurée
    e = P["suite"][-1][1] if P else C[-1] if B["complet"] else None
    if e is not None:
        fond = fig.add_axes([.858, .56, .1, .245])
        fond.set_xlim(0, .1 / .79 * (n + 3))
        fond.set_ylim(haut.get_ylim())
        c = fond.get_xlim()[1] / 2
        fond.axhline(0, color="#999", lw=1.5, zorder=3)
        fond.bar(c, e, width=30, color="#8f1d0a" if e > 0 else "#174a8c", zorder=2)
        fond.annotate(nb(e, 1, True), (c, e), xytext=(0, 5 if e >= 0 else -5), textcoords="offset points", ha="center",
                      va="bottom" if e >= 0 else "top", fontsize=22, fontweight="bold", color=noir)
        fond.set_yticks([])
        fond.set_xticks([c])
        fond.set_xticklabels([str(an)], fontsize=16, fontweight="bold", color=noir)
        fond.tick_params(length=0, pad=7)
        if P:
            fond.annotate("projection", (.5, 0), xycoords="axes fraction", xytext=(0, -38), textcoords="offset points", ha="center",
                          fontsize=14, color=gris, annotation_clip=False)
        for z in fond.spines.values():
            z.set_visible(False)
    haut.set_title("Écart de chaque mois à la normale (°C)", loc="left", fontsize=17, fontweight="bold", color=noir, pad=8)
    # écart depuis le 1er janvier
    bas.axhline(0, color="#999", lw=2, ls=(0, (5, 4)), zorder=1)
    valeurs, etiquettes = [0.0], [(0.0, "normale", 14, gris, "normal")]
    teintes = ["#b5b5b5"] if len(reperes) == 1 else ["#d9a441", "#7fa3c7"]
    for rep, c in zip(reperes, teintes):
        pts = [(q(dt.date(an, d.month, d.day)), v) for d, v in zip(rep["jours"], rep["courbe"]) if (d.month, d.day) != (2, 29)]
        bas.plot(*zip(*pts), color=c, lw=2.4, zorder=2)
        etiquettes.append((rep["courbe"][-1], f"{rep['annee']} : {nb(rep['moyenne'])} °C", 15, c if len(reperes) > 1 else "#8a8a8a", "bold"))
        valeurs += rep["courbe"][10:]   # leurs tout premiers jours peuvent sortir du cadre
    if C:
        X = [q(d) for d in B["jours"]]
        bas.plot(X, C, color=noir, lw=3.2, zorder=4)
        bas.plot(X[0], C[0], "o", ms=7, color=noir, zorder=4, clip_on=False)   # 1er janvier
        valeurs += C
        x, y = X[-1], C[-1]
        if P:
            bas.plot([x] + [q(d) for d, _ in P["suite"]], [y] + [v for _, v in P["suite"]], color=rouge, lw=3.4, zorder=5)
            x, y = q(P["suite"][-1][0]), P["suite"][-1][1]
        if P:
            etiquettes.append((y, f"{nb(P['centre'])} °C", 27, rouge, "bold"))
        else:
            etiquettes.append((y, f"{nb(B['moyenne'])} °C" if B["complet"] else f"{nb(y, 1, True)} °C", 27, noir, "bold"))
        bas.plot(x, y, "o", ms=11, color=rouge if P else noir, mec="white", mew=2, zorder=6, clip_on=False)
    b0, b1 = min(-.4, min(valeurs)), max(2.0, max(valeurs))
    bas.set_ylim(b0 - .08 * (b1 - b0), b1 + .12 * (b1 - b0))
    bas.locator_params(axis="y", nbins=5, integer=True)
    bas.yaxis.set_major_formatter(lambda v, _: "0" if abs(v) < 1e-9 else f"{v:+.0f}°".replace("-", "−"))
    bas.grid(axis="y", color="#ebebeb")
    bas.set_axisbelow(True)
    bas.set_xticks([])
    bas.set_title("Écart à la normale depuis le 1er janvier", loc="left", fontsize=17, fontweight="bold", color=noir, pad=8)
    # étiquettes de droite, écartées pour ne pas se toucher
    y0, y1 = bas.get_ylim()
    pt = .345 * 9 * 72 / (y1 - y0)
    etiquettes.sort()
    pos = [e[0] * pt for e in etiquettes]
    ecart = [(a[2] + b[2]) / 2 * 1.25 for a, b in zip(etiquettes, etiquettes[1:])]
    for _ in range(60):
        for i, g in enumerate(ecart):
            d = g - (pos[i + 1] - pos[i])
            if d > 0:
                pos[i] -= d / 2
                pos[i + 1] += d / 2
    for (y, t, taille, c, gras), p in zip(etiquettes, pos):
        bas.annotate(t, (n + 3, y), xytext=(10, p - y * pt), textcoords="offset points", va="center", fontsize=taille,
                     fontweight=gras, color=c, annotation_clip=False)
    for a in (haut, bas):
        a.set_xlim(0, n + 3)
        a.tick_params(length=0, labelsize=14, colors="#555", pad=7)
        for z in a.spines.values():
            z.set_visible(False)
    fig.text(.03, .935, f"Indicateur thermique national : année {an}", fontsize=26, fontweight="bold", color=noir)
    if B["complet"]:
        sous = "Température moyenne de la France, 30 stations. Bilan de l'année complète"
    elif C:
        sous = f"Température moyenne de la France, 30 stations. Mesures jusqu'au {date_fr(B['jours'][-1])}" + (", puis projection" if P else "")
    else:
        sous = "Le graphique se construira jour après jour"
    fig.text(.03, .892, sous, fontsize=16.5, color=gris)
    source = "Source : Météo-France ; prévisions CEPMMT, DWD et Google, via Open-Meteo" if P else "Source : Météo-France"
    fig.text(.97, .06, source, ha="right", fontsize=15, fontweight="bold", color=noir)
    signer(fig, .97, .025, "Réalisation : @MeteoPedagogie", ha="right", fontsize=15, fontweight="bold", color=noir)
    fig.savefig(f"images/itn_annee_{an}.png")
    plt.close(fig)


def readme_annee(B, aujourdhui):
    an, L = B["annee"], [f"## Année {B['annee']}", ""]
    if B["jours"]:
        e = B["courbe"][-1]
        L += ["| | |", "|---|---|",
              f"| Écart à la normale depuis le 1er janvier (au {date_fr(B['jours'][-1])}) | **{nb(e, 2, True)} °C** |",
              f"| Température moyenne depuis le 1er janvier | {nb(B['moyenne'], 2)} °C |"]
        if B["projection"]:
            p = B["projection"]
            L.append(f"| **Projection pour l'année {an}** | **{nb(p['centre'], 2)} °C** (± {nb(p['marge'], 2)}) |")
            L.append(f"| **Écart à la normale projeté pour l'année {an}** | **{nb(p['suite'][-1][1], 2, True)} °C** |")
        L.append("")
    L += [f"![Année {an} en France](images/itn_annee_{an}.png)", ""]
    if not B["projection"] and not B["complet"]:
        L += ["*Mesures seulement. La projection pour l'année entière apparaîtra en décembre, au plus tard le 15.*", ""]
    if aujourdhui.month == 1 and os.path.exists(f"images/itn_annee_{an - 1}.png"):
        L += [f"### Bilan de l'année {an - 1}", "", f"![Année {an - 1} en France](images/itn_annee_{an - 1}.png)", ""]
    return L


def readme(T, V, J, R, H, M, scores, alertes, aujourdhui, B):
    dernier = max(H)
    local = dernier.astimezone(PARIS)
    jours = [d for d in R["jours"] if d in V and d < aujourdhui]
    mois = f"{MOIS[aujourdhui.month - 1]} {aujourdhui.year}"
    norm = SOCLE["mensuelles"][aujourdhui.month - 1]
    E = extremes(M, aujourdhui)
    L = [f"# Indicateur thermique national : {mois}", "",
         "Température moyenne de la France, d'après 30 stations de Météo-France.", "",
         f"Dernières mesures : **{date_fr(local.date(), True)} à {local.hour} h**, heure de Paris ({nb(H[dernier])} °C en moyenne dans les 30 stations).", "",
         "| | Température moyenne | Écart à la normale |", "|---|---|---|"]
    if jours:
        x = moyenne([V[d] for d in jours])
        L.append(f"| Mois jusqu'au {date_fr(jours[-1])} (mesuré) | {nb(x, 2)} °C | {nb(x - moyenne([normale(d) for d in jours]), 1, True)} °C |")
    if aujourdhui in R["ens"]:
        x = R["ens"][aujourdhui]
        L.append(f"| Journée du {date_fr(aujourdhui)} (mesures, puis prévision) | {nb(x)} °C | {nb(x - normale(aujourdhui), 1, True)} °C |")
    if R["visible"]:
        L += [f"| **Projection pour {mois}** | **{nb(R['centre'])} °C** | **{nb(R['centre'] - norm, 1, True)} °C** |",
              f"| Fourchette (8 chances sur 10, indicative) | {nb(R['bas'])} à {nb(R['haut'])} °C | |"]
    L += [f"| Normale 1991-2020 {de(MOIS[aujourdhui.month - 1])} | {nb(norm)} °C | |", ""]
    if not R["visible"]:
        L += [f"*La moyenne finale du mois sera projetée à partir du {date_fr(R['jours'][-1] - HORIZON * JOUR)}, quand les prévisions à {HORIZON} jours couvriront toute la fin du mois.*", ""]
    if alertes:
        L += ["> **À vérifier :** " + " ; ".join(alertes), ""]
    L += ["## Jour après jour, avec les 10 jours suivants", "", "![Indicateur jour après jour](images/itn_jours.png)", "",
          f"## Le mois : {mois}", "", "![Indicateur thermique national](images/itn.png)", "", "*Images refaites une fois par jour ; chiffres actualisés chaque heure.*", ""]
    veille = aujourdhui.replace(day=1) - JOUR
    if not R["visible"] and os.path.exists(f"images/itn_{veille:%Y-%m}.png"):
        L += [f"### Bilan {de(MOIS[veille.month - 1])} {veille.year}", "", f"![Bilan du mois](images/itn_{veille:%Y-%m}.png)", ""]
    L += readme_annee(B, aujourdhui)
    a = {n: e[0] for n, e in E.items() if e[0] is not None}
    b = {n: e[1] for n, e in E.items() if e[1] is not None}
    if len(a) >= MINI:
        L += [f"## Aujourd'hui, {date_fr(aujourdhui)}, jusqu'à présent", "", "| | Moyenne des stations | Station la plus basse | Station la plus haute |", "|---|---|---|---|"]
        for titre, q in (("Température minimale", a), ("Température maximale", b)):
            if len(q) >= MINI:
                i, s = min(q, key=q.get), max(q, key=q.get)
                L.append(f"| {titre} | {nb(moyenne(list(q.values())))} °C | {i}, {nb(q[i])} °C | {s}, {nb(q[s])} °C |")
        L += ["", "Valeurs provisoires : la minimale est relevée de 18 h la veille à 18 h, la maximale de 6 h à 6 h le lendemain (temps universel).", ""]
    if R["visible"]:
        L += ["## Projection du mois par modèle", "", "| Modèle | Fin de mois |", "|---|---|"]
        L += [f"| {nom} | {nb(R['par'][m], 2)} °C |" for m, nom in TOUS.items() if m in R["par"]]
        L += [f"| **Projection retenue** | **{nb(R['centre'], 2)} °C** |", ""]
    L += ["## Prévision jour par jour", "", "| Jour | " + " | ".join(TOUS.values()) + " | Retenu | Normale |", "|---|" + "---|" * (len(TOUS) + 2)]
    for k in range(HORIZON + 1):
        d = aujourdhui + k * JOUR
        L.append(f"| {date_fr(d)} | " + " | ".join(nb(J.get(m, {}).get(d)) for m in TOUS) + f" | **{nb(R['ens'].get(d))}** | {nb(normale(d))} |")
    L += ["", "Valeur retenue : jusqu'à 3 jours, moyenne des modèles AIFS, IFS et ICON Global ; à 4 et 5 jours, WeatherNext 2 s'y ajoute ; à 6 et 7 jours, les ensembles européens aussi ; de 8 à 10 jours, la même moyenne sans ICON Global. L'IA allemande AICON, à l'essai, s'ajoute aux échéances où elle est utile (voir plus bas).", ""]
    mm = sorted({r["mois"] for r in scores})
    if mm:
        a, m = map(int, mm[-1].split("-"))
        S = {(r["modele"], int(r["echeance"])): r for r in scores if r["mois"] == mm[-1]}
        noms = {**TOUS, "moyenne": "Projection retenue"}
        n = max(int(r["jours"]) for r in S.values())

        def ligne(k):
            t = max(int(S[q]["jours"]) for q in S if q[1] == k)
            return f"{k} jour{'s' * (k > 1)} avant" + (f" (sur {t} jour{'s' * (t > 1)})" if k > 7 else "")

        def cellules(q, k):
            e = {f: float(S[f, k]["erreur"]) for f in q if (f, k) in S}
            return e and " | ".join("–" if f not in e else f"**{nb(e[f], 2)} °C**" if e[f] == min(e.values()) else f"{nb(e[f], 2)} °C" for f in q)

        L += [f"## Quel modèle est le meilleur ? {MOIS[m - 1].capitalize()} {a}", "",
              f"Erreur moyenne sur l'indicateur quotidien, prévisions brutes, {n} jour{'s' * (n > 1)}. En gras, le meilleur.", "",
              "| Prévision faite | " + " | ".join(noms.values()) + " |", "|---|" + "---|" * len(noms)]
        L += [f"| {ligne(k)} | {cellules(noms, k)} |" for k in range(1, HORIZON + 1) if cellules(noms, k)]
        L += ["", *section_apprentissage(nb), "## Déterministes ou ensembles ?", "",
              "Les mêmes modèles européens (IFS et AIFS) sous deux formes : une prévision unique, ou la moyenne de 51 scénarios.", "",
              "| | " + " | ".join(t for t, _ in FAMILLES.values()) + " |", "|---|---|---|"]
        if R["visible"]:
            L.append(f"| **Projection pour {mois}** | " + " | ".join(
                "–" if not all(m in R["par"] for m in q) else f"{nb(moyenne([R['par'][m] for m in q]), 2)} °C" for _, q in FAMILLES.values()) + " |")
        L += [f"| Erreur {ligne(k)} | {cellules(FAMILLES, k)} |" for k in range(1, HORIZON + 1) if all((f, k) in S for f in FAMILLES)]
        L += ["", "De 8 à 10 jours, la comparaison repose sur les prévisions archivées ici, jour après jour.", ""]
    bouts = lire_csv("donnees/mensuel.csv")[-12:]
    if bouts:
        L += ["## Mois terminés", "", "| Mois | Indicateur | Normale | Écart |", "|---|---|---|---|"]
        for r in reversed(bouts):
            a, m = map(int, r["mois"].split("-"))
            L.append(f"| {MOIS[m - 1]} {a} | {nb(float(r['moyenne']), 2)} °C | {nb(float(r['normale']))} °C | {nb(float(r['moyenne']) - float(r['normale']), 1, True)} °C |")
        L.append("")
    p = SOCLE["erreur_periode"]
    L += ["## Méthode", "",
          "- **Indicateur :** dans chaque station, (température minimale + température maximale) / 2, puis moyenne simple des 30 stations. "
          "Une station sans donnée est compensée par son écart habituel au reste du pays.",
          "- **Mesures :** données en direct de Météo-France, remplacées après environ deux jours par les fichiers quotidiens contrôlés. "
          f"Au-delà de {nb(TOLERANCE, 2)} °C d'écart entre les deux, une alerte s'affiche.",
          "- **Prévisions :** minimales et maximales tirées des températures horaires de chaque modèle dans les 30 stations, jusqu'à 10 jours (environ 7 pour ICON Global et AICON). "
          "Les trois quarts du biais des 30 derniers jours sont corrigés dans chaque station ; au-delà de 5 jours, avec le biais mesuré à 5 jours.",
          "- **Normales :** calculées sur 1991-2020 avec les mêmes 30 stations.",
          f"- **Fourchette :** erreurs des prévisions du {date_fr(dt.date.fromisoformat(p[0]), True)} au {date_fr(dt.date.fromisoformat(p[1]), True)} jusqu'à 7 jours, "
          "prolongées jusqu'à 10 jours, puis variabilité naturelle. Elle est indicative.",
          "- **Stations :** " + ", ".join(NOMS) + ".",
          "- Ce calcul reproduit l'indicateur de Météo-France, mais n'est pas une publication officielle.", "",
          "## Fichiers", "",
          "- `donnees/journalier.csv` : indicateur de chaque jour depuis 2025", "- `donnees/horaires_AAAA.csv` : température moyenne des 30 stations, heure par heure",
          "- `donnees/previsions.csv` : prévisions archivées chaque jour", "- `donnees/projections.csv` : projection du mois, jour après jour",
          "- `donnees/scores.csv` : erreurs des modèles, mois par mois", "- `donnees/apprentissage.csv` : erreurs avec et sans AICON, jour par jour", "- `donnees/mensuel.csv` : mois terminés",
          "- `donnees/socle.json` : normales et marges d'erreur",
          "- `donnees/reperes.csv` : années repères, pour comparaison", "- `images/itn_AAAA-MM.png` et `images/itn_annee_AAAA.png` : bilans de chaque mois et de chaque année", "",
          "Sources : [Météo-France](https://meteo.data.gouv.fr/) (Licence Ouverte 2.0) ; CEPMMT, DWD et Google (WeatherNext 2) via [Open-Meteo](https://open-meteo.com) (CC BY 4.0). Police : Inter (licence OFL).", "",
          "Réalisation : @MeteoPedagogie <img src='logo/logo-meteo-pedagogie.png' alt='Logo Météo Pédagogie' height='28' align='absmiddle'>"]
    with open("README.md", "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


def principal(tout, maintenant):
    if not SOCLE:
        raise ValueError("donnees/socle.json absent : lancer socle.py")
    aujourdhui = maintenant.date()
    etat = json.load(open("donnees/etat.json", encoding="utf-8")) if os.path.exists("donnees/etat.json") else {}
    alertes = []

    # 1. Mesures en direct, et température moyenne du pays heure par heure
    M = mesures(maintenant)
    H = {}
    for a in (aujourdhui.year - 1, aujourdhui.year):
        for r in lire_csv(f"donnees/horaires_{a}.csv"):
            H[dt.datetime.fromisoformat(r["heure_utc"].replace("Z", "+00:00"))] = float(r["temperature"])
    neuves = set()
    for h in sorted({t for n in NOMS for t in M[n]}):
        x = national({n: M[n][h][0] for n in NOMS if h in M[n]}, h.month, DECALAGES)
        if x is not None:
            H[h] = round(x, 2)
            neuves.add(h.year)
    H = dict(sorted(H.items()))
    for a in neuves:
        ecrire_csv(f"donnees/horaires_{a}.csv", ["heure_utc", "temperature"],
                   [{"heure_utc": f"{t:%Y-%m-%dT%H:%MZ}", "temperature": x} for t, x in H.items() if t.year == a])
    retard = (maintenant - max(H)) / HEURE
    if retard > 6:
        alertes.append(f"aucune mesure récente depuis {retard:.0f} heures")
    muettes = [n for n in NOMS if not M[n] or max(M[n]) < maintenant - 24 * HEURE]
    if muettes:
        alertes.append("sans mesure depuis 24 heures : " + ", ".join(muettes))

    # 2. Une fois par jour : fichiers contrôlés de Météo-France
    quotidien = tout or (etat.get("jour") != aujourdhui.isoformat() and maintenant.hour >= 9)
    Q = quotidiens("latest", dt.date(2025, 1, 1), aujourdhui) if quotidien else {}
    T = journalier(M, Q, lire_csv("donnees/journalier.csv"), aujourdhui)
    ecrire_csv("donnees/journalier.csv", ["date", "officiel", "direct", "ecart", "retenu", "tn", "tx", "stations"], T.values())
    V = {d: float(r["retenu"]) for d, r in T.items() if r["retenu"] != ""}
    for d, r in T.items():
        if d >= aujourdhui - 5 * JOUR and r["ecart"] != "" and abs(float(r["ecart"])) > TOLERANCE:
            alertes.append(f"{nb(abs(float(r['ecart'])), 2)} °C d'écart entre le direct et les données contrôlées le {date_fr(d)}")
    controle = [d for d, r in T.items() if r["officiel"] != ""]
    if controle and aujourdhui - max(controle) > 6 * JOUR:
        alertes.append(f"fichiers de Météo-France non mis à jour depuis le {date_fr(max(controle))}")

    juger(lire_csv("donnees/apprentissage.csv"))

    # 3. Une fois par jour : scores et biais des modèles, mois terminés
    if quotidien:
        A = anciennes_previsions(aujourdhui - 40 * JOUR, aujourdhui - 2 * JOUR)
        biais = biais_stations(A, Q, max(V))
        if biais:
            json.dump(biais, open("donnees/biais.json", "w", encoding="utf-8"), ensure_ascii=False)
        A = national_prevu(A, DECALAGES)
        apprendre(A, V, PART_BIAIS, ECHEANCE_BIAIS, True)
        juger(lire_csv("donnees/apprentissage.csv"))
        neufs = calcul_scores(A, V, aujourdhui) if biais else []
        faits = {r["mois"] for r in neufs}
        ecrire_csv("donnees/scores.csv", ["mois", "modele", "echeance", "jours", "biais", "erreur"],
                   sorted([r for r in lire_csv("donnees/scores.csv") if r["mois"] not in faits] + neufs,
                          key=lambda r: (r["mois"], r["modele"], int(r["echeance"]))))
        finis = {}
        for d in V:
            finis.setdefault((d.year, d.month), []).append(V[d])
        ecrire_csv("donnees/mensuel.csv", ["mois", "moyenne", "normale"],
                   [{"mois": f"{a}-{m:02d}", "moyenne": round(moyenne(v), 2), "normale": SOCLE["mensuelles"][m - 1]}
                    for (a, m), v in sorted(finis.items())
                    if (a, m) != (aujourdhui.year, aujourdhui.month) and len(v) == calendar.monthrange(a, m)[1]])

    # 4. Prévisions et projection
    biais = json.load(open("donnees/biais.json", encoding="utf-8")) if os.path.exists("donnees/biais.json") else {}
    J = jours_prevus(M, previsions(), biais, aujourdhui)
    faites = [e[2] + e[3] for e in extremes(M, aujourdhui).values()]
    R = projection(V, J, 1 - moyenne(faites) / 48, aujourdhui)
    B = bilan_annee(V, R, aujourdhui.year, aujourdhui)
    if R["trous"]:
        alertes.append("jours sans donnée : " + ", ".join(date_fr(d) for d in R["trous"]))
    if quotidien:
        cle = aujourdhui.isoformat()
        L = [r for r in lire_csv("donnees/previsions.csv") if r["emission"] != cle]
        L += [{"emission": cle, "jour": d.isoformat(), "modele": m, "prevision": round(J[m][d], 2)} for m in J for d in sorted(J[m]) if d >= aujourdhui]
        ecrire_csv("donnees/previsions.csv", ["emission", "jour", "modele", "prevision"], L)
        L = [r for r in lire_csv("donnees/projections.csv") if r["emission"] != cle]
        if R["visible"]:
            L.append({"emission": cle, "mois": cle[:7], **{m: round(x, 2) for m, x in R["par"].items()},
                      "moyenne": round(R["centre"], 2), "bas": round(R["bas"], 2), "haut": round(R["haut"], 2)})
        ecrire_csv("donnees/projections.csv", ["emission", "mois", *TOUS, "moyenne", "bas", "haut"], L)
        image(V, J, R, aujourdhui)
        image_jours(V, R, aujourdhui)
        veille = aujourdhui.replace(day=1) - JOUR   # bilan du mois qui vient de finir
        fini = mois_termine(V, veille.replace(day=1))
        if fini and (tout or aujourdhui.day <= 7):
            image(V, J, fini, aujourdhui, f"images/itn_{veille:%Y-%m}.png")
        if aujourdhui.month == 1 and aujourdhui.day <= 7:   # bilan de l'année qui vient de finir
            passe = bilan_annee(V, None, aujourdhui.year - 1, aujourdhui)
            if passe["jours"]:
                image_annee(passe, annees_reperes(V, passe["annee"], aujourdhui))
        image_annee(B, annees_reperes(V, B["annee"], aujourdhui))
        etat["jour"] = cle
    readme(T, V, J, R, H, M, lire_csv("donnees/scores.csv"), alertes, aujourdhui, B)
    etat["succes"] = maintenant.isoformat(timespec="minutes")
    print(f"{aujourdhui} : dernière mesure {max(H):%d/%m %H h} UTC, projection {R['centre']:.2f} [{R['bas']:.2f} ; {R['haut']:.2f}], {R['par']}")
    return etat, alertes


def lancer(tout=False):
    """Un échec passager n'alerte pas ; un vrai problème fait échouer la tâche une seule fois par jour (e-mail de GitHub)."""
    maintenant = dt.datetime.now(UTC)
    chemin = "donnees/etat.json"
    try:
        etat, alertes = principal(tout, maintenant)
    except Exception as e:
        print("ÉCHEC :", type(e).__name__, e)
        if tout:
            raise
        etat = json.load(open(chemin, encoding="utf-8")) if os.path.exists(chemin) else {}
        dernier = etat.get("succes")
        vieux = not dernier or maintenant - dt.datetime.fromisoformat(dernier) > 6 * HEURE
        alertes = [f"mise à jour impossible ({type(e).__name__})"] if vieux else []
    code = 0
    if alertes:
        print("À VÉRIFIER :", " ; ".join(alertes))
        if etat.get("alerte") != maintenant.date().isoformat():
            etat["alerte"], code = maintenant.date().isoformat(), 1
    with open(chemin, "w", encoding="utf-8") as f:
        json.dump(etat, f, ensure_ascii=False, indent=1)
    return code


if __name__ == "__main__":
    sys.exit(lancer("--tout" in sys.argv))
