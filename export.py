import datetime as dt, json, sys, time
import commun as c
from commun import *
m=sys.argv[1]; c.TOUS={m:m}
dec=json.load(open("donnees/socle.json",encoding="utf-8"))["decalages"]
a,b=dt.date(2026,4,1),dt.datetime.now(UTC).date()-3*JOUR
t=time.time()
while a<=b:
    f=min(a+44*JOUR,b)
    P=national_prevu(anciennes_previsions(a,f),dec)
    for k in P[m]:
        for d,x in sorted(P[m][k].items()): print(f"DATA,{m},{k},{d},{x:.3f}")
    print("BLOC",a,round(time.time()-t),"s",flush=True); a=f+JOUR
