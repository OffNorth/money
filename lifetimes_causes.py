"""Bilan : quel site fait disparaître les surebets (colonne « cause » de data/lifetimes.jsonl, remplie depuis l'ajout de ce suivi).
Usage :  py -3.12 lifetimes_causes.py"""
import json
import pathlib
from collections import Counter

f = pathlib.Path(__file__).parent / "data" / "lifetimes.jsonl"
rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []
rows = [r for r in rows if r.get("cause")]
if not rows:
    print("Aucune disparition avec cause enregistrée pour l'instant (relance le scanner et laisse tourner).")
else:
    n = len(rows)
    for cause, k in Counter(r["cause"] for r in rows).most_common():
        print(f"{cause:11} {k:4}  ({k / n * 100:4.0f} %)")
    print(f"total {n} surebets disparus")
