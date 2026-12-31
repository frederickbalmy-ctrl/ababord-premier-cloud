"""Téléchargements HTTPS séquentiels. Entrée standard JSON, aucun lien dans le journal."""
import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies

MAX = 500 * 1024**2
EXT = set("mp4 mov m4v m4a mkv webm avi wav mp3 aac flac ogg".split())
ID = re.compile(r"[A-Za-z0-9_-]{1,60}")


class Refus(Exception):
    pass


def connexion(url):
    if (not isinstance(url, str) or not url.isascii() or len(url) > 32768
            or re.search(r"[\x00-\x20\x7f\\#]", url)):
        raise Refus("Lien incorrect.")
    u = urlsplit(url)
    h = u.hostname or ""
    if (u.scheme != "https" or u.port not in (443, None) or u.username is not None
            or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", h) or
            h.endswith((".local",".internal",".localhost",".lan",".home",".arpa"))
            or not u.path.startswith("/") or u.path.startswith("//")):
        raise Refus("Lien HTTPS direct public requis.")
    cible = u.path + ("?" + u.query if u.query else "")
    proxy = getproxies().get("https")
    if proxy and h.endswith(".oaiusercontent.com"):
        # Les références du connecteur passent par le relais de confiance du cloud.
        relais = urlsplit(proxy)
        if relais.scheme != "http" or not relais.hostname:
            raise Refus("Relais HTTPS non pris en charge.")
        c = http.client.HTTPSConnection(relais.hostname, relais.port or 80, timeout=30)
        c.set_tunnel(h, port=443)
    else:
        adresses = socket.getaddrinfo(h, 443, type=socket.SOCK_STREAM)
        for _, _, _, _, adr in adresses:
            ip = ipaddress.ip_address(adr[0])
            if (not ip.is_global or ip.is_multicast or ip.is_reserved
                    or (ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo))):
                raise Refus("Destination non publique.")
        if not adresses:
            raise Refus("Adresse introuvable.")
        cible_ip = adresses[0][4][0]
        c = http.client.HTTPSConnection(h, timeout=30)
        # Connexion à l'adresse contrôlée tout en vérifiant le certificat du nom d'origine.
        c._create_connection = lambda addr, timeout, source_address: socket.create_connection(
            (cible_ip, 443), timeout, source_address)
    return c, cible


