#!/usr/bin/env bash
# Prépare l'archive d'installation d'un nœud. À lancer sur le serveur central, sans sudo,
# avec le compte qui recevra les tunnels SSH.
set -euo pipefail
umask 077   # tout ce qui est créé ici contient potentiellement un secret

usage() {
    cat <<'FIN'
Usage : ./preparer_noeud.sh <nom> [options]
  <nom>              minuscules, chiffres et tirets (ex. tp-01)
  --adresse HOTE     adresse du serveur vue par le nœud (défaut : IP détectée)
  --port-ssh PORT    port SSH du serveur (défaut : 22)
  --remplacer        si le nœud existe déjà, révoque son ancienne clé
Produit deploiement/noeud-<nom>.tar.gz, qui contient des secrets.
FIN
}
erreur() { echo "ERREUR : $*" >&2; exit 1; }
attention() { echo "ATTENTION : $*" >&2; }

ICI=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
RACINE=$(dirname "$ICI")
ENV_COORD="$RACINE/coordinateur/.env"

nom="" adresse="" port_ssh=22 remplacer=non
while [ $# -gt 0 ]; do
    case "$1" in
        --adresse)   [ $# -ge 2 ] || erreur "--adresse attend une valeur"; adresse=$2; shift ;;
        --port-ssh)  [ $# -ge 2 ] || erreur "--port-ssh attend une valeur"; port_ssh=$2; shift ;;
        --remplacer) remplacer=oui ;;
        -h|--help)   usage; exit 0 ;;
        -*)          usage >&2; erreur "option inconnue : $1" ;;
        *)           [ -z "$nom" ] || erreur "un seul nom attendu"; nom=$1 ;;
    esac
    shift
done

