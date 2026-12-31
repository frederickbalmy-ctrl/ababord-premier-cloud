"""Rendu MIDI General MIDI dans le cloud (Linux, FluidSynth 2 et banque système)."""
import ctypes as c
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import wave

BANQUE = Path("/usr/share/sounds/sf2/default-GM.sf2")
FREQUENCE = 44100
DUREE_MAX = 20 * 60


def _lire(midi):
    if not midi.is_file() or not 22 <= midi.stat().st_size <= 4 * 1024**2:
        raise ValueError("MIDI absent ou taille hors limites (4 Mio maximum).")
    data = midi.read_bytes()
    signature, taille, genre, pistes, division = struct.unpack(">4sIHHH", data[:14])
    if (signature != b"MThd" or taille != 6 or genre not in (0, 1)
            or not 1 <= pistes <= 128 or (genre == 0 and pistes != 1)
            or not 1 <= division < 32768):
        raise ValueError("MIDI 0 ou 1 à division en ticks requis (128 pistes maximum).")
    pos = 14
    for _ in range(pistes):
        if data[pos:pos+4] != b"MTrk" or pos+8 > len(data):
            raise ValueError("Piste MIDI manquante.")
        pos += 8 + int.from_bytes(data[pos+4:pos+8], "big")
        if pos > len(data) or data[pos-3:pos] != b"\xff\x2f\x00":
            raise ValueError("Piste MIDI tronquée ou sans événement de fin.")
    if pos != len(data):
        raise ValueError("Données supplémentaires après la fin des pistes MIDI.")
    return data


def _rendu(data, wav):
    """Le moteur natif est exécuté dans un processus enfant de courte durée."""
    if not BANQUE.is_file() or sys.byteorder != "little":
        raise RuntimeError("Banque GM absente ou plateforme incompatible.")
    lib = c.CDLL("libfluidsynth.so.3")
    P, I, S = c.c_void_p, c.c_int, c.c_char_p

    def fonction(nom, retour, *arguments):
        f = getattr(lib, nom)
        f.restype, f.argtypes = retour, arguments
        return f

    def verifier(code):
        if code != 0:
            raise RuntimeError("Erreur de synthèse FluidSynth.")

    def creer(nom, *arguments):
        obj = fonction("new_fluid_" + nom, P, *([P] * len(arguments)))(*arguments)
        if not obj:
            raise RuntimeError("Initialisation impossible : " + nom)
        return obj

    reglage = creer("settings")
    verifier(fonction("fluid_settings_setnum", I, P, S, c.c_double)(
        reglage, b"synth.sample-rate", FREQUENCE))
    verifier(fonction("fluid_settings_setstr", I, P, S, S)(
        reglage, b"player.timing-source", b"sample"))
    synth = creer("synth", reglage)
    if fonction("fluid_synth_sfload", I, P, S, I)(synth, os.fsencode(BANQUE), 1) < 0:
        raise RuntimeError("Chargement de la banque GM impossible.")
    lecteur = creer("player", synth)
    verifier(fonction("fluid_player_add_mem", I, P, S, c.c_size_t)(lecteur, data, len(data)))
    statut = fonction("fluid_player_get_status", I, P)
    ecrire = fonction("fluid_synth_write_s16", I, P, I, P, I, I, P, I, I)
    verifier(fonction("fluid_player_play", I, P)(lecteur))
    bloc = 2048
    tampon = (c.c_int16 * (bloc * 2))()
    with wave.open(str(wav), "wb") as sortie:
        sortie.setparams((2, 2, FREQUENCE, 0, "NONE", "not compressed"))
        while statut(lecteur) == 1:
            if sortie.tell() + bloc > FREQUENCE * DUREE_MAX:
                raise ValueError("Rendu supérieur à 20 minutes.")
            verifier(ecrire(synth, bloc, tampon, 0, 2, tampon, 1, 2))
            sortie.writeframesraw(bytes(tampon))
        if sortie.tell() == 0 or statut(lecteur) != 3:
            raise RuntimeError("Lecture MIDI interrompue.")
    for nom, obj in (("player", lecteur), ("synth", synth), ("settings", reglage)):
        fonction("delete_fluid_" + nom, None, P)(obj)


def convertir(midi: Path, wav: Path):
    """Crée un WAV PCM 16 bits stéréo, sans remplacer de fichier existant."""
    midi, wav = Path(midi).resolve(strict=True), Path(wav).absolute()
    if wav.exists() or wav.is_symlink():
        raise FileExistsError("Le fichier de destination existe déjà.")
    data = _lire(midi)
    with tempfile.TemporaryDirectory(dir=wav.parent, prefix=".prime-midi-") as dossier:
        source, rendu = Path(dossier) / "notes.mid", Path(dossier) / "rendu.wav"
        source.write_bytes(data)
        try:
            with tempfile.TemporaryFile() as journal:
                p = subprocess.run(
                    [sys.executable, "-I", str(Path(__file__).resolve()), str(source), str(rendu)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=journal,
                    timeout=120, env=dict(os.environ, OMP_NUM_THREADS="1"))
                if p.returncode:
                    journal.seek(max(0, journal.tell() - 500))
                    msg = journal.read().decode("utf-8", "replace").strip().splitlines()
                    raise RuntimeError(msg[-1] if msg else "Synthèse MIDI interrompue.")
        except subprocess.TimeoutExpired as e:
            raise RuntimeError("Le rendu MIDI dépasse le délai de 120 secondes.") from e
        with wave.open(str(rendu), "rb") as lecture:
            if not 0 < lecture.getnframes() <= FREQUENCE * DUREE_MAX:
                raise RuntimeError("WAV vide ou trop long.")
        os.link(rendu, wav)


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_FSIZE, (216 * 1024**2,) * 2)
    resource.setrlimit(resource.RLIMIT_AS, (1024**3,) * 2)
    _rendu(_lire(Path(sys.argv[1])), Path(sys.argv[2]))
