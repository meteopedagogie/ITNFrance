"""Outils communs : stations, fichiers quotidiens de Météo-France, prévisions Open-Meteo, moyenne des 30 stations."""
import csv
import datetime as dt
import gzip
import io
import os
import re
import time

import requests

UTC = dt.timezone.utc
JOUR, HEURE = dt.timedelta(days=1), dt.timedelta(hours=1)
FICHIERS = "https://www.data.gouv.fr/api/1/datasets/donnees-climatologiques-de-base-quotidiennes/"
ANCIENS = "https://previous-runs-api.open-meteo.com/v1/forecast"
MODELES = {"ecmwf_aifs025_single": "Européen IA (AIFS)", "ecmwf_ifs": "Européen classique (IFS)", "icon_global": "ICON Global"}
ENSEMBLES = {"ecmwf_aifs025_ensemble_mean": "Ensemble IA (AIFS)", "ecmwf_ifs025_ensemble_mean": "Ensemble classique (IFS)"}
GOOGLE = {"google_weathernext2_ensemble_mean": "IA de Google (WeatherNext 2)"}   # ajouté le 31 décembre 2026, après un test de juillet à décembre
# IA allemande (AICON), à l'essai depuis le 31 décembre 2026 : à chaque échéance, elle compte dans la prévision tant qu'elle ne la dégrade pas nettement.
# Le programme compare chaque jour l'erreur avec et sans elle, sur les 60 derniers jours connus.
APPRENTI = {"dwd_aicon_global_native": "IA allemande (AICON)"}
TOUS = {**MODELES, **ENSEMBLES, **GOOGLE, **APPRENTI}
MEMOIRE, MINIMUM, SEUIL = 60, 30, 0.02   # jours retenus, jours nécessaires pour juger, dégradation (°C) qui fait sortir AICON
ADMIS = {}                               # {échéance: True ou False}, rempli au démarrage
HORIZON = 10
MINI = 25   # nombre minimal de stations pour calculer l'indicateur


def recette_de_base(k):
    """Modèles moyennés à k jours d'échéance, sans AICON."""
    if k <= 3:   # à si courte échéance, WeatherNext 2 (une valeur toutes les 6 heures) n'améliore pas les extrêmes du jour
        return list(MODELES)
    if k <= 5:
        return [*MODELES, *GOOGLE]
    if k <= 7:
        return [*MODELES, *ENSEMBLES, *GOOGLE]
    return [m for m in (*MODELES, *ENSEMBLES, *GOOGLE) if m != "icon_global"]


def recette(k):
    """Modèles moyennés à k jours d'échéance, AICON comprise là où elle est admise."""
    return recette_de_base(k) + (list(APPRENTI) if k <= 7 and ADMIS.get(min(max(k, 1), 6), True) else [])


def juger(lignes):
    """{échéance: (jours, erreur sans AICON, erreur avec, admise)} ; rejoue l'historique pour garder la même décision près du seuil."""
    bilan = {}
    for k in range(1, 7):
        E, admise = sorted((l["jour"], float(l["sans"]), float(l["avec"])) for l in lignes if int(l["echeance"]) == k), True
        for i in range(MINIMUM, len(E) + 1):
            q = E[max(0, i - MEMOIRE):i]
            gain = moyenne([x[1] for x in q]) - moyenne([x[2] for x in q])
            admise = gain >= -SEUIL if admise else gain > 0
        q = E[-MEMOIRE:]
        if q:
            bilan[k] = (len(q), moyenne([x[1] for x in q]), moyenne([x[2] for x in q]), admise)
            ADMIS[k] = admise
    return bilan


def apprendre(P, V, part, echeance_biais, prolonge):
    """Ajoute à donnees/apprentissage.csv l'erreur des derniers jours connus, avec et sans AICON, après correction du biais."""
    lignes = {(l["jour"], int(l["echeance"])): l for l in lire_csv("donnees/apprentissage.csv")}
    for k in range(1, 7):
        base = recette_de_base(k)
        for d in sorted(V)[-8:]:
            if (d.isoformat(), k) in lignes:
                continue
            x = {}
            for m in [*base, *APPRENTI]:
                S, kb = P.get(m, {}).get(k, {}), min(k, echeance_biais)
                B, c = P.get(m, {}).get(kb, {}), 0.0
                if k <= echeance_biais or prolonge:
                    e = [B[j] - V[j] for j in (d - i * JOUR for i in range(k + 1, k + 31)) if j in B and j in V]
                    if len(e) < 15:
                        continue
                    c = part * moyenne(e)
                if d in S:
                    x[m] = S[d] - c
            if len(x) == len(base) + len(APPRENTI):
                lignes[d.isoformat(), k] = {"jour": d.isoformat(), "echeance": k, "sans": round(abs(moyenne([x[m] for m in base]) - V[d]), 2),
                                            "avec": round(abs(moyenne(list(x.values())) - V[d]), 2)}
    ecrire_csv("donnees/apprentissage.csv", ["jour", "echeance", "sans", "avec"], [lignes[c] for c in sorted(lignes)])


