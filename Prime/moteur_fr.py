"""Synthèse française hors ligne. À exécuter avec le Python isolé du cache."""
import json
import os
from pathlib import Path
import random
import sys
import tempfile

# Un seul fil sur le processeur partagé. Aucune télémétrie ni requête de modèle.
os.environ.update(MKL_NUM_THREADS="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
                  HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", TRANSFORMERS_OFFLINE="1",
                  TOKENIZERS_PARALLELISM="false", NUMBA_NUM_THREADS="1", OMP_WAIT_POLICY="PASSIVE",
                  TQDM_DISABLE="1")
import numpy as np
import soundfile as sf
import torch
from chatterbox.mtl_tts import (ChatterboxMultilingualTTS, T3, T3Config, S3Gen,
                                VoiceEncoder, MTLTokenizer)
from safetensors.torch import load_file
from tokenizers import Tokenizer


def charger(w):
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    t = T3(T3Config.multilingual())
    t.load_state_dict(load_file(str(w / "t3_mtl23ls_v2.safetensors")), assign=True, strict=True)
    t.eval()
    torch.ao.quantization.quantize_dynamic(t.tfmr, {torch.nn.Linear}, dtype=torch.qint8, inplace=True)
    ve = VoiceEncoder()
    ve.load_state_dict(torch.load(w / "ve.pt", map_location="cpu", weights_only=True))
    ve.eval()
    # La branche chinoise de ce tokenizer demande un dictionnaire en ligne.
    # Le chemin français utilise uniquement le vocabulaire local.
    tok = MTLTokenizer.__new__(MTLTokenizer)
    tok.tokenizer = Tokenizer.from_file(str(w / "grapheme_mtl_merged_expanded_v1.json"))
    tok.check_vocabset_sot_eot()
    s3 = S3Gen()
    s3.load_state_dict(torch.load(w / "s3gen.pt", map_location="cpu",
                                 weights_only=True, mmap=True), strict=True)
    s3.eval()
    return ChatterboxMultilingualTTS(t, s3, ve, tok, "cpu")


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
    if modele.sr != 24000:
        raise RuntimeError("Fréquence du modèle inattendue.")
    # Une seule analyse de la référence et un seul chargement pour toute la narration.
    with torch.inference_mode():
        modele.prepare_conditionals(str(reference), exaggeration=.42)
        for i, entree in enumerate(demandes):
            graine = entree["graine"]
            torch.manual_seed(graine)
            np.random.seed(graine)
            random.seed(graine)
            x = modele.generate(entree["texte"], language_id="fr", exaggeration=.42,
                                cfg_weight=.48, temperature=.73)
            son = nettoyer(x[0].detach().cpu().numpy(), modele.sr)
            cible = sortie / f"{i}.wav"
            with tempfile.NamedTemporaryFile(dir=sortie, suffix=".wav", delete=False) as f:
                tmp = Path(f.name)
            try:
                sf.write(str(tmp), son, modele.sr, subtype="PCM_16")
                os.replace(tmp, cible)
            finally:
                tmp.unlink(missing_ok=True)
            print("PRIME_OK", i, flush=True)


if __name__ == "__main__":
    principal()
