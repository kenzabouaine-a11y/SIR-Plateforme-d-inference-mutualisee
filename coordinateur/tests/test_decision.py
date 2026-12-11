import unittest
from datetime import datetime, timedelta, timezone

from sir_coord.besoins import (Besoins, ModeleCatalogue, charger_besoins, charger_catalogue,
                               instances_requises)
from sir_coord.config import BASE_DIR
from sir_coord.decision import Ressources, decider

CATALOGUE = {
    "qwen2.5-coder:7b": ModeleCatalogue(vram_min_mb=8192, ram_min_mb=16384, etudiants_par_instance=4),
    "qwen2.5:3b": ModeleCatalogue(vram_min_mb=4096, ram_min_mb=8192, etudiants_par_instance=8),
}
GROSSE = Ressources(ram_mb=32768, vram_mb=12288)
PETITE = Ressources(ram_mb=16384, vram_mb=6144)


class DecisionTest(unittest.TestCase):
    def test_refused_si_aucun_modele_ne_tient(self):
        d = decider(Ressources(ram_mb=8192, vram_mb=2048), CATALOGUE, {"qwen2.5:3b": 1}, {}, True)
        self.assertEqual(d.decision, "refused")
        self.assertIn("2048 Mo de VRAM", d.raison)
        self.assertIn("qwen2.5:3b", d.raison)
        self.assertIsNone(d.modele)

    def test_refused_si_ram_insuffisante(self):
        d = decider(Ressources(ram_mb=4096, vram_mb=24576), CATALOGUE, {"qwen2.5:3b": 1}, {}, True)
        self.assertEqual(d.decision, "refused")

    def test_standby_si_besoins_couverts(self):
        d = decider(GROSSE, CATALOGUE, {"qwen2.5:3b": 1}, {"qwen2.5:3b": 1}, True)
        self.assertEqual(d.decision, "standby")
        self.assertTrue(d.raison)

    def test_standby_si_seul_le_modele_trop_gros_manque(self):
        d = decider(PETITE, CATALOGUE, {"qwen2.5-coder:7b": 2}, {}, True)
        self.assertEqual(d.decision, "standby")

    def test_standby_si_plus_de_port(self):
        d = decider(GROSSE, CATALOGUE, {"qwen2.5:3b": 1}, {}, port_libre=False)
        self.assertEqual(d.decision, "standby")
        self.assertIn("port", d.raison)

    def test_accepted_plus_grand_manque_puis_plus_gros_modele(self):
        d = decider(GROSSE, CATALOGUE, {"qwen2.5:3b": 3, "qwen2.5-coder:7b": 2}, {"qwen2.5:3b": 1}, True)
        self.assertEqual((d.decision, d.modele), ("accepted", "qwen2.5-coder:7b"))  # manque 2 et 2 : le plus gros
        d = decider(PETITE, CATALOGUE, {"qwen2.5:3b": 2, "qwen2.5-coder:7b": 2}, {}, True)
        self.assertEqual(d.modele, "qwen2.5:3b")  # le 7b ne tient pas sur la petite machine
        d = decider(GROSSE, CATALOGUE, {"qwen2.5:3b": 3, "qwen2.5-coder:7b": 1}, {}, True)
        self.assertEqual(d.modele, "qwen2.5:3b")  # le plus grand manque d'abord
        self.assertIn("il manque 3 instance(s)", d.raison)


class BesoinsTest(unittest.TestCase):
    def besoins(self):
        return Besoins.model_validate({
            "permanent": [{"modele": "qwen2.5:3b", "etudiants": 9}],
            "creneaux": [{"nom": "TP", "modele": "qwen2.5:3b", "etudiants": 10,
                          "debut": "2027-01-12T08:00:00+01:00", "fin": "2027-01-12T12:00:00+01:00"}]})

    def test_arrondi_superieur_et_cumul(self):
        debut = datetime(2027, 1, 12, 7, 0, tzinfo=timezone.utc)  # 08:00 à Paris
        b = self.besoins()
        self.assertEqual(instances_requises(b, CATALOGUE, debut - timedelta(minutes=11)), {"qwen2.5:3b": 2})
        self.assertEqual(instances_requises(b, CATALOGUE, debut - timedelta(minutes=10)), {"qwen2.5:3b": 3})
        self.assertEqual(instances_requises(b, CATALOGUE, debut + timedelta(hours=4)), {"qwen2.5:3b": 2})

    def test_date_sans_fuseau_refusee(self):
        with self.assertRaises(ValueError):
            Besoins.model_validate({"creneaux": [{"nom": "TP", "modele": "qwen2.5:3b", "etudiants": 1,
                                                  "debut": "2027-01-12T08:00:00", "fin": "2027-01-12T12:00:00"}]})

    def test_fichiers_exemple_valides(self):
        catalogue = charger_catalogue(BASE_DIR / "catalogue.yaml")
        besoins = charger_besoins(BASE_DIR / "besoins.yaml", catalogue)
        self.assertTrue(besoins.permanent)

    def test_modele_hors_catalogue_refuse(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "besoins.yaml"
            path.write_text("permanent:\n  - modele: inconnu:1b\n    etudiants: 3\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                charger_besoins(path, CATALOGUE)


if __name__ == "__main__":
    unittest.main()
