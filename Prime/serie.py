"""Préparer plusieurs montages indépendants en une seule demande privée."""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import lots
from prime import FORMATS, MIO, verifier_id


def _fusion(defauts, options):
    """Fusion récursive des dictionnaires. Les listes sont remplacées en entier."""
    resultat = deepcopy(defauts)
    for cle, valeur in options.items():
        if isinstance(valeur, dict) and isinstance(resultat.get(cle), dict):
            resultat[cle] = _fusion(resultat[cle], valeur)
        else:
            resultat[cle] = deepcopy(valeur)
    return resultat


def _references(tache):
    if "synthese" in tache:
        import narration
        narration.valider(tache)
    voix_seule = (tache.get("format") == "mp3" and "synthese" in tache
                  and not {"source", "segments"}.intersection(tache))
    plans = [] if voix_seule else tache.get("segments", [tache])
    prises = tache.get("voix", [])
    if "segments" in tache and {"source", "debut", "fin", "zoom"} & tache.keys():
        raise ValueError("Choisir une coupe simple ou une liste de segments.")
    if not voix_seule and (not isinstance(plans, list) or not 1 <= len(plans) <= 30):
        raise ValueError("Un montage doit contenir de 1 à 30 plans.")
    if not isinstance(prises, list) or len(prises) > 32:
        raise ValueError("Liste de prises vocales incorrecte.")
    for element in plans + prises:
        if not isinstance(element, dict) or "source" not in element:
            raise ValueError("Une source est obligatoire pour chaque plan et prise vocale.")
        yield element["source"]
    for piste in ("musique", "narration"):
        if piste in tache:
            yield tache[piste]


def _compatible(nom, medias, taches, tailles):
    if len(taches) > 50 or len(medias) > 32 or sum(tailles[k] for k in medias) > 2048 * MIO:
        return False
    # Même format que lots.preparer et prime.ecrire, sans lire les médias deux fois.
    fiches = {k: {"nom": f"s{i}{p.suffix.lower()}", "sha256": "0" * 64}
              for i, (k, p) in enumerate(medias.items(), 1)}
    commande = {"schema": 2, "lot": nom, "sources": fiches, "taches": taches}
    donnees = json.dumps(commande, ensure_ascii=False, indent=2, allow_nan=False)
    return len(donnees.encode("utf-8")) <= 100_000


def _decouper(nom, entrees, tailles):
    groupes, medias, taches = [], {}, []
    for tache, refs in entrees:
        if not _compatible(nom, medias | refs, taches + [tache], tailles):
            if not _compatible(nom, refs, [tache], tailles):
                raise ValueError(f"Le montage {tache['id']} dépasse à lui seul les limites du lot.")
            groupes.append((medias, taches))
            medias, taches = {}, []
        medias.update(refs)
        taches.append(tache)
    groupes.append((medias, taches))
    return groupes


def preparer_serie(nom, sources, videos, dossier, *, nombre=None, commun=None) -> list[Path]:
    """Prépare une archive .prime.zip ou une suite numérotée, sans lancer les rendus.

    Chaque dictionnaire de videos décrit un montage selon lots.preparer. Les options
    individuelles remplacent les réglages communs. Les identifiants absents suivent
    l'ordre global (video-001, video-002…). Le format par défaut est mp4. Si nombre
    est donné, la liste doit comporter exactement ce nombre de montages.

    Exemple : preparer_serie("film", {"clip": chemin}, [{"source": "clip", "fin": 5},
    {"source": "clip", "debut": 5}], sortie, nombre=2, commun={"cadre": "vertical"}).
    """
    verifier_id(nom)
    if not isinstance(videos, list) or not videos:
        raise ValueError("Fournir au moins un montage dans la liste.")
    if nombre is not None and (type(nombre) is not int or nombre != len(videos)):
        raise ValueError(f"Nombre attendu : {nombre}. Montages reçus : {len(videos)}.")
    if commun is None:
        commun = {}
    if not isinstance(commun, dict) or not isinstance(sources, dict):
        raise ValueError("Les réglages communs et les sources doivent être des dictionnaires.")

    identifiants, fichiers, tailles, entrees = set(), {}, {}, []
    for i, video in enumerate(videos, 1):
        if not isinstance(video, dict):
            raise ValueError(f"Montage numéro {i} incorrect.")
        tache = _fusion(commun, video)
        # Le choix explicite d'une suite de plans remplace toute coupe par défaut.
        if "segments" in video:
            for cle in {"source", "debut", "fin", "zoom"} - video.keys():
                tache.pop(cle, None)
        elif "source" in video:
            tache.pop("segments", None)
        ident = tache.setdefault("id", f"video-{i:03d}")
        verifier_id(ident)
        if ident.lower() in identifiants:
            raise ValueError(f"Identifiant de montage répété : {ident}.")
        identifiants.add(ident.lower())
        if tache.setdefault("format", "mp4") not in ("mp4", "mp3"):
            raise ValueError(f"Format incorrect pour {ident}.")
        if tache["format"] == "mp3" and "cadre" not in video:
            tache.pop("cadre", None)
        refs = {}
        for cle in _references(tache):
            verifier_id(cle)
            if cle not in sources:
                raise ValueError(f"Source inconnue pour {ident} : {cle}.")
            if cle not in fichiers:
                fichier = Path(sources[cle])
                if fichier.is_symlink() or not fichier.is_file() or fichier.suffix[1:].lower() not in FORMATS:
                    raise ValueError(f"Source absente ou non prise en charge : {cle}.")
                taille = fichier.stat().st_size
                if not 1 <= taille <= 500 * MIO:
                    raise ValueError(f"Taille de source incorrecte : {cle}.")
                fichiers[cle], tailles[cle] = fichier, taille
            refs[cle] = fichiers[cle]
        entrees.append((tache, refs))

    groupes = _decouper(nom, entrees, tailles)
    noms = [nom]
    if len(groupes) > 1:
        # Le suffixe compte aussi dans la longueur du nom et dans commande.json.
        largeur = max(3, len(str(len(groupes))))
        while True:
            modele = nom + "-" + "0" * largeur
            verifier_id(modele)
            groupes = _decouper(modele, entrees, tailles)
            if len(str(len(groupes))) <= largeur:
                break
            largeur += 1
        noms = [f"{nom}-{i:0{largeur}d}" for i in range(1, len(groupes) + 1)]

    dossier = Path(dossier)
    chemins = [dossier / (lot + ".prime.zip") for lot in noms]
    if dossier.exists():
        occupes = {p.name.lower() for p in dossier.iterdir()}
        for p in chemins:
            if p.name.lower() in occupes:
                raise FileExistsError(f"Archive déjà présente : {p.name}.")

    # Tout préparer sur le même volume avant de rendre la première archive disponible.
    racine = next(p for p in (dossier, *dossier.parents) if p.is_dir())
    with TemporaryDirectory(prefix=".serie-", dir=racine) as tmp:
        archives = [lots.preparer(lot, medias, taches, tmp)
                    for lot, (medias, taches) in zip(noms, groupes, strict=True)]
        dossier.mkdir(parents=True, exist_ok=True)
        ajoutes = []
        try:
            for archive, cible in zip(archives, chemins, strict=True):
                os.link(archive, cible)
                ajoutes.append((archive, cible))
        except BaseException:
            for archive, cible in reversed(ajoutes):
                if cible.exists() and not cible.is_symlink() and cible.samefile(archive):
                    cible.unlink()
            raise
    return chemins
