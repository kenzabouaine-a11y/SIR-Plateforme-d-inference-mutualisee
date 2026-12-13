# Test local Docker Compose

Cette stack démarre trois services :

- `coordinateur` : API SIR, LiteLLM et `sshd` dans un même conteneur ;
- `postgres` : deux bases séparées (`sir_coord`, `litellm`) ;
- `daemon` : Ollama et l'agent SIR, avec GPU NVIDIA demandé à Docker.

Les secrets SSH, clés hôte et stockage local LiteLLM sont conservés dans des fichiers/volumes dédiés.

Les interfaces HTTP LiteLLM et coordinateur sont publiées seulement sur `127.0.0.1` de l'hôte. Le port SSH du coordinateur est publié sur `127.0.0.1:2222` pour le test SSH depuis l'hôte ; le conteneur daemon le rejoint sur le réseau Compose avec `coordinateur:22`. Les ports reverse `20001-20050` ne sont pas publiés : ils restent sur le loopback du conteneur coordinateur où tournent LiteLLM et l'API.

## Prérequis

- Docker Engine avec plugin `docker compose` ;
- pilote NVIDIA côté hôte et NVIDIA Container Toolkit configuré pour Docker ;
- `openssl`, `ssh-keygen` et `bash` pour le script de préparation.

Vérification GPU avant le lancement :

```bash
docker run --rm --gpus all nvidia/cuda:12.4.1-base-ubuntu22.04 nvidia-smi
```

## Préparer et démarrer

Depuis la racine du dépôt :

```bash
bash docker/setup-local.sh
docker compose --env-file docker/.env -f docker/compose.yaml config
# démarrer d'abord PostgreSQL et le coordinateur afin que sshd génère ses clés hôte
docker compose --env-file docker/.env -f docker/compose.yaml up --build
```

Le script génère des secrets de test, une clé SSH dédiée, `docker/secrets/agent_authorized_keys` et `daemon/.env`. Il refuse d'écraser `docker/.env` ou `daemon/.env` s'ils existent déjà. Les fichiers contenant secrets/clé sont ignorés par Git et ont des permissions restrictives. **Ne pas réutiliser ces secrets en production.** Pour régénérer l'installation, sauvegarder les volumes/configurations nécessaires puis supprimer manuellement ces fichiers et `docker/secrets/`.

Le premier démarrage peut prendre plusieurs minutes : images Python/LiteLLM/Ollama et modèle Ollama sont téléchargés. L'agent télécharge automatiquement le modèle attribué seulement s'il n'est pas déjà présent dans son volume Ollama. Le conteneur daemon a le GPU NVIDIA passé à Docker ; confirme l'accès avec `docker compose --env-file docker/.env -f docker/compose.yaml exec daemon nvidia-smi`. Comme les besoins persistants sont agrégés selon `besoins.yaml`, adapte `catalogue.yaml`/`besoins.yaml` si ta machine ne peut pas accueillir toutes les instances d'exemple.

## Vérifier

```bash
docker compose --env-file docker/.env -f docker/compose.yaml ps
docker compose --env-file docker/.env -f docker/compose.yaml logs -f coordinateur daemon
curl -fsS http://127.0.0.1:8000/docs >/dev/null && echo 'coordinateur OK'
curl -fsS http://127.0.0.1:4000/health/liveliness
```

LiteLLM UI/API : <http://127.0.0.1:4000>. Coordinateur Swagger : <http://127.0.0.1:8000/docs>.

L'exemple `besoins.yaml` / `catalogue.yaml` du dépôt est utilisé tel quel. Avec un GPU NVIDIA reconnu, le modèle attribué est téléchargé dans le volume `ollama-models`. Le conteneur coordonnateur s'authentifie sur LiteLLM avec la Master Key générée dans `docker/.env`.

## Ports du tunnel

`sshd` dans le conteneur coordinateur autorise l'utilisateur `sir-tunnel` uniquement par clé publique et n'autorise que les forwards nécessaires :

- local `18000` dans l'agent → `127.0.0.1:8000` dans le coordinateur via SSH local forwarding ;
- reverse `20001-20050` sur `localhost` côté coordinateur → Ollama `127.0.0.1:11434` côté agent.

Le `PermitListen` et `SIR_COORD_TUNNEL_HOST=127.0.0.1` sont cohérents avec ce choix. Le conteneur coordinateur et LiteLLM partagent l'espace réseau, donc LiteLLM peut appeler `127.0.0.1:<port reverse>`.

## SSH manuel (facultatif)

Après avoir lancé la stack, la clé privée de test peut vérifier SSH côté hôte :

```bash
ssh -i docker/secrets/agent_key -p 2222 sir-tunnel@127.0.0.1
```

L'authentification est par clé seulement ; l'utilisateur SSH dédié est limité par clé aux forwards configurés, sans shell, commande, PTY ou forwarding d'agent. Le test du tunnel depuis l'hôte est manuel : l'agent Compose, lui, utilise `coordinateur:22` sur le réseau interne.

## Arrêt et reset

Arrêt sans effacer les données : `Ctrl+C` ou `docker compose ... down`.

Pour supprimer aussi les modèles Ollama, les données LitellM/SSH et les données PostgreSQL :

```bash
docker compose --env-file docker/.env -f docker/compose.yaml down -v
```

Les secrets générés demeurent dans `docker/.env` et `docker/secrets/` après `down -v`. Pour un redémarrage complet, l'agent a aussi besoin de son volume `agent-ssh` (clé d'hôte déjà approuvée), conservé par défaut. Le volume `coordinator-data` garde également l'état LitellM local en complément de PostgreSQL.

## Notes / limites MVP

- C'est une stack de développement locale, pas un profil de production : secrets en fichiers locaux, SSH publié seulement sur `127.0.0.1:2222` pour le test manuel, HTTP local sans TLS. L'agent utilise `StrictHostKeyChecking=accept-new` et conserve les hôtes acceptés dans le volume `agent-identity`.
- `gpus: all` nécessite un runtime NVIDIA opérationnel ; le code agent ne calcule la VRAM que via `nvidia-smi`. La configuration `besoins.yaml` est volontairement limitée au modèle CPU `qwen2.5:0.5b` pour le test local ; le modèle `llama3.2:1b` (2 Go de VRAM minimum) est disponible dans le catalogue, mais n'est pas demandé par défaut.
- La mesure RAM actuelle de l'agent peut renvoyer la mémoire de l'hôte, pas une limite cgroup.
- Le modèle par défaut et les besoins du dépôt peuvent entraîner un téléchargement volumineux. Le stockage est persistant dans le volume Ollama.
- Les tags `latest`/contraintes de version LiteLLM sont adaptés à un premier test, mais il faudra figer des versions/digests avant déploiement.
- LiteLLM utilise une base `litellm` distincte de `sir_coord`. Le script d'init Postgres ne s'exécute que lors de la création initiale du volume de données.
