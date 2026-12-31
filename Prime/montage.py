"""Montage local pour À Bâbord Prime. Nécessite FFmpeg et FFprobe dans le PATH."""
import json
import math
import os
import subprocess as sp
import tempfile
import threading
from fractions import Fraction
from pathlib import Path

# Pas de listes de lecture, de scripts, de protocoles réseau ou d'entrées libres.
_OPTIONS = ["-protocol_whitelist", "file", "-format_whitelist",
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,ogg,"
            "mp3,wav,aiff,flac,aac,ac3,asf,opus,wv"]
_COUPE = {"source", "debut", "fin", "zoom"}
_PISTES = {"original": 1.0, "musique": 0.25, "narration": 1.0}
_MAX_SEC = 4 * 3600


def _nombre(obj, cle, defaut, mini, maxi):
    n = obj.get(cle, defaut)
    if type(n) not in (int, float) or not mini <= n <= maxi or not math.isfinite(n):
        raise ValueError(f"{cle} doit être compris entre {mini} et {maxi}.")
    return n


def _sonder(fichier):
    if not fichier.is_file():
        raise ValueError(f"Fichier absent : {fichier.name}")
    cmd = ["ffprobe", "-v", "error", *_OPTIONS, "-show_entries",
           "format=duration:stream=codec_type,width,height,sample_aspect_ratio,avg_frame_rate,duration:"
           "stream_side_data=rotation:stream_disposition=attached_pic", "-of", "json", str(fichier)]
    p = sp.run(cmd, capture_output=True, timeout=60, stdin=sp.DEVNULL)
    if p.returncode:
        raise ValueError(f"Média illisible ou non pris en charge : {fichier.name}")
    infos = json.loads(p.stdout)
    pistes = infos.get("streams", [])
    video = next((s for s in pistes if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = any(s["codec_type"] == "audio" for s in pistes)
    duree = float(infos.get("format", {}).get("duration", 0))
    if not (audio or video) or not math.isfinite(duree) or duree <= 0:
        raise ValueError(f"Pistes ou durée absentes : {fichier.name}")
    return video, audio, duree


def _cadre(video):
    largeur, hauteur = video["width"], video["height"]
    if any(round(s.get("rotation", 0)) % 180 == 90 for s in video.get("side_data_list", [])):
        largeur, hauteur = hauteur, largeur
    try:
        cadence = Fraction(video["avg_frame_rate"])
    except (ValueError, KeyError, ZeroDivisionError):
        cadence = Fraction(25)
    if not 1 <= cadence <= 60:
        cadence = Fraction(25)
    return largeur // 2 * 2, hauteur // 2 * 2, cadence


def _encoder(cmd, duree, progression):
    with tempfile.TemporaryFile() as erreurs, sp.Popen(
            cmd, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=erreurs) as p:
        limite = threading.Timer(max(1800, duree * 6), p.kill)
        limite.daemon = True
        limite.start()
        try:
            dernier = -1
            for ligne in p.stdout:
                if progression and ligne.startswith(b"out_time_us="):
                    valeur = ligne.split(b"=", 1)[1].strip()
                    if valeur.isdigit():
                        pct = min(99, int(int(valeur) / (10000 * duree)))
                        if pct > dernier:
                            progression(pct)
                            dernier = pct
            if p.wait():
                erreurs.seek(max(0, erreurs.tell() - 1500))
                detail = erreurs.read().decode("utf-8", "replace").strip()
                raise RuntimeError(detail or "Encodage interrompu ou délai dépassé.")
        finally:
            limite.cancel()
            if p.poll() is None:
                p.kill()


def rendre(tache, sources, sortie, progression=None, *, _aac=False):
    """Exporte vers un nouveau fichier. Les références désignent uniquement des clés de sources.

    Les temps sont exprimés en secondes. Les pistes musique et narration démarrent
    au début du montage. Elles sont coupées ou complétées par du silence à sa fin.
    """
    autorise = _COUPE | {"id", "format", "segments", "narration", "musique", "cadre", "voix", "baisser_musique"}
    autorise.update("volume_" + nom for nom in _PISTES)
    if not isinstance(tache, dict) or set(tache) - autorise:
        raise ValueError("Champs de montage non reconnus.")
    fmt = tache.get("format", "mp4")
    if fmt not in ("mp4", "mp3"):
        raise ValueError("Seuls les formats MP4 et MP3 sont acceptés.")
    video = fmt == "mp4"
    cadre = tache.get("cadre", "source")
    if "cadre" in tache and not video:
        raise ValueError("Le cadre est réservé aux exports MP4.")
    if cadre not in ("source", "vertical", "horizontal"):
        raise ValueError("Cadre attendu : source, vertical ou horizontal.")
    if "segments" in tache:
        plans = tache["segments"]
        if _COUPE.intersection(tache) or not isinstance(plans, list) or not 1 <= len(plans) <= 30:
            raise ValueError("Indiquez une seule source ou une liste de 1 à 30 segments.")
    else:
        plans = [{k: tache[k] for k in _COUPE.intersection(tache)}]
    gains = {k: _nombre(tache, "volume_" + k, v, 0, 2) for k, v in _PISTES.items()}
    sortie = Path(sortie).absolute()
    if sortie.exists() or sortie.is_symlink():
        raise FileExistsError("Le fichier de sortie existe déjà.")
    cache = {}

    def media(cle):
        if not isinstance(cle, str) or cle not in sources:
            raise ValueError("Référence de média inconnue.")
        chemin = Path(sources[cle]).resolve(strict=True)
        if chemin not in cache:
            cache[chemin] = _sonder(chemin)
        return (str(chemin), *cache[chemin])

    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
           "-filter_complex_threads", "2"]
    graphe = []
    pistes = []
    video_steps = []
    duree = 0.0
    son_present = False
    stereo = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    for i, plan in enumerate(plans):
        if not isinstance(plan, dict) or set(plan) - _COUPE:
            raise ValueError(f"Segment {i+1} invalide.")
        chemin, image, son, longueur = media(plan.get("source"))
        if video and not image:
            raise ValueError(f"Le segment {i+1} ne contient pas de vidéo.")
        if video and image.get("duration"):
            longueur = min(longueur, float(image["duration"]))
        debut = _nombre(plan, "debut", 0, 0, longueur)
        fin = min(longueur, _nombre(plan, "fin", longueur, 0, longueur + 0.05))
        zoom = _nombre(plan, "zoom", 1, 1, 3)
        secondes = fin - debut
        if secondes <= 0 or duree + secondes > _MAX_SEC:
            raise ValueError("Durée de coupe incorrecte ou montage supérieur à quatre heures.")
        d = f"{secondes:.8f}"
        duree += secondes
        cmd += [*_OPTIONS, "-threads", "2", "-ss", f"{debut:.8f}", "-t", d, "-i", chemin]
        if video:
            video_start = len(graphe)
            largeur, hauteur, cadence = _cadre(image)
            if i == 0:
                fps = cadence
                w, h = {"vertical": (1080, 1920), "horizontal": (1920, 1080)}.get(
                    cadre, (largeur, hauteur))
            if secondes < 1 / float(fps) - 0.000001:
                raise ValueError(f"Le segment {i+1} dure moins d’une image.")
            filtre = f"[{i}:V:0]setpts=PTS-STARTPTS,"
            if zoom > 1:
                filtre += f"crop=trunc(iw/{zoom}/2)*2:trunc(ih/{zoom}/2)*2,"
            if largeur * h != hauteur * w or image.get("sample_aspect_ratio", "1:1") != "1:1":
                # Deux copies synchrones du même plan. Le fond seul est recadré.
                bw, bh = (w // 8) * 2, (h // 8) * 2
                bw, bh = max(bw, 2), max(bh, 2)
                graphe.append(filtre + f"split=2[net{i}][fond{i}]")
                graphe.append(
                    f"[fond{i}]scale='max({bw},ceil({bh}*dar/2)*2)':'max({bh},ceil({bw}/dar/2)*2)',"
                    f"crop={bw}:{bh},setsar=1,gblur=sigma=8,eq=brightness=-0.14:saturation=0.8,"
                    f"scale={w}:{h},setsar=1[fondflou{i}]")
                graphe.append(
                    f"[net{i}]scale='max(2,min({w},round({h}*dar/2)*2))':"
                    f"'max(2,min({h},round({w}/dar/2)*2))',setsar=1[plan{i}]")
                filtre = f"[fondflou{i}][plan{i}]overlay=(W-w)/2:(H-h)/2:shortest=1,"
            else:
                filtre += f"scale={w}:{h},"
            filtre += ("setsar=1,format=yuv420p,"
                       f"fps={fps},tpad=stop_mode=clone:stop_duration={d},trim=duration={d}[v{i}]")
            video_steps.extend(graphe[video_start:])
            video_steps.append(filtre)
            graphe.append(filtre)
            pistes.append(f"[v{i}]")
        son_present |= son
        audio = f"[{i}:a:0]asetpts=PTS-STARTPTS,{stereo},apad" if son else "anullsrc=r=48000:cl=stereo"
        graphe.append(f"{audio},atrim=duration={d},asetpts=PTS-STARTPTS[a{i}]")
        pistes.append(f"[a{i}]")

    image_finale = "[image]" if video else ""
    graphe.append("".join(pistes) + f"concat=n={len(plans)}:v={int(video)}:a=1{image_finale}[direct]")
    graphe.append(f"[direct]volume={gains['original']}[original]")
    mix = ["[original]"]
    segment_cmd = cmd.copy()
    prises=tache.get("voix",[])
    if not isinstance(prises,list) or len(prises)>32:
        raise ValueError("Format de la liste de voix incorrect, 32 prises maximum.")
    if "narration" in tache:
        prises=[{"source":tache["narration"]}]+prises
    canaux=[]
    for k, prise in enumerate(prises):
        if not isinstance(prise,dict) or set(prise)-{"source","debut","fin","a","vitesse","demi_tons","ondulation","frequence","volume"}:
            raise ValueError("Champ de voix non reconnu.")
        chemin, _, son, longueur = media(prise.get("source"))
        if not son:
            raise ValueError("Enregistrement vocal sans piste audio.")
        debut = _nombre(prise,"debut",0,0,longueur)
        fin = min(longueur,_nombre(prise,"fin",longueur,0,longueur+0.05))
        pos = _nombre(prise,"a",0,0,duree)
        vitesse = _nombre(prise,"vitesse",1,0.5,2)
        hauteur = _nombre(prise,"demi_tons",0,-12,12)
        ondulation = _nombre(prise,"ondulation",0,0,1)
        hz = _nombre(prise,"frequence",5,0.1,12)
        gain = _nombre(prise,"volume",1,0,2)*gains["narration"]
        if fin<=debut or pos>=duree:
            raise ValueError("Coupe ou placement de la voix hors limites.")
        longueur = min(fin-debut,(duree-pos)*vitesse)
        cmd += [*_OPTIONS, "-threads", "1", "-ss", f"{debut:.8f}", "-t", f"{longueur:.8f}", "-i", chemin]
        effets=[f"[{len(plans)+k}:a:0]asetpts=PTS-STARTPTS",stereo]
        if hauteur or vitesse!=1:
            effets.append(f"rubberband=tempo={vitesse}:pitch={2**(hauteur/12):.10f}:formant=preserved:pitchq=quality:channels=together")
        if ondulation:
            effets.append(f"vibrato=f={hz}:d={ondulation}")
        effets += [f"volume={gain:.8f}", f"adelay={round(pos*48000)}S:all=1"]
        graphe.append(",".join(effets)+f"[prise{k}]")
        canaux.append(f"[prise{k}]")
    baisse=tache.get("baisser_musique",True)
    if type(baisse)!=bool:
        raise ValueError("baisser_musique doit être vrai ou faux.")
    if canaux:
        graphe.append("".join(canaux)+f"amix=inputs={len(canaux)}:normalize=0:duration=longest,apad,atrim=duration={duree:.8f}[paroles]")
        if "musique" in tache and baisse:
            graphe.append("[paroles]asplit=2[voix][commande]")
            mix.append("[voix]")
        else:
            mix.append("[paroles]")
    if "musique" in tache:
        chemin, _, son, _ = media(tache["musique"])
        if not son:
            raise ValueError("Musique sans piste audio.")
        index = len(plans)+len(prises)
        cmd += [*_OPTIONS, "-threads", "2", "-t", f"{duree:.8f}", "-i", chemin]
        graphe.append(f"[{index}:a:0]asetpts=PTS-STARTPTS,{stereo},volume={gains['musique']}[musique]")
        if canaux and baisse:
            graphe.append("[musique][commande]sidechaincompress=threshold=0.018:ratio=6:attack=15:release=350[lit]")
            mix.append("[lit]")
        else:
            mix.append("[musique]")
    if not video and not son_present and len(mix) == 1:
        raise ValueError("Aucune piste sonore à exporter en MP3.")
    graphe.append("".join(mix) + f"amix=inputs={len(mix)}:duration=first:normalize=0,"
                  "alimiter=limit=0.97:level=0:latency=1[son]")
    # Encode the soundtrack independently so video backpressure cannot truncate a voice.
    cmd += ["-filter_complex", ";".join(graphe), "-map_metadata", "-1", "-map_chapters", "-1"]
    if video:
        cmd += ["-map", image_finale, "-c:v", "libx264", "-threads:v", "4", "-preset", "veryfast",
                "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-c:a", "aac", "-b:a", "192k"]
    elif _aac:
        fmt="ipod"
        cmd += ["-vn","-c:a","aac","-b:a","192k"]
    else:
        cmd += ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]
    cmd += ["-map", "[son]", "-ar", "48000", "-ac", "2", "-t", f"{duree:.8f}",
            "-progress", "pipe:1", "-f", fmt]
    with tempfile.TemporaryDirectory(prefix=".prime-", dir=sortie.parent) as dossier:
        fichier = Path(dossier) / ("export." + fmt)
        if video and (prises or "musique" in tache):
            audio_file = Path(dossier) / "mix.m4a"
            audio_task = dict(tache,format="mp3")
            audio_task.pop("cadre",None)
            rendre(audio_task,sources,audio_file,lambda n: progression(n//4) if progression else None, _aac=True)
            steps = video_steps
            steps.append("".join(pistes[::2])+f"concat=n={len(plans)}:v=1:a=0[image]")
            cmd = segment_cmd + [*_OPTIONS,"-i",str(audio_file),"-filter_complex",";".join(steps),
                    "-map_metadata","-1","-map_chapters","-1","-map","[image]","-map",f"{len(plans)}:a:0",
                    "-c:v","libx264","-threads:v","4","-preset","veryfast","-crf","18","-pix_fmt","yuv420p",
                    "-movflags","+faststart","-c:a","copy","-t",f"{duree:.8f}","-progress","pipe:1","-f","mp4"]
            _encoder(cmd+[str(fichier)],duree,lambda n: progression(25+n*3//4) if progression else None)
        else:
            _encoder(cmd + [str(fichier)], duree, progression)
        v, a, temps = _sonder(fichier)
        if (video and not v) or not a or abs(temps - duree) > max(0.15, len(plans) * 0.05):
            raise RuntimeError("Échec du contrôle des pistes ou de la durée du rendu.")
        if sortie.exists() or sortie.is_symlink():
            raise FileExistsError("La destination n'est plus libre.")
        os.replace(fichier, sortie)
