"""Maths du surebet (copie indépendante, ce bot ne dépend d'aucun autre dossier).
On couvre tous les résultats possibles avec des paris dont la somme des 1/cote < 1."""
from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class Leg:
    platform: str            # "polymarket" | "stake"
    label: str               # texte lisible : "Bayern (No)", "Stake Mayo"
    covers: frozenset        # résultats couverts si ce pari gagne
    odds: float              # cote décimale EFFECTIVE (frais inclus)
    avail: float = float("inf")   # mise max ($) disponible à ce prix
    ref: dict = field(default_factory=dict)


def poly_effective_odds(price: float, fee_rate: float, exponent: float = 1.0) -> float:
    """Taker fee Polymarket par share = rate * (p*(1-p))**exponent ; la share paie 1 si gagnante."""
    return 1.0 / (price + fee_rate * (price * (1 - price)) ** exponent)


def set_partitions(items: list):
    if not items:
        yield []
        return
    first, rest = items[0], items[1:]
    for part in set_partitions(rest):
        yield [[first]] + part
        for i in range(len(part)):
            yield part[:i] + [[first] + part[i]] + part[i + 1:]


@dataclass
class Opportunity:
    margin: float            # gain garanti / mise totale (0.02 = +2 %)
    legs: list[Leg]
    fractions: list[float]   # part de la mise totale sur chaque leg
    max_stake: float         # mise totale max vu la profondeur dispo

    @property
    def is_cross(self) -> bool:
        return len({l.platform for l in self.legs}) > 1


def best_cover(omega: set, legs: list[Leg], max_legs: int | None = None, cross_only: bool = True) -> Opportunity | None:
    """Meilleure partition de omega couverte par nos legs (marge max, peut être négative).
    cross_only : ignore les couvertures 100 % Polymarket ou 100 % Stake (inutiles ici)."""
    best: Opportunity | None = None
    by_cover: dict[tuple, Leg] = {}
    for l in legs:                       # meilleur leg par (couverture, plateforme)
        k = (l.covers, l.platform)
        cur = by_cover.get(k)
        if cur is None or l.odds > cur.odds:
            by_cover[k] = l
    platforms = {l.platform for l in legs}
    for part in set_partitions(sorted(omega)):
        if max_legs and len(part) > max_legs:
            continue
        options = []
        for block in part:
            opts = [by_cover[(frozenset(block), p)] for p in platforms if (frozenset(block), p) in by_cover]
            if not opts:
                break
            options.append(opts)
        else:
            # toutes les combinaisons de plateformes (2 blocs max en pratique -> petit)
            combos = [[]]
            for opts in options:
                combos = [c + [o] for c in combos for o in opts]
            for chosen in combos:
                if cross_only and len({l.platform for l in chosen}) < 2:
                    continue
                s = sum(1 / l.odds for l in chosen)
                fr = [(1 / l.odds) / s for l in chosen]
                opp = Opportunity(1 / s - 1, chosen, fr, min(l.avail / f for l, f in zip(chosen, fr)))
                if best is None or opp.margin > best.margin:
                    best = opp
    return best
