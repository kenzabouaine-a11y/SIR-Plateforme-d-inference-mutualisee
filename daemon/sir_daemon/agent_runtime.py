"""Cycle de vie principal de l'agent SIR."""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from .agent_config import AgentConfig, measure_resources
from .coordinator_api import CoordinatorClient, CoordinatorError
from .tunnel import Tunnel, TunnelError

log = logging.getLogger("sir_daemon")


class RejoinRequired(Exception):
    pass


def _modele_present(cfg: AgentConfig, model: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(f"{cfg.ollama_url}/api/tags")
    try:
        with opener.open(request, timeout=5) as response:
            data = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"impossible de vérifier les modèles Ollama locaux : {exc}") from exc
    names = {item.get("model") or item.get("name") for item in data.get("models", [])
             if isinstance(item, dict)}
    return model in names


def _ollama_pull(cfg: AgentConfig, client: CoordinatorClient, token: str, model: str,
                 timeout: int, interval: int, disk_free_mb: int | None = None) -> tuple[int, str | None]:
    if _modele_present(cfg, model):
        log.info("Modèle %s déjà présent dans Ollama : téléchargement ignoré", model)
        return interval, None
    parsed = urlparse(cfg.ollama_url)
    if parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("ollama pull automatique nécessite un Ollama local")
    if disk_free_mb is not None:
        try:
            model_store = Path.home() / ".ollama" / "models"
            if model_store.exists() and shutil.disk_usage(model_store).free < 2 * 1024 * 1024 * 1024:
                log.warning("Espace disque faible dans le stockage Ollama local")
        except OSError:
            pass
    env = {**os.environ, "OLLAMA_HOST": cfg.ollama_url}
    try:
        with tempfile.TemporaryFile(mode="w+") as err:
            try:
                proc = subprocess.Popen(["ollama", "pull", model], stdout=subprocess.DEVNULL,
                                        stderr=err, text=True, env=env)
            except FileNotFoundError as exc:
                raise RuntimeError("commande ollama introuvable dans PATH") from exc
            deadline = time.monotonic() + timeout
            next_heartbeat = time.monotonic() + max(1, interval)
            while proc.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    proc.kill()
                    proc.wait()
                    raise TimeoutError(f"ollama pull {model} a dépassé {timeout} secondes")
                if now >= next_heartbeat:
                    try:
                        heartbeat = client.heartbeat(token, status="loading", model=model)
                    except CoordinatorError as exc:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        if exc.status in (401, 404):
                            raise RejoinRequired from exc
                        raise
                    action = heartbeat.get("action", "none")
                    if action in ("release", "shutdown"):
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        return int(heartbeat.get("heartbeat_interval_s", interval)), action
                    interval = int(heartbeat.get("heartbeat_interval_s", interval))
                    next_heartbeat = now + max(1, interval)
                time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
            if proc.returncode:
                err.seek(0)
                details = err.read().strip()[-300:]
                raise RuntimeError(f"ollama pull a échoué: {details}")
            return interval, None
    except FileNotFoundError as exc:
        raise RuntimeError("commande ollama introuvable dans PATH") from exc


def _action(client: CoordinatorClient, tunnel: Tunnel, cfg: AgentConfig, token: str,
            action: dict, current_model: str | None) -> tuple[int, str | None]:
    name = action.get("action", "none")
    if name == "release":
        tunnel.ensure(None)
        log.info("Attribution libérée : %s", action.get("reason", ""))
        return int(action.get("heartbeat_interval_s", 60)), None
    if name == "activate":
        model, port = action.get("model"), action.get("tunnel_port")
        if not model or not isinstance(port, int):
            raise RuntimeError("réponse activate incomplète")
        tunnel.ensure(port)
        try:
            interval, pull_action = _ollama_pull(cfg, client, token, model, cfg.pull_timeout_s,
                                                 int(action.get("heartbeat_interval_s", 15)))
        except RejoinRequired:
            raise
        except (TimeoutError, RuntimeError) as exc:
            log.error("Machine indisponible pendant le chargement: %s", exc)
            try:
                client.leave(token)
            except CoordinatorError:
                pass
            time.sleep(cfg.retry_delay_s)
            raise RejoinRequired
        if pull_action == "shutdown":
            raise KeyboardInterrupt
        if pull_action == "release":
            tunnel.ensure(None)
            return interval, None
        ready = client.ready(token, model, port)
        if ready.get("status") != "registered":
            log.error("Modèle non prêt (%s): %s", ready.get("status"), ready.get("reason"))
            return interval, None
        log.info("Modèle %s prêt et enregistré", model)
        return interval, model
    if name == "shutdown":
        raise KeyboardInterrupt
    return int(action.get("heartbeat_interval_s", cfg.heartbeat_fallback_s)), current_model


