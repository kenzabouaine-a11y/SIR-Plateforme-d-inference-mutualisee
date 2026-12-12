#!/usr/bin/env bash
# Révoque un nœud : supprime sa clé de authorized_keys et ferme son tunnel s'il est ouvert.
# À lancer sur le serveur central, sans sudo, avec le même compte que preparer_noeud.sh.
set -euo pipefail
umask 077

erreur() { echo "ERREUR : $*" >&2; exit 1; }

case "${1:-}" in
    -h|--help) echo "Usage : ./retirer_noeud.sh <nom>"; exit 0 ;;
esac
[ $# -eq 1 ] || erreur "usage : ./retirer_noeud.sh <nom>"
nom=$1
[[ $nom =~ ^[a-z0-9][a-z0-9-]{0,30}$ ]] || erreur "nom invalide"
[ "$(id -u)" -ne 0 ] || erreur "à lancer sans sudo, avec le compte qui reçoit les tunnels"

ICI=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
cles="$HOME/.ssh/authorized_keys"
marque="sir-noeud:$nom"
[ -f "$cles" ] || erreur "$cles n'existe pas"

# Comparaison exacte du commentaire final : retirer "tp-1" ne touche pas "tp-10".
lignes=$(awk -v m="$marque" '$NF == m' "$cles")
if [ -z "$lignes" ]; then
    echo "Nœuds connus :" >&2
    awk '$NF ~ /^sir-noeud:/ {sub(/^sir-noeud:/, "", $NF); print "  " $NF}' "$cles" >&2
    erreur "aucun nœud $nom dans $cles"
fi
empreintes=$(awk '{print $(NF-2), $(NF-1)}' <<<"$lignes" | ssh-keygen -lf - | awk '{print $2}')

(
    flock 9
    cp -p "$cles" "$cles.sir-sauvegarde"
    nouveau=$(mktemp "$HOME/.ssh/.sir-cles.XXXXXX")
    awk -v m="$marque" '$NF != m' "$cles" > "$nouveau"
    cat "$nouveau" > "$cles"   # garde les droits (et le lien éventuel) du fichier d'origine
    rm -f "$nouveau"
) 9>"$HOME/.ssh/.sir-verrou"
echo "Clé du nœud $nom supprimée : il ne peut plus se reconnecter."

# Une connexion déjà ouverte survit à la suppression de la clé. Le journal de sshd donne, pour chaque
# connexion acceptée, l'empreinte de la clé et le PID ; le processus fils appartient à notre compte.
if ! journal=$(journalctl -q -b -t sshd -t sshd-session --no-pager 2>/dev/null) || [ -z "$journal" ]; then
    echo "ATTENTION : journal SSH illisible. Si le nœud est connecté, son tunnel reste ouvert." >&2
    echo "  Pour fermer TOUTES les connexions SSH de ce compte : pkill -u $(id -un) -x 'sshd|sshd-session'" >&2
else
    fermees=0
    while read -r empreinte; do
        for pid in $(grep -F "Accepted publickey" <<<"$journal" | grep -F "$empreinte" \
                     | sed -nE 's/.*sshd(-session)?\[([0-9]+)\]: .*/\2/p' | sort -u); do
            if pkill -u "$(id -u)" -P "$pid" -x 'sshd|sshd-session'; then fermees=$((fermees + 1)); fi
        done
    done <<<"$empreintes"
    echo "Connexions ouvertes fermées : $fermees."
    echo "Si le nœud était actif, le coordinateur le retire de LiteLLM après 3 signes de vie manqués."
fi

if [ -f "$ICI/noeud-$nom.tar.gz" ]; then
    rm -f "$ICI/noeud-$nom.tar.gz"
    echo "Archive noeud-$nom.tar.gz supprimée (clé révoquée, elle ne sert plus)."
fi
