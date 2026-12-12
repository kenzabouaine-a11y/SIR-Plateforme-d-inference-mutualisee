#!/usr/bin/env bash
# Installe (ou met à jour) l'agent SIR sur un nœud Ubuntu. À lancer avec sudo depuis l'archive extraite.
set -euo pipefail
umask 022

DEST=/opt/sir-agent
COMPTE=sir-agent
UNITE=/etc/systemd/system/sir-agent.service
PROXY_OLLAMA=/etc/systemd/system/ollama.service.d/sir-proxy.conf
SANS_PROXY="localhost,127.0.0.1,::1"

usage() {
    cat <<'FIN'
Usage : sudo ./install.sh [options]
  --proxy URL             proxy à utiliser (défaut : http_proxy, puis /etc/environment)
  --sans-demarrage-auto   installe le service sans l'activer au démarrage ni le lancer :
                          sudo systemctl start sir-agent
Relançable : l'identité de la machine est conservée.
FIN
}
erreur() { echo "ERREUR : $*" >&2; exit 1; }
attention() { echo "ATTENTION : $*" >&2; }
etape() { echo "==> $*"; }

# Proxy : --proxy, sinon l'environnement, sinon /etc/environment (sudo efface http_proxy par défaut).
trouver_proxy() {
    local v valeur
    for v in https_proxy HTTPS_PROXY http_proxy HTTP_PROXY; do
        if [ -n "${!v:-}" ]; then echo "${!v}"; return; fi
    done
    [ -r /etc/environment ] || return 0
    for v in https_proxy HTTPS_PROXY http_proxy HTTP_PROXY; do
        valeur=$(sed -nE "s/^[[:space:]]*(export[[:space:]]+)?$v=[\"']?([^\"']*)[\"']?[[:space:]]*\$/\2/p" /etc/environment | tail -n1)
        if [ -n "$valeur" ]; then echo "$valeur"; return; fi
    done
}