def run_agent(cfg: AgentConfig) -> int:
    resources = measure_resources(cfg.ollama_url)
    ram_mb, vram_mb, disk_free_mb, models = resources
    local_url = f"http://127.0.0.1:{cfg.coordinator_local_port}"
    # La cible SSH expose le coordinateur par le -L ; ne pas joindre l'URL distante directement.
    client = CoordinatorClient(local_url)
    tunnel = Tunnel(cfg)
    machine_token: str | None = None
    current_model: str | None = None
    assigned_model: str | None = None
    assigned_port: int | None = None
    try:
        while True:
            try:
                tunnel.ensure(None)
                response = client.join(cfg.enroll_token, {
                    "hardware_id": cfg.hardware_id,
                    "hostname": cfg.hostname,
                    "ram_mb": ram_mb,
                    "vram_mb": vram_mb,
                    "disk_free_mb": disk_free_mb,
                    "models_local": models,
                })
                decision = response.get("decision")
                log.info("Admission %s (%s): %s", decision, response.get("machine_id"), response.get("reason"))
                if decision == "refused":
                    time.sleep(cfg.retry_delay_s)
                    continue
                machine_token = response.get("machine_token")
                if not machine_token:
                    raise RuntimeError("réponse join sans machine_token")
                interval = int(response.get("heartbeat_interval_s", cfg.heartbeat_fallback_s))
                assignment = response.get("assignment") or {}
                if decision == "standby":
                    assigned_model, assigned_port = None, None
                if decision == "accepted":
                    model, port = assignment.get("model"), response.get("tunnel_port")
                    if not model or not isinstance(port, int):
                        raise RuntimeError("réponse accepted sans modèle ou tunnel_port")
                    tunnel.ensure(port)
                    assigned_model, assigned_port = model, port
                    try:
                        interval, pull_action = _ollama_pull(cfg, client, machine_token, model,
                                                             cfg.pull_timeout_s, interval)
                    except RejoinRequired:
                        machine_token = None
                        current_model = None
                        tunnel.ensure(None)
                        time.sleep(cfg.retry_delay_s)
                        continue
                    except (TimeoutError, RuntimeError) as exc:
                        log.error("Machine indisponible pendant le chargement: %s", exc)
                        try:
                            client.leave(machine_token)
                        except CoordinatorError as leave_error:
                            log.warning("/v1/leave a échoué: %s", leave_error)
                        machine_token = None
                        current_model = None
                        tunnel.ensure(None)
                        time.sleep(cfg.retry_delay_s)
                        continue
                    if pull_action == "shutdown":
                        raise KeyboardInterrupt
                    if pull_action == "release":
                        current_model = None
                        tunnel.ensure(None)
                    elif pull_action == "none":
                        current_model = None
                        machine_token = None
                        tunnel.ensure(None)
                        time.sleep(cfg.retry_delay_s)
                        continue
                    else:
                        ready = client.ready(machine_token, model, port)
                        if ready.get("status") != "registered":
                            log.error("/v1/ready: %s (%s)", ready.get("status"), ready.get("reason"))
                        else:
                            current_model = model
                            log.info("Modèle %s prêt et enregistré", model)
                while machine_token:
                    time.sleep(max(1, interval))
                    try:
                        hb = client.heartbeat(machine_token, status="active" if current_model else "standby",
                                              model=current_model)
                    except CoordinatorError as exc:
                        if exc.status in (401, 404):
                            log.warning("Jeton expiré ou machine inconnue, nouvel enrôlement")
                            machine_token = None
                            current_model = None
                            assigned_model, assigned_port = None, None
                            tunnel.ensure(None)
                            break
                        raise
                    if hb.get("action") == "activate":
                        assigned_model, assigned_port = hb.get("model"), hb.get("tunnel_port")
                    elif hb.get("action") == "release":
                        assigned_model, assigned_port = None, None
                        tunnel.ensure(None)
                    elif hb.get("action") == "shutdown":
                        raise KeyboardInterrupt
                    try:
                        interval, current_model = _action(client, tunnel, cfg, machine_token, hb, current_model)
                        if (hb.get("action") == "none" and current_model is None
                                and assigned_model and assigned_port):
                            ready = client.ready(machine_token, assigned_model, assigned_port)
                            if ready.get("status") == "registered":
                                current_model = assigned_model
                                log.info("Modèle %s prêt et enregistré", assigned_model)
                            else:
                                log.warning("Nouvel essai /v1/ready: %s", ready.get("reason"))
                    except RejoinRequired:
                        machine_token = None
                        current_model = None
                        assigned_model, assigned_port = None, None
                        tunnel.ensure(None)
                        time.sleep(cfg.retry_delay_s)
                        break
                    except (TimeoutError, RuntimeError) as exc:
                        log.error("Échec d'activation: %s", exc)
                        try:
                            client.leave(machine_token)
                        except CoordinatorError:
                            pass
                        machine_token = None
                        current_model = None
                        assigned_model, assigned_port = None, None
                        tunnel.ensure(None)
                        time.sleep(cfg.retry_delay_s)
                        break
            except RejoinRequired:
                machine_token = None
                current_model = None
                assigned_model, assigned_port = None, None
                tunnel.ensure(None)
                time.sleep(cfg.retry_delay_s)
            except CoordinatorError as exc:
                log.warning("Coordinateur indisponible : %s", exc)
                if machine_token and exc.status not in (401, 404):
                    try:
                        client.leave(machine_token)
                    except CoordinatorError:
                        pass
                machine_token = None
                current_model = None
                assigned_model, assigned_port = None, None
                tunnel.stop()
                time.sleep(cfg.retry_delay_s)
            except TunnelError as exc:
                log.warning("Tunnel indisponible : %s", exc)
                if machine_token:
                    try:
                        client.leave(machine_token)
                    except CoordinatorError:
                        pass
                machine_token = None
                current_model = None
                assigned_model, assigned_port = None, None
                tunnel.stop()
                time.sleep(cfg.retry_delay_s)
    except KeyboardInterrupt:
        log.info("Arrêt de l'agent demandé")
        if machine_token:
            try:
                client.leave(machine_token)
            except CoordinatorError as exc:
                log.warning("/v1/leave impossible à l'arrêt : %s", exc)
        return 0
    finally:
        tunnel.stop()
