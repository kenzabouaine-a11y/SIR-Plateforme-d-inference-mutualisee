"""Synchronisation Ollama -> LiteLLM.

Règles :
- Un modèle géré par le démon porte model_info.managed_by == "sir-daemon" et
  un id déterministe calculé à partir de (URL annoncée, nom du modèle).
- Chaque démon ne crée / modifie / supprime QUE les modèles gérés dont
  api_base est sa propre URL annoncée. Les modèles manuels et ceux des autres
  machines ne sont jamais touchés.
- En mode tunnel, model_info.sir_machine porte le nom de la machine : un démon
  reconnaît ses modèles même si son port a changé, et ne touche jamais ceux
  d'une autre machine, même à la même adresse.
- Si l'inventaire Ollama n'a pas pu être lu, on ne fait rien du tout (aucune
  suppression sur une panne temporaire).
"""

from __future__ import annotations

import logging
import urllib.parse
import uuid

from . import api
from .config import Config

log = logging.getLogger("sir_daemon")

MANAGED_BY = "sir-daemon"
NAMESPACE = uuid.UUID("5b1d7c8e-6a0f-4c3e-9d2a-51c0de5e1a00")  # fixe : ne jamais changer
_last_names: list[str] | None = None  # dernier inventaire affiché


def norm(url: str | None) -> str:
    return (url or "").rstrip("/").lower()


def model_id(api_base: str, name: str) -> str:
    """Même machine + même modèle -> toujours le même id, sur n'importe quel OS."""
    return str(uuid.uuid5(NAMESPACE, f"{norm(api_base)}|{name}"))


def build_entry(name: str, api_base: str, machine: str | None = None) -> dict:
    info = {"id": model_id(api_base, name), "managed_by": MANAGED_BY}
    if machine:
        info["sir_machine"] = machine
    return {
        "model_name": name,  # nom exact : identique sur toutes les machines -> mutualisation
        "litellm_params": {"model": f"ollama/{name}", "api_base": api_base},
        "model_info": info,
    }


def build_inventory(names: list[str], api_base: str, machine: str | None = None) -> list[dict]:
    return [build_entry(n, api_base, machine) for n in names]


def _target(dep: dict) -> tuple[str, str]:
    """(api_base, nom Ollama) servi par un déploiement, quel que soit son préfixe."""
    lp = dep.get("litellm_params") or {}
    model = lp.get("model") or ""
    for prefix in ("ollama_chat/", "ollama/"):
        if model.startswith(prefix):
            model = model[len(prefix):]
    return norm(lp.get("api_base")), model


def _is_managed(dep: dict) -> bool:
    return (dep.get("model_info") or {}).get("managed_by") == MANAGED_BY


def _owned(dep: dict, api_base: str, machine: str | None) -> bool:
    """Ce déploiement appartient-il à CE démon ?"""
    if not _is_managed(dep):
        return False
    owner = (dep.get("model_info") or {}).get("sir_machine")
    if owner and owner != machine:
        return False  # celui d'une autre machine, même à la même adresse
    same_address = norm((dep.get("litellm_params") or {}).get("api_base")) == norm(api_base)
    return same_address or bool(machine and owner == machine)


def _differs(want: dict, have: dict) -> bool:
    w, h = want["litellm_params"], have.get("litellm_params") or {}
    return (want["model_name"] != have.get("model_name")
            or w["model"] != h.get("model")
            or norm(w["api_base"]) != norm(h.get("api_base")))


def plan(desired: list[dict], existing: list[dict], api_base: str, machine: str | None = None) -> dict[str, list]:
    """Calcule les actions, sans rien exécuter."""
    by_id = {(d.get("model_info") or {}).get("id"): d for d in existing}
    manual_targets = {_target(d) for d in existing if not _is_managed(d)}
    wanted_ids = {e["model_info"]["id"] for e in desired}
    actions: dict[str, list] = {"create": [], "update": [], "delete": [], "skip": []}

    for e in desired:
        have = by_id.get(e["model_info"]["id"])
        if have is not None and _owned(have, api_base, machine):
            if _differs(e, have):
                actions["update"].append(e)
        elif have is not None or _target(e) in manual_targets:
            actions["skip"].append(e)  # un modèle manuel sert déjà ce modèle : pas de doublon
        else:
            actions["create"].append(e)

    for d in existing:
        if _owned(d, api_base, machine) and (d.get("model_info") or {}).get("id") not in wanted_ids:
            actions["delete"].append(d)
    return actions


