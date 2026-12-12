"""Logique du coordinateur, indépendante de FastAPI (testable sans serveur HTTP).

Règle de concurrence : le registre est modifié sous son verrou, mais aucun appel réseau
(LiteLLM, test d'Ollama) n'est fait en tenant le verrou ; après un appel réseau, on vérifie
que la machine n'a pas changé d'état entre-temps.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timezone
from typing import Callable

from .besoins import Besoins, Catalogue, charger_besoins, charger_catalogue, instances_requises
from .config import Settings
from .decision import Ressources, decider
from .litellm import ClientLiteLLM, build_entry
from .registre import Machine, Registre, machine_id_pour
from .reseau import ApiError
from .schemas import (Assignment, HeartbeatRequest, HeartbeatResponse, JoinRequest, JoinResponse,
                      LeaveResponse, ReadyRequest, ReadyResponse)
from .sonde import tester_ollama

log = logging.getLogger("sir_coord")


class ErreurApi(Exception):
    """Erreur renvoyée à l'agent sous la forme {"error": {"code", "message"}}."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Coordinateur:
    def __init__(self, settings: Settings, catalogue: Catalogue, besoins: Besoins, litellm: ClientLiteLLM,
                 sonde: Callable[[int, str, float], tuple[bool, str]] = tester_ollama,
                 horloge: Callable[[], datetime] = utc_now) -> None:
        self.settings = settings
        self.catalogue = catalogue
        self.besoins = besoins
        self.litellm = litellm
        self.sonde = sonde
        self.horloge = horloge
        self.registre = Registre(settings.ports(), settings.database_url.get_secret_value(), horloge)
        self._inscriptions_en_cours: set[str] = set()  # ids LiteLLM en cours de création (/v1/ready)

    @classmethod
    def depuis_settings(cls, settings: Settings) -> "Coordinateur":
        catalogue = charger_catalogue(settings.catalogue_path)
        return cls(settings, catalogue, charger_besoins(settings.besoins_path, catalogue),
                   ClientLiteLLM(settings.litellm_url, settings.master_key.get_secret_value(),
                                 settings.litellm_timeout_s))

    # --- outils ----------------------------------------------------------------

    def requises(self) -> dict[str, int]:
        return instances_requises(self.besoins, self.catalogue, self.horloge(), self.settings.activation_lead_min)

    def api_base(self, port: int) -> str:
        return f"http://{self.settings.tunnel_host}:{port}"

    def verifier_enrolement(self, jeton: str) -> None:
        attendu = self.settings.enroll_token.get_secret_value()
        if not secrets.compare_digest(jeton.encode(), attendu.encode()):
            raise ErreurApi(401, "invalid_token", "jeton d'enrôlement invalide")

    def authentifier(self, jeton: str) -> Machine:
        """Jeton machine -> machine. 401 si inconnu : l'agent doit refaire /v1/join."""
        machine = self.registre.par_jeton(jeton)
        if machine is None:
            raise ErreurApi(401, "invalid_token", "jeton machine inconnu ou expiré : refaire /v1/join")
        return machine

    def _retirer_de_litellm(self, dep_id: str, quoi: str) -> None:
        try:
            self.litellm.delete(dep_id)
            log.info("Retiré de LiteLLM : %s (id %s)", quoi, dep_id[:8])
        except ApiError as exc:
            log.warning("Retrait LiteLLM de %s échoué, nouvel essai à la prochaine réconciliation : %s", quoi, exc)

    # --- /v1/join --------------------------------------------------------------

    def join(self, req: JoinRequest) -> JoinResponse:
        mid = machine_id_pour(req.hardware_id)
        with self.registre.verrou:
            ancienne = self.registre.retirer(mid)  # même hardware_id : même machine_id, nouveau jeton
            port = self.registre.port_libre(prefere=ancienne.tunnel_port if ancienne else None)
            d = decider(Ressources(req.ram_mb, req.vram_mb), self.catalogue, self.requises(),
                        self.registre.instances_actuelles(), port_libre=port is not None)
            if d.decision == "refused":
                reponse = JoinResponse(decision="refused", reason=d.raison, machine_id=mid)
            else:
                accepted = d.decision == "accepted"
                machine = Machine(
                    machine_id=mid, hardware_id=req.hardware_id, hostname=req.hostname,
                    ram_mb=req.ram_mb, vram_mb=req.vram_mb,
                    etat="assigned" if accepted else "standby",
                    intervalle_s=self.settings.heartbeat_active_s if accepted else self.settings.heartbeat_standby_s,
                    dernier_signe=self.horloge(),
                    modele=d.modele if accepted else None,
                    tunnel_port=port if accepted else None)
                jeton = self.registre.ajouter(machine)
                reponse = JoinResponse(decision=d.decision, reason=d.raison, machine_id=mid, machine_token=jeton,
                                       tunnel_port=machine.tunnel_port,
                                       assignment=Assignment(model=d.modele) if accepted else None,
                                       heartbeat_interval_s=machine.intervalle_s)
        log.info("join %s (%s, VRAM %d Mo, RAM %d Mo) -> %s : %s",
                 req.hostname or mid[:8], mid[:8], req.vram_mb, req.ram_mb, d.decision, d.raison)
        if ancienne and ancienne.litellm_id:
            self._retirer_de_litellm(ancienne.litellm_id, f"{ancienne.modele} sur {mid[:8]} (nouveau join)")
        return reponse

    # --- /v1/ready -------------------------------------------------------------

    def ready(self, machine: Machine, req: ReadyRequest) -> ReadyResponse:
        with self.registre.verrou:
            machine.dernier_signe = self.horloge()
            if machine.etat == "standby":
                raise ErreurApi(409, "not_assigned", "aucun modèle attribué à cette machine (en réserve)")
            if (req.model, req.tunnel_port) != (machine.modele, machine.tunnel_port):
                raise ErreurApi(409, "assignment_mismatch",
                                f"attribution attendue : {machine.modele} sur le port {machine.tunnel_port}")
            if machine.etat == "active":
                return ReadyResponse(status="registered", reason="déjà inscrite dans LiteLLM")
            modele, port = machine.modele, machine.tunnel_port

        ok, raison = self.sonde(port, modele, self.settings.ready_timeout_s)  # jusqu'à 30 s, hors verrou
        if not ok:
            log.warning("ready %s : test échoué : %s", machine.machine_id[:8], raison)
            return ReadyResponse(status="test_failed", reason=raison)

        entry = build_entry(modele, self.api_base(port), machine.machine_id)
        dep_id = entry["model_info"]["id"]
        with self.registre.verrou:
            if not self._toujours_attribuee(machine, modele, port):
                raise ErreurApi(409, "assignment_changed", "attribution modifiée pendant le test : suivre le heartbeat")
            self._inscriptions_en_cours.add(dep_id)
        try:
            self.litellm.delete(dep_id)  # idempotent : une entrée restée d'avant ne crée pas de doublon
            self.litellm.create(entry)
        except ApiError as exc:
            with self.registre.verrou:
                self._inscriptions_en_cours.discard(dep_id)
            log.error("ready %s : inscription LiteLLM échouée : %s", machine.machine_id[:8], exc)
            raise ErreurApi(502, "litellm_unavailable",
                            "inscription dans LiteLLM impossible, réessayer /v1/ready") from exc
        with self.registre.verrou:
            self._inscriptions_en_cours.discard(dep_id)
            inscrite = self._toujours_attribuee(machine, modele, port)
            if inscrite:
                machine.etat, machine.litellm_id = "active", dep_id
        if not inscrite:  # partie (leave, perte, release) pendant l'inscription : pas d'entrée orpheline
            self._retirer_de_litellm(dep_id, f"{modele} sur {machine.machine_id[:8]} (attribution changée)")
            raise ErreurApi(409, "assignment_changed", "attribution modifiée pendant l'inscription")
        log.info("ready %s : %s inscrit dans LiteLLM (%s)", machine.machine_id[:8], modele, self.api_base(port))
        return ReadyResponse(status="registered", reason=raison)

    def _toujours_attribuee(self, machine: Machine, modele: str, port: int) -> bool:
        return (self.registre.get(machine.machine_id) is machine and machine.etat == "assigned"
                and machine.modele == modele and machine.tunnel_port == port)

    # --- /v1/heartbeat ---------------------------------------------------------

    def heartbeat(self, machine: Machine, req: HeartbeatRequest) -> HeartbeatResponse:
        a_retirer = None
        with self.registre.verrou:
            machine.dernier_signe = self.horloge()
            requises, actuelles = self.requises(), self.registre.instances_actuelles()

            if machine.etat == "standby":
                port = self.registre.port_libre()
                d = decider(Ressources(machine.ram_mb, machine.vram_mb), self.catalogue, requises, actuelles,
                            port_libre=port is not None)
                if d.decision != "accepted":
                    return HeartbeatResponse(action="none", heartbeat_interval_s=machine.intervalle_s)
                machine.etat, machine.modele, machine.tunnel_port = "assigned", d.modele, port
                machine.intervalle_s = self.settings.heartbeat_active_s
                log.info("activate %s : %s", machine.machine_id[:8], d.raison)
                return HeartbeatResponse(action="activate", model=d.modele, tunnel_port=port,
                                         heartbeat_interval_s=machine.intervalle_s, reason=d.raison)

            modele = machine.modele
            if actuelles.get(modele, 0) <= requises.get(modele, 0):
                return HeartbeatResponse(action="none", heartbeat_interval_s=machine.intervalle_s)
            # Surplus : cette machine repasse en réserve (une seule à la fois, le compte est mis à jour aussitôt).
            raison = f"besoin couvert pour {modele} ({actuelles[modele]}/{requises.get(modele, 0)} instances)"
            a_retirer = machine.litellm_id
            machine.etat, machine.modele, machine.tunnel_port, machine.litellm_id = "standby", None, None, None
            machine.intervalle_s = self.settings.heartbeat_standby_s
        log.info("release %s : %s", machine.machine_id[:8], raison)
        if a_retirer:  # retiré de LiteLLM AVANT que l'agent n'arrête de servir le modèle
            self._retirer_de_litellm(a_retirer, f"{modele} sur {machine.machine_id[:8]} (release)")
        return HeartbeatResponse(action="release", heartbeat_interval_s=machine.intervalle_s, reason=raison)

    # --- /v1/leave -------------------------------------------------------------

    def leave(self, machine: Machine) -> LeaveResponse:
        self.registre.retirer(machine.machine_id)
        log.info("leave %s", machine.machine_id[:8])
        if machine.litellm_id:
            self._retirer_de_litellm(machine.litellm_id, f"{machine.modele} sur {machine.machine_id[:8]} (leave)")
        return LeaveResponse()

    # --- surveillance (thread de fond) -----------------------------------------

    def verifier_signes_de_vie(self) -> list[Machine]:
        """3 signes de vie manqués = machine perdue : retirée du registre et de LiteLLM."""
        maintenant = self.horloge()
        with self.registre.verrou:
            perdues = [m for m in self.registre.machines() if m.perdue(maintenant, self.settings.missed_heartbeats)]
            for m in perdues:
                self.registre.retirer(m.machine_id)
        for m in perdues:
            log.warning("Machine perdue : %s (%s), dernier signe de vie %s",
                        m.hostname or m.machine_id[:8], m.machine_id[:8], m.dernier_signe.isoformat())
            if m.litellm_id:
                self._retirer_de_litellm(m.litellm_id, f"{m.modele} sur {m.machine_id[:8]} (perdue)")
        return perdues

    def reconcilier_litellm(self) -> int:
        """Retire de LiteLLM les entrées du coordinateur qui ne correspondent à aucune machine active.

        Au démarrage, garde les entrées des machines actives retrouvées dans la base.
        Ne touche jamais aux modèles manuels ni à ceux de l'ancien daemon. Si LiteLLM ne répond
        pas, ne fait rien.
        """
        try:
            existants = self.litellm.managed_ids()
        except ApiError as exc:
            log.warning("Réconciliation LiteLLM ignorée : %s", exc)
            return 0
        with self.registre.verrou:
            connus = {m.litellm_id for m in self.registre.machines() if m.litellm_id} | self._inscriptions_en_cours
        orphelins = [i for i in existants if i not in connus]
        for dep_id in orphelins:
            self._retirer_de_litellm(dep_id, "entrée sans machine active")
        return len(orphelins)
