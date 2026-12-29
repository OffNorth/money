"""Notification Discord (webhook) du bot prématch. L'URL du webhook est un secret : fichier discord_webhook.txt
à côté de ce script (ou variable DISCORD_WEBHOOK). Ne jamais l'afficher ni la partager."""
from __future__ import annotations
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

PREFIX = "https://discord.com/api/webhooks/"


def load_webhook(filename: str = "discord_webhook.txt", env: str = "DISCORD_WEBHOOK") -> str | None:
    url = os.environ.get(env, "").strip()
    if not url:
        f = Path(__file__).parent / filename
        url = f.read_text(encoding="utf-8").strip() if f.exists() else ""
    return url if url.startswith(PREFIX) else None


def post(url: str, text: str, ping: bool = False) -> int:
    """Envoie un message (ping=True : @everyone). Renvoie le code HTTP (204/200 = ok), -1 si erreur réseau.
    Un seul réessai si limite de débit."""
    body = json.dumps({"content": ("@everyone " if ping else "") + text[:1880],
                       "allowed_mentions": {"parse": ["everyone"] if ping else []}}).encode()
    for attempt in (1, 2):
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", "User-Agent": "DiscordBot (surebet-prematch, 1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 1:
                time.sleep(2)
                continue
            return e.code
        except Exception:
            return -1
    return -1
