"""Décision d'admission : accepted, standby ou refused, toujours avec une raison.

Fonction pure (aucun accès réseau, registre ni horloge) : facile à tester et à justifier.
Elle sert à /v1/join et, pour une machine en réserve, au calcul de l'action `activate`.

Règles, dans l'ordre :
1. refused  : aucun modèle du catalogue ne tient dans la VRAM et la RAM de la machine ;
2. standby  : aucun besoin actif non couvert pour les modèles compatibles ;
3. standby  : plus aucun port de tunnel libre ;
4. accepted : modèle compatible où il manque le plus d'instances (à égalité, le plus gros).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .besoins import Catalogue

Verdict = Literal["accepted", "standby", "refused"]


@dataclass(frozen=True)
class Ressources:
    ram_mb: int
    vram_mb: int


@dataclass(frozen=True)
class Decision:
    decision: Verdict
    raison: str
    modele: str | None = None


def modeles_compatibles(res: Ressources, catalogue: Catalogue) -> list[str]:
    return [m for m, c in catalogue.items() if res.vram_mb >= c.vram_min_mb and res.ram_mb >= c.ram_min_mb]


def manques(requises: dict[str, int], actuelles: dict[str, int]) -> dict[str, int]:
    """{modèle: instances manquantes} pour les seuls modèles en déficit."""
    return {m: n - actuelles.get(m, 0) for m, n in requises.items() if n > actuelles.get(m, 0)}


def decider(res: Ressources, catalogue: Catalogue, requises: dict[str, int],
            actuelles: dict[str, int], port_libre: bool) -> Decision:
    compatibles = modeles_compatibles(res, catalogue)
    if not compatibles:
        plus_petit = min(catalogue.items(), key=lambda kv: (kv[1].vram_min_mb, kv[1].ram_min_mb))
        return Decision("refused",
                        f"{res.vram_mb} Mo de VRAM et {res.ram_mb} Mo de RAM : aucun modèle du catalogue "
                        f"ne tient (le plus léger, {plus_petit[0]}, demande {plus_petit[1].vram_min_mb} Mo "
                        f"de VRAM et {plus_petit[1].ram_min_mb} Mo de RAM)")

    a_couvrir = {m: n for m, n in manques(requises, actuelles).items() if m in compatibles}
    if not a_couvrir:
        return Decision("standby", "aucun besoin actif non couvert pour les modèles compatibles "
                                   f"({', '.join(compatibles)}) : machine en réserve")
    if not port_libre:
        return Decision("standby", "plus aucun port de tunnel libre : machine en réserve")

    modele = max(a_couvrir, key=lambda m: (a_couvrir[m], catalogue[m].vram_min_mb))
    return Decision("accepted", f"il manque {a_couvrir[modele]} instance(s) de {modele} "
                                f"({actuelles.get(modele, 0)}/{requises[modele]} attribuées)", modele)
