"""Séquence RÉELLE : Polymarket d'abord, puis (si rempli, ~3 s plus tard) décision Stake. Tourne seulement avec --live-poly.

Règles (voulues par l'utilisateur) :
 - mise totale d'un pari = au plus 10 % de la bankroll ACTUELLE (solde Polymarket lu en direct + solde Stake enregistré), les deux jambes comprises ;
 - ordre Polymarket « tout ou rien » au prix détecté, envoyé tout de suite ; pas rempli -> rien n'est joué, aucune perte ;
 - rempli -> on attend ~3 s en tout, puis on relit la cote Stake :
       (seule une cote LUE APRÈS l'envoi de l'ordre compte : on attend la prochaine relecture du navigateur, 12 s max)
       cote >= cote détectée -> alerte « À JOUER SUR STAKE MAINTENANT » (équipe, mise, cote minimale) : TU places le pari d'un clic ;
       cote plus basse, MODE « hedge » (règle en test) -> on couvre quand même pour limiter la casse : alerte « COUVRE TA JAMBE » avec la mise Stake
           (plus grosse, car la cote est plus basse) et le résultat garanti, comparé au coût d'une revente ;
       cote plus basse, MODE « alert » -> on N'AUTOMATISE PLUS : alerte « jambe Polymarket ouverte, décide » ;
       cote inconnue/périmée -> alerte seulement (impossible de calculer la mise de couverture). AUCUNE revente automatique dans tous les cas.
 - sort de l'ordre inconnu (coupure réseau, toujours « delayed ») -> alerte @everyone et PLUS AUCUN ordre réel jusqu'au redémarrage.
Le pari Stake n'est jamais envoyé par le bot (système anti-robot de Stake) : c'est toi qui cliques.
"""
from __future__ import annotations
import time

import real_bankroll as rb
from poly_account import balance_usd


def poly_balance_usd(trader):
    """Solde Polymarket disponible pour trader, en $ : lu en priorité sur la blockchain (pUSD de l'adresse POLY_FUNDER, sans SDK),
    sinon par l'API du CLOB (ancien SDK). None si illisible."""
    from poly_chain import pusd_balance
    funder = trader.env.get("POLY_FUNDER")
    if funder:
        v = pusd_balance(funder)
        if v is not None:
            return v
    try:
        from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
        st = int(trader.env.get("POLY_SIGNATURE_TYPE", "1") or 1)
        bal = trader.client().get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=st))
        return balance_usd(bal)
    except Exception:
        return None


def poly_cost(job: dict, res: dict) -> float:
    """Coût total de la jambe Polymarket, FRAIS COMPRIS (les frais s'ajoutent au prix : poly_odds = 1 / (prix + frais par part))."""
    fee_per_share = max(0.0, 1 / job["poly_odds"] - job["price"])
    return res["usd"] + res["shares"] * fee_per_share


def guaranteed_result(job: dict, res: dict, stake_usd: float, odds_now: float) -> float:
    """Pire des deux issues, frais compris : exact même si la mise Stake est limitée par le solde."""
    return min(res["shares"], stake_usd * odds_now) - poly_cost(job, res) - stake_usd


def result_line(guaranteed: float, needed: float, stake_usd: float) -> str:
    line = f"Pire résultat, frais compris : **{'gain' if guaranteed >= 0 else 'perte'} de {abs(guaranteed):.2f} $**"
    if needed - stake_usd > 0.02:
        line += (f"\n**⚠ COUVERTURE INCOMPLÈTE** : solde Stake enregistré insuffisant ({stake_usd:.2f} $ au lieu de {needed:.2f} $). "
                 "Si tu as plus sur Stake, mise le montant complet.")
    return line


def wait_fresh_odds(get, since: float, timeout: float = 12.0, every: float = 0.25, now=time.time, sleep=time.sleep):
    """(cote, âge) d'une lecture Stake commencée APRÈS `since`, ou (None, None) si aucune n'arrive à temps (onglet fermé, marché suspendu…).
    get() -> (cote, âge en s). Sans cette attente, on comparerait souvent la cote détectée à elle-même."""
    for i in range(int(timeout / every) + 1):
        if i:
            sleep(every)
        odds, age = get()
        if odds is not None and age is not None and now() - age >= since:
            return odds, age
    return None, None


