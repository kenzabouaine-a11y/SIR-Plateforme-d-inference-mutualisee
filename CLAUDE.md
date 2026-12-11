# Projet SIR — Plateforme d'inférence mutualisée (INSA Lyon, 2026-2027)

Groupe de 5 : Farah, Ryan, Aida, Loujaine, Kenza. Encadrants : Stéphane Frenot et Damien Reimert.
Objectif : mettre des LLM à disposition des étudiants pour des TP agentiques (OpenCode), en
mutualisant des machines hétérogènes (PC de TP, machines GPU de GE, PC personnels), sans API payante.

## Architecture retenue (décembre 2026)

Trois rôles, vocabulaire à garder tel quel :

- **Passerelle (LiteLLM)** : authentification des étudiants, quotas, routage. On ne la modifie pas.
  Tourne sur le serveur central (aujourd'hui le WSL de Farah, à terme une machine du TC Center, via VPN + SSH).
- **Coordinateur** (dossier `coordinateur/`, FastAPI, sur la même machine que LiteLLM) :
  - catalogue des modèles autorisés (VRAM minimale, étudiants par instance) ;
  - registre des machines (ressources, état, dernier signe de vie) ;
  - décision d'admission : `accepted`, `standby` (en réserve) ou `refused`, toujours avec une raison ;
  - besoins : un besoin permanent + des créneaux de TP (modèle, nombre d'étudiants) dans `besoins.yaml` ;
    instances = arrondi_sup(étudiants / étudiants_par_instance), activation 10 min avant un TP ;
  - SEUL composant à appeler l'API admin de LiteLLM (`/model/new`, `/model/delete`) avec la Master Key,
    en localhost. La Master Key ne quitte jamais le serveur.
- **Agent** (dossier `daemon/`, sur clé USB) : volontairement simple. Mesure ses ressources, applique
  les ordres du coordinateur (`ollama pull`, préchauffage), envoie des signes de vie. Ne parle jamais à LiteLLM.

## Contrat d'API agent ↔ coordinateur (v1)

L'agent joint le coordinateur via la redirection `-L 8000:127.0.0.1:8000` du tunnel SSH.
Toutes les routes : JSON, `Authorization: Bearer <jeton>`, tailles en Mo (entiers), dates ISO 8601 UTC.

- `POST /v1/join` (jeton d'enrôlement) : ressources de la machine → `decision` accepted / standby / refused.
  Si accepted : `machine_token`, `tunnel_port` (20001-20050), `assignment.model`, `heartbeat_interval_s`.
  Même `hardware_id` = même `machine_id`, nouveau jeton.
- `POST /v1/ready` (jeton machine) : modèle prêt + port → le coordinateur teste Ollama via le tunnel (30 s max),
  puis inscrit la machine dans LiteLLM → `registered` ou `test_failed`.
- `POST /v1/heartbeat` : signe de vie (15 s si active, 60 s en réserve) ; la réponse porte une `action` :
  `none`, `activate` (+ model, tunnel_port), `release`, `shutdown`. 3 signes de vie manqués = machine perdue,
  retirée de LiteLLM.
- `POST /v1/leave` : départ propre, retrait immédiat de LiteLLM.

Erreurs : `{"error": {"code", "message"}}` ; 401 / 404 → l'agent refait `/v1/join`.
Un refus d'admission n'est pas une erreur (200 + `decision: refused`).
Le contrat complet (PDF) est dans `docs/`. Toute modification se décide entre les deux équipes.

## Existant réutilisable

- `daemon/sir_daemon/sync.py` : ids déterministes (`uuid5`), marqueurs `managed_by` / `sir_machine`,
  aucune suppression si Ollama ne répond pas. À déplacer côté coordinateur pour les appels LiteLLM.
- `daemon/sir_daemon/tunnel.py` : tunnel SSH `-L` + `-R`, reste dans l'agent.
- `faux_coordinateur.py` : mock des 4 routes pour développer l'agent sans le vrai coordinateur.

## Règles

- Secrets (Master Key, jeton d'enrôlement, URL PostgreSQL) uniquement dans `coordinateur/.env`, jamais dans Git.
- Base du coordinateur : `sir_coord`, séparée de la base de LiteLLM (même serveur PostgreSQL).
- MVP : un seul modèle par machine. Le cache (KV / LMCache) est reporté après le MVP.
- Les profs veulent : schémas UML simples (statique + séquences), choix justifiés, mesures
  (tokens/s, TTFT, selon le nombre d'utilisateurs simultanés), et un coût OVH en fourchette haute.

## Points ouverts

- Qui choisit le port du tunnel : le coordinateur (contrat v1) ou l'agent (calcul actuel dans tunnel.py) ?
- Distribution du jeton d'enrôlement (commun en MVP, un par clé plus tard ?).
- Modèles copiés sur la clé USB ou téléchargés au démarrage, pour tenir l'objectif de 5 minutes ?
