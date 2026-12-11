"""Configuration de l'agent. Secrets d'accès chargés depuis daemon/.env ou l'environnement."""
from __future__ import annotations

import os
import shlex
import socket
import uuid
from dataclasses import dataclass
from pathlib import Path


def _env_file() -> Path:
    return Path(os.environ.get("SIR_AGENT_ENV", Path(__file__).resolve().parent.parent / ".env"))


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        if sep:
            parsed = shlex.split(value, comments=True) if value.strip() else []
            values[key.strip()] = parsed[0] if parsed else ""
    return values


def _local_config_path() -> Path:
    return Path(os.environ.get("SIR_AGENT_CONFIG", Path.home() / ".config" / "sir-daemon" / "agent.json")).expanduser()


def _identity(path: Path) -> str:
    import json
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data.get("hardware_id"), str) and data["hardware_id"]:
            return data["hardware_id"]
    except (OSError, ValueError, AttributeError):
        pass
    identity = str(uuid.uuid4())
    path.write_text(json.dumps({"hardware_id": identity}, indent=2), encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o600)
    return identity


@dataclass(frozen=True)
class AgentConfig:
    coordinator_url: str
    coordinator_local_port: int
    enroll_token: str
    ssh_target: str
    ssh_key: str
    ollama_url: str
    pull_timeout_s: int
    retry_delay_s: int
    heartbeat_fallback_s: int
    hardware_id: str
    hostname: str
    config_path: Path


def load_agent_config() -> AgentConfig:
    values = _read_env(_env_file())
    values.update({k: v for k, v in os.environ.items() if k.startswith("SIR_")})
    required = ("SIR_COORDINATOR_URL", "SIR_ENROLL_TOKEN", "SIR_SSH_TARGET")
    missing = [name for name in required if not values.get(name)]
    if missing:
        raise ValueError("Configuration agent manquante dans daemon/.env : " + ", ".join(missing))
    identity_path = _local_config_path()
    return AgentConfig(
        coordinator_url=values["SIR_COORDINATOR_URL"].rstrip("/"),
        coordinator_local_port=int(values.get("SIR_COORDINATOR_LOCAL_PORT", "18000")),
        enroll_token=values["SIR_ENROLL_TOKEN"],
        ssh_target=values["SIR_SSH_TARGET"],
        ssh_key=str(Path(values.get("SIR_SSH_KEY", "~/.ssh/id_ed25519")).expanduser()),
        ollama_url=values.get("SIR_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
        pull_timeout_s=int(values.get("SIR_MODEL_PULL_TIMEOUT_S", "300")),
        retry_delay_s=int(values.get("SIR_RETRY_DELAY_S", "30")),
        heartbeat_fallback_s=int(values.get("SIR_HEARTBEAT_FALLBACK_S", "15")),
        hardware_id=_identity(identity_path), hostname=socket.gethostname(), config_path=identity_path,
    )


def measure_resources(ollama_url: str = "http://127.0.0.1:11434") -> tuple[int, int, int, list[str]]:
    """Ressources en Mo, inventaire Ollama étant facultatif pour l'admission."""
    import shutil
    import subprocess
    import urllib.request
    import json

    try:
        ram_mb = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024))
    except (AttributeError, ValueError, OSError):
        ram_mb = 0
        if os.name == "nt":
            import ctypes
            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            status = MemoryStatus()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                ram_mb = int(status.ullTotalPhys / (1024 * 1024))
        elif os.sys.platform == "darwin":
            import subprocess
            result = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=3)
            if result.returncode == 0:
                ram_mb = int(result.stdout.strip()) // (1024 * 1024)
    vram_mb = 0
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=3, check=True)
        vram_mb = sum(int(line.strip()) for line in result.stdout.splitlines() if line.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    disk_mb = int(shutil.disk_usage(Path.home()).free / 1_000_000)
    models: list[str] = []
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{ollama_url.rstrip('/')}/api/tags", timeout=3) as response:
            data = json.loads(response.read())
        models = sorted({m.get("model") or m.get("name") for m in data.get("models", []) if isinstance(m, dict)})
    except Exception:
        pass
    return ram_mb, vram_mb, disk_mb, models