def taken_ports(existing: list[dict], cfg: Config) -> set[int]:
    """Ports du tunnel déjà utilisés par d'AUTRES machines (ou par d'anciens modèles sans propriétaire)."""
    taken = set()
    for d in existing:
        info = d.get("model_info") or {}
        url = urllib.parse.urlparse((d.get("litellm_params") or {}).get("api_base") or "")
        if (_is_managed(d) and url.hostname == cfg.tunnel_host.lower() and url.port
                and info.get("sir_machine") != cfg.machine):
            taken.add(url.port)
    return taken


def unregister(cfg: Config) -> int:
    """Retire de LiteLLM tous les modèles de cette machine (arrêt propre, --unregister)."""
    removed = 0
    for d in plan([], api.litellm_models(cfg), cfg.advertised_url, cfg.machine)["delete"]:
        try:
            api.litellm_delete(cfg, d["model_info"]["id"])
            removed += 1
            log.info("Retiré : %s (id %s)", d["model_name"], d["model_info"]["id"][:8])
        except api.ApiError as exc:
            log.error("Échec retrait %s : %s", d["model_name"], exc)
    return removed


def sync_once(cfg: Config, dry_run: bool = False) -> dict[str, list]:
    """Un cycle. Lève api.ApiError si Ollama ou LiteLLM n'ont pas pu être lus (rien n'est modifié)."""
    names = api.ollama_models(cfg)
    global _last_names
    if names != _last_names:  # n'affiche l'inventaire qu'au démarrage et quand il change
        log.info("Ollama : %d modèle(s) : %s", len(names), ", ".join(names) or "aucun (ollama pull <modèle>)")
        _last_names = names
    desired = build_inventory(names, cfg.advertised_url, cfg.machine)
    try:
        existing = api.litellm_models(cfg)
    except api.ApiError as exc:
        if exc.status != 403 or dry_run:
            raise
        # Passerelle qui n'autorise que POST /model/new : on ne peut ni lire, ni mettre à
        # jour, ni supprimer -> on se limite à déclarer les modèles (sans risque de doublon).
        log.warning("GET /model/info refusé (403) : mode limité à l'ajout des modèles.")
        created = register_only(cfg, desired)
        return {"create": [e for e in desired if created[e["model_name"]] == "created"],
                "update": [], "delete": [], "skip": []}
    actions = plan(desired, existing, cfg.advertised_url, cfg.machine)

    for e in actions["skip"]:
        log.info("Ignoré (modèle manuel équivalent déjà présent) : %s", e["model_name"])
    if dry_run:
        return actions

    steps = [("create", "Ajouté", lambda e: api.litellm_create(cfg, e)),
             ("update", "Mis à jour", lambda e: api.litellm_update(cfg, e["model_info"]["id"], e)),
             ("delete", "Supprimé", lambda d: api.litellm_delete(cfg, d["model_info"]["id"]))]
    for kind, verb, action in steps:
        for item in actions[kind]:
            try:
                action(item)
                log.info("%s : %s (id %s)", verb, item["model_name"], item["model_info"]["id"][:8])
            except api.ApiError as exc:
                log.error("Échec %s %s : %s", kind, item["model_name"], exc)
    return actions


def register_only(cfg: Config, desired: list[dict] | None = None) -> dict[str, str]:
    """Mode limité à POST /model/new (quand /model/info n'est pas accessible).

    Ne lit pas LiteLLM, ne met rien à jour, ne supprime rien. Les doublons sont
    refusés par LiteLLM lui-même : l'id déterministe est une clé unique en base.
    """
    results = {}
    if desired is None:
        desired = build_inventory(api.ollama_models(cfg), cfg.advertised_url, cfg.machine)
    for e in desired:
        try:
            api.litellm_create(cfg, e)
            results[e["model_name"]] = "created"
            log.info("Ajouté : %s (id %s)", e["model_name"], e["model_info"]["id"][:8])
        except api.ApiError as exc:
            # LiteLLM 1.x masque l'erreur d'unicité derrière "Failed to add model to db".
            if any(w in str(exc).lower() for w in ("unique", "already exists", "duplicate", "failed to add model to db")):
                results[e["model_name"]] = "exists"
                log.info("Refusé par la base, très probablement déjà enregistré : %s (id %s)",
                         e["model_name"], e["model_info"]["id"][:8])
            else:
                results[e["model_name"]] = "error"
                log.error("Échec ajout %s : %s", e["model_name"], exc)
    return results
