"""Entrée unique pour les commandes que Charlie prépare dans le cloud."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
from zipfile import BadZipFile, ZipFile
import lots
from diffusion import commander
from prime import distinct, lire, sha, verifier_id


def preparer(fiche, repertoire, destination):
    demande = lire(fiche)
    if not isinstance(demande, dict) or set(demande) - {
            "nom", "nombre", "sources", "videos", "commun", "destinations", "mode"}:
        raise ValueError("Champs inconnus dans la demande.")
    medias = {}
    if repertoire.is_symlink() or not repertoire.is_dir():
        raise ValueError("Dossier de médias invalide.")
    for cle, nom in demande.pop("sources").items():
        verifier_id(cle)
        if not isinstance(nom, str) or Path(nom).name != nom or nom in (".", "..") or "\\" in nom:
            raise ValueError("Chaque source doit être une copie locale du dossier de médias.")
        medias[cle] = repertoire / nom
    chemins = commander(sources=medias, dossier=destination, **demande)
    return [{"nom": f.name, "sha256": sha(f), "octets": f.stat().st_size} for f in chemins]


def traiter(archives, sortie):
    bilan = {"demandes": 0, "termines": 0, "erreurs": [], "lots": []}
    for archive in archives:
        try:
            r = lots.ouvrir(archive, sortie)
            bilan["lots"].append(r["lot"])
            for s in r["statuts"]:
                bilan["demandes"] += 1
                if s["statut"] == "terminé":
                    bilan["termines"] += 1
                else:
                    bilan["erreurs"].append({"lot": r["lot"], "id": s["id"], "raison": s.get("erreur")})
        except (ValueError, KeyError, TypeError, OSError, RuntimeError, BadZipFile) as exc:
            bilan["erreurs"].append({"lot": archive.name, "raison": str(exc)[:240]})
    return bilan


def inspecter(archive):
    """Lire seulement les besoins techniques du lot avant d'ouvrir la voix privée."""
    with ZipFile(archive) as z:
        infos = [i for i in z.infolist() if i.filename == "commande.json"]
        if len(infos)!=1 or not 1<=infos[0].file_size<=100000:
            raise ValueError("Commande absente, répétée ou hors limites.")
        commande = json.loads(z.read(infos[0]), object_pairs_hook=distinct)
    if (commande.get("schema")!=2 or archive.name != commande["lot"]+".prime.zip"
            or not isinstance(commande["taches"],list) or not 1<=len(commande["taches"])<=50):
        raise ValueError("Commande incompatible.")
    verifier_id(commande["lot"])
    voix = [t for t in commande["taches"] if "synthese" in t]
    if voix:
        from narration import valider
        for t in voix:
            valider(t)
    return {"lot":commande["lot"], "syntheses":len(voix), "taches":len(commande["taches"])}


def raconter(texte, sortie, nom, moteur="chatterbox"):
    """Un texte devient un lot MP3 privé, sans copie de la voix source dans le lot."""
    verifier_id(nom)
    if texte.is_symlink() or not texte.is_file() or not 1 <= texte.stat().st_size <= 100_000:
        raise ValueError("Texte UTF-8 vide, absent ou trop volumineux.")
    contenu = texte.read_text(encoding="utf-8-sig").strip()
    tache = {"id": "narration", "format": "mp3", "synthese": {"texte": contenu}}
    if moteur != "chatterbox":
        tache["synthese"]["moteur"] = moteur
    with tempfile.TemporaryDirectory(prefix="prime-voix-") as dossier:
        archive = lots.preparer(nom, {}, [tache], dossier)
        return traiter([archive], sortie)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="À Bâbord Prime • une demande pour toute la série")
    sous = cli.add_subparsers(dest="action", required=True)
    creation = sous.add_parser("preparer")
    for champ in ("fiche", "medias", "destination"):
        creation.add_argument(champ, type=Path)
    sous.add_parser("inspecter").add_argument("archive", type=Path)
    rendu = sous.add_parser("rendre")
    rendu.add_argument("sortie", type=Path)
    rendu.add_argument("archives", type=Path, nargs="+")
    voix = sous.add_parser("raconter", help="Créer une narration MP3 privée depuis un texte UTF-8")
    voix.add_argument("texte", type=Path)
    voix.add_argument("sortie", type=Path)
    voix.add_argument("--nom", required=True, help="Identifiant unique du lot")
    voix.add_argument("--moteur", choices=("chatterbox","qwen"), default="chatterbox")
    for action in (rendu, voix):
        action.add_argument("--voix", type=Path, help="Enregistrement original de la personne autorisée, hors lot")
        action.add_argument("--cache", type=Path, help="Dossier du moteur vocal et des modèles")
    a = cli.parse_args()
    try:
        for option, variable in (("voix", "PRIME_VOIX_FREDERICK"), ("cache", "PRIME_CACHE_VOIX")):
            valeur = getattr(a, option, None)
            if valeur is not None:
                os.environ[variable] = str(valeur.absolute())
        if a.action == "preparer":
            resultat = preparer(a.fiche, a.medias, a.destination)
        elif a.action == "inspecter":
            resultat = inspecter(a.archive)
        elif a.action == "raconter":
            resultat = raconter(a.texte, a.sortie, a.nom, a.moteur)
        else:
            resultat = traiter(a.archives, a.sortie)
        print(json.dumps(resultat, ensure_ascii=False, indent=2))
        if a.action in ("raconter", "rendre") and resultat["erreurs"]:
            sys.exit(1)
    except Exception as exc:
        print(f"Demande à vérifier : {exc}", file=sys.stderr)
        sys.exit(2)