installer_paquets() {
    local paquets=()
    command -v python3 >/dev/null || paquets+=(python3)
    command -v ssh >/dev/null || paquets+=(openssh-client)
    command -v curl >/dev/null || paquets+=(curl ca-certificates)
    if ! command -v ollama >/dev/null && ! command -v zstd >/dev/null; then paquets+=(zstd); fi
    [ ${#paquets[@]} -gt 0 ] || return 0
    etape "Installation de : ${paquets[*]}"
    apt-get update -q
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${paquets[@]}"
}

installer_ollama() {
    if command -v ollama >/dev/null; then
        etape "Ollama déjà présent"
        return
    fi
    etape "Installation d'Ollama (script officiel)"
    curl -fsSL https://ollama.com/install.sh -o "$TMP/ollama.sh" \
        || erreur "téléchargement d'Ollama impossible : réseau, ou proxy à préciser avec --proxy"
    sh "$TMP/ollama.sh"
    command -v ollama >/dev/null || erreur "l'installation d'Ollama a échoué"
}

# C'est le service Ollama qui télécharge les modèles, pas la commande `ollama pull` : le proxy doit être chez lui.
configurer_ollama() {
    if ! systemctl cat ollama.service >/dev/null 2>&1; then
        attention "pas de service systemd ollama : c'est à vous de lancer Ollama (et de lui donner le proxy)"
        return
    fi
    if [ -n "$PROXY" ]; then
        local valeur=${PROXY//%/%%}   # % est spécial dans un fichier systemd
        printf '# Créé par install.sh (agent SIR)\n[Service]\nEnvironment="HTTPS_PROXY=%s"\nEnvironment="NO_PROXY=%s"\n' \
            "$valeur" "$SANS_PROXY" > "$TMP/sir-proxy.conf"
        if ! cmp -s "$TMP/sir-proxy.conf" "$PROXY_OLLAMA"; then
            etape "Proxy ajouté au service Ollama"
            install -D -m 600 "$TMP/sir-proxy.conf" "$PROXY_OLLAMA"   # 600 : peut contenir un mot de passe
            systemctl daemon-reload
            systemctl restart ollama.service
        fi
    fi
    systemctl start ollama.service
}

attendre_ollama() {
    for _ in $(seq 30); do
        if curl -fsS --noproxy '*' -m 2 -o /dev/null http://127.0.0.1:11434/api/version 2>/dev/null; then return; fi
        sleep 1
    done
    attention "Ollama ne répond pas sur 127.0.0.1:11434 (journalctl -u ollama)"
}

copier_agent() {
    getent passwd "$COMPTE" >/dev/null || \
        useradd --system --user-group --home-dir "$DEST/etat" --no-create-home --shell /usr/sbin/nologin "$COMPTE"

    install -d -o root -g "$COMPTE" -m 750 "$DEST"
    install -d -o "$COMPTE" -g "$COMPTE" -m 700 "$DEST/etat" "$DEST/etat/.ssh"   # identité : jamais effacée ici

    rm -rf "$DEST/sir_daemon.nouveau"
    install -d -o root -g "$COMPTE" -m 750 "$DEST/sir_daemon.nouveau"
    install -o root -g "$COMPTE" -m 640 "$SOURCE"/sir_daemon/*.py "$DEST/sir_daemon.nouveau/"
    rm -rf "$DEST/sir_daemon"
    mv "$DEST/sir_daemon.nouveau" "$DEST/sir_daemon"

    install -o "$COMPTE" -g "$COMPTE" -m 600 "$SOURCE/.env" "$DEST/.env"
    install -o "$COMPTE" -g "$COMPTE" -m 600 "$SOURCE/cle_ssh" "$DEST/cle_ssh"
    install -o "$COMPTE" -g "$COMPTE" -m 600 "$SOURCE/known_hosts" "$DEST/etat/.ssh/known_hosts"
    install -o root -g root -m 755 "$SOURCE/uninstall.sh" "$DEST/uninstall.sh"
}

ecrire_service() {
    # KillSignal=SIGINT : l'agent n'envoie /v1/leave que sur Ctrl+C.
    # KillMode=mixed : le signal ne va qu'à l'agent, son tunnel ssh reste ouvert le temps du leave.
    cat > "$UNITE" <<FIN
[Unit]
Description=Agent SIR (nœud d'inférence)
After=network-online.target ollama.service
Wants=network-online.target ollama.service
StartLimitIntervalSec=0

[Service]
User=$COMPTE
Group=$COMPTE
WorkingDirectory=$DEST
Environment=SIR_AGENT_CONFIG=$DEST/etat/agent.json
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/lib/wsl/lib
ExecStart=/usr/bin/python3 -m sir_daemon
Restart=always
RestartSec=10
KillSignal=SIGINT
KillMode=mixed
TimeoutStopSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths=$DEST/etat

[Install]
WantedBy=multi-user.target
FIN
    chmod 644 "$UNITE"
    systemctl daemon-reload
}

verifier_serveur() {
    local cible hote port=22
    cible=$(sed -n 's/^SIR_SSH_TARGET=//p' "$SOURCE/.env")
    hote=${cible#*@}
    if [[ $hote == *:* ]]; then port=${hote##*:}; hote=${hote%:*}; fi
    if timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$hote" "$port" 2>/dev/null; then
        etape "Serveur $hote:$port joignable"
    else
        attention "serveur $hote:$port injoignable (réseau, VPN, pare-feu ?). L'agent réessaiera tout seul."
    fi
}

attendre_admission() {
    local depuis=$1 ligne
    for _ in $(seq 30); do
        ligne=$(journalctl -q -u sir-agent --since "$depuis" -o cat --no-pager 2>/dev/null | grep -m1 'Admission ' || true)
        if [ -n "$ligne" ]; then echo "    $ligne"; return; fi
        sleep 1
    done
    attention "pas encore de réponse du coordinateur : sudo journalctl -u sir-agent -f"
}

main() {
    local demarrage_auto=oui etait_actif=non depuis
    PROXY=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --proxy) [ $# -ge 2 ] || erreur "--proxy attend une URL"; PROXY=$2; shift ;;
            --sans-demarrage-auto) demarrage_auto=non ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; erreur "option inconnue : $1" ;;
        esac
        shift
    done

    [ "$(id -u)" -eq 0 ] || erreur "à lancer avec sudo"
    command -v apt-get >/dev/null && command -v systemctl >/dev/null || erreur "Ubuntu avec systemd requis"
    SOURCE=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
    for f in sir_daemon/__main__.py .env cle_ssh known_hosts uninstall.sh; do
        [ -f "$SOURCE/$f" ] || erreur "$f absent : lancer install.sh depuis l'archive faite par preparer_noeud.sh"
    done
    TMP=$(mktemp -d)
    trap 'rm -rf "$TMP"' EXIT

    [ -n "$PROXY" ] || PROXY=$(trouver_proxy)
    if [ -n "$PROXY" ]; then
        [[ $PROXY == *://* ]] || PROXY="http://$PROXY"
        [[ $PROXY =~ ^[A-Za-z0-9+]+://[^[:space:]\"\'\\]+$ ]] || erreur "URL de proxy invalide"
        export http_proxy=$PROXY https_proxy=$PROXY no_proxy=$SANS_PROXY
        echo "Proxy : $(sed -E 's#//[^/@]*@#//***@#' <<<"$PROXY")"
    else
        echo "Proxy : aucun (sinon : --proxy URL)"
    fi

    installer_paquets
    installer_ollama
    configurer_ollama
    attendre_ollama

    # La nouvelle configuration est validée AVANT de toucher à une installation qui marche.
    (cd "$SOURCE" && SIR_AGENT_CONFIG="$TMP/agent.json" PYTHONDONTWRITEBYTECODE=1 \
        python3 -m sir_daemon --check-config >/dev/null) || erreur "configuration de l'agent invalide, rien n'a été modifié"

    if systemctl is-active --quiet sir-agent.service; then
        etait_actif=oui
        etape "Arrêt de l'agent en place"
        systemctl stop sir-agent.service
    fi
    etape "Copie de l'agent dans $DEST"
    copier_agent
    ecrire_service
    verifier_serveur

    depuis=$(date '+%Y-%m-%d %H:%M:%S')
    if [ "$demarrage_auto" = oui ]; then
        etape "Service sir-agent : activé au démarrage"
        systemctl enable sir-agent.service
    else
        etape "Service sir-agent : pas de démarrage automatique"
        systemctl disable sir-agent.service
    fi
    # Sans démarrage automatique, on ne relance que s'il tournait déjà avant la mise à jour.
    if [ "$demarrage_auto" = oui ] || [ "$etait_actif" = oui ]; then
        systemctl start sir-agent.service
        attendre_admission "$depuis"
        systemctl is-active --quiet sir-agent.service || erreur "le service ne tient pas : journalctl -u sir-agent"
        echo "Agent démarré."
    else
        echo "Agent installé, non démarré. Pour le lancer : sudo systemctl start sir-agent"
    fi
    echo "Journal : sudo journalctl -u sir-agent -f"
    echo "Supprimer maintenant l'archive et ce dossier : ils contiennent des secrets."
}

main "$@"