def uncertain_text(job: dict, res: dict) -> str:
    return "\n".join([
        f"**⚠ ORDRE POLYMARKET : RÉSULTAT INCONNU** — {job['title']}",
        f"{res.get('shares')} parts à {job['price']} (≈ {res.get('usd')} $) sur « {job['poly_label']} » · statut {res.get('status')}"
        + (f" · {res['error']}" if res.get("error") else ""),
        "L'ordre est PEUT-ÊTRE rempli. Vérifie tes positions sur Polymarket ; s'il est rempli, couvre sur Stake "
        f"(« {job['stake_label']} », cote détectée {job['odds_detected']}) ou revends.",
        "Plus aucun ordre réel ne sera envoyé avant le redémarrage du bot.",
    ])


def handoff_text(job: dict, res: dict, stake_usd: float, odds_now: float, guaranteed: float, needed: float) -> str:
    return "\n".join([
        f"**À JOUER SUR STAKE MAINTENANT** — {job['title']}",
        f"Polymarket : rempli ({res['shares']} parts à {job['price']}, {res['usd']:.2f} $) sur « {job['poly_label']} ».",
        f"→ Stake : **{job['stake_label']}** — mise **{stake_usd:.2f} $** — cote minimale **{job['odds_detected']}** (actuelle {odds_now})",
        result_line(guaranteed, needed, stake_usd) + (f"\n{job['tournament']}" if job.get("tournament") else ""),
    ] + ([f"Ouvrir : {job['stake_url']}"] if job.get("stake_url") else []))


def drop_text(job: dict, res: dict, odds_now, bid_info: str) -> str:
    known = odds_now is not None
    seen = f"cote {odds_now} < {job['odds_detected']}" if known else f"aucune cote relue depuis l'ordre (détectée {job['odds_detected']})"
    return "\n".join([
        f"**⚠ COTE STAKE {'BAISSÉE' if known else 'INCONNUE'} — jambe Polymarket OUVERTE** — {job['title']}",
        f"Polymarket rempli : {res['shares']} parts à {job['price']} ({res['usd']:.2f} $) sur « {job['poly_label']} ».",
        f"Stake : {seen} → AUCUN pari Stake préparé, aucune revente automatique.",
        f"À toi de décider : revendre ({bid_info}) ou garder (jambe non couverte).",
    ])


def hedge_text(job: dict, res: dict, stake_usd: float, odds_now: float, guaranteed: float, needed: float, sell_info: str) -> str:
    return "\n".join([
        f"**COUVRE TA JAMBE — À JOUER SUR STAKE MAINTENANT (cote baissée)** — {job['title']}",
        f"Polymarket : rempli ({res['shares']} parts à {job['price']}, {res['usd']:.2f} $) sur « {job['poly_label']} ».",
        f"→ Stake : **{job['stake_label']}** — mise **{stake_usd:.2f} $** — cote actuelle **{odds_now}** (détectée {job['odds_detected']})",
        result_line(guaranteed, needed, stake_usd),
        sell_info,
        "(règle en test : on couvre quand même pour limiter la casse ; tu restes libre de ne pas jouer.)",
    ] + ([f"Ouvrir : {job['stake_url']}"] if job.get("stake_url") else []))