def section_apprentissage(nb):
    """Tableau de l'essai d'AICON, pour la page d'accueil."""
    bilan = juger(lire_csv("donnees/apprentissage.csv"))
    if not bilan:
        return []
    L = ["## L'IA allemande (AICON) à l'essai", "",
         f"Erreur de notre prévision sans elle, puis avec elle, sur les {MEMOIRE} derniers jours connus au plus.", "",
         "| Prévision faite | Sans AICON | Avec AICON | Jours | Décision |", "|---|---|---|---|---|"]
    decision = {True: "**utilisée**", False: "écartée pour l'instant"}
    L += [f"| {k} jour{'s' * (k > 1)} avant | {nb(a, 2)} °C | {nb(b, 2)} °C | {n} | {decision[ok]} |"
          for k, (n, a, b, ok) in bilan.items()]
    return L + ["", "La décision est revue chaque jour : à chaque échéance, AICON sort de la prévision si elle la dégrade de plus de 0,02 °C, et y revient dès qu'elle l'améliore.", ""]


def moyenne(v):
    return sum(v) / len(v)


def lire_csv(chemin):
    if not os.path.exists(chemin):
        return []
    with open(chemin, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def ecrire_csv(chemin, champs, lignes):
    with open(chemin, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, champs, lineterminator="\n")
        w.writeheader()
        w.writerows(lignes)


STATIONS = lire_csv("stations.csv")
NOMS = [s["station"] for s in STATIONS]


def telecharger(url, params=None, essais=4):
    for i in range(essais):
        try:
            r = requests.get(url, params=params, timeout=180, headers={"User-Agent": "ITNFrance (github.com/meteopedagogie/ITNFrance)"})
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            erreur = e
            print(f"Nouvel essai ({type(e).__name__} {getattr(e.response, 'status_code', '')}) : {url[:90]}")
            if i < essais - 1:   # 429 : trop de demandes dans la minute
                time.sleep(65 if getattr(e.response, "status_code", 0) == 429 else 5 * 2 ** i)
    raise erreur


# ---------- fichiers quotidiens de Météo-France ----------
def adresses(motif):
    """{département: [adresses]} des fichiers « RR-T-Vent » dont le nom contient motif."""
    res = {}
    for r in telecharger(FICHIERS).json()["resources"]:
        m = re.search(r"/Q_(\w\w)_" + motif + r"[^/]*RR-T-Vent\.csv\.gz$", r["url"])
        if m:
            res.setdefault(m[1], []).append(r["url"])
    return res


def valeur(texte, qualite):
    """Température, ou None si absente, douteuse (code 2) ou impossible."""
    if not texte.strip() or qualite.strip() == "2":
        return None
    v = float(texte)
    return v if -45 <= v <= 50 else None


def quotidiens(motif, debut, fin):
    """{station: {jour: (tn, tx)}} d'après les fichiers de Météo-France."""
    urls, X = adresses(motif), {n: {} for n in NOMS}
    for s in STATIONS:
        if s["departement"] not in urls:
            raise ValueError(f"fichier absent pour le département {s['departement']}")
        change = dt.date.fromisoformat(s["dernier_jour_poste"]) if s["poste_suivant"] else None
        for u in urls[s["departement"]]:
            with gzip.open(io.BytesIO(telecharger(u).content), "rt", encoding="utf-8", errors="replace") as f:
                # ces fichiers couvrent tout un département : on ne décode que les lignes de la station
                codes = tuple({c for q in (s["poste"], s["poste_suivant"]) if q for c in (q + ";", q.lstrip("0") + ";")})
                entete = next(f)
                for l in csv.DictReader((x for x in f if x.lstrip(' "').startswith(codes)), entete.strip().split(";"), delimiter=";"):
                    p = l["NUM_POSTE"].strip().zfill(8)
                    d = dt.datetime.strptime(l["AAAAMMJJ"], "%Y%m%d").date()
                    if not debut <= d <= fin or (change and (p == s["poste"]) != (d <= change)):
                        continue
                    X[s["station"]][d] = (valeur(l["TN"], l["QTN"]), valeur(l["TX"], l["QTX"]))
    return X


# ---------- indicateur ----------
def national(valeurs, mois, decalages):
    """Moyenne des 30 stations. Une station absente est compensée par son écart habituel au reste du pays."""
    v = [x - decalages.get(n, [0.0] * 12)[mois - 1] for n, x in valeurs.items() if x is not None]
    return moyenne(v) if len(v) >= MINI else None


def fenetres(d):
    """Heures (UTC) des températures du jour : Tn de 18 h la veille à 18 h, Tx de 6 h à 6 h le lendemain."""
    z = dt.datetime(d.year, d.month, d.day, tzinfo=UTC)
    return [z + k * HEURE for k in range(-5, 19)], [z + k * HEURE for k in range(7, 31)]


# ---------- prévisions ----------
def par_station(url, variables, modeles, **p):
    """{station: {colonne: {heure: température}}} ; les 30 stations sont demandées en deux fois."""
    res = {}
    for i in range(0, len(STATIONS), 15):
        lot = STATIONS[i:i + 15]
        r = telecharger(url, {"latitude": ",".join(s["lat"] for s in lot), "longitude": ",".join(s["lon"] for s in lot),
                              "timezone": "GMT", "hourly": ",".join(variables), "models": ",".join(modeles), **p}).json()
        if len(r) != len(lot):
            raise ValueError("réponse incomplète d'Open-Meteo")
        for s, x in zip(lot, r):
            h = x["hourly"]
            T = [dt.datetime.fromisoformat(t).replace(tzinfo=UTC) for t in h["time"]]
            res[s["station"]] = {c: {t: v for t, v in zip(T, w) if v is not None} for c, w in h.items() if c != "time"}
    return res


def moyenne_prevue(T, d):
    """(Tn + Tx) / 2 d'une série horaire prévue, ou None si la journée est incomplète."""
    N, X = fenetres(d)
    n, x = [T[t] for t in N if t in T], [T[t] for t in X if t in T]
    # une série qui s'arrête dans la nuit suivante contient déjà, presque toujours, le maximum du jour
    if len(n) < 24 or any(t not in T for t in X[:12]):
        return None
    return (min(n) + max(x)) / 2


def anciennes_previsions(debut, fin):
    """{modèle: {échéance: {jour: {station: moyenne prévue}}}} ; échéances de 0 à 7 jours."""
    noms = ["temperature_2m"] + [f"temperature_2m_previous_day{k}" for k in range(1, 8)]
    P = {}
    for m in TOUS:
        P[m] = {k: {} for k in range(8)}
        a = debut
        while a <= fin:
            b = min(a + 60 * JOUR, fin)
            try:
                R = par_station(ANCIENS, noms, [m], start_date=(a - JOUR).isoformat(), end_date=(b + JOUR).isoformat())
            except (requests.RequestException, ValueError, KeyError) as e:
                print(f"Anciennes prévisions absentes : {m}, {a} : {type(e).__name__}")
                R = {}
            for n, C in R.items():
                for k, nom in enumerate(noms):
                    T = C.get(nom, {})
                    for i in range((b - a).days + 1):
                        d = a + i * JOUR
                        v = moyenne_prevue(T, d) if T else None
                        if v is not None:
                            P[m][k].setdefault(d, {})[n] = v
            a = b + JOUR
    return P


def national_prevu(P, decalages):
    """Même structure, moyenne des 30 stations."""
    return {m: {k: {d: x for d, v in S.items() if (x := national(v, d.month, decalages)) is not None} for k, S in K.items()} for m, K in P.items()}


def melange(P, k):
    """Prévision retenue à k jours : moyenne des modèles de la recette, sur leurs jours communs."""
    S = [P[m][k] for m in recette(k) if P.get(m, {}).get(k)]
    return {d: moyenne([x[d] for x in S]) for d in set.intersection(*map(set, S))} if S else {}
