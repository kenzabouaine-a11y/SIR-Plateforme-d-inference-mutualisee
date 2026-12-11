"""Application FastAPI : les 4 routes du contrat v1.

Routes synchrones (def) : FastAPI les exécute dans un pool de threads, ce qui permet
les appels bloquants à LiteLLM et le test d'Ollama (jusqu'à 30 s) sans bloquer les autres.

Lancement : python -m sir_coord   (ou : uvicorn sir_coord.main:creer_app --factory)
"""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import Settings
from .registre import Machine
from .schemas import (ErrorResponse, HeartbeatRequest, HeartbeatResponse, JoinRequest, JoinResponse,
                      LeaveResponse, ReadyRequest, ReadyResponse)
from .service import Coordinateur, ErreurApi

log = logging.getLogger("sir_coord")

SURVEILLANCE_S = 5        # vérification des signes de vie
RECONCILIATION_S = 30     # nettoyage des entrées LiteLLM sans machine


def _erreur(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _surveiller(coord: Coordinateur, stop: threading.Event) -> None:
    ticks = 0
    while not stop.wait(SURVEILLANCE_S):
        try:
            coord.verifier_signes_de_vie()
            ticks += 1
            if ticks * SURVEILLANCE_S >= RECONCILIATION_S:
                ticks = 0
                coord.reconcilier_litellm()
        except Exception:  # la surveillance ne doit jamais s'arrêter
            log.exception("Erreur dans la surveillance")


def creer_app(coord: Coordinateur | None = None, surveillance: bool = True) -> FastAPI:
    if coord is None:
        coord = Coordinateur.depuis_settings(Settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        coord.reconcilier_litellm()  # registre vide : retire les entrées d'un lancement précédent
        stop = threading.Event()
        fil = threading.Thread(target=_surveiller, args=(coord, stop), name="surveillance", daemon=True)
        if surveillance:
            fil.start()
        yield
        stop.set()

    app = FastAPI(title="Coordinateur SIR", version="1", lifespan=lifespan,
                  responses={401: {"model": ErrorResponse}, 409: {"model": ErrorResponse},
                             422: {"model": ErrorResponse}})
    app.state.coord = coord

    # --- erreurs : toujours {"error": {"code", "message"}} ---------------------

    @app.exception_handler(ErreurApi)
    async def _erreur_api(request: Request, exc: ErreurApi):
        return _erreur(exc.status, exc.code, exc.message)

    @app.exception_handler(StarletteHTTPException)
    async def _erreur_http(request: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        return _erreur(exc.status_code, code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def _erreur_validation(request: Request, exc: RequestValidationError):
        details = "; ".join(f"{'.'.join(str(p) for p in e['loc'])} : {e['msg']}" for e in exc.errors())
        return _erreur(422, "invalid_request", details or "requête invalide")

    # --- authentification ------------------------------------------------------

    def jeton(authorization: str | None = Header(None)) -> str:
        schema, _, valeur = (authorization or "").partition(" ")
        if schema.lower() != "bearer" or not valeur.strip():
            raise ErreurApi(401, "missing_token", "en-tête 'Authorization: Bearer <jeton>' requis")
        return valeur.strip()

    def machine_courante(valeur: str = Depends(jeton)) -> Machine:
        return coord.authentifier(valeur)

    # --- routes ----------------------------------------------------------------

    @app.post("/v1/join", response_model=JoinResponse, response_model_exclude_none=True)
    def join(req: JoinRequest, valeur: str = Depends(jeton)):
        coord.verifier_enrolement(valeur)
        return coord.join(req)

    @app.post("/v1/ready", response_model=ReadyResponse)
    def ready(req: ReadyRequest, machine: Machine = Depends(machine_courante)):
        return coord.ready(machine, req)

    @app.post("/v1/heartbeat", response_model=HeartbeatResponse, response_model_exclude_none=True)
    def heartbeat(req: HeartbeatRequest | None = None, machine: Machine = Depends(machine_courante)):
        return coord.heartbeat(machine, req or HeartbeatRequest())

    @app.post("/v1/leave", response_model=LeaveResponse)
    def leave(machine: Machine = Depends(machine_courante)):
        return coord.leave(machine)

    return app
