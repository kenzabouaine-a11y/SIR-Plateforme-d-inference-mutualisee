"""Tests des 4 routes du contrat v1, de bout en bout à travers FastAPI.

LiteLLM, le test d'Ollama et l'horloge sont simulés : aucun réseau, aucune attente réelle.
Rejoue automatiquement les scénarios testés à la main avec faux_agent.py.
"""

import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from sir_coord.besoins import Besoins, ModeleCatalogue
from sir_coord.config import Settings
from sir_coord.main import creer_app
from sir_coord.reseau import ApiError
from sir_coord.service import Coordinateur

ENROL = "enroll-test"
PETIT = "qwen2.5:0.5b"
CATALOGUE = {
    PETIT: ModeleCatalogue(vram_min_mb=0, ram_min_mb=2048, etudiants_par_instance=4),
    "qwen2.5:3b": ModeleCatalogue(vram_min_mb=4096, ram_min_mb=8192, etudiants_par_instance=8),
}
# Permanent : 1 instance du petit modèle. Créneau de 10 h à 12 h (UTC) : 1 instance de plus.
BESOINS = Besoins.model_validate({
    "permanent": [{"modele": PETIT, "etudiants": 4}],
    "creneaux": [{"nom": "TP", "modele": PETIT, "etudiants": 4,
                  "debut": "2027-01-12T10:00:00+00:00", "fin": "2027-01-12T12:00:00+00:00"}],
})
DEBUT = datetime(2027, 1, 12, 8, 0, tzinfo=timezone.utc)


def reglages(test):
    """Configuration de test : base SQLite temporaire, jamais la vraie base ni le vrai .env."""
    dossier = tempfile.TemporaryDirectory()
    test.addCleanup(dossier.cleanup)
    return Settings(master_key="sk-test", enroll_token=ENROL, database_url=f"sqlite:///{dossier.name}/test.db",
                    _env_file=None)


class FauxLiteLLM:
    """LiteLLM en mémoire : {id: entrée}."""

    def __init__(self):
        self.db: dict[str, dict] = {}
        self.en_panne = False

    def _verifier(self):
        if self.en_panne:
            raise ApiError("http://127.0.0.1:4000 -> Connection refused")

    def models(self):
        self._verifier()
        return copy.deepcopy(list(self.db.values()))

    def create(self, entry):
        self._verifier()
        if entry["model_info"]["id"] in self.db:
            raise ApiError("unique constraint", 500)
        self.db[entry["model_info"]["id"]] = copy.deepcopy(entry)

    def delete(self, dep_id):
        self._verifier()
        self.db.pop(dep_id, None)

    def managed_ids(self):
        return [d["model_info"]["id"] for d in self.models()
                if d["model_info"].get("managed_by") == "sir-coordinateur"]

    def machines(self):
        return sorted(d["model_info"]["sir_machine"] for d in self.db.values())


class Horloge:
    def __init__(self):
        self.t = DEBUT

    def __call__(self):
        return self.t

    def avancer(self, **delta):
        self.t += timedelta(**delta)


def machine(hardware_id, ram_mb=8192, vram_mb=0):
    return {"hardware_id": hardware_id, "hostname": hardware_id, "ram_mb": ram_mb, "vram_mb": vram_mb}


class RoutesTest(unittest.TestCase):
    def setUp(self):
        self.litellm = FauxLiteLLM()
        self.horloge = Horloge()
        self.sonde_ok = True
        self.sondes = []  # (port, modèle) testés

        def sonde(port, modele, delai):
            self.sondes.append((port, modele))
            return (True, "ok") if self.sonde_ok else (False, f"Ollama injoignable par le tunnel (port {port})")

        settings = reglages(self)
        self.coord = Coordinateur(settings, CATALOGUE, BESOINS, self.litellm, sonde=sonde, horloge=self.horloge)
        self.client = TestClient(creer_app(self.coord, surveillance=False))
        self.client.__enter__()  # lance le lifespan (réconciliation au démarrage)
        self.addCleanup(self.client.__exit__, None, None, None)

    # --- aides -----------------------------------------------------------------

    def post(self, chemin, jeton, corps=None):
        return self.client.post(chemin, json=corps if corps is not None else {},
                                headers={"Authorization": f"Bearer {jeton}"})

    def join(self, hardware_id, **ressources):
        r = self.post("/v1/join", ENROL, machine(hardware_id, **ressources))
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def ready(self, rep):
        return self.post("/v1/ready", rep["machine_token"],
                         {"model": rep["assignment"]["model"], "tunnel_port": rep["tunnel_port"]})

    def heartbeat(self, jeton):
        return self.post("/v1/heartbeat", jeton, {"status": "active"})

    def assertErreur(self, r, status, code):
        self.assertEqual(r.status_code, status, r.text)
        self.assertEqual(set(r.json()), {"error"})
        self.assertEqual(r.json()["error"]["code"], code)
        self.assertTrue(r.json()["error"]["message"])

    def machine_active(self, hardware_id):
        rep = self.join(hardware_id)
        self.assertEqual(self.ready(rep).json()["status"], "registered")
        return rep

    # --- join ------------------------------------------------------------------

    def test_accepted(self):
        rep = self.join("pc-a")
        self.assertEqual(rep["decision"], "accepted")
        self.assertIn("il manque 1 instance(s) de qwen2.5:0.5b", rep["reason"])
        self.assertEqual(rep["tunnel_port"], 20001)
        self.assertEqual(rep["assignment"], {"model": PETIT})
        self.assertEqual(rep["heartbeat_interval_s"], 15)
        self.assertTrue(rep["machine_token"])
        self.assertEqual(self.litellm.db, {})  # rien dans LiteLLM avant ready

    def test_refused_est_un_200_sans_jeton(self):
        rep = self.join("pc-faible", ram_mb=1024)
        self.assertEqual(rep["decision"], "refused")
        self.assertIn("1024 Mo de RAM", rep["reason"])
        self.assertTrue(rep["machine_id"])
        for champ in ("machine_token", "tunnel_port", "assignment"):
            self.assertNotIn(champ, rep)

    def test_standby_quand_le_besoin_est_couvert(self):
        self.machine_active("pc-a")
        rep = self.join("pc-b")
        self.assertEqual(rep["decision"], "standby")
        self.assertIn("en réserve", rep["reason"])
        self.assertEqual(rep["heartbeat_interval_s"], 60)
        self.assertTrue(rep["machine_token"])  # la réserve envoie aussi des signes de vie
        self.assertNotIn("tunnel_port", rep)
        self.assertNotIn("assignment", rep)

    def test_meme_hardware_id_meme_machine_nouveau_jeton(self):
        ancien = self.machine_active("pc-a")
        nouveau = self.join("pc-a")
        self.assertEqual(nouveau["machine_id"], ancien["machine_id"])
        self.assertNotEqual(nouveau["machine_token"], ancien["machine_token"])
        self.assertEqual(nouveau["tunnel_port"], ancien["tunnel_port"])
        self.assertErreur(self.heartbeat(ancien["machine_token"]), 401, "invalid_token")
        self.assertEqual(self.litellm.db, {})  # ancienne entrée retirée, en attente du nouveau ready

    # --- ready -----------------------------------------------------------------

    def test_ready_registered(self):
        rep = self.join("pc-a")
        r = self.ready(rep)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "registered")
        self.assertEqual(self.sondes, [(20001, PETIT)])
        (entree,) = self.litellm.db.values()
        self.assertEqual(entree["model_name"], PETIT)
        self.assertEqual(entree["litellm_params"], {"model": f"ollama/{PETIT}", "api_base": "http://127.0.0.1:20001"})
        self.assertEqual(entree["model_info"]["managed_by"], "sir-coordinateur")
        self.assertEqual(entree["model_info"]["sir_machine"], rep["machine_id"])
        # rejoué : pas de doublon
        self.assertEqual(self.ready(rep).json()["status"], "registered")
        self.assertEqual(len(self.litellm.db), 1)

    def test_ready_test_failed_puis_nouvel_essai(self):
        rep = self.join("pc-a")
        self.sonde_ok = False
        r = self.ready(rep)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "test_failed")
        self.assertIn("port 20001", r.json()["reason"])
        self.assertEqual(self.litellm.db, {})
        self.sonde_ok = True
        self.assertEqual(self.ready(rep).json()["status"], "registered")

    def test_ready_mauvaise_attribution_409(self):
        rep = self.join("pc-a")
        r = self.post("/v1/ready", rep["machine_token"], {"model": "qwen2.5:3b", "tunnel_port": 20001})
        self.assertErreur(r, 409, "assignment_mismatch")

    def test_ready_en_reserve_409(self):
        self.machine_active("pc-a")
        b = self.join("pc-b")
        r = self.post("/v1/ready", b["machine_token"], {"model": PETIT, "tunnel_port": 20002})
        self.assertErreur(r, 409, "not_assigned")

    def test_ready_litellm_en_panne_502(self):
        rep = self.join("pc-a")
        self.litellm.en_panne = True
        self.assertErreur(self.ready(rep), 502, "litellm_unavailable")
        self.litellm.en_panne = False
        self.assertEqual(self.ready(rep).json()["status"], "registered")

    # --- heartbeat : activate / release ------------------------------------------

    def test_heartbeat_none_quand_rien_ne_change(self):
        a = self.machine_active("pc-a")
        r = self.heartbeat(a["machine_token"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"action": "none", "heartbeat_interval_s": 15})

    def test_activate_au_debut_du_creneau_puis_release_a_la_fin(self):
        a = self.machine_active("pc-a")
        b = self.join("pc-b")
        self.assertEqual(b["decision"], "standby")
        self.assertEqual(self.heartbeat(b["machine_token"]).json()["action"], "none")

        self.horloge.t = DEBUT.replace(hour=9, minute=50)  # 10 min avant le créneau : 2 instances
        r = self.heartbeat(b["machine_token"]).json()
        self.assertEqual(r["action"], "activate")
        self.assertEqual((r["model"], r["tunnel_port"], r["heartbeat_interval_s"]), (PETIT, 20002, 15))
        rb = self.post("/v1/ready", b["machine_token"], {"model": PETIT, "tunnel_port": 20002})
        self.assertEqual(rb.json()["status"], "registered")
        self.assertEqual(self.litellm.machines(), sorted([a["machine_id"], b["machine_id"]]))

        self.horloge.t = DEBUT.replace(hour=12)  # fin du créneau : 1 seule instance
        r = self.heartbeat(a["machine_token"]).json()
        self.assertEqual(r["action"], "release")
        self.assertEqual(r["heartbeat_interval_s"], 60)
        self.assertEqual(self.litellm.machines(), [b["machine_id"]])  # retirée AVANT la réponse
        self.assertEqual(self.heartbeat(b["machine_token"]).json()["action"], "none")  # une seule libérée

    def test_activate_quand_une_machine_active_est_perdue(self):
        a = self.machine_active("pc-a")
        b = self.join("pc-b")
        self.horloge.avancer(seconds=46)
        self.heartbeat(b["machine_token"])  # B reste vivante ; A ne donne plus signe de vie
        perdues = self.coord.verifier_signes_de_vie()
        self.assertEqual([m.machine_id for m in perdues], [a["machine_id"]])
        r = self.heartbeat(b["machine_token"]).json()
        self.assertEqual((r["action"], r["tunnel_port"]), ("activate", 20001))  # port de A libéré
        self.post("/v1/ready", b["machine_token"], {"model": PETIT, "tunnel_port": 20001})
        self.assertEqual(self.litellm.machines(), [b["machine_id"]])

    # --- leave -----------------------------------------------------------------

    def test_leave(self):
        a = self.machine_active("pc-a")
        r = self.post("/v1/leave", a["machine_token"])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "left"})
        self.assertEqual(self.litellm.db, {})
        self.assertErreur(self.heartbeat(a["machine_token"]), 401, "invalid_token")

    # --- machine perdue --------------------------------------------------------

    def test_machine_perdue_apres_3_heartbeats_manques(self):
        a = self.machine_active("pc-a")
        b = self.join("pc-b")  # en réserve : 3 x 60 s
        self.horloge.avancer(seconds=45)
        self.assertEqual(self.coord.verifier_signes_de_vie(), [])  # pile 3 x 15 s : pas encore
        self.horloge.avancer(seconds=1)
        perdues = self.coord.verifier_signes_de_vie()
        self.assertEqual([m.machine_id for m in perdues], [a["machine_id"]])
        self.assertEqual(self.litellm.db, {})
        self.assertErreur(self.heartbeat(a["machine_token"]), 401, "invalid_token")  # l'agent refera join
        self.assertEqual(self.heartbeat(b["machine_token"]).status_code, 200)  # la réserve tient 180 s

    def test_heartbeat_regulier_garde_la_machine(self):
        a = self.machine_active("pc-a")
        for _ in range(10):
            self.horloge.avancer(seconds=15)
            self.heartbeat(a["machine_token"])
            self.assertEqual(self.coord.verifier_signes_de_vie(), [])

    # --- authentification et format d'erreur -----------------------------------

    def test_sans_jeton_401(self):
        r = self.client.post("/v1/join", json=machine("pc-a"))
        self.assertErreur(r, 401, "missing_token")

    def test_jeton_enrolement_invalide_401(self):
        self.assertErreur(self.post("/v1/join", "mauvais", machine("pc-a")), 401, "invalid_token")

    def test_jeton_machine_invalide_401(self):
        for route in ("/v1/ready", "/v1/heartbeat", "/v1/leave"):
            self.assertErreur(self.post(route, "inconnu", {"model": PETIT, "tunnel_port": 20001}),
                              401, "invalid_token")

    def test_jeton_enrolement_refuse_sur_les_routes_machine(self):
        self.assertErreur(self.heartbeat(ENROL), 401, "invalid_token")

    def test_requete_invalide_422(self):
        self.assertErreur(self.post("/v1/join", ENROL, {"hardware_id": "pc-a"}), 422, "invalid_request")

    def test_route_inconnue_404(self):
        self.assertErreur(self.client.get("/v2/rien"), 404, "not_found")


class ReconciliationTest(unittest.TestCase):
    def test_au_demarrage_retire_les_orphelins_et_garde_le_reste(self):
        litellm = FauxLiteLLM()
        litellm.db = {
            "orphelin": {"model_name": PETIT, "litellm_params": {},
                         "model_info": {"id": "orphelin", "managed_by": "sir-coordinateur"}},
            "manuel": {"model_name": "gpt", "litellm_params": {}, "model_info": {"id": "manuel"}},
            "daemon": {"model_name": PETIT, "litellm_params": {},
                       "model_info": {"id": "daemon", "managed_by": "sir-daemon"}},
        }
        settings = reglages(self)
        coord = Coordinateur(settings, CATALOGUE, BESOINS, litellm, sonde=lambda *a: (True, "ok"))
        with TestClient(creer_app(coord, surveillance=False)):
            pass
        self.assertEqual(sorted(litellm.db), ["daemon", "manuel"])

    def test_litellm_en_panne_au_demarrage_ne_bloque_pas(self):
        litellm = FauxLiteLLM()
        litellm.en_panne = True
        settings = reglages(self)
        coord = Coordinateur(settings, CATALOGUE, BESOINS, litellm, sonde=lambda *a: (True, "ok"))
        with TestClient(creer_app(coord, surveillance=False)) as client:
            self.assertEqual(client.get("/v2/rien").status_code, 404)  # l'application répond


if __name__ == "__main__":
    unittest.main()
