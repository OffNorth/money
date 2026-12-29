"""Bankroll (papier) du bot prématch. Règles :
 - tant qu'un match n'est pas fini, l'argent engagé dessus est BLOQUÉ (indisponible pour d'autres paris) ;
 - 100 $ maximum au total (les deux jambes) par match ;
 - à la fin du match, la mise est rendue avec le gain garanti du surebet (mise x marge) ;
 - la simulation de la séquence corrige la position (settle_sim) : ordre non rempli -> annulée, cote Stake baissée -> perte de revente.
Le bot suppose que tu prends chaque alerte à la mise conseillée (aucun ordre n'est passé par le bot)."""
from __future__ import annotations
import datetime as dt
import json
import pathlib
import threading
import uuid


class Bankroll:
    def __init__(self, path: pathlib.Path, start: float = 1000.0, per_match: float = 100.0, min_bet: float = 1.0,
                 per_match_pct: float | None = None):
        self.path, self.min_bet = pathlib.Path(path), min_bet
        self.per_match_fixed, self.per_match_pct = per_match, per_match_pct
        self.lock = threading.RLock()          # la simulation corrige les positions depuis un autre fil
        self.topped_up = 0.0                   # montant injecté à ce démarrage (pour le journal)
        try:
            self.s = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.s = {"start": start, "free": start, "realized": 0.0, "positions": [], "history": []}
            return
        # `start` = capital total à investir : si la bankroll existante en a moins, on injecte la DIFFÉRENCE
        # (gains et positions conservés). Idempotent : relancer avec la même valeur n'ajoute rien ; jamais de retrait.
        if start > self.s.get("start", start):
            diff = round(start - self.s["start"], 2)
            self.s["free"] = round(self.s["free"] + diff, 6)
            self.s["start"] = start
            self.s.setdefault("deposits", []).append({"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                                                      "amount": diff, "capital": start})
            self.topped_up = diff
            self.save()

    # -- état
    @property
    def per_match(self) -> float:
        """Plafond de mise totale (2 jambes) par match : montant fixe, ou X % de la bankroll ACTUELLE (libre + bloqué,
        gains et pertes compris) si per_match_pct est défini (mode argent réel : 10 % -> 10 $ pour 100 $)."""
        return self.per_match_pct * self.total if self.per_match_pct else self.per_match_fixed

    @property
    def free(self) -> float:
        return self.s["free"]

    @property
    def locked(self) -> float:
        return sum(p["stake"] for p in self.s["positions"])

    @property
    def total(self) -> float:
        return self.free + self.locked

    def committed(self, game_id: str) -> float:
        return sum(p["stake"] for p in self.s["positions"] if p["game_id"] == game_id)

    def best_margin(self, game_id: str):
        """Meilleure marge déjà prise (position ouverte) sur ce match, None si rien."""
        ms = [p["margin"] for p in self.s["positions"] if p["game_id"] == game_id]
        return max(ms) if ms else None

    def save(self):
        self.path.write_text(json.dumps(self.s, indent=1, ensure_ascii=False), encoding="utf-8")

    # -- règles de mise
    POLY_MIN_REASON = "jambe Polymarket"          # préfixe de la raison « jambe Polymarket trop petite » (détecté par le scanner)

    def plan_stake(self, game_id: str, max_stake: float, min_total: float = 0.0, poly_min: float = 1.0) -> tuple[float, str]:
        """Mise totale (2 jambes) autorisée pour ce surebet, et la raison si elle est nulle.
        min_total = mise totale minimale pour que la jambe Polymarket atteigne `poly_min` $ (minimum de l'interface)."""
        room = self.per_match - self.committed(game_id)
        stake = min(room, self.free, max_stake)
        need = max(self.min_bet, min_total)
        if stake >= need:
            return round(stake, 2), ""
        if room < self.min_bet:
            return 0.0, f"{self.per_match:.0f} $ déjà engagés sur ce match"
        if self.free < self.min_bet:
            return 0.0, "bankroll libre épuisée (argent bloqué sur d'autres matchs)"
        if min_total > self.min_bet and stake >= self.min_bet:
            return 0.0, (f"{self.POLY_MIN_REASON} < {poly_min:.0f} $ : il faudrait {min_total:,.2f} $ de mise totale "
                         f"(possible : {stake:,.2f} $)")
        return 0.0, f"carnet Polymarket trop mince (< {self.min_bet:.0f} $)"

    def open(self, key: str, game_id: str, slug: str, title: str, start: dt.datetime, stake: float, margin: float, now: dt.datetime) -> str:
        pid = uuid.uuid4().hex
        with self.lock:
            self.s["free"] = round(self.s["free"] - stake, 6)
            self.s["positions"].append({"id": pid, "key": key, "game_id": game_id, "slug": slug, "title": title,
                                        "start": start.isoformat(timespec="minutes"), "opened": now.isoformat(timespec="seconds"),
                                        "stake": stake, "margin": margin})
            self.save()
        return pid

    def _close(self, p: dict, gain: float, how: str, now: dt.datetime) -> dict:
        self.s["free"] = round(self.s["free"] + p["stake"] + gain, 6)
        self.s["realized"] = round(self.s["realized"] + gain, 6)
        self.s["positions"].remove(p)
        rec = {**p, "closed": now.isoformat(timespec="seconds"), "gain": round(gain, 4), "how": how}
        self.s["history"].append(rec)
        return rec

    def settle_sim(self, pid: str, res: dict, now: dt.datetime | None = None) -> None:
        """Applique le résultat de la séquence simulée (scan.sim_outcome) à la position papier `pid`."""
        now = now or dt.datetime.now(dt.timezone.utc)
        with self.lock:
            p = next((x for x in self.s["positions"] if x.get("id") == pid), None)
            if p is None:
                return
            if res["result"] == "ok":
                p["margin"] = res["margin_real"]
            elif res["result"] == "poly_non_rempli":
                self._close(p, 0.0, "simulation : Polymarket non rempli", now)
            else:                              # revente ; les parts invendables sont comptées perdues (prudent)
                loss = res.get("loss", 0.0) + res.get("unsold_shares", 0.0) * res.get("poly_avg_cost", 0.0)
                self._close(p, -loss, "simulation : " + res["result"], now)
            self.save()

    def release_finished(self, now: dt.datetime, is_finished, lock_hours: float = 12.0) -> list[dict]:
        """Libère les positions dont le match est fini (is_finished(slug) -> True/False/None) ou, à défaut d'info,
        démarré depuis plus de lock_hours. Rend mise + gain garanti à la bankroll libre."""
        done = []
        for p in list(self.s["positions"]):
            start = dt.datetime.fromisoformat(p["start"])
            if now < start:
                continue                                  # pas encore commencé : forcément pas fini
            fin = is_finished(p["slug"])
            forced = (fin is not True) and (now - start) > dt.timedelta(hours=lock_hours)
            if fin is True or forced:
                with self.lock:
                    if p in self.s["positions"]:          # pas déjà soldée par la simulation
                        done.append(self._close(p, p["stake"] * p["margin"],
                                                "match fini" if fin is True else f"libéré d'office après {lock_hours:.0f} h", now))
        if done:
            with self.lock:
                self.save()
        return done

    def status(self) -> str:
        return (f"bankroll {self.total:,.2f} $ sur {self.s['start']:,.0f} investis (libre {self.free:,.2f} · bloqué "
                f"{self.locked:,.2f} sur {len(self.s['positions'])} positions · gains réalisés {self.s['realized']:+,.2f} · "
                f"plafond/match {self.per_match:,.2f})")
