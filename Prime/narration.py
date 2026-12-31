"""Voix de la personne autorisée, français. Rendu hors ligne à partir de la prise privée vérifiée."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile
import wave

import montage

ORIGINAL = os.environ.get("PRIME_VOIX_SHA256", "")
VERSION = "Chatterbox Multilingual v2 • 0.1.7 • fr • CPU int8"
VERSIONS = {"chatterbox": VERSION,
            "qwen": "Qwen3-TTS 12Hz 0.6B Base • 5d83992 • 0.1.1 • fr • CPU fp32 • v2"}
LIMITE = 180


def empreinte(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def decouper(texte):
    """Privilégier les fins de phrase et les respirations, respecter les alinéas."""
    morceaux = []
    for ligne in texte.splitlines():
        reste = " ".join(ligne.split())
        while len(reste) > LIMITE:
            fenetre = reste[:LIMITE+1]
            coupure = 0
            for delim in (r'(?<=[.!?…])\s', r'(?<=[,:;])\s', r'\s'):
                places = [m.start() for m in re.finditer(delim, fenetre) if m.start() >= 45]
                if places:
                    coupure = places[-1]
                    break
            if coupure == 0:
                raise ValueError("Un mot de la narration est trop long.")
            morceaux.append(reste[:coupure].strip())
            reste = reste[coupure:].strip()
        if reste:
            morceaux.append(reste)
    return morceaux


def valider(tache):
    s = tache.get("synthese")
    if not isinstance(s, dict) or set(s) - {"texte", "graine", "pause_ms", "vitesse", "moteur",
                                           "respiration_ms", "marge_ms"}:
        raise ValueError("Paramètres de synthèse inconnus.")
    moteur = s.get("moteur", "chatterbox")
    if not isinstance(moteur, str) or moteur not in VERSIONS:
        raise ValueError("Moteur vocal inconnu. Choisir qwen ou chatterbox.")
    texte = s.get("texte")
    if not isinstance(texte, str) or not 1 <= len(texte.strip()) <= 24000 or "\0" in texte:
        raise ValueError("La narration doit contenir de 1 à 24 000 caractères.")
    passages = decouper(texte)
    if not passages or len(passages)>300 or any(not any(c.isalnum() for c in m) for m in passages):
        raise ValueError("Vérifiez les passages du texte, 300 maximum et aucun passage sans mots.")
    for cle, mini, maxi in (("graine",0,2147483647),("pause_ms",0,3000),("respiration_ms",0,750),("marge_ms",0,2000)):
        v = s.get(cle,0)
        if type(v) is not int or not mini <= v <= maxi:
            raise ValueError(f"{cle} hors limites.")
    montage._nombre(s, "vitesse", 1, .8, 1.25)
    if "narration" in tache:
        raise ValueError("Choisir une synthèse ou une piste de narration existante.")
    if "source" not in tache and "segments" not in tache:
        if tache.get("format") != "mp3" or {"debut","fin","zoom","cadre"} & tache.keys():
            raise ValueError("Pour une narration seule, choisir MP3 sans coupe ni cadre.")
    elif "source" in tache and "segments" in tache:
        raise ValueError("Choisir une source ou une liste de plans.")


def _ff(*args):
    sp.run(["ffmpeg","-v","error","-nostdin","-n",*map(str,args)],
           check=True, timeout=600, stdin=sp.DEVNULL)


def _reference(tmp):
    source = Path(os.environ.get("PRIME_VOIX_FREDERICK",""))
    if source.is_symlink() or not source.is_file() or empreinte(source) != ORIGINAL:
        raise ValueError("Prise originale de la personne autorisée absente ou différente. Vérifier --voix.")
    ref = tmp / "reference.wav"
    _ff("-ss",os.environ.get("PRIME_VOIX_DEBUT","0"),"-t",os.environ.get("PRIME_VOIX_DUREE","8.15"),"-protocol_whitelist","file","-i",source,
        "-af","aresample=24000,aformat=channel_layouts=mono,highpass=f=60,volume=8dB,"
        "afade=t=in:st=0:d=0.024,afade=t=out:st=8.05:d=0.1","-ac",1,"-ar",24000,
        "-c:a","pcm_s24le",ref)
    return ref


def _verifier_son(p):
    with wave.open(str(p),"rb") as f:
        if (f.getnchannels(),f.getsampwidth(),f.getframerate()) != (1,2,24000):
            raise ValueError("Format de passage inattendu.")
        if not 3600 <= f.getnframes() <= 24000*42:
            raise ValueError("Durée de passage incorrecte.")
        if len(f.readframes(f.getnframes())) != 2*f.getnframes():
            raise ValueError("Passage tronqué.")


def _produire(passages, ref, dossier, maj, tmp, moteur="chatterbox"):
    """Garder par passage une copie de travail vérifiable en cas d'interruption."""
    dossier.mkdir(mode=0o700,exist_ok=True)
    if dossier.is_symlink():
        raise ValueError("Dossier de voix invalide.")
    attente, fichiers = {}, []
    for d in passages:
        ident = hashlib.sha256(json.dumps([VERSIONS[moteur],ORIGINAL,d],sort_keys=True).encode()).hexdigest()
        p = dossier / (ident+".wav")
        marque = p.with_suffix(".sha256")
        if p.is_symlink() or marque.is_symlink():
            raise ValueError("Lien interdit dans le cache des prises.")
        fichiers.append(p)
        if p.is_file() and marque.is_file() and marque.read_text().strip()==empreinte(p):
            _verifier_son(p)
        else:
            attente[p] = d
    if not attente:
        maj(82)
        return fichiers
    emplacement = os.environ.get("PRIME_CACHE_"+moteur.upper()) or os.environ.get("PRIME_CACHE_VOIX")
    if not emplacement:
        raise ValueError("Cache vocal absent. Indiquer --cache après installation du moteur.")
    cache = Path(emplacement).absolute()
    python = cache/".venv"/"bin"/"python"
    if moteur == "qwen":
        from installer_qwen import verifier_poids
        installation, script = "installer_qwen.py", "moteur_qwen.py"
    else:
        from installer_voix import verifier_poids
        installation, script = "installer_voix.py", "moteur_fr.py"
    if not python.is_file():
        raise ValueError(f"Installer le moteur avec {installation} dans le cache vocal.")
    verifier_poids(cache)
    maj(4)
    cmd = [str(python),"-I","-B","-u",str(Path(__file__).with_name(script).resolve()),
           str(cache/"weights"),str(ref),str(tmp)]
    liste = list(attente)
    # Texte transmis par l'entrée standard, jamais comme commande ni argument système.
    with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as entree:
        entree.write(json.dumps(list(attente.values())).encode())
        entree.seek(0)
        with sp.Popen(cmd, stdin=entree, stdout=sp.PIPE, stderr=err, cwd=tmp) as proc:
            faits = 0
            try:
                for ligne in proc.stdout:
                    if ligne.strip() in (b"PRIME_MODELE",b"PRIME_REFERENCE"):
                        maj(7 if ligne.strip()==b"PRIME_MODELE" else 10)
                        continue
                    if not ligne.startswith(b"PRIME_OK "):
                        continue
                    i = int(ligne.split()[1])
                    if i != faits or i>=len(liste):
                        raise RuntimeError("Ordre de synthèse incohérent.")
                    brut = tmp / f"{i}.wav"
                    _verifier_son(brut)
                    p = liste[i]
                    os.replace(brut,p)
                    h = tmp / "controle.tmp"
                    h.write_text(empreinte(p),encoding="ascii")
                    os.replace(h,p.with_suffix(".sha256"))
                    faits += 1
                    maj(10+int(72*faits/len(liste)))
                if proc.wait()!=0 or faits!=len(liste):
                    err.seek(max(0,err.tell()-500))
                    derniere = err.read().decode("utf-8","replace").strip().splitlines()
                    cause = derniere[-1][:160] if derniere else "calcul interrompu"
                    raise RuntimeError(f"Synthèse interrompue au passage {faits+1}. {cause}")
            finally:
                if proc.poll() is None:
                    proc.kill()
    return fichiers


