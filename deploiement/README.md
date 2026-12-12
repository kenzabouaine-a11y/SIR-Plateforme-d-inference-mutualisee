# Déploiement d'un nœud SIR

Ajouter une machine (un **nœud**) à la plateforme en deux commandes, sans éditer de `.env` ni copier de clé.

| Script | Où | Rôle |
|---|---|---|
| `preparer_noeud.sh <nom>` | serveur, sans sudo | crée la clé du nœud et l'archive `noeud-<nom>.tar.gz` |
| `install.sh` | nœud, avec sudo | installe ou met à jour Ollama, l'agent et son service |
| `uninstall.sh` | nœud, avec sudo | retire l'agent |
| `retirer_noeud.sh <nom>` | serveur, sans sudo | révoque la clé et ferme le tunnel |

## Préparer le serveur (une seule fois)

1. Le coordinateur est configuré : `coordinateur/.env` est rempli (voir [son README](../coordinateur/README.md)).
2. Le serveur SSH est installé (`sudo apt install openssh-server`) et les nœuds peuvent joindre son port 22.
3. Installer les réglages SSH des tunnels :

```bash
sudo install -m 644 deploiement/sshd-sir.conf /etc/ssh/sshd_config.d/sir-tunnels.conf
sudo sshd -t && sudo systemctl restart ssh
```

Sans ce réglage, le port d'un nœud débranché peut rester bloqué longtemps, et la machine de réserve qui le reçoit n'arrive pas à ouvrir son tunnel.

**Serveur sous WSL** : le pare-feu Windows doit aussi laisser entrer le port 22.

## Ajouter un nœud

Sur le serveur, avec le compte qui recevra les tunnels :

```bash
cd deploiement
./preparer_noeud.sh tp-01
```

Transférer `noeud-tp-01.tar.gz` par clé USB ou `scp`, puis sur le nœud (Ubuntu) :

```bash
tar xzf noeud-tp-01.tar.gz && cd noeud-tp-01
sudo ./install.sh
```

Le script affiche la réponse du coordinateur (`Admission accepted`, `standby` ou `refused`, avec la raison).

**Supprimer ensuite l'archive et le dossier extrait**, sur le nœud, la clé USB et le serveur : ils contiennent la clé privée et le jeton d'enrôlement. Une archive = une machine.

Options de `preparer_noeud.sh` :

- `--adresse HOTE` : adresse du serveur vue par le nœud. Par défaut, l'IP détectée. **Si cette IP change, il faut refaire les archives** : préférer un nom DNS quand il y en a un.
- `--port-ssh PORT` : si le serveur SSH n'écoute pas sur 22.
- `--remplacer` : refait l'archive d'un nœud existant et révoque son ancienne clé.

Options de `install.sh` :

- `--sans-demarrage-auto` : installe le service sans l'activer au démarrage ni le lancer (PC personnel, par exemple). On le lance avec `sudo systemctl start sir-agent` et on l'arrête avec `sudo systemctl stop sir-agent`.
- `--proxy URL` : voir ci-dessous.

## Proxy de l'INSA

`install.sh` cherche le proxy dans `--proxy`, puis `http_proxy` / `https_proxy`, puis `/etc/environment`. `sudo` efface `http_proxy` par défaut, donc si la première ligne affiche `Proxy : aucun` :

```bash
sudo ./install.sh --proxy http://proxy.exemple.fr:3128
```

Le proxy sert à l'installation et au service Ollama, car c'est ce service qui télécharge les modèles. Il est écrit dans `/etc/systemd/system/ollama.service.d/sir-proxy.conf`. Si la machine change de réseau, supprimer ce fichier puis lancer `sudo systemctl daemon-reload && sudo systemctl restart ollama`.

L'agent, lui, n'utilise jamais le proxy : il joint le serveur directement en SSH.

## Mettre à jour un nœud

Refaire une archive avec `--remplacer`, puis relancer `install.sh` sur le nœud. L'agent en place s'arrête proprement, le code, la clé et le `.env` sont remplacés, et l'identité de la machine est conservée : le coordinateur la reconnaît.

Dès `--remplacer`, l'ancienne clé ne marche plus : le nœud est hors service jusqu'à la réinstallation.

Le choix du démarrage automatique n'est pas mémorisé : redonner `--sans-demarrage-auto` si besoin. Si l'agent tournait avant la mise à jour, il est relancé dans tous les cas.

## Retirer un nœud

```bash
sudo /opt/sir-agent/uninstall.sh      # sur le nœud
./retirer_noeud.sh tp-01              # sur le serveur
```

Si la machine est perdue ou volée, `retirer_noeud.sh` suffit : le coordinateur n'est joignable que par le tunnel, donc sans clé valide le jeton ne sert à rien. Par prudence, changer aussi `SIR_COORD_ENROLL_TOKEN`, qui est commun à tous les nœuds (il faut alors refaire leurs archives).

`uninstall.sh` garde Ollama, ses modèles et son réglage de proxy.

## Ce que la clé d'un nœud permet

Une ligne par nœud dans `~/.ssh/authorized_keys`, marquée `sir-noeud:<nom>` :

- **permis** : joindre le coordinateur (`127.0.0.1:8000`) et ouvrir un des ports de tunnel (`SIR_COORD_TUNNEL_PORTS`) ;
- **interdit** : shell, commandes, `sftp`, et tout autre port ou service du serveur.

L'archive contient aussi l'identité du serveur : le nœud refuse de se connecter à une machine qui se ferait passer pour lui. `authorized_keys` est sauvegardé dans `authorized_keys.sir-sauvegarde` avant chaque modification.

## Sur le nœud

| Emplacement | Contenu |
|---|---|
| `/opt/sir-agent/.env`, `cle_ssh` | configuration et clé, droits 600 |
| `/opt/sir-agent/etat/` | identité de la machine |
| `/etc/systemd/system/sir-agent.service` | le service, sous le compte système `sir-agent` (ni root, ni shell) |

## Dépannage

`sudo journalctl -u sir-agent -f` affiche le journal de l'agent.

| Message | Cause probable |
|---|---|
| `Tunnel indisponible` … `Connection timed out` | serveur injoignable : mauvaise IP, VPN, pare-feu |
| `Permission denied (publickey)` | clé révoquée ou remplacée : refaire une archive |
| `Host key verification failed` | le serveur SSH a été réinstallé : refaire une archive |
| `remote port forwarding failed` | port encore pris par un ancien tunnel : vérifier `sshd-sir.conf` |
| `Coordinateur indisponible` | le coordinateur n'est pas lancé, ou son port a changé |
| `ollama pull a échoué` | proxy manquant dans le service Ollama, ou disque plein |
| `Admission refused` | machine trop petite pour les modèles du catalogue, la raison est affichée |
