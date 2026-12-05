"""Appels HTTP vers Ollama et LiteLLM (bibliothèque standard uniquement).

Ollama  : GET /api/version, GET /api/tags
LiteLLM : GET /model/info, POST /model/new, POST /model/update, POST /model/delete
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from .config import Config


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def call(method: str, url: str, body: dict | None = None, headers: dict | None = None, timeout: float = 10):
    """Requête JSON. Lève ApiError pour toute erreur réseau, HTTP ou de format.
    Les headers (secrets) ne figurent jamais dans les messages d'erreur."""
    headers = {"Content-Type": "application/json", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError(f"{method} {url} -> HTTP {exc.code} {detail}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise ApiError(f"{method} {url} -> {exc}") from exc


# --- Ollama -----------------------------------------------------------------

def ollama_models(cfg: Config) -> list[str]:
    """Noms exacts des modèles. Lève ApiError si Ollama est absent ou répond mal."""
    call("GET", f"{cfg.ollama_url}/api/version", timeout=cfg.timeout)
    data = call("GET", f"{cfg.ollama_url}/api/tags", timeout=cfg.timeout)
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ApiError("réponse /api/tags inattendue")
    return sorted({m.get("model") or m["name"] for m in data["models"]})


# --- LiteLLM ----------------------------------------------------------------

def auth_headers(cfg: Config) -> dict:
    """x-litellm-api-key : clé virtuelle LiteLLM ; X-SIR-Token : passerelle devant LiteLLM."""
    headers = {}
    if cfg.api_key:
        headers["x-litellm-api-key"] = cfg.api_key
    if cfg.sir_token:
        headers["X-SIR-Token"] = cfg.sir_token
    return headers


def litellm_models(cfg: Config) -> list[dict]:
    data = call("GET", f"{cfg.litellm_url}/model/info", headers=auth_headers(cfg), timeout=cfg.timeout)
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ApiError("réponse /model/info inattendue")
    return data["data"]


def litellm_create(cfg: Config, entry: dict) -> None:
    call("POST", f"{cfg.litellm_url}/model/new", entry, auth_headers(cfg), cfg.timeout)


def litellm_update(cfg: Config, model_id: str, entry: dict) -> None:
    """POST /model/update : l'id est dans model_info ; LiteLLM fusionne avec l'existant."""
    body = {**entry, "model_info": {**entry.get("model_info", {}), "id": model_id}}
    call("POST", f"{cfg.litellm_url}/model/update", body, auth_headers(cfg), cfg.timeout)


def litellm_delete(cfg: Config, model_id: str) -> None:
    try:
        call("POST", f"{cfg.litellm_url}/model/delete", {"id": model_id}, auth_headers(cfg), cfg.timeout)
    except ApiError as exc:
        if exc.status in (400, 404) and "not found" in str(exc).lower():
            return  # déjà supprimé (par exemple par un autre démon) : rien à faire
        raise