class LiveSequence:
    def __init__(self, trader, get_stake_odds, get_book, notify, log=print, delay: float = 3.0, pct: float = rb.PCT,
                 stake_file=rb.FILE, stale_after: float = 10.0, now=time.time, sleep=time.sleep, get_poly_balance=None, on_drop: str = "hedge", open_url=None,
                 time_tiers: bool = False, fresh_timeout: float = 12.0, recheck_timeout: float = 30.0):
        self.trader, self.get_stake_odds, self.get_book = trader, get_stake_odds, get_book
        self.notify, self.log, self.delay, self.pct = notify, log, delay, pct
        self.stake_file, self.stale_after, self.now, self.sleep = stake_file, stale_after, now, sleep
        self.open_url = open_url or (lambda url, prefill=None: None)   # ouvre la page du match Stake dans le navigateur de l'utilisateur
        self.on_drop = on_drop                         # « hedge » : couvrir quand même si la cote Stake a baissé ; « alert » : alerte seulement
        self.get_poly_balance = get_poly_balance or (lambda: poly_balance_usd(self.trader))
        self.time_tiers, self.fresh_timeout, self.recheck_timeout = time_tiers, fresh_timeout, recheck_timeout
        self.halted: str | None = None                 # motif d'arrêt des ordres réels (ordre au sort inconnu), jusqu'au redémarrage
        self.exposure: dict[str, float] = {}          # match -> $ déjà engagé en réel (plafond par match = 10 % de la bankroll)

    # -- dimensionnement
    # `pct` est un MAXIMUM. Seulement avec time_tiers (--live-time-tiers), le plafond monte près du match : < 1 h -> 30 %, < 3 h -> 20 %
    TIME_PCTS = ((1.0, 0.30), (3.0, 0.20))

    def hours_to_start(self, job: dict):
        start = job.get("start_ts")
        return None if start is None else (start - self.now()) / 3600

    def pct_for(self, job: dict) -> float:
        h = self.hours_to_start(job)
        if not self.time_tiers or h is None or h < 0:      # heure inconnue ou match déjà commencé : règle de base
            return self.pct
        for limit, pct in self.TIME_PCTS:
            if h < limit:
                return max(pct, self.pct)
        return self.pct

    def _pct_note(self, job: dict) -> str:
        h = self.hours_to_start(job)
        return "" if h is None else f", début dans {h:.1f} h"

    def plan(self, job: dict):
        """Renvoie (plan, None) ou (None, raison)."""
        poly = self.get_poly_balance()
        stake = rb.stake_balance(self.stake_file)
        if not poly:
            return None, "solde Polymarket illisible ou nul"
        if stake is None:
            return None, "solde Stake inconnu (py -3.12 real_bankroll.py --stake <montant>)"
        bankroll = poly + stake
        pct = self.pct_for(job)
        cap = rb.max_bet(bankroll, pct)
        room = max(0.0, cap - self.exposure.get(job["match_id"], 0.0))
        total = round(min(cap, room, job["max_stake"]), 2)
        pf = job["pf"]
        poly_usd, stake_usd = total * pf, total * (1 - pf)
        if poly_usd > poly + 1e-9 or stake_usd > stake + 1e-9:
            return None, f"solde insuffisant (Polymarket {poly:.2f} $, Stake {stake:.2f} $)"
        shares = poly_usd * job["poly_odds"]
        # le plafond de sécurité du trader (5 $ par défaut, pour les tests manuels) cède la place à la règle des 10 % de la bankroll,
        # DÉJÀ appliquée ci-dessus : sinon tout ordre > 5 $ était refusé avant même d'être envoyé.
        self.trader.max_order_usd = poly_usd + 0.05
        ok, why = self.trader.check_order(job["price"], shares)
        if not ok:
            return None, why
        return {"bankroll": bankroll, "pct": pct, "cap": cap, "total": total, "poly_usd": poly_usd, "stake_usd": stake_usd, "shares": shares}, None

    # -- la séquence
    def run(self, job: dict) -> dict:
        if self.halted:
            self.log(f"[réel] {job['title'][:45]} : pas d'ordre — {self.halted}")
            return {"result": "refuse", "reason": self.halted}
        plan, why = self.plan(job)
        if not plan:
            self.log(f"[réel] {job['title'][:45]} : pas d'ordre — {why}")
            return {"result": "refuse", "reason": why}
        self.trader.max_order_usd = plan["poly_usd"] + 0.05
        self.log(f"[réel] {job['title'][:45]} : ordre FOK envoyé — {plan['shares']:.2f} parts à {job['price']} (≈ {plan['poly_usd']:.2f} $) sur « {job.get('poly_label')} » "
                 f"· marge {job.get('margin', 0) * 100:.2f} % · bankroll {plan['bankroll']:.2f} $ (plafond {plan.get('pct', self.pct) * 100:.0f} % = {plan['cap']:.2f} ${self._pct_note(job)})")
        t_send = self.now()
        res = self.trader.buy_fok(job["token_id"], job["price"], plan["shares"])
        self.log(f"[réel] {job['title'][:45]} : réponse Polymarket — envoyé={res.get('sent')} rempli={res.get('filled')} statut={res.get('status')} "
                 f"parts={res.get('shares')} montant={res.get('usd')} raison={res.get('reason')}")
        if not res.get("sent"):
            self.log(f"[réel] {job['title'][:45]} : ordre non envoyé — {res.get('reason')}")
            return {"result": "refuse", "reason": res.get("reason")}
        if res.get("uncertain"):
            self.log(f"[réel] {job['title'][:45]} : sort de l'ordre inconnu, nouvelle vérification ({self.recheck_timeout:g} s max)…")
            res = self.trader.recheck(res, self.recheck_timeout)
            if res.get("uncertain"):
                self.halted = "ordre précédent au résultat INCONNU : vérifie Polymarket puis redémarre le bot"
                self.exposure[job["match_id"]] = self.exposure.get(job["match_id"], 0.0) + plan["total"]
                self.log(f"[réel] {job['title'][:45]} : ⚠ résultat INCONNU ({res.get('status')}) → ordres réels suspendus, vérifie tes positions")
                self.notify(uncertain_text(job, res), True)
                return {"result": "inconnu", "status": res.get("status")}
        if not res.get("filled"):
            self.log(f"[réel] {job['title'][:45]} : Polymarket NON rempli ({res.get('status')}) → rien joué, aucune perte")
            return {"result": "poly_non_rempli", "status": res.get("status")}
        self.exposure[job["match_id"]] = self.exposure.get(job["match_id"], 0.0) + plan["total"]
        wait = self.delay - (self.now() - t_send)
        if wait > 0:
            self.sleep(wait)
        odds_now, age = wait_fresh_odds(lambda: self.get_stake_odds(job["stake_id"], job["side"]), t_send, self.fresh_timeout,
                                        now=self.now, sleep=self.sleep)
        stale = odds_now is None or age is None or age > self.stale_after
        if not stale and odds_now >= job["odds_detected"] - 1e-9:
            stake_usd, needed = self._take_stake(job, res, odds_now)
            guaranteed = guaranteed_result(job, res, stake_usd, odds_now)
            self.notify(handoff_text(job, res, stake_usd, odds_now, guaranteed, needed), True)
            self.open_url(job.get("stake_url"), self._prefill(job, odds_now, stake_usd))
            self.log(f"[réel] {job['title'][:45]} : Polymarket rempli, Stake {odds_now} ≥ {job['odds_detected']} → pari Stake à placer ({stake_usd:.2f} $, pire résultat {guaranteed:+.2f} $)")
            return {"result": "handoff", "stake_usd": stake_usd, "odds_now": odds_now, "guaranteed": guaranteed}
        sell_info = self._sell_info(job, res)
        if not stale and self.on_drop == "hedge":
            stake_usd, needed = self._take_stake(job, res, odds_now)          # couverture : mise plus grosse, cote plus basse
            guaranteed = guaranteed_result(job, res, stake_usd, odds_now)
            self.notify(hedge_text(job, res, stake_usd, odds_now, guaranteed, needed, sell_info), True)
            self.open_url(job.get("stake_url"), self._prefill(job, odds_now, stake_usd))
            self.log(f"[réel] {job['title'][:45]} : Stake {odds_now} < {job['odds_detected']} → on couvre quand même ({stake_usd:.2f} $, pire résultat {guaranteed:+.2f} $)")
            return {"result": "handoff_baisse", "stake_usd": stake_usd, "odds_now": odds_now, "guaranteed": guaranteed}
        self.notify(drop_text(job, res, odds_now, sell_info), True)
        self.log(f"[réel] {job['title'][:45]} : Stake {'cote inconnue' if odds_now is None else f"{odds_now} < {job['odds_detected']}"} → alerte seulement (jambe Polymarket ouverte)")
        return {"result": "stake_baisse_alerte", "odds_now": odds_now}

    # -- outils
    @staticmethod
    def _prefill(job: dict, odds_now: float, stake_usd: float) -> dict:
        """Instruction pour le navigateur : issue à sélectionner (libellé du bouton), cote attendue et mise en $."""
        return {"outcome": job.get("stake_outcome") or job.get("stake_label"), "odds": odds_now, "amount_usd": round(stake_usd, 2)}

    def _take_stake(self, job: dict, res: dict, odds_now: float) -> tuple[float, float]:
        """Mise Stake qui égalise les gains des deux jambes (parts / cote), limitée au solde Stake ; le solde enregistré est diminué.
        Renvoie (mise possible, mise nécessaire) : si elles diffèrent, la couverture est incomplète."""
        needed = stake_usd = round(res["shares"] / odds_now, 2)
        bal = rb.stake_balance(self.stake_file) or 0.0
        if stake_usd > bal + 1e-9:
            stake_usd = bal
        rb.adjust_stake_balance(-stake_usd, f"pari Stake à placer : {job['title'][:40]}", self.stake_file)
        return stake_usd, needed

    def _sell_info(self, job: dict, res: dict) -> str:
        """Ce que rapporterait une revente de la jambe Polymarket (information seulement : rien n'est vendu)."""
        try:
            asks, bids = self.get_book(job["token_id"])
            sold, proceeds = 0.0, 0.0
            for p, s in bids:
                if sold >= res["shares"]:
                    break
                take = min(s, res["shares"] - sold)
                proceeds += take * p
                sold += take
            if sold:
                return (f"revente possible : offre d'achat {bids[0][0]}, produit ≈ {proceeds:.2f} $ pour {sold:.0f} parts "
                        f"(perte ≈ {poly_cost(job, res) * sold / res['shares'] - proceeds:.2f} $ avant frais de vente)")
        except Exception:
            pass
        return "offres d'achat illisibles"
