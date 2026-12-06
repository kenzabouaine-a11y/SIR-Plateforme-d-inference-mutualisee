import copy
import unittest
from pathlib import Path
from unittest import mock

from sir_daemon import api, tunnel as tunnel_mod
from sir_daemon.config import Config, port_range, preferred_port
from sir_daemon.sync import build_entry, plan, sync_once, taken_ports, unregister
from sir_daemon.tunnel import Tunnel, split_target, ssh_command

from tests.test_sync import FakeNet, LITELLM

HUB = "host.docker.internal"


def tcfg(machine, port=20001):
    return Config(ollama_url="http://localhost:11434", advertised_url=f"http://{HUB}:{port}",
                  litellm_url=LITELLM, api_key="sk-test", ssh_target="sir@10.0.0.1",
                  ssh_key="k", machine=machine)


class PortTest(unittest.TestCase):
    def test_range_and_stable_port(self):
        ports = port_range("20001-20050")
        self.assertEqual((ports[0], ports[-1], len(ports)), (20001, 20050, 50))
        self.assertEqual(preferred_port("pc-a", ports), preferred_port("pc-a", ports))
        self.assertIn(preferred_port("pc-a", ports), ports)

    def test_split_target(self):
        self.assertEqual(split_target("sir@10.0.0.1"), ("sir@10.0.0.1", "22"))
        self.assertEqual(split_target("sir@hote:2222"), ("sir@hote", "2222"))


class SshCommandTest(unittest.TestCase):
    def test_forwards(self):
        cfg = Config("http://localhost:11434", "", "http://127.0.0.1:14000", ssh_target="sir@10.0.0.1:2222")
        cmd = ssh_command(cfg, Path("k"), 20007)
        self.assertIn("20007:127.0.0.1:11434", cmd)          # 127.0.0.1, jamais "localhost" (IPv6)
        self.assertIn("14000:127.0.0.1:4000", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "2222")
        self.assertEqual(cmd[-1], "sir@10.0.0.1")
        self.assertIn("ExitOnForwardFailure=yes", cmd)

    def test_no_local_forward_for_remote_litellm(self):
        cfg = Config("http://localhost:11434", "", "https://passerelle.example", ssh_target="sir@h")
        self.assertNotIn("-L", ssh_command(cfg, Path("k"), 20001))


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        self.net = FakeNet()
        patcher = mock.patch.object(api, "call", self.net)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_entries_carry_machine(self):
        self.net.ollama["http://localhost:11434"] = ["qwen3:4b"]
        sync_once(tcfg("pc-a"))
        entry = next(iter(self.net.db.values()))
        self.assertEqual(entry["model_info"]["sir_machine"], "pc-a")

    def test_other_machine_same_address_never_touched(self):
        other = build_entry("phi4", f"http://{HUB}:20001", "pc-b")
        self.net.db = {other["model_info"]["id"]: copy.deepcopy(other)}
        self.net.ollama["http://localhost:11434"] = []
        sync_once(tcfg("pc-a", 20001))                         # même port par erreur, aucun modèle
        self.assertEqual(list(self.net.db.values()), [other])

    def test_port_change_removes_old_entries(self):
        self.net.ollama["http://localhost:11434"] = ["qwen3:4b"]
        sync_once(tcfg("pc-a", 20001))
        sync_once(tcfg("pc-a", 20002))                         # le tunnel a changé de port
        self.assertEqual([d["litellm_params"]["api_base"] for d in self.net.db.values()],
                         [f"http://{HUB}:20002"])

    def test_unregister_only_own_models(self):
        self.net.ollama["http://localhost:11434"] = ["qwen3:4b"]
        sync_once(tcfg("pc-a", 20001))
        sync_once(tcfg("pc-b", 20002))
        self.assertEqual(unregister(tcfg("pc-a", 20001)), 1)
        self.assertEqual([d["model_info"]["sir_machine"] for d in self.net.db.values()], ["pc-b"])

    def test_taken_ports(self):
        mine = build_entry("a", f"http://{HUB}:20001", "pc-a")
        theirs = build_entry("a", f"http://{HUB}:20002", "pc-b")
        legacy = build_entry("a", f"http://{HUB}:20003")          # ancien modèle sans propriétaire
        lan = build_entry("a", "http://10.0.0.5:11434", "pc-c")
        self.assertEqual(taken_ports([mine, theirs, legacy, lan], tcfg("pc-a")), {20002, 20003})


class EnsureTest(unittest.TestCase):
    def test_conflict_moves_to_next_free_port(self):
        cfg = tcfg("pc-a")
        t = Tunnel(cfg)
        first = t.port
        busy = build_entry("x", f"http://{HUB}:{first}", "pc-b")
        starts = []
        with mock.patch.object(Tunnel, "_start", lambda self: starts.append(self.port)), \
             mock.patch.object(Tunnel, "stop", lambda self: None), \
             mock.patch.object(api, "litellm_models", return_value=[busy]):
            t.ensure()
        self.assertEqual(starts[0], first)
        self.assertNotEqual(t.port, first)
        self.assertTrue(t.config.advertised_url.endswith(f":{t.port}"))


if __name__ == "__main__":
    unittest.main()
