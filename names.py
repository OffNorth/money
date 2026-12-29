"""Rapprochement des noms d'équipes / joueurs entre plateformes (copie indépendante, version prématch :
garde-fous contre les faux appariements, car un faux match = un faux surebet)."""
import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache

STOP = {"fc", "afc", "cf", "sc", "ac", "as", "club", "the", "de", "fk", "sk", "cd", "ud", "if", "bk", "cs"}
# Marqueurs de catégorie : doivent être identiques des deux côtés (Real Madrid != Real Madrid Castilla / U21 / féminin)
CATEGORY = {"w", "women", "womens", "feminin", "u16", "u17", "u18", "u19", "u20", "u21", "u23",
            "ii", "iii", "b", "reserves", "res", "youth", "academy", "castilla", "jong", "ifk"}


_ALIASES: dict[str, str] = {}      # nom normalisé -> nom normalisé canonique (rempli depuis aliases.json)


def _raw_norm(s: str) -> str:
    if "," in s:   # Stake écrit "Nom, Prénom"
        last, first = s.split(",", 1)
        s = f"{first.strip()} {last.strip()}"
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return " ".join(t for t in s.split() if t not in STOP)


def set_aliases(pairs: dict[str, str]):
    """pairs = {"nom côté Stake": "nom côté Polymarket"} : les deux deviennent un seul nom pour le rapprochement."""
    _ALIASES.clear()
    for a, b in pairs.items():
        if not a.startswith("_"):                  # clés "_exemple" = commentaires
            _ALIASES[_raw_norm(a)] = _raw_norm(b)
    norm.cache_clear()
    sim.cache_clear()


@lru_cache(maxsize=None)
def norm(s: str) -> str:
    n = _raw_norm(s)
    return _ALIASES.get(n, n)


def category(s: str) -> frozenset:
    return frozenset(t for t in norm(s).split() if t in CATEGORY)


@lru_cache(maxsize=None)
def sim(a: str, b: str) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0.0
    if category(a) != category(b):
        return 0.0
    if na == nb:
        return 1.0
    score = SequenceMatcher(None, na, nb).ratio()
    ta, tb = na.split(), nb.split()
    # joueurs : "A. Mayo" vs "Aidan Mayo" -> même nom de famille + initiale compatible
    if len(ta) >= 2 and len(tb) >= 2 and ta[-1] == tb[-1] and ta[0][0] == tb[0][0]:
        score = max(score, 0.95)
    # basket US : "SFA Lumberjacks" vs "Stephen F. Austin Lumberjacks"
    for short, long_ in ((ta, tb), (tb, ta)):
        if len(short) == 2 and len(long_) >= 3 and short[1] == long_[-1] and short[0] == "".join(t[0] for t in long_[:-1]):
            score = max(score, 0.92)
    # "Bayern" vs "Bayern Munchen" : l'un contenu dans l'autre (catégories déjà vérifiées identiques)
    if na in nb or nb in na:
        score = max(score, 0.88)
    return score


def match_pair(poly_names: list[str], home: str, away: str, thr: float = 0.85):
    """Renvoie ({'home': nom_poly, 'away': nom_poly}, qualité) ou None. Teste les deux orientations."""
    a, b = poly_names
    direct = min(sim(a, home), sim(b, away))
    swap = min(sim(a, away), sim(b, home))
    q = max(direct, swap)
    if q < thr:
        return None
    return ({"home": a, "away": b} if direct >= swap else {"home": b, "away": a}), q
