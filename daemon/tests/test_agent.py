import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sir_daemon.agent_config import load_agent_config
from sir_daemon.coordinator_api import CoordinatorClient, CoordinatorError
from sir_daemon.agent_runtime import _modele_present, _ollama_pull
from sir_daemon.tunnel import Tunnel, split_target


class ConfigTest(unittest.TestCase):
    def test_env_file_required_and_identity_is_stable(self):
        with tempfile.TemporaryDirectory() as d:
            env = Path(d) / ".env"
            identity = Path(d) / "agent.json"
            env.write_text("SIR_COORDINATOR_URL=http://127.0.0.1:18000\n"
                           "SIR_ENROLL_TOKEN=secret\nSIR_SSH_TARGET=sir@example.org:2222\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"SIR_AGENT_ENV": str(env), "SIR_AGENT_CONFIG": str(identity)}, clear=True):
                one, two = load_agent_config(), load_agent_config()
            self.assertEqual(one.hardware_id, two.hardware_id)
            self.assertEqual(one.coordinator_local_port, 18000)
            self.assertEqual(json.loads(identity.read_text())["hardware_id"], one.hardware_id)
            self.assertEqual(one.ssh_target, "sir@example.org:2222")


class OllamaModelTest(unittest.TestCase):
    def test_existing_model_is_detected_without_pull(self):
        from sir_daemon.agent_config import AgentConfig
        cfg = AgentConfig("http://127.0.0.1:8000", 18000, "enroll", "sir@host", "/tmp/key",
                          "http://127.0.0.1:11434", 300, 30, 15, "id", "host", Path("agent.json"))
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b'{"models":[{"name":"llama3.2:1b","model":"llama3.2:1b"}]}'
        with mock.patch("sir_daemon.agent_runtime.urllib.request.build_opener") as build:
            build.return_value.open.return_value = Response()
            self.assertTrue(_modele_present(cfg, "llama3.2:1b"))
            self.assertFalse(_modele_present(cfg, "qwen2.5:3b"))
        build.return_value.open.assert_called()

    def test_pull_does_not_deadlock_when_stderr_is_large(self):
        from sir_daemon.agent_config import AgentConfig

        with tempfile.TemporaryDirectory() as d:
            fake_ollama = Path(d) / "ollama"
            fake_ollama.write_text(
                f"#!{sys.executable}\nimport sys\nsys.stderr.write('x' * 1_000_000)\nsys.stderr.flush()\n",
                encoding="utf-8",
            )
            fake_ollama.chmod(0o755)
            env = {**os.environ, "PATH": f"{d}{os.pathsep}{os.environ['PATH']}"}
            result = subprocess.run(
                [sys.executable, "-c", (
                    "from pathlib import Path; "
                    "from sir_daemon.agent_config import AgentConfig; "
                    "import sir_daemon.agent_runtime as runtime; "
                    "runtime._modele_present = lambda cfg, model: False; "
                    "cfg = AgentConfig('http://127.0.0.1:8000', 18000, 'enroll', 'sir@host', '/tmp/key', "
                    "'http://127.0.0.1:11434', 300, 30, 15, 'id', 'host', Path('agent.json')); "
                    "print(runtime._ollama_pull(cfg, object(), 'token', 'qwen2.5:0.5b', 5, 15))"
                )],
                cwd=Path(__file__).resolve().parents[1],
                env=env,
                capture_output=True,
                text=True,
                timeout=3,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("(15, None)", result.stdout)


class ApiTest(unittest.TestCase):
    def test_paths_and_bearer_headers(self):
        seen = []
        def fake(method, url, body=None, token=None, timeout=10):
            seen.append((method, url, body, token))
            return {"decision": "standby"}
        with mock.patch("sir_daemon.coordinator_api.call", fake):
            client = CoordinatorClient("http://127.0.0.1:18000")
            client.join("enroll", {"hardware_id": "id"})
            client.ready("machine", "model:1", 20001)
            client.heartbeat("machine", status="loading", model="model:1")
            client.leave("machine")
        self.assertEqual([x[1].split("/")[-1] for x in seen], ["join", "ready", "heartbeat", "leave"])
        self.assertEqual([x[3] for x in seen], ["enroll", "machine", "machine", "machine"])

    def test_http_status_preserved(self):
        error = CoordinatorError("unauthorized", 401)
        self.assertEqual(error.status, 401)


class TunnelTest(unittest.TestCase):
    def test_command_uses_coordinator_local_forward_and_assigned_reverse_port(self):
        from sir_daemon.agent_config import AgentConfig
        from sir_daemon.tunnel import ssh_command
        cfg = AgentConfig("http://127.0.0.1:8000", 18000, "enroll", "sir@host:2222", "/tmp/key",
                          "http://127.0.0.1:11434", 300, 30, 15, "id", "host", Path("agent.json"))
        self.assertEqual(split_target(cfg.ssh_target), ("sir@host", "2222"))
        command = ssh_command(cfg, Path(cfg.ssh_key), 20042)
        self.assertIn("18000:127.0.0.1:8000", command)
        self.assertIn("20042:127.0.0.1:11434", command)
        tunnel = Tunnel(cfg)
        with mock.patch("sir_daemon.tunnel.subprocess.Popen") as popen, \
             mock.patch("sir_daemon.tunnel.socket.create_connection") as connect, \
             mock.patch("sir_daemon.tunnel.time.sleep"):
            proc = mock.Mock()
            proc.poll.return_value = None
            popen.return_value = proc
            tunnel.ensure(20042)
        command = popen.call_args.args[0]
        self.assertIn("18000:127.0.0.1:8000", command)
        self.assertIn("20042:127.0.0.1:11434", command)
        self.assertEqual(command[command.index("-p") + 1], "2222")
        tunnel.stop()


if __name__ == "__main__":
    unittest.main()
