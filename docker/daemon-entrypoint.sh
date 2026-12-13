#!/bin/sh
set -eu

# Docker bind mounts preserve host ownership; the container runs as root and
# OpenSSH refuses to use a private key owned by another UID.
if [ -r /run/secrets/agent_key ]; then
    install -m 0600 /run/secrets/agent_key /root/.ssh/sir-agent-key
    export SIR_SSH_KEY=/root/.ssh/sir-agent-key
    if [ -r /run/secrets/agent_key.pub ]; then
        install -m 0644 /run/secrets/agent_key.pub /root/.ssh/sir-agent-key.pub
    fi
fi

ollama serve &
OLLAMA_PID=$!
AGENT_PID=

cleanup() {
    [ -z "$AGENT_PID" ] || kill "$AGENT_PID" 2>/dev/null || true
    kill "$OLLAMA_PID" 2>/dev/null || true
    [ -z "$AGENT_PID" ] || wait "$AGENT_PID" 2>/dev/null || true
    wait "$OLLAMA_PID" 2>/dev/null || true
}
trap cleanup INT TERM EXIT

attempt=0
until curl -fsS http://127.0.0.1:11434/api/version >/dev/null; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 60 ]; then
        echo 'Ollama failed to start' >&2
        exit 1
    fi
    sleep 2
done

python3 -m sir_daemon &
AGENT_PID=$!
while kill -0 "$OLLAMA_PID" 2>/dev/null && kill -0 "$AGENT_PID" 2>/dev/null; do
    sleep 2
done
exit 1
