import datetime as dt, json, csv
from commun import *
dec=json.load(open("donnees/socle.json",encoding="utf-8"))["decalages"]
a,b=dt.date(2026,3,1),dt.datetime.now(UTC).date()-3*JOUR
P=national_prevu(anciennes_previsions(a,b),dec)
with open("donnees/test.csv","w") as f:
    f.write("modele,echeance,jour,prevision\n")
    for m in P:
        for k in P[m]:
            for d,x in sorted(P[m][k].items()): f.write(f"{m},{k},{d},{x:.3f}\n")
