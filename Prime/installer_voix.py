"""Installe le moteur français de Prime dans un cache privé, sans lire les médias.

Linux x86_64 et Python 3.12. --verifier ne crée rien et ne contacte aucun serveur.
Le moteur ne requiert ni l'interface Gradio ni les poids des autres langues.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import importlib.metadata
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import venv

REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
DEPOT = f"https://huggingface.co/ResembleAI/chatterbox/resolve/{REVISION}/"
POIDS = {
    "ve.pt": (5698626, "4b16d836bc598509860f6fa068165a8bb5e9ac84f05582dfcf278a5a372879f1"),
    "t3_mtl23ls_v2.safetensors": (2143989752, "b1237586127ce98e7800a68e49938eb5092846862aabcb6e17b2fda7889a6c75"),
    "s3gen.pt": (1057165844, "9b9ff07e60b20c136e2b1b3d7563a24604e8d2c4c267888d1ee929dd0151d2a3"),
    "grapheme_mtl_merged_expanded_v1.json": (69989, "69632f47220a788a52ce2661d096453c5655e9bf25289d89a8d832c46ee07dbf"),
}
MANIFESTE = Path(__file__).with_name("voix_cpu.lock")


def _valide(fichier, descriptif):
    taille, attendu = descriptif
    if fichier.is_symlink() or not fichier.is_file() or fichier.stat().st_size != taille:
        return False
    with fichier.open("rb") as flux:
        return hashlib.file_digest(flux, "sha256").hexdigest() == attendu


def verifier_poids(dossier):
    """Contrôle les quatre fichiers avant utilisation, sans accès réseau."""
    for nom, descriptif in POIDS.items():
        if not _valide(Path(dossier) / "weights" / nom, descriptif):
            raise RuntimeError(f"Fichier de modèle absent ou incorrect : {nom}.")


def _telecharger(rep, nom):
    taille, empreinte = POIDS[nom]
    cible = rep / nom
    if cible.is_symlink():
        raise RuntimeError(f"Le cache contient un lien symbolique pour {nom}.")
    if _valide(cible, POIDS[nom]):
        return
    if cible.exists():
        raise RuntimeError(f"Le fichier existant {nom} est incorrect. Utiliser un cache neuf.")
    morceau = rep / (nom + ".part")
    if morceau.is_symlink() or (morceau.exists() and not morceau.is_file()):
        raise RuntimeError(f"Fichier temporaire incorrect pour {nom}.")
    for essai in range(4):
        debut = morceau.stat().st_size if morceau.exists() else 0
        if debut >= taille:
            if _valide(morceau, POIDS[nom]):
                morceau.replace(cible)
                return
            morceau.unlink()
            debut = 0
        try:
            entetes = {"Accept-Encoding": "identity"}
            if debut:
                entetes["Range"] = f"bytes={debut}-"
            requete = urllib.request.Request(DEPOT + nom, headers=entetes)
            with urllib.request.urlopen(requete, timeout=100) as reponse:
                if not reponse.geturl().startswith("https://"):
                    raise RuntimeError("Le téléchargement du modèle exige HTTPS.")
                if reponse.status == 200:
                    debut = 0
                elif reponse.status != 206 or reponse.headers.get("Content-Range") != f"bytes {debut}-{taille-1}/{taille}":
                    raise RuntimeError(f"Reprise non conforme pour {nom}.")
                reste = taille - debut
                with morceau.open("ab" if debut else "wb") as sortie:
                    while bloc := reponse.read(1024 * 1024):
                        reste -= len(bloc)
                        if reste < 0:
                            raise RuntimeError(f"Taille dépassée pour {nom}.")
                        sortie.write(bloc)
            if reste:
                raise OSError("Transfert incomplet")
            if not _valide(morceau, (taille, empreinte)):
                morceau.unlink()
                raise RuntimeError(f"Empreinte SHA-256 incorrecte pour {nom}.")
            morceau.replace(cible)
            return
        except (OSError, http.client.HTTPException):
            if essai == 3:
                raise RuntimeError(f"Transfert de {nom} interrompu. Relancer avec le même dossier.") from None
            time.sleep(2**essai)


def _liste():
    resultat = {}
    for ligne in MANIFESTE.read_text(encoding="utf-8").splitlines():
        if not ligne or ligne.startswith("#"):
            continue
        m = re.fullmatch(r"([a-z0-9-]+)==([a-z0-9.+]+) --hash=sha256:[0-9a-f]{64}", ligne)
        if not m or m[1] in resultat:
            raise RuntimeError("Liste de dépendances non conforme.")
        resultat[m[1]] = (m[2], ligne)
    if not {"chatterbox-tts", "torch", "torchaudio", "setuptools"} <= resultat.keys():
        raise RuntimeError("Liste de dépendances incomplète.")
    return resultat


def _manquants(dossier, liste):
    # Lecture des métadonnées uniquement. Aucun import de modèle, aucun lancement de pip.
    rep = dossier / ".venv" / "lib" / "python3.12" / "site-packages"
    presents = {re.sub(r"[-_.]+", "-", p.name).lower(): p.version
                for p in importlib.metadata.distributions(path=[str(rep)])}
    return {nom: ligne for nom, (v, ligne) in liste.items() if presents.get(nom) != v}


def _installer_paquets(dossier, interprete, manquants):
    uv = shutil.which("uv")
    if uv:
        commande = [uv, "--no-config", "pip", "install", "--python", str(interprete)]
    else:
        commande = [str(interprete), "-I", "-B", "-m", "pip", "--isolated",
                    "--disable-pip-version-check", "install"]
    commande += ["--only-binary=:all:", "--no-deps", "--require-hashes"]
    options = dict(os.environ, UV_HTTP_TIMEOUT="300", UV_LINK_MODE="copy")
    # Deux dépôts distincts pour ne charger que les roues PyTorch sans CUDA.
    for cpu, index in ((True, "https://download.pytorch.org/whl/cpu"),
                       (False, "https://pypi.org/simple")):
        lignes = [val for nom, val in manquants.items() if (nom in {"torch", "torchaudio"}) == cpu]
        if lignes:
            with tempfile.TemporaryDirectory(dir=dossier) as travail:
                chemin = Path(travail) / "paquets.txt"
                chemin.write_text("\n".join(lignes) + "\n", encoding="utf-8")
                subprocess.run(commande + ["--index-url", index, "-r", str(chemin)],
                               env=options, stdin=subprocess.DEVNULL, check=True)


def installer(dossier, verifier=False):
    if (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12)
            or platform.system() != "Linux" or platform.machine() != "x86_64"):
        raise RuntimeError("Le moteur vocal testé requiert CPython 3.12 sur Linux x86_64.")
    if not all(shutil.which(x) for x in ("ffmpeg", "ffprobe")):
        raise RuntimeError("FFmpeg et FFprobe sont nécessaires.")
    dossier = Path(dossier).expanduser().resolve()
    env = dossier / ".venv"
    py = env / "bin" / "python"
    modele = dossier / "weights"
    if env.is_symlink() or modele.is_symlink():
        raise RuntimeError("Choisir un cache dédié sans liens symboliques.")
    liste = _liste()
    if not verifier:
        dossier.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not py.is_file():
            if env.exists() and not (env / "pyvenv.cfg").exists() and any(env.iterdir()):
                raise RuntimeError("Le dossier .venv est déjà occupé. Choisir un cache dédié.")
            venv.EnvBuilder(with_pip=not shutil.which("uv")).create(env)
    if not py.is_file() or not (env / "pyvenv.cfg").is_file() or not (env / "lib" / "python3.12").is_dir():
        raise RuntimeError("Environnement Python 3.12 absent ou incomplet.")
    requis = _manquants(dossier, liste)
    if requis and not verifier:
        _installer_paquets(dossier, py, requis)
        requis = _manquants(dossier, liste)
    if requis:
        raise RuntimeError("Dépendances absentes ou à corriger : " + ", ".join(sorted(requis)))
    if verifier:
        verifier_poids(dossier)
    else:
        modele.mkdir(exist_ok=True, mode=0o700)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda nom: _telecharger(modele, nom), POIDS))
    print("Chatterbox multilingue prêt sur processeur. Paquets, poids et outils audio vérifiés.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dossier", type=Path, required=True, help="Cache privé du moteur.")
    p.add_argument("--verifier", action="store_true", help="Contrôle local sans écriture ni téléchargement.")
    args = p.parse_args()
    try:
        installer(args.dossier, args.verifier)
    except (RuntimeError, OSError, subprocess.SubprocessError) as erreur:
        p.exit(1, f"Chatterbox indisponible. {erreur}\n")
