"""Tunnel SSH inverse vers le PC central (client `ssh` du système : Windows 10+, Linux, macOS).

Une seule connexion par machine :
  -L <port de litellm_url> -> LiteLLM du PC central (127.0.0.1:4000)   le démon enregistre ses modèles
  -R <port du tunnel>      -> Ollama de cette machine                   LiteLLM envoie les requêtes
LiteLLM joint alors cet Ollama à http://<tunnel_host>:<port du tunnel>.

Le port est calculé à partir du nom de la machine ; s'il est déjà utilisé par une autre
machine (vu dans LiteLLM), le démon prend le suivant libre.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import socket
import subprocess
import time
import urllib.parse
from pathlib import Path

from . import api
from .config import Config, port_range, preferred_port, tunnel_url
from .sync import taken_ports

log = logging.getLogger("sir_daemon")

HUB_LITELLM = "127.0.0.1:4000"   # LiteLLM tel que vu depuis le PC central (PermitOpen)
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class TunnelError(Exception):
    pass


def prepare_key(src: Path) -> Path:
    """ssh refuse une clé privée lisible par d'autres (clé USB, dossier partagé...) :
    on en fait une copie protégée dans ~/.ssh, refaite seulement si la clé change."""
    if not src.exists():
        raise TunnelError(f"clé SSH introuvable : {src}")
    data = src.read_bytes()
    dest = Path.home() / ".ssh" / "sir-tunnel-key"
    if dest.exists() and dest.read_bytes() == data:
        return dest
    dest.parent.mkdir(exist_ok=True)
    dest.unlink(missing_ok=True)
    dest.write_bytes(data)
    if os.name == "nt":
        subprocess.run(["icacls", str(dest), "/inheritance:r", "/grant:r",
                        f"{os.environ.get('USERNAME', '')}:F"], capture_output=True, check=True)
    else:
        os.chmod(dest, 0o600)
    return dest


def split_target(target: str) -> tuple[str, str]:
    """'sir@hote:2222' -> ('sir@hote', '2222') ; port 22 par défaut."""
    user_host, sep, port = target.rpartition(":")
    return (user_host, port) if sep and port.isdigit() else (target, "22")


def ssh_command(cfg: Config, key: Path, port: int) -> list[str]:
    target, ssh_port = split_target(cfg.ssh_target or "")
    ollama = urllib.parse.urlparse(cfg.ollama_url)
    ollama_host = "127.0.0.1" if ollama.hostname in LOCAL_HOSTS else ollama.hostname  # pas d'ambiguïté IPv6
    cmd = ["ssh", "-i", str(key), "-N", "-p", ssh_port,
           "-R", f"{port}:{ollama_host}:{ollama.port or 11434}"]
    litellm = urllib.parse.urlparse(cfg.litellm_url)
    if litellm.hostname in LOCAL_HOSTS:  # LiteLLM n'est joignable que par le tunnel
        cmd += ["-L", f"{litellm.port or 80}:{HUB_LITELLM}"]
    cmd += ["-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new", target]
    return cmd


class Tunnel:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.ports = port_range(cfg.tunnel_ports)
        self.port = preferred_port(cfg.machine or "", self.ports)
        self.proc: subprocess.Popen | None = None

    @property
    def config(self) -> Config:
        """Configuration à utiliser pour la synchronisation : adresse annoncée = ce tunnel."""
        return dataclasses.replace(self.cfg, advertised_url=tunnel_url(self.cfg.tunnel_host, self.port))

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self) -> None:
        """Ouvre le tunnel s'il n'est pas actif, en évitant les ports des autres machines."""
        if self.alive():
            return
        tried = set()
        while True:
            tried.add(self.port)
            self._start()
            taken = taken_ports(api.litellm_models(self.config), self.cfg)
            if self.port not in taken:
                log.info("Tunnel SSH ouvert vers %s : LiteLLM joindra cet Ollama à %s",
                         self.cfg.ssh_target, self.config.advertised_url)
                return
            free = [p for p in self.ports if p not in taken and p not in tried]
            if not free:
                self.stop()
                raise TunnelError(f"aucun port libre dans {self.cfg.tunnel_ports}")
            log.warning("Port %d déjà utilisé par une autre machine : essai du port %d", self.port, free[0])
            self.stop()
            self.port = free[0]

    def _start(self) -> None:
        key = prepare_key(Path(self.cfg.ssh_key or ""))
        self.proc = subprocess.Popen(ssh_command(self.cfg, key, self.port), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        litellm = urllib.parse.urlparse(self.cfg.litellm_url)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                lines = [l for l in (self.proc.stderr.read() if self.proc.stderr else "").splitlines()
                         if l.strip() and not l.startswith("**")]
                self.proc = None
                raise TunnelError(f"ssh {self.cfg.ssh_target} : " + (lines[-1] if lines else "connexion impossible"))
            if litellm.hostname not in LOCAL_HOSTS:
                time.sleep(3)  # pas de redirection locale à sonder : on laisse ssh établir le -R
                if self.proc.poll() is None:
                    return
                continue
            try:
                socket.create_connection(("127.0.0.1", litellm.port or 80), timeout=1).close()
                time.sleep(1)  # laisse à ssh le temps de signaler un échec du -R (ExitOnForwardFailure)
                if self.proc.poll() is None:
                    return
            except OSError:
                time.sleep(0.5)
        self.stop()
        raise TunnelError(f"ssh {self.cfg.ssh_target} : délai dépassé")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