def _respirer(pcm, ajout):
    """Prolonger de vraies pauses internes, en conservant les consonnes et les extrémités."""
    if not ajout:
        return pcm
    import array
    import sys
    x = array.array("h")
    x.frombytes(pcm)
    if sys.byteorder != "little":
        x.byteswap()
    bloc = 240  # 10 ms à 24 kHz
    debut, precedent = None, -24000
    points = []
    for i in range(0,len(x)-bloc,bloc):
        if max(map(abs,x[i:i+bloc])) < 1000:
            if debut is None:
                debut = i
        elif debut is not None:
            milieu = (debut+i)//2
            if (i-debut >= 5*bloc and debut >= 7200 and len(x)-i >= 14400
                    and milieu-precedent >= 16800):
                points.append(milieu)
                precedent = milieu
            debut = None
    # La synthèse garde une courte marge après la dernière syllabe.
    # Atténuer les résidus aux deux bords sans affecter l’attaque de la voix.
    if len(x)>=7200 and max(map(abs,x[-7200:])) < 1000:
        for k in range(2400):
            x[-7200+k] = round(x[-7200+k]*(1-k/2400)**2)
        x[-4800:] = array.array("h",[0])*4800
    for k in range(min(2640,len(x))):
        x[-1-k] = round(x[-1-k]*(k/2640)**2)
    for k in range(min(480,len(x))):
        x[k] = round(x[k]*k/480)
    for centre in reversed(points):
        for k in range(552):
            x[centre-1-k] = round(x[centre-1-k]*k/552)
            x[centre+k] = round(x[centre+k]*k/552)
        x[centre:centre] = array.array("h",[0])*(24*ajout)
    if sys.byteorder != "little":
        x.byteswap()
    return x.tobytes()


