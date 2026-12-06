"""SIR Daemon : synchronise les modèles Ollama de cette machine dans LiteLLM.

  python -m sir_daemon --setup    première installation (crée la configuration locale)
  python -m sir_daemon            surveillance continue (Ctrl+C pour arrêter)
  python -m sir_daemon --once     un seul cycle de synchronisation
  python -m sir_daemon --dry-run  affiche ce qui serait fait, sans rien écrire
  python -m sir_daemon --register-only  envoie seulement POST /model/new (pas de lecture ni suppression)
  python -m sir_daemon --json     affiche l'inventaire JSON local (sans LiteLLM)
  python -m sir_daemon --unregister  retire de LiteLLM les modèles de cette machine

Si ssh_target est configuré, le démon ouvre lui-même le tunnel SSH vers le PC central,
le relance s'il tombe, et retire les modèles de la machine à l'arrêt (Ctrl+C).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time

from . import api
from .config import config_path, load_config
from .sync import build_inventory, register_only, sync_once, unregister
from .tunnel import Tunnel, TunnelError

log = logging.getLogger("sir_daemon")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sir_daemon", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="un seul cycle")
    mode.add_argument("--dry-run", action="store_true", help="affiche le plan sans rien écrire")
    mode.add_argument("--json", action="store_true", help="inventaire JSON local")
    mode.add_argument("--setup", action="store_true", help="assistant de configuration initiale")
    mode.add_argument("--register-only", action="store_true",
                      help="envoie seulement POST /model/new pour chaque modèle (sans lecture ni suppression)")
    mode.add_argument("--unregister", action="store_true", help="retire de LiteLLM les modèles de cette machine")
    args = parser.parse_args(argv)

    if args.setup:
        from .setup import run_setup
        try:
            return run_setup()
        except (KeyboardInterrupt, EOFError):
            print("\nInstallation annulée, rien n'a été enregistré.")
            return 1

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    cfg = load_config()

    if args.json:
        try:
            print(json.dumps(build_inventory(api.ollama_models(cfg), cfg.advertised_url), indent=2))
        except api.ApiError as exc:
            log.error("Ollama indisponible : %s", exc)
            return 1
        return 0

    if not cfg.api_key:
        log.error("Clé API absente : lancez 'python -m sir_daemon --setup' (ou définissez "
                  "SIR_LITELLM_API_KEY). Fichier de configuration attendu : %s", config_path())
        return 2
    if cfg.advertised_url.startswith(("http://localhost", "http://127.0.0.1")):
        log.warning("SIR_ADVERTISED_URL vaut %s : LiteLLM (Docker ou autre machine) ne pourra "
                    "probablement pas joindre Ollama à cette adresse.", cfg.advertised_url)

    tunnel = Tunnel(cfg) if cfg.ssh_target else None
    if not (args.register_only or args.once or args.dry_run or args.unregister):
        return watch(cfg, tunnel)
    try:
        if tunnel:
            tunnel.ensure()
            cfg = tunnel.config
        return run_once(cfg, args)
    except (api.ApiError, TunnelError) as exc:
        log.error("Cycle annulé, rien n'a été modifié : %s", exc)
        return 1
    finally:
        if tunnel:
            tunnel.stop()


def run_once(cfg, args) -> int:
    if args.unregister:
        log.info("%d modèle(s) retiré(s) de LiteLLM.", unregister(cfg))
        return 0
    if args.register_only:
        results = register_only(cfg)
        return 1 if "error" in results.values() else 0
    actions = sync_once(cfg, dry_run=args.dry_run)
    if args.dry_run:
        for kind in ("create", "update", "delete"):
            for item in actions[kind]:
                print(f"[{kind}] {item['model_name']} (id {item['model_info']['id'][:8]})")
        if not any(actions[k] for k in ("create", "update", "delete")):
            print("Rien à faire : LiteLLM est synchronisé.")
    return 0


def watch(cfg, tunnel: Tunnel | None) -> int:
    log.info("Surveillance : Ollama %s -> LiteLLM %s%s, toutes les %.0fs", cfg.ollama_url, cfg.litellm_url,
             f" par tunnel SSH ({cfg.ssh_target})" if tunnel else f", annoncé {cfg.advertised_url}", cfg.interval)
    try:
        while True:
            try:
                if tunnel:
                    tunnel.ensure()  # (re)ouvre le tunnel si besoin
                sync_once(tunnel.config if tunnel else cfg)
            except (api.ApiError, TunnelError) as exc:
                log.warning("Cycle ignoré, rien n'a été modifié : %s", exc)
            time.sleep(cfg.interval)
    except KeyboardInterrupt:
        log.info("Arrêt demandé.")
        if tunnel and tunnel.alive():  # l'adresse du tunnel va disparaître : on retire nos modèles
            try:
                unregister(tunnel.config)
            except api.ApiError as exc:
                log.warning("Modèles non retirés : %s", exc)
    finally:
        if tunnel:
            tunnel.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
