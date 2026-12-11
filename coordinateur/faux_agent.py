#!/usr/bin/env python3
"""Faux agent : teste le coordinateur en local, sans clé USB ni tunnel SSH.

Déroulé (contrat v1) :
  1. POST /v1/join         ressources de la machine (par défaut : sans GPU, 8 Go de RAM)
  2. relais TCP            127.0.0.1:<tunnel_port> -> Ollama local : remplace le -R du tunnel SSH
  3. POST /v1/ready        le coordinateur teste Ollama via ce port puis inscrit la machine dans LiteLLM
  4. POST /v1/heartbeat    toutes les heartbeat_interval_s secondes, applique activate / release / shutdown
  5. POST /v1/leave        à la fin (--duree) ou sur Ctrl+C

Comme le vrai agent, il ne parle jamais à LiteLLM. Bibliothèque standard uniquement ;
les proxys (http_proxy...) sont ignorés : tout est local.

Jeton d'enrôlement : variable SIR_ENROLL_TOKEN, sinon SIR_COORD_ENROLL_TOKEN de coordinateur/.env.
Aucun jeton n'est jamais affiché.

  python faux_agent.py                       # 60 s puis leave
  python faux_agent.py --duree 0             # jusqu'à Ctrl+C
  python faux_agent.py --duree 0 --sans-leave   # jusqu'à l'arrêt, sans jamais faire leave
  python faux_agent.py --vram-mb 8192 --ram-mb 16384
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # aucun proxy


# --- HTTP vers le coordinateur -----------------------------------------------

def appel(url: str, jeton: str, corps: dict | None = None, timeout: float = 10) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=json.dumps(corps or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {jeton}"})
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            return resp.status, _json(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, _json(exc.read())
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"error": {"code": "network", "message": str(exc)}}


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw or b"{}")
        return data if isinstance(data, dict) else {"brut": data}
    except json.JSONDecodeError:
        return {"brut": raw.decode("utf-8", "replace")[:300]}


def afficher(titre: str, statut: int, corps: dict) -> None:
    corps = dict(corps)
    if corps.get("machine_token"):
        corps["machine_token"] = corps["machine_token"][:4] + "… (masqué)"
    print(f"\n=== {titre} -> HTTP {statut}\n{json.dumps(corps, indent=2, ensure_ascii=False)}", flush=True)


def lire_jeton_enrolement() -> str:
    if os.environ.get("SIR_ENROLL_TOKEN"):
        return os.environ["SIR_ENROLL_TOKEN"]
    env = Path(__file__).resolve().parent / ".env"
    if env.exists():
        for ligne in env.read_text(encoding="utf-8").splitlines():
            cle, _, valeur = ligne.partition("=")
            if cle.strip() == "SIR_COORD_ENROLL_TOKEN":
                return valeur.strip().strip("\"'")
    sys.exit("Jeton d'enrôlement introuvable : définir SIR_ENROLL_TOKEN ou SIR_COORD_ENROLL_TOKEN dans .env")


# --- relais TCP (simule le -R du tunnel SSH) ----------------------------------

def _pomper(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class Relais:
    """Écoute 127.0.0.1:<port> et relaie chaque connexion vers Ollama."""

    def __init__(self, port: int, cible: tuple[str, int]) -> None:
        self.port, self.cible, self.connexions = port, cible, 0
        relais = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                relais.connexions += 1
                try:
                    amont = socket.create_connection(relais.cible, timeout=5)
                except OSError as exc:
                    print(f"[relais] Ollama injoignable ({relais.cible[0]}:{relais.cible[1]}) : {exc}", flush=True)
                    return
                amont.settimeout(None)
                fil = threading.Thread(target=_pomper, args=(self.request, amont), daemon=True)
                fil.start()
                _pomper(amont, self.request)
                fil.join(timeout=5)
                amont.close()

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        self.serveur = socketserver.ThreadingTCPServer(("127.0.0.1", port), Handler)
        self.serveur.daemon_threads = True
        threading.Thread(target=self.serveur.serve_forever, daemon=True).start()
        print(f"\n[relais] 127.0.0.1:{port} -> {cible[0]}:{cible[1]} (simule ssh -R {port}:...)", flush=True)

    def arreter(self) -> None:
        self.serveur.shutdown()
        self.serveur.server_close()
        print(f"[relais] fermé ({self.connexions} connexion(s) relayée(s))", flush=True)


def modeles_via(port: int) -> list[str]:
    try:
        with OPENER.open(f"http://127.0.0.1:{port}/api/tags", timeout=5) as resp:
            return sorted(m.get("model") or m.get("name") for m in json.loads(resp.read()).get("models", []))
    except (OSError, ValueError) as exc:
        print(f"[relais] /api/tags impossible : {exc}", flush=True)
        return []


# --- déroulé -------------------------------------------------------------------

def activer(args, jeton: str, modele: str, port: int) -> Relais:
    relais = Relais(port, (args.ollama_host, args.ollama_port))
    presents = modeles_via(port)
    if modele not in presents:  # le vrai agent ferait `ollama pull` ici
        print(f"[agent] ATTENTION : {modele} absent d'Ollama (présents : {', '.join(presents) or 'aucun'})")
    statut, rep = appel(f"{args.coordinateur}/v1/ready", jeton, {"model": modele, "tunnel_port": port}, timeout=45)
    afficher(f"POST /v1/ready ({modele}, port {port})", statut, rep)
    return relais


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--coordinateur", default="http://127.0.0.1:8000")
    p.add_argument("--hardware-id", default=f"faux-agent-{socket.gethostname()}")
    p.add_argument("--hostname", default=f"faux-agent-{socket.gethostname()}")
    p.add_argument("--ram-mb", type=int, default=8192)
    p.add_argument("--vram-mb", type=int, default=0)
    p.add_argument("--ollama-host", default="127.0.0.1")
    p.add_argument("--ollama-port", type=int, default=11434)
    p.add_argument("--duree", type=float, default=60, help="secondes avant leave (0 = jusqu'à Ctrl+C)")
    p.add_argument("--sans-leave", action="store_true",
                   help="ne jamais envoyer /v1/leave, même sur Ctrl+C (simule une machine qui disparaît)")
    args = p.parse_args()
    args.coordinateur = args.coordinateur.rstrip("/")

    ressources = {"hardware_id": args.hardware_id, "hostname": args.hostname, "ram_mb": args.ram_mb,
                  "vram_mb": args.vram_mb, "disk_free_mb": 50000, "models_local": []}
    statut, rep = appel(f"{args.coordinateur}/v1/join", lire_jeton_enrolement(), ressources)
    afficher(f"POST /v1/join (VRAM {args.vram_mb} Mo, RAM {args.ram_mb} Mo)", statut, rep)
    if statut != 200 or rep.get("decision") == "refused":
        return 1

    jeton = rep["machine_token"]
    intervalle = rep.get("heartbeat_interval_s") or 15
    modele, port = (rep.get("assignment") or {}).get("model"), rep.get("tunnel_port")
    relais = activer(args, jeton, modele, port) if modele and port else None
    fin = time.monotonic() + args.duree if args.duree > 0 else float("inf")
    try:
        while time.monotonic() + intervalle <= fin:
            time.sleep(intervalle)
            statut, rep = appel(f"{args.coordinateur}/v1/heartbeat", jeton,
                                {"status": "active" if relais else "standby", "model": modele})
            action = rep.get("action")
            print(f"[agent] heartbeat -> HTTP {statut}, action={action}"
                  + (f" ({rep['reason']})" if rep.get("reason") else ""), flush=True)
            if statut in (401, 404) or statut == 0:
                afficher("heartbeat refusé (un vrai agent referait /v1/join)", statut, rep)
                return 1
            intervalle = rep.get("heartbeat_interval_s") or intervalle
            if action == "activate":
                modele, port = rep["model"], rep["tunnel_port"]
                relais = activer(args, jeton, modele, port)
            elif action == "release" and relais:
                relais.arreter()
                relais, modele, port = None, None, None
            elif action == "shutdown":
                break
    except KeyboardInterrupt:
        print("\n[agent] Ctrl+C")
    finally:
        if args.sans_leave:
            print("[agent] arrêt SANS /v1/leave : le coordinateur détectera la perte après 3 heartbeats manqués",
                  flush=True)
        else:
            statut, rep = appel(f"{args.coordinateur}/v1/leave", jeton)
            afficher("POST /v1/leave", statut, rep)
        if relais:
            relais.arreter()
    return 0


if __name__ == "__main__":
    sys.exit(main())
