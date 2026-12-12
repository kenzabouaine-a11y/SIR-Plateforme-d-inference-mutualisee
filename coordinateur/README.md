# Coordinateur SIR

Le coordinateur décide quelles machines servent quels modèles, et les inscrit dans LiteLLM.
Il tourne sur le serveur central, à côté de LiteLLM.

```
 étudiants ──► LiteLLM (passerelle, :4000) ──► Ollama des machines (par le tunnel SSH, ports 20001-20050)
                    ▲ /model/new, /model/delete
                    │ (Master Key, localhost)
              Coordinateur (:8000) ◄── agents (clé USB), par -L 8000:127.0.0.1:8000
```

Ce qu'il fait :

- **Catalogue** ([catalogue.yaml](catalogue.yaml)) : les modèles autorisés, avec la VRAM et la RAM minimales et le nombre d'étudiants par instance.
- **Besoins** ([besoins.yaml](besoins.yaml)) : un besoin permanent et des créneaux de TP.
  - Instances nécessaires = arrondi_sup(étudiants / étudiants_par_instance).
  - Un créneau compte dès 10 min avant son début.
- **Admission** : à chaque `join`, il répond `accepted`, `standby` (en réserve) ou `refused`, toujours avec une raison.
- **Registre des machines** : ressources, état et dernier signe de vie de chaque machine. Une machine qui manque 3 signes de vie est déclarée perdue et retirée de LiteLLM.
- **Réserve** : une machine en réserve reçoit `activate` dès qu'il manque une instance (créneau qui commence, machine perdue). Une machine en trop reçoit `release`.
- **Accès à LiteLLM** : c'est le **seul** composant à appeler l'API admin de LiteLLM. La Master Key ne quitte jamais le serveur. Les agents ne parlent jamais à LiteLLM.

Le registre est conservé dans PostgreSQL (base `sir_coord`, table `machines`, créée au démarrage) :

- **Redémarrage du coordinateur** : les machines sont retrouvées avec leur jeton, leur port et leur état. Les machines actives restent dans LiteLLM, sans refaire `join`. Leur délai de 3 signes de vie repart de zéro.
- **Jetons** : seule leur empreinte SHA-256 est enregistrée.
- **PostgreSQL injoignable au démarrage** : le coordinateur refuse de démarrer.
- **PostgreSQL en panne ensuite** : le coordinateur continue en mémoire et rattrape le retard dès que la base répond.
- **Limite** : un seul coordinateur à la fois sur une même base.

## Installation

Python 3.11 ou plus récent, sur le serveur central (WSL ou Linux) :

```bash
cd coordinateur
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Base de données

À faire une seule fois, sur le PostgreSQL du serveur (`createuser` demande le mot de passe à choisir) :

```bash
sudo -u postgres createuser --pwprompt sir_coord
sudo -u postgres createdb --owner=sir_coord sir_coord
```

## Configuration : le `.env`

```bash
cp .env.example .env
chmod 600 .env
```

Puis remplace les valeurs `a-remplacer`. Le coordinateur refuse de démarrer tant qu'il en reste une.

| Variable | Rôle |
|---|---|
| `SIR_COORD_MASTER_KEY` | Master Key de LiteLLM (la même que `LITELLM_MASTER_KEY`) |
| `SIR_COORD_ENROLL_TOKEN` | Jeton d'enrôlement présent sur les clés USB, accepté uniquement par `/v1/join` |
| `SIR_COORD_DATABASE_URL` | `postgresql://sir_coord:<mot de passe>@127.0.0.1:5432/sir_coord` |
| `SIR_COORD_LITELLM_URL` | `http://127.0.0.1:4000` |
| `SIR_COORD_TUNNEL_HOST` | Adresse par laquelle **LiteLLM** joint les ports du tunnel : `127.0.0.1` si LiteLLM tourne directement, `host.docker.internal` s'il tourne dans Docker |
| `SIR_COORD_TUNNEL_PORTS` | `20001-20050`, à garder identique au `PermitListen` de sshd |

Règles :

- **Ne jamais commiter `.env`.** Il est déjà exclu par `.gitignore`.
- **Proxy de la fac** : le coordinateur ignore `http_proxy` et `https_proxy`, car il ne parle qu'à des services locaux. Pour `curl` et `pip`, ajoute `export no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1` à ton `~/.bashrc`.

## Lancement, à côté de LiteLLM

LiteLLM doit tourner sur `127.0.0.1:4000` et PostgreSQL sur `127.0.0.1:5432`.

```bash
cd coordinateur
.venv/bin/python -m sir_coord
```

- Le coordinateur écoute sur **`127.0.0.1:8000`**, en localhost seulement. Les agents l'atteignent par la redirection `-L 8000:127.0.0.1:8000` de leur tunnel SSH.
- Au démarrage, puis toutes les 30 s, il retire de LiteLLM ses entrées qui ne correspondent plus à aucune machine active. Il ne touche jamais aux modèles ajoutés à la main, ni à ceux de l'ancien daemon (`managed_by` différent).
- La documentation interactive de l'API est sur <http://127.0.0.1:8000/docs>.
- Arrêt : Ctrl+C.

## Rejouer la démo avec `faux_agent.py`

