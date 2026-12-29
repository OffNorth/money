"""Journal : chaque ligne affichée dans PowerShell est aussi envoyée sur le webhook de logs Discord (« logs »).
Deux salons différents quand `live_url` existe :
  - « logs » (`url`) : tout SAUF l'argent réel -> appariements, délais, surebets + le PAPIER (bankroll fictive, séquences simulées, mises fictives) ;
  - « argent réel » (`live_url`) : tout SAUF le papier -> appariements, délais, surebets + l'ARGENT RÉEL (ordres, bankroll réelle).
Sans `live_url`, « logs » reçoit tout.
Les lignes sont regroupées (un message toutes les `flush_every` secondes, 1900 caractères max) pour respecter la
limite de débit des webhooks. L'envoi se fait en arrière-plan : il ne ralentit jamais le scanner."""
from __future__ import annotations
import threading
import time

import notify

# lignes du PAPIER (bankroll fictive, séquences simulées, mises fictives) : jamais envoyées dans le salon « argent réel »
# lignes de l'ARGENT RÉEL : si un salon « argent réel » existe, elles n'apparaissent QUE là (pas dans « logs », qui reste le salon du papier)
REAL_MARKERS = ("[réel]", "MODE RÉEL", "bankroll réelle", "argent réel", "Compte portefeuille")
PAPER_MARKERS = ("[multi]", "investis (libre", "[sim", "séquence +", "-> mise", "RE-ENTRÉE", "pas de mise", "match fini", "Injection de", "Bankroll remise")


class Logger:
    def __init__(self, url: str | None = None, send=notify.post, flush_every: float = 5.0, max_queue: int = 500,
                 live_url: str | None = None):
        self.url, self.send, self.flush_every, self.max_queue = url, send, flush_every, max_queue
        self.live_url = live_url
        self.q: list[str] = []
        self.lq: list[str] = []                # même contenu, pour le salon « argent réel »
        self.dropped = 0
        self.ldropped = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = None
        if url or live_url:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def log(self, *args):
        text = " ".join(str(a) for a in args)
        print(text, flush=True)
        if not self.url and not self.live_url:
            return
        with self.lock:
            for line in text.splitlines() or [""]:
                if self.url and not (self.live_url and any(m in line for m in REAL_MARKERS)):
                    if len(self.q) >= self.max_queue:
                        self.q.pop(0)
                        self.dropped += 1
                    self.q.append(line)
                if self.live_url and not any(m in line for m in PAPER_MARKERS):
                    if len(self.lq) >= self.max_queue:
                        self.lq.pop(0)
                        self.ldropped += 1
                    self.lq.append(line)

    @staticmethod
    def _pack(lines: list[str], dropped: int) -> list[str]:
        if dropped:
            lines.insert(0, f"(… {dropped} lignes omises, trop de messages d'un coup)")
        out, cur = [], ""
        for line in lines:
            line = line[:1800]
            if len(cur) + len(line) + 1 > 1800:
                out.append(cur)
                cur = ""
            cur += line + "\n"
        if cur.strip():
            out.append(cur)
        return out

    def _chunks(self) -> list[str]:
        with self.lock:
            lines, self.q = self.q, []
            dropped, self.dropped = self.dropped, 0
        return self._pack(lines, dropped)

    def _live_chunks(self) -> list[str]:
        with self.lock:
            lines, self.lq = self.lq, []
            dropped, self.ldropped = self.ldropped, 0
        return self._pack(lines, dropped)

    def _send_all(self, url: str, chunks: list[str], name: str):
        for chunk in chunks:
            code = self.send(url, "```\n" + chunk.rstrip("\n") + "\n```")
            if code not in (200, 204):
                print(f"  [discord {name}] envoi échoué (code {code})", flush=True)
            time.sleep(0.5)

    def flush(self):
        if self.url:
            self._send_all(self.url, self._chunks(), "logs")
        if self.live_url:
            self._send_all(self.live_url, self._live_chunks(), "logs réel")

    def _run(self):
        while not self.stop.wait(self.flush_every):
            self.flush()

    def close(self):
        self.stop.set()
        if self.url or self.live_url:
            self.flush()


LOGGER = Logger()          # sans webhook tant que main() ne l'a pas configuré


def configure(url: str | None, **kw) -> Logger:
    global LOGGER
    LOGGER = Logger(url, **kw)
    return LOGGER


def log(*args):
    LOGGER.log(*args)
