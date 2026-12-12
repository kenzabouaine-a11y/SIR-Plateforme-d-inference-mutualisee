"""Registre des machines, conservé dans PostgreSQL (base sir_coord, séparée de celle de LiteLLM).

La mémoire est la copie de travail, la base la copie durable. Toute modification d'une Machine
se fait sous `registre.verrou` : à la sortie du verrou, ce qui a changé est écrit en une seule
transaction. Un join ou un activate n'est donc jamais enregistré à moitié.

Au démarrage, les machines connues sont rechargées avec leur jeton (haché), leur port et leur état.
Si la base tombe en panne ensuite, le coordinateur continue en mémoire et rattrape le retard à la
première écriture réussie. Un seul coordinateur à la fois par base.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal

from sqlalchemy import (CheckConstraint, Column, DateTime, Integer, MetaData, String, Table, create_engine, delete,
                        insert, select)
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger("sir_coord")

# Espace de noms des machine_id (distinct de celui des modèles LiteLLM) : ne jamais changer.
NAMESPACE_MACHINES = uuid.UUID("0f6d2c1e-4b7a-4e58-a3c9-7d1e2f3a4b5c")

Etat = Literal["standby", "assigned", "active"]
# standby  : en réserve, signe de vie toutes les 60 s
# assigned : modèle et port attribués, en attente de /v1/ready (pull, préchauffage)
# active   : inscrite dans LiteLLM, reçoit des requêtes

METADATA = MetaData()
# Mêmes noms de colonnes que les champs de Machine.
MACHINES = Table(
    "machines", METADATA,
    Column("machine_id", String, primary_key=True),
    Column("hardware_id", String, nullable=False, unique=True),
    Column("hostname", String, nullable=False),
    Column("ram_mb", Integer, nullable=False),
    Column("vram_mb", Integer, nullable=False),
    Column("etat", String, nullable=False),
    Column("intervalle_s", Integer, nullable=False),
    Column("dernier_signe", DateTime(timezone=True), nullable=False),
    Column("modele", String),
    Column("tunnel_port", Integer, unique=True),
    Column("litellm_id", String),
    Column("jeton_hash", String(64), nullable=False, unique=True),  # sha256, jamais le jeton
    CheckConstraint("etat IN ('standby', 'assigned', 'active')", name="machines_etat_valide"),
)


class RegistreIndisponible(Exception):
    """Base inaccessible ou inutilisable au démarrage."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def machine_id_pour(hardware_id: str) -> str:
    """Même hardware_id -> même machine_id, même après un redémarrage du coordinateur."""
    return str(uuid.uuid5(NAMESPACE_MACHINES, hardware_id))


def hacher(jeton: str) -> str:
    return hashlib.sha256(jeton.encode()).hexdigest()


@dataclass
class Machine:
    machine_id: str
    hardware_id: str
    hostname: str
    ram_mb: int
    vram_mb: int
    etat: Etat
    intervalle_s: int
    dernier_signe: datetime
    modele: str | None = None
    tunnel_port: int | None = None
    litellm_id: str | None = None          # entrée LiteLLM, si la machine y est inscrite
    jeton_hash: str = field(default="", repr=False)

    def perdue(self, maintenant: datetime, manques: int) -> bool:
        return maintenant - self.dernier_signe > timedelta(seconds=manques * self.intervalle_s)


class _Verrou:
    """RLock qui appelle `a_la_sortie` juste avant d'être vraiment libéré (sortie du `with` extérieur)."""

    def __init__(self, a_la_sortie: Callable[[], None]) -> None:
        self._rlock = threading.RLock()
        self._niveau = 0
        self._a_la_sortie = a_la_sortie

    def __enter__(self) -> None:
        self._rlock.acquire()
        self._niveau += 1

    def __exit__(self, *exc) -> None:
        try:
            if self._niveau == 1:
                self._a_la_sortie()
        finally:
            self._niveau -= 1
            self._rlock.release()


