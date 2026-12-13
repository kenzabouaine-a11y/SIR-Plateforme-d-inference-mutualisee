#!/bin/bash
set -Eeuo pipefail

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=coord_password="$SIR_COORD_DB_PASSWORD" \
  --set=litellm_password="$LITELLM_DB_PASSWORD" <<'SQL'
CREATE ROLE sir_coord LOGIN PASSWORD :'coord_password';
CREATE DATABASE sir_coord OWNER sir_coord;
CREATE ROLE litellm LOGIN PASSWORD :'litellm_password';
CREATE DATABASE litellm OWNER litellm;
SQL
