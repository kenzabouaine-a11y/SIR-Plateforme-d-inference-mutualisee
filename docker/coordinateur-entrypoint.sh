#!/bin/sh
set -eu

# Generate persistent SSH host keys (mounted volume) and install the agent key.
mkdir -p /var/lib/ssh-host-keys /run/sshd /home/sir-tunnel/.ssh
for keytype in ed25519 rsa; do
    key="/var/lib/ssh-host-keys/ssh_host_${keytype}_key"
    if [ ! -s "$key" ]; then
        ssh-keygen -q -t "$keytype" -N '' -f "$key"
    fi
    chmod 600 "$key"
done
cp /var/lib/ssh-host-keys/ssh_host_* /etc/ssh/
chmod 600 /etc/ssh/ssh_host_*_key
chmod 644 /etc/ssh/ssh_host_*_key.pub
chown root:root /etc/ssh/ssh_host_*_key /etc/ssh/ssh_host_*_key.pub

if [ ! -r /run/secrets/agent_authorized_keys ]; then
    echo 'Missing docker/secrets/agent_authorized_keys (create with docker/setup-local.sh)' >&2
    exit 2
fi
install -o sir-tunnel -g sir-tunnel -m 0700 -d /home/sir-tunnel/.ssh
install -o sir-tunnel -g sir-tunnel -m 0600 /run/secrets/agent_authorized_keys /home/sir-tunnel/.ssh/authorized_keys
# PermitListen accepts exact host:port entries; allow only the configured tunnel pool.
PERMIT_LISTEN=""
port=20001
while [ "$port" -le 20050 ]; do
    PERMIT_LISTEN="${PERMIT_LISTEN}${PERMIT_LISTEN:+ }localhost:${port}"
    port=$((port + 1))
done
sed -i '/^PermitListen /d' /etc/ssh/sshd_config
printf '\nPermitListen %s\n' "$PERMIT_LISTEN" >> /etc/ssh/sshd_config
/usr/sbin/sshd -t

# LiteLLM and the coordinator share this network namespace; reverse forwards terminate here.
/usr/sbin/sshd
litellm --host 0.0.0.0 --port 4000 --config /app/litellm_config.yaml &
LITELLM_PID=$!
attempt=0
until curl -fsS -H "Authorization: Bearer ${SIR_COORD_MASTER_KEY}" http://127.0.0.1:4000/health/liveliness >/dev/null; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 60 ] || ! kill -0 "$LITELLM_PID" 2>/dev/null; then
        echo 'LiteLLM failed to become ready' >&2
        kill "$LITELLM_PID" 2>/dev/null || true
        exit 1
    fi
    sleep 2
done
python -m sir_coord &
COORD_PID=$!

cleanup() {
    kill "$COORD_PID" "$LITELLM_PID" 2>/dev/null || true
    wait "$COORD_PID" "$LITELLM_PID" 2>/dev/null || true
}
trap cleanup INT TERM EXIT

# Fail the container if either service exits; Compose restart policy handles recovery.
while kill -0 "$COORD_PID" 2>/dev/null && kill -0 "$LITELLM_PID" 2>/dev/null; do
    sleep 2
done
exit 1
