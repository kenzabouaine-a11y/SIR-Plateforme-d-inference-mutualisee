import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sir_daemon import api
from sir_daemon.config import DEFAULTS, load_config, read_file
from sir_daemon.config import local_ip_towards, suggest_advertised_url
from sir_daemon.setup import run_setup

SECRET = "sk-super-secret-123"
TOKEN = "sir-token-456"


def fake_call(method, url, body=None, headers=None, timeout=10):
    if url.endswith("/model/info"):
        if (headers or {}).get("x-litellm-api-key") != SECRET:
            raise api.ApiError("HTTP 401", 401)
        return {"data": []}
    if url.endswith("/api/version"):
        return {"version": "0.40"}
    if url.endswith("/api/tags"):
        return {"models": [{"name": "qwen3:0.6b"}]}
    raise AssertionError(url)


EXISTING = {"litellm_url": "https://gateway.example", "api_key": SECRET, "sir_token": TOKEN,
            "ollama_url": "http://localhost:11434", "advertised_url": "http://192.168.1.100:11434",
            "interval": 45, "timeout": 20, "custom": "conservé"}


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "sub" / "config.json"
        clean_env = {k: v for k, v in os.environ.items()
                     if not k.startswith("SIR_") and k != "LITELLM_MASTER_KEY"}
        clean_env["SIR_CONFIG"] = str(self.path)
        clean_env["SIR_PRESET"] = str(Path(self.dir.name) / "preset.json")  # absent sauf test dédié
        for patcher in (mock.patch.dict(os.environ, clean_env, clear=True),
                        mock.patch.object(api, "call", fake_call),
                        mock.patch("sir_daemon.config.local_ip_towards", return_value="10.0.0.7")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.output = []

    def existing(self, values=EXISTING):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(values, indent=2), encoding="utf-8")

    def run_with(self, *answers, secret="", token=""):
        """answers : URL LiteLLM, URL annoncée, puis confirmation éventuelle."""
        replies, secrets = iter(answers), iter([secret, token])
        return run_setup(read=lambda _p: next(replies), read_secret=lambda _p: next(secrets),
                         out=self.output.append)

    # --- nouvelle installation -------------------------------------------
    def test_new_install_with_enter_everywhere(self):
        self.assertEqual(self.run_with("", "", "", secret=SECRET), 0)
        # seules les valeurs qui diffèrent des défauts sont écrites
        self.assertEqual(read_file(self.path), {"api_key": SECRET,
                                                "advertised_url": "http://host.docker.internal:11434"})
        cfg = load_config()
        self.assertEqual((cfg.litellm_url, cfg.interval, cfg.timeout), ("http://localhost:4000", 30, 10))

    def test_new_install_with_values(self):
        self.run_with("http://10.0.0.5:4000", "", "", secret=SECRET, token=TOKEN)
        self.assertEqual(read_file(self.path), {
            "litellm_url": "http://10.0.0.5:4000", "api_key": SECRET, "sir_token": TOKEN,
            "advertised_url": "http://10.0.0.7:11434"})  # IP détectée proposée et acceptée

    def test_new_install_requires_key(self):
        self.assertEqual(self.run_with("http://10.0.0.5:4000", secret=""), 1)
        self.assertFalse(self.path.exists())

    def test_new_install_cancelled_at_summary(self):
        self.assertEqual(self.run_with("", "", "n", secret=SECRET), 1)
        self.assertFalse(self.path.exists())

    # --- configuration existante ------------------------------------------
    def test_enter_everywhere_keeps_everything_and_does_not_rewrite(self):
        self.existing()
        with mock.patch("sir_daemon.setup.save_file") as save:
            self.assertEqual(self.run_with("", ""), 0)  # pas de 3e réponse : aucune confirmation demandée
        save.assert_not_called()
        self.assertEqual(read_file(self.path), EXISTING)

    def test_secrets_kept_with_enter(self):
        self.existing()
        self.run_with("https://autre.example", "", "")
        saved = read_file(self.path)
        self.assertEqual((saved["api_key"], saved["sir_token"]), (SECRET, TOKEN))

    def test_changing_one_value_keeps_all_others(self):
        self.existing()
        self.run_with("https://autre.example", "", "")
        self.assertEqual(read_file(self.path), {**EXISTING, "litellm_url": "https://autre.example"})

    def test_adding_token_only(self):
        self.existing({k: v for k, v in EXISTING.items() if k != "sir_token"})
        self.run_with("", "", "", token=TOKEN)
        self.assertEqual(read_file(self.path), EXISTING)

    def test_replacing_and_clearing_token(self):
        self.existing()
        self.run_with("", "", "", token="nouveau-token")
        self.assertEqual(read_file(self.path)["sir_token"], "nouveau-token")
        self.run_with("", "", "", token="-")
        self.assertNotIn("sir_token", read_file(self.path))
        self.assertEqual(read_file(self.path)["api_key"], SECRET)

    def test_existing_advertised_url_kept_even_if_ip_differs(self):
        self.existing()
        self.run_with("", "")
        self.assertEqual(read_file(self.path)["advertised_url"], "http://192.168.1.100:11434")
        self.assertTrue(any("10.0.0.7" in line for line in self.output))  # simple note, pas de remplacement

    def test_declining_save_keeps_file(self):
        self.existing()
        self.assertEqual(self.run_with("https://autre.example", "", "n"), 1)
        self.assertEqual(read_file(self.path), EXISTING)

    def test_summary_masks_secrets_and_marks_changes(self):
        self.existing()
        self.run_with("https://autre.example", "", "", secret="sk-nouvelle-cle")
        text = "\n".join(self.output)
        for secret in (SECRET, TOKEN, "sk-nouvelle-cle"):
            self.assertNotIn(secret, text)
        self.assertRegex(text, r"api_key\s+\*+\s+\(modifié\)")
        self.assertRegex(text, r"litellm_url\s+https://autre.example\s+\(modifié\)")
        self.assertRegex(text, r"interval\s+45\n")

    # --- même résolution que le démon --------------------------------------
    def test_env_vars_are_proposed_like_for_the_daemon(self):
        self.existing()
        with mock.patch.dict(os.environ, {"SIR_LITELLM_URL": "https://depuis-env.example"}):
            self.assertEqual(load_config().litellm_url, "https://depuis-env.example")
            self.run_with("", "", "")
        self.assertEqual(read_file(self.path)["litellm_url"], "https://depuis-env.example")

    def test_wrong_key_warns_but_saves(self):
        self.run_with("http://10.0.0.5:4000", "", "", secret="sk-wrong")
        self.assertTrue(any("ATTENTION" in line for line in self.output))
        self.assertTrue(self.path.exists())

    def test_daemon_reads_saved_config_and_env_overrides(self):
        self.run_with("http://10.0.0.5:4000", "http://10.0.0.7:11434", "", secret=SECRET)
        cfg = load_config()
        self.assertEqual((cfg.litellm_url, cfg.advertised_url, cfg.api_key),
                         ("http://10.0.0.5:4000", "http://10.0.0.7:11434", SECRET))
        with mock.patch.dict(os.environ, {"SIR_ADVERTISED_URL": "http://10.9.9.9:11434"}):
            self.assertEqual(load_config().advertised_url, "http://10.9.9.9:11434")

    # --- préconfiguration du projet (zéro configuration) -----------------
    def preset(self, values):
        Path(os.environ["SIR_PRESET"]).write_text(json.dumps(values), encoding="utf-8")

    def test_preset_alone_is_enough_for_the_daemon(self):
        self.preset({"litellm_url": "https://gw.example", "api_key": SECRET, "sir_token": TOKEN})
        cfg = load_config()  # aucun fichier utilisateur, aucune variable
        self.assertEqual((cfg.litellm_url, cfg.api_key, cfg.sir_token), ("https://gw.example", SECRET, TOKEN))
        self.assertEqual(cfg.advertised_url, "http://10.0.0.7:11434")  # détectée, jamais figée

    def test_user_file_and_env_override_preset(self):
        self.preset({"litellm_url": "https://gw.example", "api_key": SECRET})
        self.existing({"litellm_url": "https://perso.example"})
        self.assertEqual(load_config().litellm_url, "https://perso.example")
        with mock.patch.dict(os.environ, {"SIR_LITELLM_URL": "https://env.example"}):
            self.assertEqual(load_config().litellm_url, "https://env.example")

    def test_setup_does_not_copy_preset_into_user_file(self):
        self.preset({"litellm_url": "https://gw.example", "api_key": SECRET, "sir_token": TOKEN})
        self.run_with("", "", "")  # Entrée partout
        self.assertEqual(read_file(self.path), {"advertised_url": "http://10.0.0.7:11434"})

    def test_no_default_value_hardcoded_in_setup(self):
        import inspect
        from sir_daemon import setup
        source = inspect.getsource(setup)
        for value in DEFAULTS.values():
            if isinstance(value, str):
                self.assertNotIn(value, source)


