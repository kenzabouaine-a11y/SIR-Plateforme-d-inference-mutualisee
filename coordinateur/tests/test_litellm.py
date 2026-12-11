import unittest

from sir_coord.litellm import MANAGED_BY, build_entry, model_id

PORT = "http://127.0.0.1:20001"
A = "0a67be69-1e96-596f-8614-c0a818339c8c"
B = "66f7093c-a082-54c1-b43e-30ed70fb272b"


class ModelIdTest(unittest.TestCase):
    def test_deux_machines_meme_port_meme_modele_ids_differents(self):
        # A tombe, B reprend le même port pour le même modèle : un retrait tardif de
        # l'entrée de A ne doit jamais pouvoir supprimer celle de B.
        id_a = build_entry("qwen2.5:0.5b", PORT, A)["model_info"]["id"]
        id_b = build_entry("qwen2.5:0.5b", PORT, B)["model_info"]["id"]
        self.assertNotEqual(id_a, id_b)

    def test_id_stable_pour_la_meme_machine(self):
        # ready rejoué : même id, donc pas de doublon dans LiteLLM
        self.assertEqual(model_id(A, PORT, "qwen2.5:0.5b"), model_id(A, PORT + "/", "qwen2.5:0.5b"))
        self.assertNotEqual(model_id(A, PORT, "qwen2.5:0.5b"), model_id(A, PORT, "qwen2.5:3b"))
        self.assertNotEqual(model_id(A, PORT, "qwen2.5:0.5b"),
                            model_id(A, "http://127.0.0.1:20002", "qwen2.5:0.5b"))

    def test_entree(self):
        e = build_entry("qwen2.5:0.5b", PORT, A)
        self.assertEqual(e["model_name"], "qwen2.5:0.5b")
        self.assertEqual(e["litellm_params"], {"model": "ollama/qwen2.5:0.5b", "api_base": PORT})
        self.assertEqual(e["model_info"]["managed_by"], MANAGED_BY)
        self.assertEqual(e["model_info"]["sir_machine"], A)


if __name__ == "__main__":
    unittest.main()