class Registre:
    def __init__(self, ports: list[int], database_url: str, horloge: Callable[[], datetime] = utc_now) -> None:
        self.verrou = _Verrou(self._sauver)  # les routes FastAPI (def) tournent dans des threads
        self._ports = ports
        self._machines: dict[str, Machine] = {}
        self._par_hash: dict[str, str] = {}  # sha256(jeton) -> machine_id
        self._enregistrees: dict[str, dict] = {}  # lignes telles qu'elles sont dans la base
        self._base_en_panne = False
        self._charger(database_url, horloge)

    # --- base de données -------------------------------------------------------

    def _charger(self, database_url: str, horloge: Callable[[], datetime]) -> None:
        """Crée la table si besoin, puis recharge les machines connues."""
        options = {"connect_timeout": 3} if database_url.startswith("postgresql") else {}
        try:
            self._moteur = create_engine(database_url, connect_args=options, pool_pre_ping=True, hide_parameters=True)
            METADATA.create_all(self._moteur)
            with self._moteur.connect() as cx:
                lignes = [dict(ligne) for ligne in cx.execute(select(MACHINES)).mappings()]
        except SQLAlchemyError as exc:
            raise RegistreIndisponible(str(getattr(exc, "orig", None) or exc).strip()) from exc

        maintenant = horloge()
        for ligne in lignes:
            self._enregistrees[ligne["machine_id"]] = ligne
            # Les agents n'ont pas pu donner signe de vie pendant l'arrêt du coordinateur : le délai
            # repart de zéro, sinon toutes les machines seraient aussitôt déclarées perdues.
            machine = Machine(**{**ligne, "dernier_signe": maintenant})
            self._machines[machine.machine_id] = machine
            self._par_hash[machine.jeton_hash] = machine.machine_id
        log.info("Registre : %d machine(s) retrouvée(s) dans la base", len(lignes))

    def _sauver(self) -> None:
        """Écrit les différences entre la mémoire et la base. Appelé en sortie de verrou."""
        actuelles = {mid: asdict(m) for mid, m in self._machines.items()}
        modifiees = [ligne for mid, ligne in actuelles.items() if ligne != self._enregistrees.get(mid)]
        a_effacer = [mid for mid, ligne in self._enregistrees.items() if actuelles.get(mid) != ligne]
        if not modifiees and not a_effacer:
            return
        try:
            with self._moteur.begin() as cx:
                # Effacer puis réinsérer : un port passé d'une machine à une autre ne viole jamais l'unicité.
                if a_effacer:
                    cx.execute(delete(MACHINES).where(MACHINES.c.machine_id.in_(a_effacer)))
                if modifiees:
                    cx.execute(insert(MACHINES), modifiees)
        except SQLAlchemyError as exc:
            if not self._base_en_panne:
                log.error("Base du registre en panne, le coordinateur continue en mémoire : %s",
                          str(getattr(exc, "orig", None) or exc).strip())
            self._base_en_panne = True
            return  # _enregistrees inchangé : tout sera réécrit au prochain passage
        self._enregistrees = actuelles
        if self._base_en_panne:
            self._base_en_panne = False
            log.info("Base du registre de nouveau disponible, retard rattrapé")

    def fermer(self) -> None:
        self._moteur.dispose()

    # --- machines --------------------------------------------------------------

    def ajouter(self, machine: Machine) -> str:
        """Enregistre la machine avec un nouveau jeton, renvoyé en clair une seule fois."""
        with self.verrou:
            jeton = secrets.token_urlsafe(32)
            machine.jeton_hash = hacher(jeton)
            self._machines[machine.machine_id] = machine
            self._par_hash[machine.jeton_hash] = machine.machine_id
            return jeton

    def retirer(self, machine_id: str) -> Machine | None:
        """Retire la machine ; son jeton et son port redeviennent invalides / libres."""
        with self.verrou:
            machine = self._machines.pop(machine_id, None)
            if machine:
                self._par_hash.pop(machine.jeton_hash, None)
            return machine

    def get(self, machine_id: str) -> Machine | None:
        return self._machines.get(machine_id)

    def par_jeton(self, jeton: str) -> Machine | None:
        with self.verrou:
            machine_id = self._par_hash.get(hacher(jeton))
            return self._machines.get(machine_id) if machine_id else None

    def machines(self) -> list[Machine]:
        with self.verrou:
            return list(self._machines.values())

    def port_libre(self, prefere: int | None = None) -> int | None:
        """Port de tunnel inutilisé ; `prefere` (l'ancien port de la machine) s'il est libre."""
        with self.verrou:
            pris = {m.tunnel_port for m in self._machines.values() if m.tunnel_port is not None}
            if prefere in self._ports and prefere not in pris:
                return prefere
            return next((p for p in self._ports if p not in pris), None)

    def instances_actuelles(self) -> dict[str, int]:
        """{modèle: machines attribuées ou actives}."""
        with self.verrou:
            compte: dict[str, int] = {}
            for m in self._machines.values():
                if m.etat in ("assigned", "active") and m.modele:
                    compte[m.modele] = compte.get(m.modele, 0) + 1
            return compte
