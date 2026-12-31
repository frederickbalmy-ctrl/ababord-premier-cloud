"""Lecture française avec Qwen3-TTS Base 12 Hz. Exécution dans le cache Qwen."""
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import ctypes
import errno


def isoler():
    """Interdire les communications réseau avant même l'import des dépendances."""
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    contexte = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not contexte:
        raise RuntimeError("Impossible de préparer le mode hors ligne.")
    try:
        for appel in (b"socket", b"connect", b"sendto", b"sendmsg", b"sendmmsg", b"io_uring_setup"):
            numero = lib.seccomp_syscall_resolve_name(appel)
            if numero < 0 or lib.seccomp_rule_add(contexte, 0x50000 | errno.EPERM, numero, 0):
                raise RuntimeError("Isolation réseau indisponible.")
        if lib.seccomp_load(contexte):
            raise RuntimeError("Impossible de désactiver le réseau pour la synthèse.")
    finally:
        lib.seccomp_release(contexte)


isoler()

os.environ.update(MKL_NUM_THREADS="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
                  HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1",
                  TOKENIZERS_PARALLELISM="false", NUMBA_NUM_THREADS="1", OMP_WAIT_POLICY="PASSIVE",
                  TQDM_DISABLE="1", DO_NOT_TRACK="1", OTEL_SDK_DISABLED="true")
import numpy as np
import soundfile as sf
import torch
import onnxruntime
onnxruntime.disable_telemetry_events()
from qwen_tts import Qwen3TTSModel

# Transcription de l'extrait contrôlé par narration._reference, de 186,22 s à 194,37 s.
TRANSCRIPTION = ("Aujourd'hui, nous allons vous raconter une nouvelle histoire. Nous allons "
                 "reprendre les événements, examiner les documents et tenter de comprendre "
                 "ce qui s'est réellement passé.")


def charger(racine):
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    synth = Qwen3TTSModel.from_pretrained(
        str(racine.resolve()), device_map="cpu", dtype=torch.float32,
        attn_implementation="sdpa", local_files_only=True)
    synth.model.eval()
    return synth


def nettoyer(x, sr):
    x = x.flatten()
    if not np.isfinite(x).all() or len(x) < sr * .18:
        raise ValueError("Prise incomplète.")
    win = sr // 100
    niveaux = np.sqrt(np.mean(np.square(x[:len(x)//win*win].reshape(-1, win)), axis=1))
    pic = np.quantile(niveaux, .97)
    if pic < .001:
        raise ValueError("Prise muette.")
    valides = np.flatnonzero(niveaux > pic * .025)
    debut = max(0, valides[0]*win - int(.075*sr))
    fin = min(len(x), (valides[-1]+1)*win + int(.13*sr))
    son = x[debut:fin].copy()
    intensite = np.sqrt(np.mean(niveaux[niveaux > pic*.17]**2))
    son *= min(.9/np.max(np.abs(son)), .10/intensite)
    rampe = np.sin(np.linspace(0, np.pi/2, int(.009*sr)))**2
    son[:len(rampe)] *= rampe
    son[-len(rampe):] *= rampe[::-1]
    return son


def principal():
    racine, reference, sortie = map(Path, sys.argv[1:])
    demandes = json.load(sys.stdin)
    modele = charger(racine)
    print("PRIME_MODELE", flush=True)
    with torch.inference_mode():
        son_ref, sr = sf.read(str(reference), dtype="float32")
        if sr != 24000 or son_ref.ndim != 1 or len(son_ref) != 195600:
            raise ValueError("Format de référence inattendu.")
        voix = modele.create_voice_clone_prompt(ref_audio=(son_ref,sr), ref_text=TRANSCRIPTION)
        print("PRIME_REFERENCE", flush=True)
        for i, entree in enumerate(demandes):
            graine = entree["graine"]
            torch.manual_seed(graine)
            np.random.seed(graine)
            random.seed(graine)
            texte = entree["texte"]
            limite = min(480, max(96, len(texte)*2+35))
            prises, frequence = modele.generate_voice_clone(
                text=texte, language="French", voice_clone_prompt=voix,
                non_streaming_mode=False, temperature=.82, subtalker_temperature=.9, top_p=.98,
                repetition_penalty=1.08, max_new_tokens=limite)
            if frequence != 24000 or len(prises) != 1:
                raise RuntimeError("Fréquence ou durée de prise à vérifier.")
            if len(prises[0]) >= (limite-2)*1920:
                raise RuntimeError("Durée maximale atteinte. Vérifier la diction ou scinder la phrase.")
            son = nettoyer(prises[0], frequence)
            cible = sortie / f"{i}.wav"
            with tempfile.NamedTemporaryFile(dir=sortie, suffix=".wav", delete=False) as f:
                tmp = Path(f.name)
            try:
                sf.write(str(tmp), son, frequence, subtype="PCM_16")
                os.replace(tmp, cible)
            finally:
                tmp.unlink(missing_ok=True)
            print("PRIME_OK", i, flush=True)


if __name__ == "__main__":
    principal()
