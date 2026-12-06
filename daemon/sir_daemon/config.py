"""Configuration, par ordre de priorité croissante :
  1. DEFAULTS (ci-dessous)
  2. préconfiguration du projet : daemon/sir-preset.json (exclu de Git ; SIR_PRESET pour changer)
  3. fichier utilisateur (créé ou modifié par --setup)
  4. variables d'environnement
L'adresse annoncée, si elle n'est configurée nulle part, est détectée automatiquement.

Le fichier utilisateur est stocké dans le dossier de configuration de l'utilisateur, hors
de tout dépôt Git :
  Windows       : %APPDATA%\\sir-daemon\\config.json
  Linux / macOS : ~/.config/sir-daemon/config.json   (droits 600)
Chemin modifiable avec SIR_CONFIG.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.parse
import zlib
from dataclasses import dataclass, field
from pathlib import Path

# Seule source de vérité des valeurs par défaut (utilisée par le démon ET par --setup).
DEFAULTS = {
    "ollama_url": "http://localhost:11434",
    "litellm_url": "http://localhost:4000",
    "interval": 30,
    "timeout": 10,
    # Tunnel SSH inverse (actif seulement si ssh_target est défini)
    "ssh_key": "sir-tunnel-key",        # relatif au dossier du preset
    "tunnel_ports": "20001-20050",      # doit correspondre à PermitListen sur le PC central
    "tunnel_host": "host.docker.internal",  # comment LiteLLM (Docker) joint les ports du PC central
}

# clé du fichier -> variable d'environnement correspondante
ENV_VARS = {
    "ollama_url": "SIR_OLLAMA_URL",
    "advertised_url": "SIR_ADVERTISED_URL",
    "litellm_url": "SIR_LITELLM_URL",
    "api_key": "SIR_LITELLM_API_KEY",   # clé virtuelle LiteLLM (pas la Master Key)
    "sir_token": "SIR_TOKEN",
    "interval": "SIR_INTERVAL",
    "timeout": "SIR_TIMEOUT",
    "ssh_target": "SIR_SSH_TARGET",     # ex. sir@192.168.1.10 ou sir@hote:2222
    "machine": "SIR_MACHINE",
}

SECRETS = ("api_key", "sir_token")
DOCKER_HOST = "host.docker.internal"


@dataclass(frozen=True)
class Config:
    ollama_url: str        # où CE démon joint Ollama (en local)
    advertised_url: str    # où LITELLM joint cet Ollama (IP de la machine) ; identifie la machine
    litellm_url: str
    api_key: str | None = field(default=None, repr=False)    # header x-litellm-api-key ; jamais loguée
    sir_token: str | None = field(default=None, repr=False)  # header X-SIR-Token (passerelle) ; jamais loguée
    interval: float = DEFAULTS["interval"]
    timeout: float = DEFAULTS["timeout"]
    ssh_target: str | None = None   # défini -> le démon ouvre lui-même un tunnel SSH vers le PC central
    ssh_key: str | None = None
    tunnel_ports: str = DEFAULTS["tunnel_ports"]
    tunnel_host: str = DEFAULTS["tunnel_host"]
    machine: str | None = None      # nom de la machine, inscrit dans model_info (mode tunnel)


def config_path() -> Path:
    if os.environ.get("SIR_CONFIG"):
        return Path(os.environ["SIR_CONFIG"])
    base = os.environ.get("APPDATA") if os.name == "nt" else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / "sir-daemon" / "config.json"


def preset_path() -> Path:
    return Path(os.environ.get("SIR_PRESET") or Path(__file__).resolve().parent.parent / "sir-preset.json")


def read_file(path: Path | None = None) -> dict:
    path = path or config_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))  # tolère le BOM de PowerShell 5.1
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Fichier de configuration illisible ({path}) : {exc}")
    return data if isinstance(data, dict) else {}


def save_file(values: dict, path: Path | None = None) -> Path:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(values, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)  # sous Windows, %APPDATA% est déjà propre à l'utilisateur
    return path


def base_values() -> dict:
    """Ce qui s'applique sans fichier utilisateur : défauts < préconfiguration du projet."""
    return {**DEFAULTS, **read_file(preset_path())}


def resolve_values(path: Path | None = None) -> dict:
    """Valeurs effectives : défauts < préconfiguration < fichier utilisateur < environnement."""
    values = {**base_values(), **read_file(path)}
    values.update({key: os.environ[var] for key, var in ENV_VARS.items() if os.environ.get(var)})
    return values


def local_ip_towards(host: str) -> str:
    """IP de l'interface utilisée pour joindre `host` (aucun paquet n'est envoyé)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((host, 80))
            return s.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def suggest_advertised_url(litellm_url: str, ollama_url: str) -> str:
    """Adresse à laquelle LiteLLM peut joindre l'Ollama de CETTE machine."""
    port = urllib.parse.urlparse(ollama_url).port or 11434
    host = urllib.parse.urlparse(litellm_url).hostname or "localhost"
    if host in ("localhost", "127.0.0.1", "::1"):
        # LiteLLM sur cette même machine : dans Docker, "localhost" désigne le conteneur.
        return f"http://{DOCKER_HOST}:{port}"
    return f"http://{local_ip_towards(host)}:{port}"


def port_range(spec: str) -> list[int]:
    """'20001-20050' -> [20001, ..., 20050]"""
    first, _, last = str(spec).partition("-")
    return list(range(int(first), int(last or first) + 1))


def preferred_port(machine: str, ports: list[int]) -> int:
    """Port stable pour une machine (crc32 : identique à chaque démarrage, sur tout OS)."""
    return ports[zlib.crc32(machine.encode()) % len(ports)]


def tunnel_url(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def load_config() -> Config:
    v = resolve_values()
    ollama_url = str(v["ollama_url"]).rstrip("/")
    litellm_url = str(v["litellm_url"]).rstrip("/")
    ssh_target = v.get("ssh_target") or None
    machine = str(v.get("machine") or socket.gethostname()).lower() if ssh_target else None
    key = Path(str(v["ssh_key"]))
    if not key.is_absolute():
        key = preset_path().parent / key
    if v.get("advertised_url"):
        advertised = str(v["advertised_url"])
    elif ssh_target:  # adresse définitive fixée par le tunnel (le port peut changer en cas de conflit)
        advertised = tunnel_url(v["tunnel_host"], preferred_port(machine, port_range(v["tunnel_ports"])))
    else:
        advertised = suggest_advertised_url(litellm_url, ollama_url)
    return Config(
        ollama_url=ollama_url,
        advertised_url=advertised.rstrip("/"),
        litellm_url=litellm_url,
        api_key=v.get("api_key") or None,
        sir_token=v.get("sir_token") or None,
        interval=float(v["interval"]),
        timeout=float(v["timeout"]),
        ssh_target=ssh_target,
        ssh_key=str(key),
        tunnel_ports=str(v["tunnel_ports"]),
        tunnel_host=str(v["tunnel_host"]),
        machine=machine,
    )
