"""À lancer une fois : normales 1991-2020 et marges d'erreur de l'indicateur -> donnees/socle.json"""
import datetime as dt
import json
import math
import sys

from commun import HORIZON, JOUR, MINI, NOMS, UTC, anciennes_previsions, melange, moyenne, national, national_prevu, quotidiens

A, B = dt.date(1991, 1, 1), dt.date(2020, 12, 31)
# Normales publiées par Météo-France, déduites de ses bilans (moyenne moins écart) : contrôle seulement
OFFICIEL = {6: 18.9, 7: 21.1, 11: 9.0, 12: 6.1}


def ecart_type(v):
    m = moyenne(v)
    return math.sqrt(moyenne([(x - m) ** 2 for x in v]))


def lisser(v, demi=15):
    """Moyenne glissante sur l'année, appliquée deux fois."""
    for _ in range(2):
        v = [moyenne([v[(i + j) % len(v)] for j in range(-demi, demi + 1)]) for i in range(len(v))]
    return v


def tm(x):
    return (x[0] + x[1]) / 2 if x and None not in x else None


def main():
    X = quotidiens("previous-1950", A, B)
    n_jours = (B - A).days + 1
    parmois = {}
    for n in NOMS:
        v = {d: tm(x) for d, x in X[n].items() if tm(x) is not None}
        print(f"{n} : {len(v)} jours sur {n_jours}")
        if len(v) < .9 * n_jours:
            raise SystemExit(f"Série trop courte : {n}")
        parmois[n] = [moyenne([x for d, x in v.items() if d.month == m]) for m in range(1, 13)]
    pays = [moyenne([parmois[n][m] for n in NOMS]) for m in range(12)]
    decalages = {n: [round(parmois[n][m] - pays[m], 3) for m in range(12)] for n in NOMS}
    V = {}
    for i in range(n_jours):
        d = A + i * JOUR
        x = national({n: tm(X[n].get(d)) for n in NOMS}, d.month, decalages)
        if x is not None:
            V[d] = x
    mensuelles = [moyenne([x for d, x in V.items() if d.month == m]) for m in range(1, 13)]
    # normale de chaque jour du calendrier (année de 366 jours), lissée
    cal = [dt.date(2020, 1, 1) + i * JOUR for i in range(366)]
    G = {}
    for d, x in V.items():
        G.setdefault((d.month, d.day), []).append(x)
    jours = lisser([moyenne(G[c.month, c.day]) for c in cal])
    norm = {(c.month, c.day): x for c, x in zip(cal, jours)}
    ano = {d: x - norm[d.month, d.day] for d, x in V.items()}
    sigma = [ecart_type([x for d, x in ano.items() if d.month == m]) for m in range(1, 13)]
    paires = [(x, ano[d + JOUR]) for d, x in ano.items() if d + JOUR in ano]
    persistance = moyenne([a * b for a, b in paires]) / moyenne([a * a for a, _ in paires])
    annee = moyenne(list(V.values()))
    print("Normales :", [round(x, 2) for x in mensuelles], "année", round(annee, 2), "persistance", round(persistance, 2))
    for m, o in OFFICIEL.items():
        if abs(mensuelles[m - 1] - o) > 0.2:
            raise SystemExit(f"Normale du mois {m} : {mensuelles[m - 1]:.2f} au lieu de {o}")

    # Erreurs de la prévision retenue, d'avril 2026 à aujourd'hui
    debut, fin = dt.date(2026, 4, 1), dt.datetime.now(UTC).date() - 3 * JOUR
    Y = quotidiens("latest", debut, fin)
    O = {}
    for i in range((fin - debut).days + 1):
        d = debut + i * JOUR
        x = national({n: tm(Y[n].get(d)) for n in NOMS}, d.month, decalages)
        if x is not None:
            O[d] = x
    P = national_prevu(anciennes_previsions(debut, fin), decalages)
    E = {k: {d: x - O[d] for d, x in melange(P, k).items() if d in O} for k in range(8)}
    erreur = []
    for k in range(8):
        if len(E[k]) < 60:
            raise SystemExit(f"Trop peu de prévisions à {k} jours : {len(E[k])}")
        erreur.append(math.sqrt(moyenne([x * x for x in E[k].values()])))
    for k in range(1, 8):   # l'erreur ne diminue pas avec l'échéance
        erreur[k] = max(erreur[k], erreur[k - 1])
    pente = (erreur[7] - erreur[4]) / 3   # 8 à 10 jours : prolongement de la hausse, sans archive disponible
    erreur += [min(erreur[7] + pente * j, moyenne(sigma)) for j in range(1, HORIZON - 6)]
    liens = []
    for k in range(7):
        q = [(x, E[k + 1][d + JOUR]) for d, x in E[k].items() if d + JOUR in E[k + 1]]
        c = moyenne([a * b for a, b in q]) / math.sqrt(moyenne([a * a for a, _ in q]) * moyenne([b * b for _, b in q]))
        liens.append(min(max(c, 0.0), .95))
    liens += [max(liens[-1], .7)] * (HORIZON - 7)
    print("Erreurs :", [round(x, 2) for x in erreur], "liens", [round(x, 2) for x in liens], "jours", [len(E[k]) for k in range(8)])
    json.dump({"periode": "1991-2020", "mensuelles": [round(x, 2) for x in mensuelles], "annee": round(annee, 2),
               "jours": {f"{c.month:02d}-{c.day:02d}": round(x, 2) for c, x in zip(cal, jours)},
               "decalages": decalages, "sigma": [round(x, 2) for x in sigma], "persistance": round(persistance, 2),
               "erreur": [round(x, 2) for x in erreur], "liens": [round(x, 2) for x in liens],
               "erreur_periode": [debut.isoformat(), fin.isoformat()]},
              open("donnees/socle.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
