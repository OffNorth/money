"""Récepteur local des cotes Stake PREMATCH. Le userscript (stake_prematch.user.js) POSTe ce que lit TON navigateur.
Port 8766 (différent du bot live, qui garde 8765). Écoute uniquement sur 127.0.0.1.
Protection : n'importe quel site ouvert dans ton navigateur peut tenter d'écrire à 127.0.0.1. On exige donc l'en-tête X-Polystake, qu'une page
web ne peut pas envoyer sans autorisation CORS (que l'on ne donne jamais) ; le userscript (GM_xmlhttpRequest) n'est pas soumis à cette règle.
Les cotes plus vieilles que max_age secondes sont ignorées."""
from __future__ import annotations
import datetime as dt
import json
import threading
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class StakeMatch:
    id: str
    sport: str
    tournament: str
    home: str
    away: str
    start: dt.datetime | None
    odds: dict          # {"home": x, "away": y, ["draw": z]}
    ts: float = 0.0     # instant de réception (time.time()) -> âge des cotes
    outcome_ids: dict = field(default_factory=dict)   # {"home": id, "away": id, ["draw": id]} : identifiants d'issue Stake (pour parier)
    url: str = ""       # adresse de la page du match sur stake.bet (vide si Stake ne l'a pas donnée)
    outcome_names: dict = field(default_factory=dict)  # {"home": libellé du bouton, ...} : sert à retrouver le bouton de l'issue sur la page


def _parse_iso(s):
    """Date de début d'un match Stake -> datetime UTC, ou None. Formats rencontrés / prévus :
    « Sun, 13 Dec 2026 03:00:00 GMT » (format actuel de Stake), ISO 8601 (« 2026-12-13T03:00:00Z »), epoch en s ou ms.
    Une date sans fuseau est considérée comme UTC."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)) or (isinstance(s, str) and s.strip().replace(".", "", 1).isdigit()):
        try:
            v = float(s)
            return dt.datetime.fromtimestamp(v / 1000 if v > 1e11 else v, dt.timezone.utc)
        except Exception:
            return None
    s = str(s).strip()
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        try:
            d = parsedate_to_datetime(s)
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


class StakeFeed:
    def __init__(self, port: int = 8766, max_age: float = 20.0, serve: bool = True):
        self.max_age = max_age
        self.hot_sports: set[str] = set()      # sports ayant des matchs appariés : le navigateur les relit à chaque tour
        self.cycle_ms: float | None = None     # durée du dernier tour complet côté navigateur
        self.gap_ms: float | None = None       # écart réel entre deux relectures côté navigateur (>> 6 s = onglet ralenti)
        self.data: dict[str, tuple[float, StakeMatch]] = {}
        self.lock = threading.Lock()
        self.last_post = 0.0
        self.refused = 0                       # requêtes refusées (userscript trop ancien, ou site qui essaie d'écrire)
        self.open_queue: list[str] = []        # adresses de matchs que le navigateur doit ouvrir (une seule fois chacune)
        self.open_prefill: dict[str, dict] = {}  # adresse -> instruction de pré-remplissage du ticket (issue, cote, mise)
        feed = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _allowed(self) -> bool:
                origin = self.headers.get("Origin") or ""
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                return (self.headers.get("X-Polystake") == "1" and host in ("127.0.0.1", "localhost")      # Host : contre le DNS rebinding
                        and (not origin.startswith("http") or origin == "https://stake.bet"))

            def _refuse(self):
                feed.refused += 1
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_OPTIONS = _refuse                   # aucune autorisation CORS : le navigateur bloque alors les pages web

            def do_POST(self):
                if not self._allowed():
                    self._refuse()
                    return
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    if n > 20_000_000:
                        raise ValueError("trop gros")
                    feed.ingest(json.loads(self.rfile.read(n)))
                    urls, prefill = feed.take_open()
                    body = json.dumps({"sports": sorted(feed.hot_sports), "open": urls, "prefill": prefill}).encode()   # sports + pages à ouvrir + ticket
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                except Exception:
                    body = b""
                    self.send_response(400)
                self.end_headers()
                if body:
                    self.wfile.write(body)

        self.server = None
        if serve:
            self.server = ThreadingHTTPServer(("127.0.0.1", port), H)
            threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ingest(self, payload: dict):
        now = time.time()
        # l'âge compte depuis le DÉBUT de la lecture dans le navigateur (age_ms), pas depuis la réception
        age = payload.get("age_ms")
        read = now - min(max(float(age), 0.0), 60_000.0) / 1000 if isinstance(age, (int, float)) else now
        with self.lock:
            self.last_post = now
            if isinstance(payload.get("cycle_ms"), (int, float)):
                self.cycle_ms = float(payload["cycle_ms"])
            if isinstance(payload.get("gap_ms"), (int, float)):
                self.gap_ms = float(payload["gap_ms"])
            for m in payload.get("matches", []):
                odds = {k: float(v) for k, v in m["odds"].items() if k in ("home", "draw", "away") and float(v) > 1}
                if "home" in odds and "away" in odds:
                    self.data[m["id"]] = (read, StakeMatch(m["id"], m["sport"], m.get("tournament", ""),
                                                          m["home"], m["away"], _parse_iso(m.get("start")), odds, read,
                                                          {k: str(v) for k, v in (m.get("outcome_ids") or {}).items() if k in odds},
                                                          m.get("url") or "",
                                                          {k: str(v) for k, v in (m.get("outcome_names") or {}).items() if k in odds}))

    def queue_open(self, url: str, prefill: dict | None = None) -> None:
        """Demande au navigateur d'ouvrir cette page (adresses https://stake.bet/ seulement ; pas de doublon en attente),
        avec, si fourni, l'instruction de pré-remplissage : {"outcome": libellé de l'issue, "odds": cote attendue, "amount_usd": mise}."""
        if isinstance(url, str) and url.startswith("https://stake.bet/"):
            with self.lock:
                if url not in self.open_queue:
                    self.open_queue.append(url)
                if prefill:
                    self.open_prefill[url] = prefill

    def take_open(self) -> tuple[list[str], dict]:
        with self.lock:
            q, pf = self.open_queue, self.open_prefill
            self.open_queue, self.open_prefill = [], {}
        return q, {u: pf[u] for u in q if u in pf}

    def pop_open(self) -> list[str]:
        return self.take_open()[0]

    def fetch(self) -> list[StakeMatch]:
        now = time.time()
        with self.lock:
            self.data = {k: v for k, v in self.data.items() if now - v[0] <= self.max_age}
            return [m for _, m in self.data.values()]
