"""Registre des machines, EN MÉMOIRE pour commencer (perdu au redémarrage).

L'interface (ajouter, retirer, par_jeton, port_libre, ...) est celle qu'aura la version
PostgreSQL (base sir_coord) : seul ce module devra changer.

Au redémarrage, le registre est vide : le coordinateur retire alors de LiteLLM toutes ses
entrées (voir Coordinateur.purger_litellm) et les agents, qui reçoivent 401, refont /v1/join.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

# Espace de noms des machine_id (distinct de celui des modèles LiteLLM) : ne jamais changer.
NAMESPACE_MACHINES = uuid.UUID("0f6d2c1e-4b7a-4e58-a3c9-7d1e2f3a4b5c")

Etat = Literal["standby", "assigned", "active"]
# standby  : en réserve, signe de vie toutes les 60 s
# assigned : modèle et port attribués, en attente de /v1/ready (pull, préchauffage)
# active   : inscrite dans LiteLLM, reçoit des requêtes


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


class Registre:
    def __init__(self, ports: list[int]) -> None:
        self.verrou = threading.RLock()  # les routes FastAPI (def) tournent dans des threads
        self._ports = ports
        self._machines: dict[str, Machine] = {}
        self._par_hash: dict[str, str] = {}  # sha256(jeton) -> machine_id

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
