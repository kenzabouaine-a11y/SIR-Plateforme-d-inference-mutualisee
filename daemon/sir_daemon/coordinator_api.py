"""Client HTTP du contrat agent ↔ coordinateur v1."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class CoordinatorError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def call(method: str, url: str, body: dict | None = None, token: str | None = None, timeout: float = 10):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                    headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:250]
        raise CoordinatorError(f"coordinateur HTTP {exc.code}: {detail}", exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError(f"coordinateur inaccessible : {exc}") from exc


class CoordinatorClient:
    def __init__(self, base_url: str, timeout: float = 10):
        self.base_url, self.timeout = base_url.rstrip("/"), timeout

    def join(self, enrollment_token: str, payload: dict) -> dict:
        return call("POST", f"{self.base_url}/v1/join", payload, enrollment_token, self.timeout)

    def ready(self, token: str, model: str, port: int) -> dict:
        return call("POST", f"{self.base_url}/v1/ready", {"model": model, "tunnel_port": port}, token, 35)

    def heartbeat(self, token: str, status: str | None = None, model: str | None = None) -> dict:
        return call("POST", f"{self.base_url}/v1/heartbeat", {"status": status, "model": model}, token,
                    self.timeout)

    def leave(self, token: str) -> dict:
        return call("POST", f"{self.base_url}/v1/leave", {}, token, self.timeout)