def _assembler(fichiers, vitesse, pause, tmp, respiration=0, marge=0):
    brut = tmp / "passages.wav"
    with wave.open(str(brut),"wb") as w:
        w.setparams((1,2,24000,0,"NONE",""))
        w.writeframes(bytes(2*(2400+24*marge)))
        for i,p in enumerate(fichiers):
            if i:
                w.writeframes(bytes(2*24*pause))
            with wave.open(str(p),"rb") as f:
                w.writeframes(_respirer(f.readframes(f.getnframes()),respiration))
        w.writeframes(bytes(2*(5400+24*marge)))
    ref = tmp / "narration.wav"
    filtre = (f"atempo={vitesse}," if vitesse!=1 else "") + (
        "highpass=f=58,acompressor=threshold=0.15:ratio=1.65:attack=10:release=125:makeup=1.25,"
        "loudnorm=I=-17:TP=-1.7:LRA=9")
    _ff("-i",brut,"-af",filtre,"-ar",48000,"-ac",1,"-c:a","pcm_s24le",ref)
    return ref


def rendre(tache, medias, etape, maj, dest):
    valider(tache)
    t = dict(tache)
    s = t.pop("synthese")
    lignes = decouper(s["texte"])
    graines = s.get("graine",425)
    passages = [dict(texte=texte, graine=graines+i) for i,texte in enumerate(lignes)]
    prises = Path(dest)/(".voix-"+t["id"])
    with tempfile.TemporaryDirectory(prefix=".voix-",dir=etape.parent) as espace:
        tmp = Path(espace).resolve()
        ref = _reference(tmp)
        moteur = s.get("moteur", "chatterbox")
        fichiers = _produire(passages,ref,prises,maj,tmp,moteur)
        audio = _assembler(fichiers, s.get("vitesse",1), s.get("pause_ms",380), tmp,
                           s.get("respiration_ms",0),s.get("marge_ms",0))
        duree = montage._sonder(audio)[2]
        sources = dict(medias)
        # Ces clés internes contiennent un point, interdit dans les clés de commande.
        sources[".narration"] = audio
        t["narration"] = ".narration"
        if "source" not in t and "segments" not in t:
            silence = tmp/"duree.wav"
            _ff("-f","lavfi","-i","anullsrc=r=48000:cl=mono","-t",duree,silence)
            sources[".duree"] = silence
            t["source"] = ".duree"
        maj(85)
        montage.rendre(t,sources,etape,lambda v: maj(85+int(.14*v)))
        duree_finale = montage._sonder(etape)[2]
        if duree_finale + .06 < duree:
            raise ValueError(f"Narration de {duree:.2f} s pour {duree_finale:.2f} s disponibles. "
                             "Allonger le montage ou raccourcir le texte pour conserver la fin.")
    return {"moteur":VERSIONS[moteur], "passages":len(passages), "duree_voix":round(duree,3),
            "ecoute":"Contrôler le texte et les intonations avant diffusion."}
