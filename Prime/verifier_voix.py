"""Vérifications locales de la narration, sans modèle ni voix personnelle.

Exécuter avec python3 -E -s -B Prime/verifier_voix.py
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import lots
import narration
from diffusion import commander
from montage import _sonder
from prime import lire, sha


TEXTE = "Le témoin regarde la mer. Quel bateau vient de quitter le port ?"


def tache(**reglages):
    return {"id": "lecture", "format": "mp3", "synthese": {"texte": TEXTE, **reglages}}


class ControleVoix(unittest.TestCase):
    def setUp(self):
        zone = tempfile.TemporaryDirectory(prefix="prime-controle-voix-")
        self.addCleanup(zone.cleanup)
        self.racine = Path(zone.name)
        self.demandes = self.racine / "demandes"
        self.sorties = self.racine / "sorties"
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for cle in ("PRIME_VOIX_FREDERICK", "PRIME_CACHE_VOIX", "PRIME_CACHE_QWEN", "PRIME_CACHE_CHATTERBOX"):
            os.environ.pop(cle, None)

    def test_decoupage(self):
        texte = " ".join(f"Extrait numéro {i}. {TEXTE}" for i in range(1, 14))
        morceaux = narration.decouper(texte)
        self.assertGreater(len(morceaux), 1)
        self.assertTrue(all(0 < len(s) <= 180 and s.strip() for s in morceaux))
        self.assertEqual(" ".join(" ".join(morceaux).split()), texte)

    def test_reglages(self):
        narration.valider(tache(graine=15, pause_ms=0, vitesse=0.8))
        narration.valider(tache(moteur="qwen"))
        narration.valider(tache(moteur="chatterbox"))
        narration.valider(tache(graine=28, pause_ms=3000, vitesse=1.25))
        narration.valider({**tache(), "format": "mp4", "source": "image"})
        invalides = [
            tache(marge_ms=-1), tache(marge_ms=2001), tache(respiration_ms=751), tache(respiration_ms=-1),
            tache(moteur="inconnu"), tache(moteur=None), tache(moteur=["qwen"]),
            tache(texte=" \t\n "), tache(texte=42), tache(chemin="../original.wav"),
            tache(voix="autre.wav"), tache(pause_ms=-1), tache(pause_ms=3001),
            tache(vitesse=.79), tache(vitesse=1.26),
            {**tache(), "format": "mp4"}, {**tache(), "narration": "autre"},
        ]
        for i, entree in enumerate(invalides):
            with self.subTest(cas=i), self.assertRaises(ValueError):
                narration.valider(entree)

    def test_respiration(self):
        bruit = b"\x00\x40"*14400
        signal = bruit+bytes(2*4800)+bruit
        self.assertEqual(narration._respirer(signal,0),signal)
        avec = narration._respirer(signal,250)
        self.assertEqual(len(avec),len(signal)+12000)
        self.assertEqual(avec[len(bruit):-len(bruit)], bytes(2*10800))
        self.assertEqual(len(narration._respirer(bruit,200)),len(bruit))

    def test_selecteur_qwen(self):
        import atelier
        texte = self.racine / "essai.txt"
        texte.write_text(TEXTE, encoding="utf-8")
        for moteur in ("qwen","chatterbox"):
            def examiner(archives, sortie):
                with ZipFile(archives[0]) as z:
                    self.assertEqual(z.namelist(), ["commande.json"])
                    lot = json.loads(z.read("commande.json"))
                    self.assertEqual(lot["sources"], {})
                    s = lot["taches"][0]["synthese"]
                    self.assertEqual(s.get("moteur", "chatterbox"), moteur)
                    self.assertEqual(s["texte"], TEXTE)
            with patch.object(atelier, "traiter", side_effect=examiner):
                atelier.raconter(texte, self.sorties, "controle", moteur)

    def test_cache_distinct(self):
        from hashlib import sha256
        q = self.racine / "prises"
        q.mkdir()
        demande = {"texte": TEXTE, "graine": 425}
        cle = sha256(json.dumps([narration.VERSION,narration.ORIGINAL,demande],sort_keys=True).encode()).hexdigest()
        son = q / (cle + ".wav")
        import wave
        with wave.open(str(son),"wb") as w:
            w.setparams((1,2,24000,0,"NONE",""))
            w.writeframes(bytes(48000))
        son.with_suffix(".sha256").write_text(sha(son))
        args = ([demande], None, q, lambda _: None, self.racine)
        self.assertEqual(narration._produire(*args), [son])
        with self.assertRaisesRegex(ValueError, "Cache vocal absent"):
            narration._produire(*args, moteur="qwen")

    def test_lot_prive(self):
        lot, = commander("prive", {}, [tache()], self.demandes)
        self.assertEqual(list(self.demandes.iterdir()), [lot])
        with ZipFile(lot) as z:
            self.assertEqual(z.namelist(), ["commande.json"])
            demande = json.loads(z.read("commande.json"))
        self.assertEqual(demande["sources"], {})
        self.assertEqual(demande["taches"], [tache()])
        with self.assertRaises(ValueError):
            lots.preparer("incomplet", {}, [{"id": "vide", "format": "mp3"}], self.demandes)
        for i, tentative in enumerate((tache(texte=" "), tache(chemin="../voix.wav"))):
            with self.subTest(cas=i), self.assertRaises(ValueError):
                lots.preparer(f"refus-{i}", {}, [tentative], self.demandes)
        self.assertEqual(list(self.demandes.iterdir()), [lot])

    def test_archive_alteree(self):
        for i, nom in enumerate(("../voix.wav", "moteur.py", "inconnu.wav")):
            lot = lots.preparer(f"archive-{i}", {}, [tache()], self.demandes)
            with ZipFile(lot, "a") as z:
                z.writestr(nom, b"intrus")
            with self.subTest(entree=nom), self.assertRaises(ValueError):
                lots.ouvrir(lot, self.sorties)
        self.assertFalse(self.sorties.exists())

    def test_raconter_sans_reference(self):
        texte = self.racine / "lecture.txt"
        texte.write_text(TEXTE, encoding="utf-8")
        cli = Path(__file__).with_name("atelier.py")
        res = subprocess.run(
            [sys.executable, "-E", "-s", "-B", str(cli), "raconter", str(texte),
             str(self.sorties), "--nom", "test-cli"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 1, res.stderr)
        bilan = json.loads(res.stdout)
        self.assertEqual((bilan["demandes"], bilan["termines"]), (1, 0))
        erreur = bilan["erreurs"][0]["raison"]
        self.assertRegex(erreur.lower(), r"voix|référence|enregistrement")
        self.assertNotIn(TEXTE, erreur)
        self.assertFalse((self.sorties / "test-cli" / "narration.mp3").exists())

    def test_autre_tache_et_reprise(self):
        source = self.racine / "son.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi", "-i",
                        "sine=frequency=450:sample_rate=48000:duration=1", str(source)],
                       check=True, timeout=30)
        empreinte = sha(source)
        suite = {"id": "direct", "format": "mp3", "source": "son"}
        lot, = commander("mixte", {"son": source}, [tache(), suite], self.demandes)
        rep = self.sorties / "mixte"
        mp3 = rep / "direct.mp3"
        for passage in range(2):
            recu = lots.ouvrir(lot, self.sorties)
            self.assertEqual(recu["code"], 1)
            self.assertEqual(lire(rep / "recu.json"), recu)
            self.assertNotIn(TEXTE, json.dumps(recu, ensure_ascii=False))
            echec, succes = recu["statuts"]
            self.assertEqual(echec["statut"], "échec")
            self.assertRegex(echec["erreur"].lower(), r"voix|référence|enregistrement")
            self.assertFalse((rep / "lecture.mp3").exists())
            self.assertEqual(succes["statut"], "terminé")
            self.assertEqual(succes["sortie"]["sha256"], sha(mp3))
            _, audio, duree = _sonder(mp3)
            self.assertTrue(audio)
            self.assertAlmostEqual(duree, 1, delta=.1)
            etat = (sha(mp3), mp3.stat().st_mtime_ns)
            if passage == 0:
                initial = etat
            else:
                self.assertEqual(etat, initial)
        self.assertEqual(empreinte, sha(source))

    def test_mixage_video_et_protection_de_la_fin(self):
        """Vérifier le vrai mixage avec un signal témoin en lieu et place de la synthèse."""
        video = self.racine / "mire.mp4"
        signal = self.racine / "bip.wav"
        for args in (
            ["-i", "testsrc2=s=160x90:r=25:d=2", "-c:v", "libx264", "-threads", "1",
             "-pix_fmt", "yuv420p", str(video)],
            ["-i", "sine=frequency=600:sample_rate=24000:duration=1", "-ac", "1", str(signal)],
        ):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "lavfi", *args],
                           check=True, timeout=30)
        film = {**tache(), "id": "film", "format": "mp4", "source": "image"}
        court = {**film, "id": "court", "fin": .4}
        lot, = commander("image", {"image": video}, [court, film], self.demandes)
        with patch.object(narration, "_reference", return_value=signal), \
                patch.object(narration, "_produire", return_value=[signal]):
            recu = lots.ouvrir(lot, self.sorties)
        echec, succes = recu["statuts"]
        rep = self.sorties / "image"
        self.assertEqual(echec["statut"], "échec")
        self.assertIn("narration", echec["erreur"].lower())
        self.assertFalse((rep / "court.mp4").exists())
        self.assertEqual(succes["statut"], "terminé")
        rendu = rep / "film.mp4"
        image, audio, duree = _sonder(rendu)
        self.assertTrue(image and audio)
        self.assertAlmostEqual(duree, 2, delta=.1)
        son = subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(rendu), "-vn",
             "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], timeout=30)
        self.assertTrue(any(son), "La piste audio de la mire est silencieuse.")


if __name__ == "__main__":
    unittest.main(verbosity=2)
