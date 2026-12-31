"""Tests isolés avec mires et journal temporaire. Aucun accès aux réseaux sociaux."""
from pathlib import Path
import json
import shutil
import tempfile

import atelier
from diffusion import commander, plan, noter, fiche
from prime import lire, sha
from verifier_serie import mires, plans, verifier


def refuse(f, *args, **kwargs):
    try:
        f(*args, **kwargs)
    except (ValueError, FileExistsError):
        return
    raise AssertionError("Une action non prévue est passée.")


def verifier_diffusion(base):
    src = mires(base)
    demandes, sorties, journal = (base / n for n in ("Demandes", "Résultats", "Diffusions"))
    sorties.mkdir()
    journal.mkdir()
    lot = "verification"
    commandes = plans(10)
    for i, tache in enumerate(commandes, 1):
        tache["titre"] = "Essai " + str(i)
    commandes[1]["destinations"] = []
    commandes[2]["destinations"] = ["crime"]
    commandes[3].update(debut=1.5, fin=0.25)
    bloc = dict(nom=lot, sources={k: p.name for k,p in src.items()}, nombre=10, videos=commandes,
                destinations=["facebook", "youtube"])
    entree = base / "serie.json"
    entree.write_text(json.dumps(bloc), encoding="utf-8")
    a, d = atelier.preparer(entree, base, demandes)
    fiche_lot = demandes / d["nom"]
    cle = d["sha256"]
    archive = demandes / a["nom"]
    resume = atelier.traiter([archive], base/"travail")
    verifier(resume["termines"] == 9 and resume["erreurs"][0]["id"] == "video-004", "Bilan erroné")
    for p in (base / "travail" / lot).iterdir():
        if p.suffix == ".mp4" or p.name == "recu.json":
            shutil.copyfile(p, sorties / (lot+"-"+p.name))
    refuse(plan, fiche_lot, sorties, journal, "0"*64)
    def suite():
        return plan(fiche_lot, sorties, journal, cle)
    actions = suite()
    verifier(len(actions) == 17 and sum(x["action"] == "preparer" for x in actions) == 15, str(actions))
    verifier(all(x["mode"] == "preparation" for x in actions), "Mise en public intempestive")
    verifier(not any(x["id"]=="video-002" for x in actions), "Vidéo privée ciblée")
    verifier({x["cible"] for x in actions if x["id"]=="video-003"} == {"crime"}, "Mauvaise chaîne")
    print("Série unique de 10. 9 MP4, 15 préparations simulées, 2 envois bloqués pour le montage 4.", flush=True)
    k = actions[0]["cle"]
    noter(journal, k, "depot", lot)
    refuse(noter, journal, k, "depot", lot)
    verifier(suite()[0]["action"] == "verifier_sans_renvoyer", "Reprise ambiguë non protégée")
    noter(journal, k, "preparation", "brouillon-temoin")
    verifier(suite()[0]["action"] == "deja_prepare", "Brouillon dupliqué")
    envois = lire(fiche_lot)["envois"]
    envois[0]["mode"] = "public"
    autre = base / "mise-en-public"
    autre.mkdir()
    nouveau = fiche(archive, envois[:1], autre)
    refuse(plan, nouveau, sorties, journal, cle)
    def suite_publique():
        return plan(nouveau, sorties, journal, sha(nouveau))[0]["action"]
    verifier(suite_publique() == "publier_existant", "Réimport au lieu de reprendre le brouillon")
    noter(journal, k, "publication", "brouillon-temoin")
    verifier(suite_publique() == "verifier_sans_republier", "Publication ambiguë non protégée")
    noter(journal, k, "public", "simulation")
    verifier(suite_publique() == "deja_public", "Double publication")
    print("Reprise avant et après envoi, réemploi du brouillon et changement de consigne vérifiés hors ligne.", flush=True)
    refuse(commander, "instagram", src, plans(1), demandes, destinations=["instagram"])
    refuse(commander, "doublon", src, plans(1), demandes, destinations=["facebook","facebook"])
    seul, = commander("local", src, plans(3), demandes, nombre=3)
    verifier(seul.name == "local.prime.zip", "Montage seul incorrect")
    mp4 = sorties / actions[0]["fichier"]
    with mp4.open("ab") as f:
        f.write(b"alteration")
    verifier(suite_publique() == "bloque", "MP4 modifié non refusé")
    print("Montage sans envoi confirmé. Instagram, doublons, ordre sans accord et média modifié refusés.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        verifier_diffusion(Path(d))
