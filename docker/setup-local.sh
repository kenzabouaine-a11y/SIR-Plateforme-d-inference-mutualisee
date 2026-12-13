#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
if [[ -e docker/.env || -e daemon/.env ]]; then
  echo 'docker/.env or daemon/.env already exists; back up/remove them before setup.' >&2
  exit 1
fi
mkdir -p docker/secrets
chmod 700 docker/secrets

random_secret() { openssl rand -hex 32; }
write_env() {
  local file="$1"
  if [[ -e "$file" ]]; then
    echo "Refusing to overwrite $file" >&2
    exit 1
  fi
  umask 077
  cat > "$file"
  chmod 600 "$file"
}

COORD_DB_PASSWORD="$(random_secret)"
LITELLM_DB_PASSWORD="$(random_secret)"
POSTGRES_ADMIN_PASSWORD="$(random_secret)"
MASTER_KEY="sk-$(random_secret)"
ENROLL_TOKEN="$(random_secret)"

write_env docker/.env <<EOF
POSTGRES_ADMIN_PASSWORD=$POSTGRES_ADMIN_PASSWORD
SIR_COORD_DB_PASSWORD=$COORD_DB_PASSWORD
LITELLM_DB_PASSWORD=$LITELLM_DB_PASSWORD
SIR_COORD_MASTER_KEY=$MASTER_KEY
SIR_COORD_ENROLL_TOKEN=$ENROLL_TOKEN
EOF

if [[ ! -e docker/secrets/agent_key ]]; then
  ssh-keygen -q -t ed25519 -N '' -C sir-agent-local -f docker/secrets/agent_key
fi
chmod 600 docker/secrets/agent_key
install -m 644 docker/secrets/agent_key.pub docker/secrets/agent_authorized_keys
cat > daemon/.env <<EOF
SIR_COORDINATOR_URL=http://127.0.0.1:8000
SIR_ENROLL_TOKEN=$ENROLL_TOKEN
SIR_SSH_TARGET=sir-tunnel@coordinateur
SIR_SSH_KEY=/run/secrets/agent_key
SIR_OLLAMA_URL=http://127.0.0.1:11434
SIR_COORDINATOR_LOCAL_PORT=18000
SIR_MODEL_PULL_TIMEOUT_S=300
SIR_RETRY_DELAY_S=30
SIR_HEARTBEAT_FALLBACK_S=15
SIR_AGENT_CONFIG=/var/lib/sir-agent/agent.json
EOF
chmod 600 daemon/.env

cat <<'EOF'
Local Docker environment prepared.
Secrets written to docker/.env and docker/secrets/; daemon/.env configured.
Start all services:
  docker compose --env-file docker/.env -f docker/compose.yaml up --build
EOF