def signature(b, ext):
    if ext in ("mp4","m4a","m4v","mov"):
        return b[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free")
    if ext in ("wav","avi"):
        return b[:4] in (b"RIFF",b"RF64") and b[8:12] == (b"WAVE" if ext == "wav" else b"AVI ")
    if ext in ("mp3","aac"):
        return b.startswith(b"ID3") or len(b) >= 2 and b[0] == 255 and b[1] & 224 == 224
    return b.startswith({"ogg":b"OggS","flac":b"fLaC","mkv":b"\x1aE\xdf\xa3","webm":b"\x1aE\xdf\xa3"}[ext])


def charger(item, fichier, maj):
    c, cible = connexion(item["url"])
    debut = time.monotonic()
    try:
        c.request("GET", cible, headers={"Accept-Encoding":"identity","User-Agent":"AbabordPrime/0.4"})
        with c.getresponse() as r:
            if r.status != 200:
                raise Refus(f"Réponse HTTP {r.status}. Aucun renvoi automatique.")
            mime = r.headers.get_content_type()
            if not (mime.startswith(("video/","audio/")) or mime in ("application/octet-stream","application/ogg")):
                raise Refus("Le lien ne fournit pas un média direct.")
            taille = int(r.getheader("Content-Length","-1"))
            if taille > MAX:
                raise Refus("Fichier supérieur à 500 Mio.")
            total, h = 0, hashlib.sha256()
            with fichier.open("wb") as f:
                while bloc := r.read(256 * 1024):
                    if total == 0 and not signature(bloc, item["extension"]):
                        raise Refus("Le format du média ne correspond pas à son extension.")
                    total += len(bloc)
                    if total > MAX or time.monotonic() - debut > 1800:
                        raise Refus("Limite de taille ou de temps atteinte.")
                    h.update(bloc)
                    f.write(bloc)
                    if total % (4 * 1024**2) == 0:
                        maj(total)
            if not total or (taille >= 0 and total != taille):
                raise Refus("Fichier vide ou incomplet.")
            if item.get("sha256") and item["sha256"] != h.hexdigest():
                raise Refus("Empreinte différente.")
            return total, h.hexdigest()
    finally:
        c.close()


def telecharger(liste, dossier, relancer=False):
    if not isinstance(liste,list) or not 1 <= len(liste) <= 100:
        raise ValueError("Une liste de 1 à 100 médias est requise.")
    racine = Path(dossier)
    racine.mkdir(parents=True, exist_ok=True)
    journal = racine / "telechargements.json"
    if racine.is_symlink() or journal.is_symlink():
        raise ValueError("Lien de dossier ou de journal refusé.")
    etats = json.loads(journal.read_text(encoding="utf-8")) if journal.exists() else {}
    ids, sortie = set(), []
    def sauvegarder():
        with tempfile.NamedTemporaryFile("w", dir=racine, encoding="utf-8", delete=False) as f:
            json.dump(etats,f,ensure_ascii=False,indent=2)
        os.replace(f.name,journal)
    for it in liste:
        ident = it.get("id") if isinstance(it,dict) else None
        if (not isinstance(ident,str) or not ID.fullmatch(ident) or ident.lower() in ids
                or re.fullmatch(r"con|aux|nul|prn|com[0-9]|lpt[0-9]",ident,re.I)):
            sortie.append({"statut":"échec","erreur":"Identifiant invalide ou répété."})
            continue
        ids.add(ident.lower())
        ancien = etats.get(ident,{})
        ligne = {"id":ident,"statut":"en cours","octets":0}
        def maj(n):
            ligne["octets"] = n
            sauvegarder()
        try:
            if (set(it)-{"id","extension","url","sha256"} or "url" not in it
                    or not isinstance(it.get("extension"),str) or it["extension"] not in EXT
                    or ("sha256" in it and not re.fullmatch("[0-9a-f]{64}",str(it["sha256"])))):
                raise Refus("Fiche média incorrecte.")
            dest = racine / (ident+"."+it["extension"])
            if dest.is_symlink():
                raise Refus("Lien de destination interdit.")
            if dest.exists():
                with dest.open("rb") as f:
                    somme = hashlib.file_digest(f,"sha256").hexdigest()
                if somme != (it.get("sha256") or ancien.get("sha256")):
                    raise Refus("Fichier déjà présent et non vérifié. Choisir un autre identifiant.")
                ligne.update(statut="terminé",fichier=dest.name,sha256=somme,octets=dest.stat().st_size)
            elif ancien.get("statut") == "échec" and not relancer:
                ligne = ancien
            else:
                etats[ident] = ligne
                maj(0)
                with tempfile.TemporaryDirectory(dir=racine) as tmp:
                    part = Path(tmp)/"media.part"
                    n, somme = charger(it, part, maj)
                    os.link(part,dest)
                ligne.update(statut="terminé",fichier=dest.name,sha256=somme,octets=n)
        except Refus as e:
            ligne.update(statut="échec",erreur=str(e))
        except Exception as e:
            ligne.update(statut="échec",erreur="Transfert impossible ("+type(e).__name__+").")
        etats[ident] = ligne
        sauvegarder()
        sortie.append(ligne)
    return sortie


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Lire la liste des médias JSON sur l’entrée standard.")
    p.add_argument("dossier", type=Path)
    p.add_argument("--relancer", action="store_true")
    args = p.parse_args()
    try:
        resultats = telecharger(json.load(sys.stdin), args.dossier, args.relancer)
        print(json.dumps(resultats, ensure_ascii=False, indent=2))
        sys.exit(int(any(r["statut"] != "terminé" for r in resultats)))
    except Exception:
        sys.exit("Entrée JSON invalide ou dossier indisponible.")
