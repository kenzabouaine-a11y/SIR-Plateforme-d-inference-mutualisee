"""Tunnel SSH agent ↔ coordinateur et tunnel inverse attribué vers Ollama."""
from __future__ import annotations

import logging
import os
import socket
import subprocess
import time
import urllib.parse
from pathlib import Path

from .agent_config import AgentConfig

log = logging.getLogger("sir_daemon")


class TunnelError(Exception):
    pass


def split_target(target: str) -> tuple[str, str]:
    host, sep, port = target.rpartition(":")
    return (host, port) if sep and port.isdigit() else (target, "22")


def ssh_command(cfg: AgentConfig, key: Path, remote_port: int | None) -> list[str]:
    target, ssh_port = split_target(cfg.ssh_target)
    coordinator = urllib.parse.urlparse(cfg.coordinator_url)
    coordinator_port = coordinator.port or (443 if coordinator.scheme == "https" else 80)
    cmd = ["ssh", "-i", str(key), "-N", "-p", ssh_port,
           "-L", f"{cfg.coordinator_local_port}:{coordinator.hostname}:{coordinator_port}"]
    if remote_port is not None:
        ollama = urllib.parse.urlparse(cfg.ollama_url)
        ollama_host = ollama.hostname or "127.0.0.1"
        if ollama_host in ("localhost", "::1"):
            ollama_host = "127.0.0.1"
        cmd += ["-R", f"{remote_port}:{ollama_host}:{ollama.port or 11434}"]
    cmd += ["-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=2", "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=accept-new", target]
    return cmd


class Tunnel:
    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.remote_port: int | None = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def ensure(self, remote_port: int | None = None) -> None:
        if self.alive() and self.remote_port == remote_port:
            return
        self.stop()
        self.remote_port = remote_port
        cmd = ssh_command(self.cfg, Path(self.cfg.ssh_key), remote_port)
        target = cmd[-1]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            raise TunnelError(f"impossible de démarrer ssh : {exc}") from exc
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = self.proc.stderr.read() if self.proc.stderr else ""
                self.proc = None
                raise TunnelError(f"ssh vers {target} a échoué : {err.strip()[-300:]}")
            try:
                socket.create_connection(("127.0.0.1", self.cfg.coordinator_local_port), timeout=0.5).close()
                time.sleep(0.5)
                if self.alive():
                    log.info("Tunnel SSH établi vers %s (port Ollama attribué : %s)", target, remote_port)
                    return
            except OSError:
                time.sleep(0.25)
        self.stop()
        raise TunnelError("délai dépassé lors de l'établissement du tunnel SSH")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        self.remote_port = None