# --- vérifications -------------------------------------------------------------
[ -n "$nom" ] || { usage >&2; exit 1; }
[[ $nom =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || erreur "nom invalide : minuscules, chiffres et tirets, 31 caractères max"
[[ $port_ssh =~ ^[0-9]{1,5}$ ]] || erreur "port SSH invalide"
[ "$(id -u)" -ne 0 ] || erreur "à lancer sans sudo, avec le compte qui recevra les tunnels"
[ -r "$ENV_COORD" ] || erreur "$ENV_COORD introuvable : configurer d'abord le coordinateur"
for cmd in python3 ssh-keygen tar flock; do
    command -v "$cmd" >/dev/null || erreur "commande manquante : $cmd"
done

if [ -z "$adresse" ]; then
    # Adresse de l'interface de sortie ; aucun paquet n'est envoyé.
    adresse=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n1)
    [ -n "$adresse" ] || erreur "IP du serveur non détectée : utiliser --adresse"
fi
[[ $adresse =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || erreur "adresse invalide : $adresse"

mkdir -p "$HOME/.ssh"
cles="$HOME/.ssh/authorized_keys"
marque="sir-noeud:$nom"
existe=non
if [ -f "$cles" ] && awk -v m="$marque" '$NF == m {t=1} END {exit !t}' "$cles"; then
    existe=oui
    [ "$remplacer" = oui ] || erreur "le nœud $nom existe déjà : --remplacer pour révoquer son ancienne clé"
fi

# --- contenu de l'archive --------------------------------------------------------
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
noeud="$tmp/noeud-$nom"
mkdir -p "$noeud/sir_daemon"

cp "$RACINE"/daemon/sir_daemon/*.py "$noeud/sir_daemon/"   # le code seul : jamais daemon/.env
cp "$ICI/install.sh" "$ICI/uninstall.sh" "$noeud/"
chmod 755 "$noeud/install.sh" "$noeud/uninstall.sh"
ssh-keygen -q -t ed25519 -N "" -C "$marque" -f "$noeud/cle_ssh"

cible="$(id -un)@$adresse"; hote_connu=$adresse
if [ "$port_ssh" != 22 ]; then cible="$cible:$port_ssh"; hote_connu="[$adresse]:$port_ssh"; fi

# Identité du serveur : le nœud refusera un serveur qui n'a pas ces clés.
for f in /etc/ssh/ssh_host_*_key.pub; do
    [ -r "$f" ] && awk -v h="$hote_connu" '{print h, $1, $2}' "$f"
done > "$noeud/known_hosts"
[ -s "$noeud/known_hosts" ] || erreur "clés publiques du serveur SSH introuvables dans /etc/ssh (openssh-server installé ?)"

# Python lit et écrit le jeton directement : il ne passe ni par l'écran ni par un argument de commande.
# Seuls le port du coordinateur et les ports de tunnel sont renvoyés au script.
infos=$(python3 - "$ENV_COORD" "$noeud/.env" "$nom" "$cible" <<'PY'
import shlex, sys

source, sortie, nom, cible = sys.argv[1:]
valeurs = {}
for ligne in open(source, encoding="utf-8-sig"):
    ligne = ligne.strip()
    if not ligne or ligne.startswith("#"):
        continue
    cle, sep, v = ligne.removeprefix("export ").partition("=")
    if not sep:
        continue
    v = v.strip()
    if v[:1] in ("'", '"') and v.find(v[0], 1) > 0:
        v = v[1:v.find(v[0], 1)]
    else:
        v = v.split(" #")[0].strip()
    valeurs[cle.strip()] = v

jeton = valeurs.get("SIR_COORD_ENROLL_TOKEN", "")
if not jeton or "a-remplacer" in jeton:
    sys.exit("ERREUR : SIR_COORD_ENROLL_TOKEN absent ou non remplacé dans coordinateur/.env")
try:
    port = int(valeurs.get("SIR_COORD_PORT") or 8000)
    debut, _, fin = (valeurs.get("SIR_COORD_TUNNEL_PORTS") or "20001-20050").partition("-")
    debut, fin = int(debut), int(fin or debut)
except ValueError:
    sys.exit("ERREUR : SIR_COORD_PORT ou SIR_COORD_TUNNEL_PORTS invalide dans coordinateur/.env")
if not 1024 <= debut <= fin <= 65535 or fin - debut >= 500:
    sys.exit("ERREUR : SIR_COORD_TUNNEL_PORTS invalide (500 ports au maximum)")

with open(sortie, "w", encoding="utf-8") as f:
    f.write(f"""# Généré par preparer_noeud.sh pour le nœud {nom}. Contient un secret : ne pas diffuser.
SIR_COORDINATOR_URL=http://127.0.0.1:{port}
SIR_ENROLL_TOKEN={shlex.quote(jeton)}
SIR_SSH_TARGET={cible}
SIR_SSH_KEY=/opt/sir-agent/cle_ssh
SIR_OLLAMA_URL=http://127.0.0.1:11434
SIR_COORDINATOR_LOCAL_PORT=18000
SIR_MODEL_PULL_TIMEOUT_S=1800
SIR_RETRY_DELAY_S=30
SIR_HEARTBEAT_FALLBACK_S=15
""")
print(port, debut, fin)
PY
)
read -r port_coord debut fin <<<"$infos"

# --- clé publique, avec le strict nécessaire ---------------------------------------
# restrict : tout est interdit (terminal, agent, X11...) ; on ne rouvre que les redirections de ports,
# limitées au coordinateur (-L) et aux ports de tunnel (-R). command= empêche d'exécuter quoi que ce soit.
# "localhost" est le nom que le client ssh envoie pour un -R sans adresse d'écoute.
options="restrict,port-forwarding,command=\"/usr/sbin/nologin\",permitopen=\"127.0.0.1:$port_coord\""
for ((p = debut; p <= fin; p++)); do options+=",permitlisten=\"localhost:$p\""; done
ligne="$options $(cat "$noeud/cle_ssh.pub")"
rm "$noeud/cle_ssh.pub"

archive="$ICI/noeud-$nom.tar.gz"
tar -C "$tmp" --owner=0 --group=0 -czf "$tmp/archive.tar.gz" "noeud-$nom"

# L'ancienne clé n'est révoquée qu'une fois la nouvelle archive prête.
[ "$existe" = non ] || "$ICI/retirer_noeud.sh" "$nom"
(
    flock 9
    [ ! -f "$cles" ] || cp -p "$cles" "$cles.sir-sauvegarde"
    touch "$cles"; chmod 600 "$cles"
    # Fichier sans saut de ligne final : ne pas coller la nouvelle clé à la dernière.
    if [ -s "$cles" ] && [ -n "$(tail -c1 "$cles")" ]; then echo >> "$cles"; fi
    printf '%s\n' "$ligne" >> "$cles"
) 9>"$HOME/.ssh/.sir-verrou"
mv -f "$tmp/archive.tar.gz" "$archive"

# --- bilan -------------------------------------------------------------------------
cat <<FIN
Nœud $nom prêt.
  Archive   : $archive
  Serveur   : $cible
  Autorisé  : coordinateur 127.0.0.1:$port_coord, ports de tunnel $debut-$fin, aucun shell

Sur la machine du nœud :
  tar xzf noeud-$nom.tar.gz && cd noeud-$nom && sudo ./install.sh

L'archive contient la clé privée et le jeton d'enrôlement : transfert par clé USB ou scp, puis à supprimer.
FIN

if ! grep -qsiE '^[[:space:]]*ClientAliveInterval[[:space:]]+[1-9]' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf; then
    attention "sshd-sir.conf n'est pas installé : un nœud débranché peut bloquer son port (README, « Préparer le serveur »)."
fi
if command -v ss >/dev/null && ! ss -ltn | grep -qE "[:.]${port_ssh}[[:space:]]"; then
    attention "rien n'écoute sur le port SSH $port_ssh de ce serveur."
fi
if grep -qi microsoft /proc/version 2>/dev/null; then
    attention "serveur sous WSL : le pare-feu Windows doit laisser entrer le port $port_ssh, et $adresse peut changer."
fi