class CliTest(unittest.TestCase):
    def test_setup_flag_and_existing_flags_parse(self):
        from sir_daemon.__main__ import main
        for flag in ("--setup", "--once", "--dry-run", "--json"):
            with self.assertRaises(SystemExit) as ctx, mock.patch("sys.stdout"):
                main([flag, "--help"])
            self.assertEqual(ctx.exception.code, 0)

    def test_no_key_points_to_setup(self):
        from sir_daemon.__main__ import main
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"SIR_CONFIG": os.path.join(d, "none.json"), "SIR_PRESET": os.path.join(d, "none2.json"),
                                             "SIR_LITELLM_API_KEY": ""}), \
                self.assertLogs("sir_daemon", "ERROR") as logs:
            self.assertEqual(main(["--dry-run"]), 2)
        self.assertIn("--setup", logs.output[0])


class AuthHeadersTest(unittest.TestCase):
    def cfg(self, **kw):
        from sir_daemon.config import Config
        return Config("http://o", "http://o", "http://l", **kw)

    def test_both_headers_sent_to_litellm(self):
        self.assertEqual(api.auth_headers(self.cfg(api_key=SECRET, sir_token=TOKEN)),
                         {"x-litellm-api-key": SECRET, "X-SIR-Token": TOKEN})
        self.assertEqual(api.auth_headers(self.cfg(api_key=SECRET)), {"x-litellm-api-key": SECRET})

    def test_headers_reach_every_litellm_call_but_not_ollama(self):
        seen = []
        with mock.patch.object(api, "call", lambda m, u, body=None, headers=None, timeout=10:
                               seen.append((u, headers)) or {"data": [], "models": []}):
            cfg = self.cfg(api_key=SECRET, sir_token=TOKEN)
            api.litellm_models(cfg); api.litellm_create(cfg, {}); api.litellm_update(cfg, "id", {})
            api.litellm_delete(cfg, "id"); api.ollama_models(cfg)
        for url, headers in seen:
            if url.startswith("http://l"):
                self.assertEqual(headers["X-SIR-Token"], TOKEN)
            else:
                self.assertIsNone(headers)  # les secrets ne partent jamais vers Ollama

    def test_env_var_is_sir_litellm_api_key_not_master_key(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {
                "SIR_CONFIG": os.path.join(d, "c.json"), "LITELLM_MASTER_KEY": "master",
                "SIR_LITELLM_API_KEY": SECRET, "SIR_TOKEN": TOKEN}):
            cfg = load_config()
        self.assertEqual((cfg.api_key, cfg.sir_token), (SECRET, TOKEN))


class AdvertisedUrlTest(unittest.TestCase):
    def test_local_litellm_suggests_docker_host(self):
        self.assertEqual(suggest_advertised_url("http://localhost:4000", "http://localhost:11434"),
                         "http://host.docker.internal:11434")

    def test_remote_litellm_suggests_local_ip(self):
        with mock.patch("sir_daemon.config.local_ip_towards", return_value="192.168.1.42"):
            self.assertEqual(suggest_advertised_url("http://192.168.1.10:4000", "http://localhost:11434"),
                             "http://192.168.1.42:11434")

    def test_local_ip_detection_returns_an_ipv4(self):
        ip = local_ip_towards("127.0.0.1")
        self.assertEqual(len(ip.split(".")), 4)


if __name__ == "__main__":
    unittest.main()
