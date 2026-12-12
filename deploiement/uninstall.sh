#!/usr/bin/env bash
# Retire l'agent SIR du nœud. Ollama, ses modèles et son réglage de proxy sont conservés.
set -euo pipefail

main() {   # dans une fonction : bash a tout lu avant que le script ne s'efface lui-même
    [ "$(id -u)" -eq 0 ] || { echo "ERREUR : à lancer avec sudo" >&2; exit 1; }
    cd /

    if [ -f /etc/systemd/system/sir-agent.service ]; then
        echo "==> Arrêt du service (l'agent prévient le coordinateur)"
        systemctl disable --now sir-agent.service || echo "ATTENTION : arrêt du service incomplet" >&2
        rm -f /etc/systemd/system/sir-agent.service
        systemctl daemon-reload
        systemctl reset-failed sir-agent.service 2>/dev/null || true
    fi
    rm -rf /opt/sir-agent
    if getent passwd sir-agent >/dev/null; then userdel sir-agent; fi

    echo "Agent SIR supprimé. Ollama et ses modèles sont conservés."
    echo "Sur le serveur, révoquer aussi la clé : ./retirer_noeud.sh <nom>"
}

main "$@"
