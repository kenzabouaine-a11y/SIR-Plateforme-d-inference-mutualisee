"""Lancement de l'agent d'inférence SIR."""
from __future__ import annotations

import argparse
import logging
import sys

from .agent_config import load_agent_config
from .agent_runtime import run_agent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sir_daemon", description=__doc__)
    parser.add_argument("--check-config", action="store_true", help="valide la configuration et affiche l'identifiant")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        cfg = load_agent_config()
    except (ValueError, OSError) as exc:
        logging.getLogger("sir_daemon").error("Configuration invalide : %s", exc)
        return 2
    if args.check_config:
        print(f"Configuration valide. hardware_id={cfg.hardware_id}; identité locale={cfg.config_path}")
        return 0
    return run_agent(cfg)


if __name__ == "__main__":
    sys.exit(main())
