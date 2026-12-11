"""Appels à l'API admin de LiteLLM : le coordinateur est le SEUL composant à les faire.

Repris (copié, pas importé) de daemon/sir_daemon/sync.py et api.py :
- id déterministe uuid5 (même NAMESPACE : ne jamais le changer) ;
- marqueurs model_info.managed_by / sir_machine ;
- suppression tolérante : un modèle déjà absent n'est pas une erreur.

Différences avec le daemon :
- managed_by vaut "sir-coordinateur", pour que le coordinateur ne touche jamais aux entrées
  créées par l'ancien daemon (ni l'inverse), ni aux modèles ajoutés à la main ;
- l'id inclut le machine_id : deux machines qui utilisent l'une après l'autre le même port
  de tunnel pour le même modèle ont des ids différents. Un retrait tardif de l'ancienne
  (perte, nouveau join) ne peut donc jamais supprimer l'entrée de la nouvelle.
La Master Key ne sert qu'ici, vers LiteLLM en localhost.
"""

from __future__ import annotations

import uuid

from .reseau import ApiError, call

MANAGED_BY = "sir-coordinateur"
NAMESPACE = uuid.UUID("5b1d7c8e-6a0f-4c3e-9d2a-51c0de5e1a00")  # repris de sync.py : ne jamais changer


def norm(url: str | None) -> str:
    return (url or "").rstrip("/").lower()


def model_id(machine: str, api_base: str, name: str) -> str:
    """Même machine + même adresse + même modèle -> toujours le même id (ready idempotent)."""
    return str(uuid.uuid5(NAMESPACE, f"{machine}|{norm(api_base)}|{name}"))


def build_entry(name: str, api_base: str, machine: str) -> dict:
    return {
        "model_name": name,  # nom exact : identique sur toutes les machines -> mutualisation par LiteLLM
        "litellm_params": {"model": f"ollama/{name}", "api_base": api_base},
        "model_info": {"id": model_id(machine, api_base, name), "managed_by": MANAGED_BY,
                       "sir_machine": machine},
    }


def is_managed(dep: dict) -> bool:
    return (dep.get("model_info") or {}).get("managed_by") == MANAGED_BY


class ClientLiteLLM:
    def __init__(self, url: str, master_key: str, timeout: float = 10) -> None:
        self.url = url.rstrip("/")
        self._key = master_key
        self.timeout = timeout

    def __repr__(self) -> str:  # jamais la clé
        return f"ClientLiteLLM({self.url!r})"

    def _headers(self) -> dict:
        return {"x-litellm-api-key": self._key}

    def models(self) -> list[dict]:
        data = call("GET", f"{self.url}/model/info", headers=self._headers(), timeout=self.timeout)
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ApiError("réponse /model/info inattendue")
        return data["data"]

    def create(self, entry: dict) -> None:
        call("POST", f"{self.url}/model/new", entry, self._headers(), self.timeout)

    def delete(self, dep_id: str) -> None:
        try:
            call("POST", f"{self.url}/model/delete", {"id": dep_id}, self._headers(), self.timeout)
        except ApiError as exc:
            if exc.status in (400, 404) and "not found" in str(exc).lower():
                return  # déjà supprimé : rien à faire
            raise

    def managed_ids(self) -> list[str]:
        """Ids des entrées créées par le coordinateur (jamais les modèles manuels)."""
        return [d["model_info"]["id"] for d in self.models() if is_managed(d)]
