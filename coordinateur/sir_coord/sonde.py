"""Test d'Ollama à travers le tunnel, avant l'inscription dans LiteLLM (/v1/ready).

Le -R du tunnel SSH ouvre le port sur le loopback du serveur central : le coordinateur,
qui tourne sur ce serveur, sonde donc toujours 127.0.0.1:<tunnel_port>.
"""

from __future__ import annotations

import time

from .reseau import ApiError, call

PAUSE_S = 2


def tester_ollama(port: int, modele: str, delai_s: float, host: str = "127.0.0.1") -> tuple[bool, str]:
    """(succès, raison). Réessaie jusqu'à delai_s secondes au total."""
    fin = time.monotonic() + delai_s
    raison = ""
    while True:
        reste = fin - time.monotonic()
        try:
            data = call("GET", f"http://{host}:{port}/api/tags", timeout=max(1.0, min(5.0, reste)))
            noms = {m.get("model") or m.get("name") for m in (data.get("models") or []) if isinstance(m, dict)}
            if modele in noms:
                return True, f"Ollama répond sur le port {port} et sert {modele}"
            raison = f"{modele} absent d'Ollama (présents : {', '.join(sorted(n for n in noms if n)) or 'aucun'})"
        except (ApiError, AttributeError) as exc:
            raison = f"Ollama injoignable par le tunnel (port {port}) : {exc}"
        if time.monotonic() + PAUSE_S >= fin:
            return False, raison
        time.sleep(PAUSE_S)
