#!/usr/bin/env python3
"""Test local de la série MP4. Lancer avec python3 -E -s -B Prime/verifier_serie.py."""
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import lots
from serie import preparer_serie


def verifier(condition, message):
    if not condition:
        raise AssertionError(message)


def etat(fichiers):
    """Relever le contenu et la date pour détecter aussi un réencodage identique."""
    resultat = {}
    for chemin in fichiers:
        with chemin.open("rb") as flux:
            empreinte = hashlib.file_digest(flux, "sha256").hexdigest()
        resultat[chemin.name] = (empreinte, chemin.stat().st_mtime_ns)
    return resultat


def mires(base):
    sources = {}
    for i in range(3):
        cle = f"plan{i + 1}"
        chemin = base / (cle + ".mp4")
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-n",
            "-f", "lavfi", "-i", f"testsrc2=s=320x180:r=25:d=2,hue=h={i * 90}",
            "-f", "lavfi", "-i", f"sine=frequency={330 + 110 * i}:sample_rate=48000:duration=2",
            "-c:v", "libx264", "-threads:v", "2", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-t", "2", str(chemin)
        ], check=True, timeout=60)
        sources[cle] = chemin
    return sources


def plans(nombre):
    return [
        {"source": f"plan{i % 3 + 1}", "debut": (i % 25) / 25,
         "fin": (i % 25 + 12) / 25, "zoom": round(1 + i * 0.02, 2)}
        for i in range(nombre)
    ]


def controler_lot(archive, sorties, echec=None):
    recu = lots.ouvrir(archive, sorties)
    dossier = sorties / recu["lot"]
    attendus = [f"video-{i:03d}" for i in range(1, 11)]
    lignes = recu["statuts"]
    verifier([v["id"] for v in lignes] == attendus, "Numérotation ou ordre incorrect.")
    verifier(recu["code"] == int(echec is not None), "Code de retour incorrect.")
    fichiers = etat(dossier.glob("*.mp4"))
    noms = {ident + ".mp4" for ident in attendus if ident != echec}
    verifier(set(fichiers) == noms, "Sorties manquantes ou surnuméraires.")
    verifier(len({v[0] for v in fichiers.values()}) == len(noms), "Montages dupliqués.")
    for ligne in lignes:
        ident = ligne["id"]
        if ident == echec:
            verifier(ligne["statut"] == "échec" and ligne.get("erreur"),
                     "La coupe invalide n'a pas été signalée.")
            continue
        verifier(ligne["statut"] == "terminé" and ligne["progression"] == 100,
                 f"{ident} est inachevée.")
        info = ligne["sortie"]
        nom = ident + ".mp4"
        verifier(info["nom"] == nom and fichiers[nom][0] == info["sha256"],
                 f"Empreinte incorrecte pour {nom}.")
        verifier(abs(info["duree"] - 0.48) < 0.08, f"Durée incorrecte pour {nom}.")
    return fichiers


def tester(base):
    sources = mires(base)
    originaux = etat(sources.values())
    sorties = base / "sorties"
    archives = base / "demandes"
    lot, = preparer_serie("serie-ok", sources, plans(10), archives, nombre=10)
    avant = controler_lot(lot, sorties)
    verifier(controler_lot(lot, sorties) == avant, "La reprise a modifié les MP4.")
    print("10 montages distincts sur 10. Tous conservés à la reprise.", flush=True)

    invalides = plans(10)
    invalides[3].update(debut=1.5, fin=0.5)
    lot, = preparer_serie("serie-erreur", sources, invalides, archives, nombre=10)
    controler_lot(lot, sorties, echec="video-004")
    print("9 réussites sur 10. Erreur isolée au 4e montage, 10e terminé.", flush=True)

    suite = preparer_serie("serie-longue", sources, plans(51), archives, nombre=51)
    verifier(len(suite) == 2, "Les 51 demandes doivent produire deux lots.")
    taches = []
    for archive in suite:
        with ZipFile(archive) as z:
            groupe = json.loads(z.read("commande.json"))["taches"]
        verifier(1 <= len(groupe) <= 50, "Taille du lot incorrecte.")
        taches.extend(groupe)
    verifier([t["id"] for t in taches] == [f"video-{i:03d}" for i in range(1, 52)],
             "La série de 51 vidéos a perdu sa numérotation ou son ordre.")
    print("51 vidéos réparties en deux lots, sans encodage.")

    refus = base / "incomplet"
    try:
        preparer_serie("serie-incomplete", sources, plans(9), refus, nombre=10)
    except ValueError:
        verifier(not list(refus.rglob("*.prime.zip")), "Lot incomplet enregistré.")
    else:
        raise AssertionError("Une série de 9 vidéos annoncée pour 10 a été acceptée.")
    verifier(etat(sources.values()) == originaux, "Une source a été modifiée.")
    print("Série incomplète refusée. Les trois sources sont intactes.")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="prime-controle-") as espace:
        tester(Path(espace))
