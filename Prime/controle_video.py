"""Contrôle en lecture seule des MP4 finaux d’À Bâbord Prime (Linux)."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess

# Les deux pistes Prime doivent référencer uniquement ce fichier (dref autonome).
_DREF = bytes.fromhex("0000001c 64726566 00000000 00000001 0000000c 75726c20 00000001")
# Les URL textuelles de crédits des encodeurs ne sont pas des références de fichier.
# Seules les références de piste du conteneur comptent. Les lectures externes
# sont aussi désactivées dans le démultiplexeur.
def _verifier_contenu(f, empreinte):
    h = hashlib.sha256()
    tampon = b""
    references = 0
    while bloc := f.read(1024 * 1024):
        h.update(bloc)
        if not tampon and (bloc[4:8] != b"ftyp" or bloc[8:12] not in
                           (b"isom", b"iso2", b"mp41", b"mp42", b"avc1")):
            raise ValueError("En-tête MP4 non conforme.")
        donnees = tampon + bloc
        references += donnees.count(_DREF)
        tampon = donnees[-(len(_DREF)-1):]
    if references != 2:
        raise ValueError("Références des pistes non conformes.")
    if h.hexdigest() != empreinte:
        raise ValueError("Empreinte SHA-256 différente du reçu.")


def _lancer(args, fd, delai):
    try:
        p = subprocess.run(args, pass_fds=(fd,), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=delai)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Impossible de terminer le contrôle avec {args[0]}.") from exc
    if p.returncode or p.stderr:
        raise ValueError(f"Lecture ou décodage impossible avec {args[0]}.")
    return p.stdout


def _inspecter(fd, duree):
    # Ouvrir le même fichier déjà contrôlé, interdire les protocoles réseau et les dref externes.
    entree = ["-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0",
              "-use_absolute_path", "0", "-i", f"/proc/self/fd/{fd}"]
    brut = _lancer(["ffprobe", "-v", "error", "-of", "json", "-show_entries",
                    "stream=codec_type,codec_name,width,height,duration:stream_disposition=attached_pic:format=duration",
                    *entree], fd, 90)
    try:
        info = json.loads(brut)
        pistes = info["streams"]
        video, = [s for s in pistes if s["codec_type"] == "video" and s["codec_name"] == "h264"]
        son, = [s for s in pistes if s["codec_type"] == "audio" and s["codec_name"] == "aac"]
        affiche = video["disposition"]["attached_pic"]
        largeur, hauteur = int(video["width"]), int(video["height"])
        temps, image, audio = map(float, (info["format"]["duration"], video["duration"], son["duration"]))
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Pistes H.264 et AAC uniques ou métadonnées valides manquantes.") from exc
    if len(pistes) != 2 or affiche or min(largeur, hauteur) <= 0:
        raise ValueError("Pistes ou dimensions non conformes.")
    if not all(math.isfinite(t) and t > 0 for t in (temps, image, audio)) or (
        abs(temps - duree) > 0.002 or abs(temps - image) > 0.080 or abs(temps - audio) > 0.080
    ):
        raise ValueError("Durée incohérente avec les pistes ou le reçu.")
    _lancer(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-abort_on", "empty_output_stream",
             "-err_detect", "explode", *entree, "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
            fd, max(120, temps * 3))
    return largeur, hauteur, temps


def controler(chemin: Path, octets: int, empreinte: str, duree: float) -> dict:
    """Vérifier le reçu, les pistes et le décodage complet avant toute livraison."""
    if not isinstance(chemin, Path) or chemin.suffix.lower() != ".mp4":
        raise ValueError("Un chemin local MP4 est obligatoire.")
    if (type(octets) is not int or octets <= 0 or not isinstance(empreinte, str)
            or not re.fullmatch(r"[a-fA-F0-9]{64}", empreinte)
            or type(duree) not in (int, float) or not 0 < duree < math.inf):
        raise ValueError("Taille, empreinte ou durée du reçu invalide.")
    empreinte = empreinte.lower()
    try:
        if any(p.is_symlink() for p in chemin.parents):
            raise ValueError("Dossier symbolique interdit.")
        avant = chemin.lstat()
        if not stat.S_ISREG(avant.st_mode) or avant.st_nlink != 1 or avant.st_size != octets:
            raise ValueError("Fichier lié, non régulier ou taille différente du reçu.")
        with os.fdopen(os.open(chemin, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            def invariant(s):
                return s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns, s.st_mtime_ns, s.st_nlink

            if invariant(os.fstat(f.fileno())) != invariant(avant):
                raise ValueError("Fichier modifié à l’ouverture.")
            _verifier_contenu(f, empreinte)
            largeur, hauteur, temps = _inspecter(f.fileno(), duree)
            if not invariant(os.fstat(f.fileno())) == invariant(avant) == invariant(chemin.lstat()):
                raise ValueError("Fichier modifié pendant le contrôle.")
    except OSError as exc:
        raise RuntimeError("Impossible de lire le fichier local ou de confirmer son identité.") from exc
    orientation = "carre" if largeur == hauteur else "vertical" if hauteur > largeur else "horizontal"
    return dict(largeur=largeur, hauteur=hauteur, duree=temps, orientation=orientation, sha256=empreinte)
