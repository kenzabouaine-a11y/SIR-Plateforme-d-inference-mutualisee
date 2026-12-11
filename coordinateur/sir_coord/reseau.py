"""Requêtes HTTP JSON (bibliothèque standard uniquement).

Copié de daemon/sir_daemon/api.py (fonction call) : le coordinateur ne dépend pas du daemon.

Différence : les variables http_proxy / https_proxy sont ignorées. Le coordinateur ne parle
qu'à des services locaux (LiteLLM en localhost, Ollama par le tunnel sur 127.0.0.1) ; derrière
le proxy de la fac, un no_proxy oublié enverrait sinon ces requêtes (et la Master Key) au proxy.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # aucun proxy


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
        with _OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise ApiError(f"{method} {url} -> HTTP {exc.code} {detail}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise ApiError(f"{method} {url} -> {exc}") from exc
