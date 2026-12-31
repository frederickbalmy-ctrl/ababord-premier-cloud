"""Installe Qwen3-TTS 12 Hz 0.6B Base sur processeur dans un cache distinct.

Pour Linux x86_64, CPython 3.12, libseccomp, FFmpeg et FFprobe.
--verifier contrôle les versions et les fichiers, sans écriture ni accès réseau.
L'installation ne lit ni texte à narrer ni enregistrement vocal.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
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

REVISION = "5d83992436eae1d760afd27aff78a71d676296fc"
DEPOT = f"https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-Base/resolve/{REVISION}/"
MANIFESTE = Path(__file__).with_name("qwen_cpu.lock")
POIDS = {
    "config.json": (4494, "2e714c787c8edb98b05432685cddb634add2de4d4e645f653d68251ef72ba011"),
    "generation_config.json": (245, "f1b90b4513f3b34c62851049e2492d7b4c5940daf1276f89c82b8ef04127f3aa"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "model.safetensors": (1829344272, "180b3b10eb1c9f1b4db7806d5475bae3071c0243c299d49926bab1da3b6946f6"),
    "preprocessor_config.json": (127, "efdde1022ea9d76928bf7a9cd53139138f5ba2e466e837f08f6105ab1af1c119"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/configuration.json": (76, "6bc26d64eb5024b4d1dab5a52371958b429256d6c9d59787f1f5294a54e0cebd"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
    "speech_tokenizer/preprocessor_config.json": (234, "fcb3805e597e786d4067706e602f6688524640f8d3396790e2e09b5942fcbdfb"),
    "tokenizer_config.json": (7344, "dc3c31c3bdaedd5016382bb3cbe07323026775ad51f5a4fb564505992ae4a670"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
}


def _valide(fichier, descriptif):
    taille, attendu = descriptif
    if fichier.is_symlink() or not fichier.is_file() or fichier.stat().st_size != taille:
        return False
    with fichier.open("rb") as flux:
        return hashlib.file_digest(flux, "sha256").hexdigest() == attendu


def verifier_poids(cache):
    """Vérifie tous les fichiers de modèle dans cache/weights, hors ligne."""
    rep = Path(cache) / "weights"
    if rep.is_symlink() or (rep / "speech_tokenizer").is_symlink():
        raise RuntimeError("Le dossier des poids de Qwen contient un lien symbolique.")
    for nom, descriptif in POIDS.items():
        if not _valide(rep / nom, descriptif):
            raise RuntimeError(f"Fichier de modèle Qwen absent ou incorrect : {nom}.")


def _telecharger(rep, nom):
    taille, empreinte = POIDS[nom]
    cible = rep / nom
    if _valide(cible, POIDS[nom]):
        return
    if cible.is_symlink() or cible.exists():
        raise RuntimeError(f"Le fichier existant {nom} est incorrect. Utiliser un cache neuf.")
    morceau = cible.with_name(cible.name + ".part")
    if morceau.is_symlink() or (morceau.exists() and
                                (not morceau.is_file() or morceau.stat().st_nlink != 1)):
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
            with urllib.request.urlopen(requete, timeout=120) as reponse:
                if not reponse.geturl().startswith("https://"):
                    raise RuntimeError("Le téléchargement du modèle exige HTTPS.")
                if reponse.status == 200:
                    debut = 0
                elif (reponse.status != 206 or
                      reponse.headers.get("Content-Range") != f"bytes {debut}-{taille-1}/{taille}"):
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
            raise RuntimeError("Liste de dépendances Qwen non conforme.")
        resultat[m[1]] = (m[2], ligne)
    if len(resultat) != 53 or not {"qwen-tts", "torch", "torchaudio", "setuptools", "sox"} <= resultat.keys():
        raise RuntimeError("Liste de dépendances Qwen incomplète.")
    return resultat


def _manquants(dossier, liste):
    rep = dossier / ".venv" / "lib" / "python3.12" / "site-packages"
    presents = {re.sub(r"[-_.]+", "-", p.name).lower(): p.version
                for p in importlib.metadata.distributions(path=[str(rep)])}
    if "chatterbox-tts" in presents:
        raise RuntimeError("Ce cache est réservé à Chatterbox. Choisir un dossier distinct pour Qwen.")
    return {nom: ligne for nom, (v, ligne) in liste.items() if presents.get(nom) != v}


def _installer_paquets(dossier, interprete, manquants):
    uv = shutil.which("uv")
    if uv:
        commande = [uv, "--no-config", "pip", "install", "--python", str(interprete)]
    else:
        commande = [str(interprete), "-I", "-B", "-m", "pip", "--isolated",
                    "--disable-pip-version-check", "install"]
    # Liste complète, sans installation implicite de Gradio ou de CUDA.
    commande += ["--no-deps", "--require-hashes"]
    options = dict(os.environ, UV_HTTP_TIMEOUT="300", UV_LINK_MODE="copy", UV_SYSTEM_CERTS="true")
    cpu = {"torch", "torchaudio"}
    pypi = "https://pypi.org/simple"
    # sox est exclusivement distribué en source. Construire avec setuptools
    # déjà installé et épinglé, sans charger d'autres outils de construction.
    for index, noms, arguments in (
        ("https://download.pytorch.org/whl/cpu", cpu, ["--only-binary=:all:"]),
        (pypi, manquants.keys() - cpu - {"sox"}, ["--only-binary=:all:"]),
        (pypi, {"sox"}, ["--no-binary=sox", "--no-build-isolation"]),
    ):
        lignes = [val for nom, val in manquants.items() if nom in noms]
        if lignes:
            with tempfile.TemporaryDirectory(dir=dossier) as travail:
                chemin = Path(travail) / "paquets.txt"
                chemin.write_text("\n".join(lignes) + "\n", encoding="utf-8")
                subprocess.run(commande + arguments + ["--index-url", index, "-r", str(chemin)],
                               env=options, stdin=subprocess.DEVNULL, check=True)


def installer(dossier, verifier=False):
    if (sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12)
            or platform.system() != "Linux" or platform.machine() != "x86_64"):
        raise RuntimeError("Ce moteur requiert CPython 3.12 sur Linux x86_64.")
    if not all(shutil.which(x) for x in ("ffmpeg", "ffprobe")):
        raise RuntimeError("FFmpeg et FFprobe sont nécessaires.")
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError as exc:
        raise RuntimeError("Installer libseccomp.so.2 pour pouvoir isoler Qwen du réseau.") from exc
    dossier = Path(dossier).expanduser().resolve()
    env = dossier / ".venv"
    py = env / "bin" / "python"
    modele = dossier / "weights"
    jetons = modele / "speech_tokenizer"
    if env.is_symlink() or modele.is_symlink() or jetons.is_symlink():
        raise RuntimeError("Choisir un cache dédié sans liens symboliques.")
    if (modele / "t3_mtl23ls_v2.safetensors").exists():
        raise RuntimeError("Ce cache est réservé à Chatterbox. Choisir un dossier distinct pour Qwen.")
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
        raise RuntimeError("Dépendances Qwen absentes ou à corriger : " + ", ".join(sorted(requis)))
    if verifier:
        verifier_poids(dossier)
    else:
        modele.mkdir(exist_ok=True, mode=0o700)
        jetons.mkdir(exist_ok=True, mode=0o700)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda nom: _telecharger(modele, nom), POIDS))
    print("Qwen3-TTS 0.6B Base CPU. Versions des paquets, fichiers du modèle et outils audio vérifiés.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dossier", type=Path, required=True, help="Cache privé du moteur Qwen.")
    p.add_argument("--verifier", action="store_true", help="Contrôle local sans écriture ni téléchargement.")
    args = p.parse_args()
    try:
        installer(args.dossier, args.verifier)
    except (RuntimeError, OSError, subprocess.SubprocessError) as erreur:
        p.exit(1, f"Qwen indisponible. {erreur}\n")
