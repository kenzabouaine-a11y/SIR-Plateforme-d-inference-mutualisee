import copy
import unittest
from unittest import mock

from sir_daemon import api
from sir_daemon.config import Config
from sir_daemon.sync import build_entry, model_id, sync_once

LITELLM = "http://litellm:4000"


class FakeNet:
    """Faux réseau : plusieurs Ollama + un LiteLLM en mémoire."""

    def __init__(self):
        self.ollama = {}      # url -> [noms de modèles]
        self.down = set()     # préfixes d'URL injoignables
        self.forbidden = set()  # chemins LiteLLM refusés par une passerelle (403)
        self.db = {}          # id -> déploiement LiteLLM

    def __call__(self, method, url, body=None, headers=None, timeout=10):
        if any(url.startswith(d) for d in self.down):
            raise api.ApiError(f"{url} -> timed out")
        if url.endswith("/api/version"):
            return {"version": "0.40"}
        if url.endswith("/api/tags"):
            return {"models": [{"name": n, "model": n} for n in self.ollama[url[:-9]]]}
        path = url[len(LITELLM):]
        if path in self.forbidden:
            raise api.ApiError(f"{url} -> HTTP 403 Endpoint not allowed", 403)
        if path == "/model/info":
            return {"data": copy.deepcopy(list(self.db.values()))}
        if path == "/model/new":
            if body["model_info"]["id"] in self.db:
                raise api.ApiError("unique constraint", 500)
            self.db[body["model_info"]["id"]] = copy.deepcopy(body)
            return {}
        if path == "/model/update":  # POST, id dans model_info (seule route de mise à jour admise)
            self.db[body["model_info"]["id"]].update(copy.deepcopy(body))
            return {}
        if path == "/model/delete":
            if body["id"] not in self.db:
                raise api.ApiError("HTTP 400 Model with id not found in db", 400)
            del self.db[body["id"]]
            return {}
        raise AssertionError(url)


def machine(url):
    return Config(ollama_url=url, advertised_url=url, litellm_url=LITELLM, api_key="sk-test")


