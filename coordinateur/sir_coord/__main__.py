"""python -m sir_coord : lance le coordinateur (par défaut sur 127.0.0.1:8000)."""

from __future__ import annotations

import logging
import sys

import uvicorn
from pydantic import ValidationError

from .config import Settings
from .main import creer_app
from .registre import RegistreIndisponible
from .service import Coordinateur


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    try:
        settings = Settings()
    except ValidationError as exc:
        champs = ", ".join("SIR_COORD_" + str(e["loc"][0]).upper() + f" ({e['msg']})" for e in exc.errors())
        print(f"Configuration invalide dans coordinateur/.env : {champs}", file=sys.stderr)
        return 2
    try:
        coord = Coordinateur.depuis_settings(settings)
    except (OSError, ValueError) as exc:  # ValidationError de pydantic est une ValueError
        print(f"Catalogue ou besoins invalides : {exc}", file=sys.stderr)
        return 2
    except RegistreIndisponible as exc:
        print(f"Base du registre inaccessible (SIR_COORD_DATABASE_URL) : {exc}", file=sys.stderr)
        return 2
    uvicorn.run(creer_app(coord), host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
