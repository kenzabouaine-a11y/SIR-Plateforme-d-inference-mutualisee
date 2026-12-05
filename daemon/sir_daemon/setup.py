"""Assistant de configuration : python -m sir_daemon --setup

- Part de la configuration effective (défauts < préconfiguration < fichier < environnement),
  exactement comme le démon.
- Entrée = conserver la valeur proposée, y compris pour les secrets.
- Fusionne avec le fichier existant : aucun paramètre non demandé n'est perdu.
- Affiche un résumé (secrets masqués) et demande confirmation avant d'écrire.
- N'écrit rien si rien n'a changé.
"""

from __future__ import annotations

import getpass

from . import api
from .config import (DOCKER_HOST, SECRETS, Config, base_values, config_path, read_file,
                     resolve_values, save_file, suggest_advertised_url)

CLEAR = "-"  # saisi pour un secret facultatif : le supprimer


def ask(prompt: str, default: str = "", read=input) -> str:
    answer = read(f"{prompt} [{default}] : " if default else f"{prompt} : ").strip()
    return answer or default


def ask_secret(prompt: str, current: str | None, optional: bool, read_secret) -> str | None:
    """Saisie masquée. Entrée = conserver ; '-' = supprimer (secret facultatif)."""
    if current:
        hint = "déjà enregistré, Entrée = conserver" + (f", '{CLEAR}' = supprimer" if optional else "")
    else:
        hint = "facultatif, Entrée = aucun" if optional else "saisie masquée"
    answer = read_secret(f"{prompt} ({hint}) : ").strip()
    if optional and answer == CLEAR:
        return None
    return answer or current


def _show(key: str, value) -> str:
    if key in SECRETS:
        return "********" if value else "(aucun)"
    return str(value)


def run_setup(read=input, read_secret=getpass.getpass, out=print) -> int:
    path = config_path()
    on_disk = read_file(path)
    current = resolve_values(path)
    timeout = float(current["timeout"])
    out(f"Configuration existante : {path}\nEntrée = conserver la valeur entre crochets."
        if on_disk else f"Nouvelle installation : la configuration sera enregistrée dans {path}")

    # 1-2. LiteLLM
    litellm_url = ask("URL du LiteLLM central", current["litellm_url"], read).rstrip("/")
    api_key = ask_secret("Clé API LiteLLM", current.get("api_key"), False, read_secret)
    if not api_key:
        out("Clé API obligatoire : configuration annulée, rien n'a été modifié.")
        return 1
    sir_token = ask_secret("Token SIR (X-SIR-Token)", current.get("sir_token"), True, read_secret)
    probe = Config("", "", litellm_url, api_key, sir_token, timeout=timeout)
    try:
        out(f"  OK : LiteLLM joignable, {len(api.litellm_models(probe))} modèle(s) enregistré(s).")
    except api.ApiError as exc:
        out(f"  ATTENTION : test LiteLLM échoué ({exc.status or 'réseau'}). Vérifiez l'URL, la clé et le token.")

    # 3. Ollama local : détection automatique, question seulement en cas d'échec
    ollama_url = str(current["ollama_url"]).rstrip("/")
    try:
        models = api.ollama_models(Config(ollama_url, ollama_url, litellm_url, timeout=timeout))
        out(f"  OK : Ollama détecté sur {ollama_url}, {len(models)} modèle(s) : {', '.join(models) or '-'}")
    except api.ApiError:
        out(f"  Ollama introuvable sur {ollama_url}.")
        ollama_url = ask("URL locale d'Ollama", ollama_url, read).rstrip("/")

    # 4-5. URL annoncée : valeur existante conservée par défaut, sinon suggestion
    suggestion = suggest_advertised_url(litellm_url, ollama_url)
    existing = current.get("advertised_url")
    if existing and existing.rstrip("/") != suggestion:
        out(f"  Note : l'adresse détectée pour cette machine serait {suggestion}.")
    advertised = ask("URL d'Ollama vue depuis LiteLLM", existing or suggestion, read).rstrip("/")
    if DOCKER_HOST not in advertised:
        try:
            api.call("GET", f"{advertised}/api/version", timeout=5)
        except api.ApiError:
            out(f"  ATTENTION : Ollama ne répond pas sur {advertised}. Pour qu'une autre machine le "
                "joigne : OLLAMA_HOST=0.0.0.0, redémarrer Ollama, ouvrir le port dans le pare-feu.")

    # 6. Fusion avec le fichier : les paramètres non demandés (interval, timeout...) sont conservés
    answers = {"litellm_url": litellm_url, "api_key": api_key, "sir_token": sir_token,
               "ollama_url": ollama_url, "advertised_url": advertised}
    new = dict(on_disk)
    base = base_values()
    for key, value in answers.items():
        # une valeur par défaut / préconfigurée acceptée telle quelle n'a pas besoin d'être écrite
        if key in on_disk or value != base.get(key):
            new[key] = value
    if sir_token is None:
        new.pop("sir_token", None)

    if new == on_disk:
        out("\nAucune modification : la configuration actuelle est conservée.")
        return 0

    out("\nRésumé de la configuration :")
    for key in sorted(set(new) | set(on_disk)):
        changed = "" if new.get(key) == on_disk.get(key) else ("  (nouveau)" if key not in on_disk else "  (modifié)")
        if key not in new:
            changed = "  (supprimé)"
        out(f"  {key:<15} {_show(key, new.get(key))}{changed}")
    if ask("Enregistrer ? (O/n)", "O", read).lower() not in ("o", "oui", "y", "yes"):
        out("Rien n'a été enregistré.")
        return 1
    save_file(new, path)
    out(f"Configuration enregistrée dans {path}")
    out("Lancez maintenant : python -m sir_daemon --dry-run   puis   python -m sir_daemon")
    return 0