A, B = "http://192.168.1.101:11434", "http://192.168.1.102:11434"
MANUAL = {"model_name": "qwen3:0.6b", "model_info": {"id": "manual-1"},
          "litellm_params": {"model": "qwen3:0.6b", "custom_llm_provider": "ollama", "api_base": A}}


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.net = FakeNet()
        patcher = mock.patch.object(api, "call", self.net)
        patcher.start()
        self.addCleanup(patcher.stop)

    def models(self):
        return sorted((d["model_name"], d["litellm_params"]["api_base"]) for d in self.net.db.values())

    def test_discovery(self):
        self.net.ollama[A] = ["qwen2.5:3b", "llama3.2:1b"]
        self.assertEqual(api.ollama_models(machine(A)), ["llama3.2:1b", "qwen2.5:3b"])

    def test_create_once_no_duplicates(self):
        self.net.ollama[A] = ["qwen2.5:3b"]
        sync_once(machine(A))
        sync_once(machine(A))
        self.assertEqual(self.models(), [("qwen2.5:3b", A)])
        entry = next(iter(self.net.db.values()))
        self.assertEqual(entry["litellm_params"]["model"], "ollama/qwen2.5:3b")
        self.assertEqual(entry["model_info"]["managed_by"], "sir-daemon")

    def test_update_when_config_changed(self):
        self.net.ollama[A] = ["qwen2.5:3b"]
        sync_once(machine(A))
        dep_id = model_id(A, "qwen2.5:3b")
        self.net.db[dep_id]["litellm_params"]["model"] = "ollama/autre"   # dérive (édition manuelle...)
        actions = sync_once(machine(A))
        self.assertEqual(len(actions["update"]), 1)
        self.assertEqual(self.net.db[dep_id]["litellm_params"]["model"], "ollama/qwen2.5:3b")

    def test_delete_when_model_removed(self):
        self.net.ollama[A] = ["qwen2.5:3b", "llama3.2:1b"]
        sync_once(machine(A))
        self.net.ollama[A] = ["qwen2.5:3b"]
        sync_once(machine(A))
        self.assertEqual(self.models(), [("qwen2.5:3b", A)])

    def test_manual_models_never_touched(self):
        manual_other = {"model_name": "gpt", "model_info": {"id": "manual-2"},
                        "litellm_params": {"model": "openai/gpt-4o"}}
        self.net.db = {"manual-1": copy.deepcopy(MANUAL), "manual-2": copy.deepcopy(manual_other)}
        self.net.ollama[A] = ["qwen3:0.6b"]
        actions = sync_once(machine(A))
        self.assertEqual(len(actions["skip"]), 1)           # pas de doublon du modèle manuel
        self.net.ollama[A] = []
        sync_once(machine(A))                                 # plus aucun modèle sur la machine
        self.assertEqual(self.net.db, {"manual-1": MANUAL, "manual-2": manual_other})

    def test_several_machines_same_model(self):
        self.net.ollama[A] = ["qwen2.5:3b"]
        self.net.ollama[B] = ["qwen2.5:3b"]
        sync_once(machine(A))
        sync_once(machine(B))
        self.assertEqual(self.models(), [("qwen2.5:3b", A), ("qwen2.5:3b", B)])
        self.net.ollama[B] = []
        sync_once(machine(B))                                 # B retire le sien, pas celui de A
        self.assertEqual(self.models(), [("qwen2.5:3b", A)])

    def test_ollama_down_changes_nothing(self):
        self.net.ollama[A] = ["qwen2.5:3b"]
        sync_once(machine(A))
        before = copy.deepcopy(self.net.db)
        self.net.down.add(A)
        with self.assertRaises(api.ApiError):
            sync_once(machine(A))
        self.assertEqual(self.net.db, before)                 # aucune suppression

    def test_litellm_down_raises(self):
        self.net.ollama[A] = ["qwen2.5:3b"]
        self.net.down.add(LITELLM)
        with self.assertRaises(api.ApiError):
            sync_once(machine(A))

    def test_register_only_creates_then_reports_existing(self):
        from sir_daemon.sync import register_only
        self.net.ollama[A] = ["qwen2.5:3b"]
        self.assertEqual(register_only(machine(A)), {"qwen2.5:3b": "created"})
        self.assertEqual(register_only(machine(A)), {"qwen2.5:3b": "exists"})  # pas de doublon
        self.assertEqual(self.models(), [("qwen2.5:3b", A)])

    def test_register_only_reports_real_errors(self):
        from sir_daemon.sync import register_only
        self.net.ollama[A] = ["qwen2.5:3b"]
        self.net.down.add(LITELLM)
        self.assertEqual(register_only(machine(A)), {"qwen2.5:3b": "error"})

    def test_gateway_403_on_read_falls_back_to_create_only(self):
        self.net.forbidden = {"/model/info", "/model/delete"}
        self.net.ollama[A] = ["qwen2.5:3b"]
        actions = sync_once(machine(A))
        self.assertEqual([e["model_name"] for e in actions["create"]], ["qwen2.5:3b"])
        self.assertEqual(sync_once(machine(A))["create"], [])  # 2e cycle : rien de nouveau
        self.assertEqual(self.models(), [("qwen2.5:3b", A)])

    def test_dry_run_never_falls_back_to_writing(self):
        self.net.forbidden = {"/model/info"}
        self.net.ollama[A] = ["qwen2.5:3b"]
        with self.assertRaises(api.ApiError):
            sync_once(machine(A), dry_run=True)
        self.assertEqual(self.net.db, {})

    def test_delete_already_gone_is_ok(self):
        api.litellm_delete(machine(A), "absent")  # ne lève pas

    def test_stable_ids(self):
        self.assertEqual(model_id(A, "qwen2.5:3b"), model_id(A + "/", "qwen2.5:3b"))
        # Valeur figée : si elle change, tous les modèles déjà enregistrés seraient recréés en double.
        self.assertEqual(model_id(A, "qwen2.5:3b"), "eecb2e77-1373-58cb-8d11-3c4d7d025fd7")
        self.assertNotEqual(model_id(A, "qwen2.5:3b"), model_id(B, "qwen2.5:3b"))
        self.assertNotEqual(model_id(A, "qwen2.5:3b"), model_id(A, "llama3.2:1b"))
        self.assertEqual(build_entry("x:1", A)["model_info"]["id"], model_id(A, "x:1"))


class RealNetworkErrorTest(unittest.TestCase):
    def test_connection_refused_becomes_api_error(self):
        cfg = Config(ollama_url="http://127.0.0.1:9", advertised_url="http://127.0.0.1:9",
                     litellm_url=LITELLM, timeout=2)
        with self.assertRaises(api.ApiError):
            api.ollama_models(cfg)


if __name__ == "__main__":
    unittest.main()
