"""Configuration lue depuis coordinateur/.env (variables préfixées SIR_COORD_).

Les variables d'environnement l'emportent sur le fichier. Les secrets sont des SecretStr :
ils n'apparaissent jamais dans les logs ni dans repr().
"""

from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent  # dossier coordinateur/
PLACEHOLDER = "a-remplacer"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", env_file_encoding="utf-8",
                                      env_prefix="SIR_COORD_", extra="ignore")

    master_key: SecretStr
    enroll_token: SecretStr
    database_url: SecretStr               # contient le mot de passe PostgreSQL

    litellm_url: str = "http://127.0.0.1:4000"
    litellm_timeout_s: float = 10

    tunnel_host: str = "127.0.0.1"        # comment LiteLLM joint les ports -R du tunnel
    tunnel_ports: str = "20001-20050"
    ready_timeout_s: float = 30           # test d'Ollama via le tunnel (/v1/ready)

    heartbeat_active_s: int = 15
    heartbeat_standby_s: int = 60
    missed_heartbeats: int = 3            # signes de vie manqués avant de déclarer la machine perdue
    activation_lead_min: int = 10         # activation avant le début d'un créneau de TP

    catalogue_path: Path = BASE_DIR / "catalogue.yaml"
    besoins_path: Path = BASE_DIR / "besoins.yaml"

    host: str = "127.0.0.1"
    port: int = 8000

    @field_validator("master_key", "enroll_token", "database_url")
    @classmethod
    def _pas_de_valeur_exemple(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if not secret or PLACEHOLDER in secret:
            raise ValueError("valeur d'exemple de .env.example : à remplacer dans coordinateur/.env")
        return value

    @field_validator("database_url")
    @classmethod
    def _pilote_psycopg(cls, value: SecretStr) -> SecretStr:
        """postgresql://... -> postgresql+psycopg://... (psycopg 3). SQLite accepté pour les tests."""
        schema, _, reste = value.get_secret_value().partition("://")
        if schema in ("postgresql", "postgres"):
            schema = "postgresql+psycopg"
        if schema not in ("postgresql+psycopg", "sqlite"):
            raise ValueError("attendu : postgresql://utilisateur:mot_de_passe@hote:port/base")
        return SecretStr(f"{schema}://{reste}")

    @field_validator("litellm_url")
    @classmethod
    def _sans_slash_final(cls, value: str) -> str:
        return value.rstrip("/")

    def ports(self) -> list[int]:
        """'20001-20050' -> [20001, ..., 20050]"""
        first, _, last = self.tunnel_ports.partition("-")
        return list(range(int(first), int(last or first) + 1))
