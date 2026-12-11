"""Corps JSON du contrat agent <-> coordinateur (v1). Tailles en Mo (entiers).

Les champs inconnus envoyés par l'agent sont ignorés : l'agent peut envoyer plus
d'informations sans casser le coordinateur.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Entree(BaseModel):
    model_config = ConfigDict(extra="ignore")


# --- /v1/join ----------------------------------------------------------------

class JoinRequest(_Entree):
    hardware_id: str = Field(min_length=1, max_length=200)
    hostname: str = Field("", max_length=200)
    ram_mb: int = Field(ge=0)
    vram_mb: int = Field(0, ge=0)
    disk_free_mb: int | None = Field(None, ge=0)
    models_local: list[str] = []


class Assignment(BaseModel):
    model: str


class JoinResponse(BaseModel):
    decision: Literal["accepted", "standby", "refused"]
    reason: str
    machine_id: str
    machine_token: str | None = None          # accepted et standby (la réserve envoie aussi des signes de vie)
    tunnel_port: int | None = None            # accepted
    assignment: Assignment | None = None      # accepted
    heartbeat_interval_s: int | None = None   # accepted (15) et standby (60)


# --- /v1/ready ---------------------------------------------------------------

class ReadyRequest(_Entree):
    model: str
    tunnel_port: int


class ReadyResponse(BaseModel):
    status: Literal["registered", "test_failed"]
    reason: str


# --- /v1/heartbeat -----------------------------------------------------------

class HeartbeatRequest(_Entree):
    status: str | None = None    # état vu par l'agent, informatif
    model: str | None = None


class HeartbeatResponse(BaseModel):
    action: Literal["none", "activate", "release", "shutdown"]
    model: str | None = None          # activate
    tunnel_port: int | None = None    # activate
    heartbeat_interval_s: int
    reason: str | None = None


# --- /v1/leave ---------------------------------------------------------------

class LeaveResponse(BaseModel):
    status: Literal["left"] = "left"


# --- erreurs -----------------------------------------------------------------

class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody
