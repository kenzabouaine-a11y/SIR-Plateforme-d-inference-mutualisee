"""Le registre survit au redémarrage du coordinateur et aux pannes de la base (SQLite temporaire)."""

import unittest
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import create_engine, text

from sir_coord.config import Settings
from sir_coord.registre import Registre, RegistreIndisponible, machine_id_pour
from sir_coord.schemas import HeartbeatRequest, JoinRequest, ReadyRequest
from sir_coord.service import Coordinateur, ErreurApi

from test_routes import BESOINS, CATALOGUE, DEBUT, ENROL, FauxLiteLLM, Horloge, reglages


class RegistreTest(unittest.TestCase):
    def setUp(self):
        self.settings = reglages(self)
        self.url = self.settings.database_url.get_secret_value()
        self.litellm, self.horloge = FauxLiteLLM(), Horloge()
        self.coord = self.demarrer()

    def demarrer(self):
        """Nouveau coordinateur sur la même base : simule un redémarrage."""
        coord = Coordinateur(self.settings, CATALOGUE, BESOINS, self.litellm,
                             sonde=lambda *a: (True, "ok"), horloge=self.horloge)
        self.addCleanup(coord.registre.fermer)
        return coord

    def join(self, hardware_id):
        return self.coord.join(JoinRequest(hardware_id=hardware_id, hostname=hardware_id, ram_mb=8192, vram_mb=0))

    def ready(self, rep):
        return self.coord.ready(self.coord.authentifier(rep.machine_token),
                                ReadyRequest(model=rep.assignment.model, tunnel_port=rep.tunnel_port))

    def heartbeat(self, rep):
        return self.coord.heartbeat(self.coord.authentifier(rep.machine_token), HeartbeatRequest())

    def sql(self, requete):
        moteur = create_engine(self.url)
        try:
            with moteur.begin() as cx:
                resultat = cx.execute(text(requete))
                return [tuple(l) for l in resultat] if resultat.returns_rows else None
        finally:
            moteur.dispose()

    # --- redémarrage -----------------------------------------------------------

    def test_machines_retrouvees_apres_redemarrage(self):
        a = self.join("pc-a")
        self.ready(a)
        b = self.join("pc-b")
        avant = {m.machine_id: m for m in self.coord.registre.machines()}
        self.coord = self.demarrer()
        self.assertEqual({m.machine_id: m for m in self.coord.registre.machines()}, avant)
        self.assertEqual(self.coord.reconcilier_litellm(), 0)  # l'entrée de A est conservée
        self.assertEqual(self.litellm.machines(), [a.machine_id])
        self.assertEqual(self.heartbeat(a).action, "none")  # jetons toujours valables, sans refaire join
        self.assertEqual(self.heartbeat(b).action, "none")
        self.assertEqual(self.coord.registre.port_libre(), 20002)  # le port de A reste réservé

    def test_machine_en_attente_de_ready_peut_finir_apres_redemarrage(self):
        a = self.join("pc-a")
        self.coord = self.demarrer()
        self.assertEqual(self.ready(a).status, "registered")

    def test_delai_de_grace_puis_perte(self):
        a = self.join("pc-a")
        self.ready(a)
        self.horloge.avancer(hours=1)  # coordinateur arrêté pendant une heure
        self.coord = self.demarrer()
        self.assertEqual(self.coord.verifier_signes_de_vie(), [])
        self.horloge.avancer(seconds=46)
        self.assertEqual([m.machine_id for m in self.coord.verifier_signes_de_vie()], [a.machine_id])
        self.assertEqual(self.litellm.db, {})
        self.assertEqual(self.sql("SELECT * FROM machines"), [])

    def test_leave_enregistre(self):
        a = self.join("pc-a")
        self.coord.leave(self.coord.authentifier(a.machine_token))
        self.coord = self.demarrer()
        self.assertEqual(self.coord.registre.machines(), [])
        with self.assertRaises(ErreurApi) as ctx:
            self.heartbeat(a)
        self.assertEqual(ctx.exception.status, 401)

    def test_activate_et_release_enregistres(self):
        a, b = self.join("pc-a"), self.join("pc-b")
        self.horloge.t = DEBUT.replace(hour=10)
        self.assertEqual(self.heartbeat(b).action, "activate")
        self.horloge.t = DEBUT.replace(hour=12)
        self.assertEqual(self.heartbeat(a).action, "release")
        self.coord = self.demarrer()
        etats = {m.hardware_id: (m.etat, m.tunnel_port, m.intervalle_s) for m in self.coord.registre.machines()}
        self.assertEqual(etats, {"pc-a": ("standby", None, 60), "pc-b": ("assigned", 20002, 15)})

    def test_nouveau_join_remplace_l_ancien_jeton(self):
        ancien, nouveau = self.join("pc-a"), self.join("pc-a")
        self.coord = self.demarrer()
        self.assertIsNone(self.coord.registre.par_jeton(ancien.machine_token))
        self.assertEqual(self.coord.registre.par_jeton(nouveau.machine_token).machine_id, machine_id_pour("pc-a"))
        self.assertEqual(len(self.sql("SELECT * FROM machines")), 1)

    # --- secrets ---------------------------------------------------------------

    def test_aucun_jeton_en_clair_dans_la_base(self):
        a = self.join("pc-a")
        contenu = Path(self.url.removeprefix("sqlite:///")).read_bytes()
        self.assertIn(b"pc-a", contenu)
        self.assertNotIn(a.machine_token.encode(), contenu)

    def test_configuration_de_la_base(self):
        def url(valeur):
            return Settings(master_key="sk-test", enroll_token=ENROL, database_url=valeur, _env_file=None)

        s = url("postgresql://u:motdepasse@127.0.0.1:5432/b")
        self.assertEqual(s.database_url.get_secret_value(), "postgresql+psycopg://u:motdepasse@127.0.0.1:5432/b")
        self.assertNotIn("motdepasse", repr(s))
        for mauvaise in ("", "postgresql://u:a-remplacer@h/b", "mysql://u:p@h/b"):
            with self.assertRaises(ValidationError):
                url(mauvaise)

    # --- pannes de la base -----------------------------------------------------

    def test_base_en_panne_puis_rattrapage(self):
        a = self.join("pc-a")
        self.sql("ALTER TABLE machines RENAME TO indisponible")  # toute écriture échoue
        with self.assertLogs("sir_coord", "ERROR"):
            b = self.join("pc-b")
        self.assertEqual(self.ready(a).status, "registered")  # le service continue en mémoire
        self.assertEqual(self.heartbeat(b).action, "none")
        self.sql("ALTER TABLE indisponible RENAME TO machines")
        self.heartbeat(b)
        self.coord = self.demarrer()
        self.assertEqual({m.hardware_id: m.etat for m in self.coord.registre.machines()},
                         {"pc-a": "active", "pc-b": "standby"})

    def test_base_inaccessible_au_demarrage(self):
        with self.assertRaises(RegistreIndisponible):
            Registre([20001], "sqlite:////dossier/inexistant/test.db")


if __name__ == "__main__":
    unittest.main()
