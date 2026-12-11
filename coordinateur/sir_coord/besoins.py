"""Catalogue des modèles autorisés et besoins (permanent + créneaux de TP).

Chargés depuis catalogue.yaml et besoins.yaml, validés au démarrage : une erreur de
saisie empêche le coordinateur de démarrer plutôt que de produire de mauvaises décisions.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class ModeleCatalogue(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vram_min_mb: int = Field(ge=0)
    ram_min_mb: int = Field(0, ge=0)
    etudiants_par_instance: int = Field(gt=0)


class Besoin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    modele: str
    etudiants: int = Field(gt=0)


class Creneau(Besoin):
    nom: str
    debut: AwareDatetime  # fuseau obligatoire
    fin: AwareDatetime

    @model_validator(mode="after")
    def _ordre(self) -> "Creneau":
        if self.fin <= self.debut:
            raise ValueError(f"créneau {self.nom!r} : fin avant le début")
        return self


class Besoins(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permanent: list[Besoin] = []
    creneaux: list[Creneau] = []


Catalogue = dict[str, ModeleCatalogue]


def _lire_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} : un dictionnaire YAML est attendu")
    return data


def charger_catalogue(path: Path) -> Catalogue:
    modeles = _lire_yaml(path).get("modeles") or {}
    catalogue = {str(nom): ModeleCatalogue.model_validate(v) for nom, v in modeles.items()}
    if not catalogue:
        raise ValueError(f"{path} : aucun modèle dans 'modeles'")
    return catalogue


def charger_besoins(path: Path, catalogue: Catalogue) -> Besoins:
    besoins = Besoins.model_validate(_lire_yaml(path))
    inconnus = {b.modele for b in [*besoins.permanent, *besoins.creneaux]} - catalogue.keys()
    if inconnus:
        raise ValueError(f"{path} : modèle(s) absent(s) du catalogue : {', '.join(sorted(inconnus))}")
    return besoins


def besoins_actifs(besoins: Besoins, maintenant: datetime, avance_min: int = 10) -> list[Besoin]:
    """Le besoin permanent + les créneaux actifs de (début - avance) à fin."""
    avance = timedelta(minutes=avance_min)
    return [*besoins.permanent,
            *(c for c in besoins.creneaux if c.debut - avance <= maintenant < c.fin)]


def instances_requises(besoins: Besoins, catalogue: Catalogue, maintenant: datetime,
                       avance_min: int = 10) -> dict[str, int]:
    """{modèle: instances} = arrondi_sup(étudiants cumulés / étudiants_par_instance)."""
    etudiants: dict[str, int] = {}
    for b in besoins_actifs(besoins, maintenant, avance_min):
        etudiants[b.modele] = etudiants.get(b.modele, 0) + b.etudiants
    return {m: math.ceil(n / catalogue[m].etudiants_par_instance) for m, n in etudiants.items()}