[faux_agent.py](faux_agent.py) se comporte comme un agent, sans clé USB ni SSH. Il n'utilise que la bibliothèque standard.

Ce qu'il fait :

- il remplace le `-R` du tunnel par un relais local `127.0.0.1:<tunnel_port>` → Ollama ;
- il enchaîne `join` → `ready` → heartbeats ;
- il applique `activate` et `release` ;
- il fait `leave` à la fin ;
- il n'affiche jamais aucun jeton.

Prérequis :

- Ollama tourne sur `127.0.0.1:11434` et sert `qwen2.5:0.5b` (`ollama pull qwen2.5:0.5b`).
- Les YAML fournis déclarent `qwen2.5:0.5b` comme besoin permanent, soit 1 instance.

```bash
# terminal 1
.venv/bin/python -m sir_coord

# terminal 2 : machine A -> accepted, puis registered dans LiteLLM
.venv/bin/python faux_agent.py --duree 0 --sans-leave --hardware-id faux-agent-A

# terminal 3 : machine B -> standby (le besoin est couvert)
.venv/bin/python faux_agent.py --duree 0 --sans-leave --hardware-id faux-agent-B
```

Pour simuler une panne : `pkill -9 -f faux-agent-A`. C'est comme si on débranchait la machine.

- Environ 45 s plus tard, le coordinateur écrit `Machine perdue : faux-agent-A` et retire son entrée de LiteLLM.
- Au heartbeat suivant de B (toutes les 60 s en réserve), B reçoit `action: activate`. Il fait `ready`, puis apparaît dans LiteLLM à la place de A.

Autres options : `--duree 60` (fait `leave` au bout de 60 s), `--vram-mb 8192 --ram-mb 16384`, `--ollama-port`.
Pour voir ce que contient LiteLLM :
`curl -s http://127.0.0.1:4000/model/info -H "x-litellm-api-key: $LITELLM_MASTER_KEY"`.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests -v
```

LiteLLM, Ollama et l'horloge sont simulés, et le registre utilise une base SQLite temporaire : les tests ne font aucun appel réseau et ne touchent jamais à la vraie base.
Ils couvrent la décision, les besoins, les ids LiteLLM, et les 4 routes : accepted, refused, standby, ready registered et test_failed, activate, release, leave, machine perdue, 401 et format d'erreur. `test_registre.py` couvre le redémarrage du coordinateur et la panne de la base.

## Contrat d'API (v1) : ce que fait ce coordinateur

Toutes les routes utilisent du JSON et `Authorization: Bearer <jeton>`. Les tailles sont en Mo.
Les erreurs ont la forme `{"error": {"code", "message"}}`.

| Route | Jeton | Réponse |
|---|---|---|
| `POST /v1/join` | enrôlement | `decision`, `reason`, `machine_id`. Si `accepted` : `machine_token`, `tunnel_port`, `assignment.model`, `heartbeat_interval_s` (15). Si `standby` : `machine_token`, `heartbeat_interval_s` (60) |
| `POST /v1/ready` | machine | `{model, tunnel_port}` → test d'Ollama par le tunnel (30 s max) → `registered` ou `test_failed` |
| `POST /v1/heartbeat` | machine | `action` : `none`, `activate` (+ `model`, `tunnel_port`), `release` ou `shutdown` ; `heartbeat_interval_s` |
| `POST /v1/leave` | machine | `{"status": "left"}`, retrait immédiat de LiteLLM |

Précisions à valider avec l'équipe agent :

- **Jeton pour la réserve** : une machine en `standby` reçoit aussi un `machine_token`, sinon elle ne pourrait pas envoyer de heartbeats.
- **Champ `reason`** : la réponse au heartbeat contient un champ `reason`, informatif.
- **Codes d'erreur ajoutés** :
  - `409 not_assigned`, `assignment_mismatch`, `assignment_changed` : un `ready` qui ne correspond pas à l'attribution ;
  - `502 litellm_unavailable` : LiteLLM injoignable pendant `ready`, à réessayer ;
  - `422 invalid_request` : requête mal formée.
- **Timeout de l'agent** : `/v1/ready` peut prendre jusqu'à 30 s, donc l'agent doit utiliser un timeout HTTP plus long (45 s).
- **Choix du port** : c'est le coordinateur qui choisit le port du tunnel (le plus petit port libre), comme dans le contrat v1.

## Organisation du code

| Fichier | Rôle |
|---|---|
| `sir_coord/main.py` | Application FastAPI : routes, authentification, format des erreurs, surveillance en arrière-plan |
| `sir_coord/service.py` | Logique des routes, détection des machines perdues, réconciliation avec LiteLLM |
| `sir_coord/decision.py` | Décision `accepted` / `standby` / `refused` (fonction pure) |
| `sir_coord/besoins.py` | Lecture du catalogue et des besoins, calcul des instances nécessaires |
| `sir_coord/registre.py` | Registre des machines (PostgreSQL, avec copie de travail en mémoire) |
| `sir_coord/litellm.py` | `/model/new`, `/model/delete`, `/model/info`, repris du daemon. L'id d'une entrée dépend de la machine, de l'adresse et du modèle |
| `sir_coord/sonde.py` | Test d'Ollama par le tunnel |
| `sir_coord/config.py` | Lecture du `.env` |
