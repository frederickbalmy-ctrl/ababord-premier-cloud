"""Liaison entre les rendus Prime et l'opérateur cloud qui agit sur les sites.

Aucun secret, cookie ni jeton de plateforme. Les destinations sont fermées.
Une fiche de données ne vaut jamais consigne de diffusion.
"""
from pathlib import Path
import argparse
import hashlib
import json
import re
import sys
import tempfile
import zipfile

from controle_video import controler
from prime import distinct, fichier, lire, maintenant, sha, verifier_id

CIBLES = {
    "facebook": {"nom": "À bâbord toute", "compte": "1463992606799719",
                 "service": "Facebook", "preparation": "brouillon"},
    "youtube": {"nom": "À bâbord toute", "compte": "UCJCfmdWflYPcsvuESw3sQLA",
                "service": "YouTube", "identifiant": "@A-babord-toute", "preparation": "prive"},
    "crime": {"nom": "Les Archives du crime", "compte": "UCHxZqhEE2SdXC1C7Z3n_OlQ",
              "service": "YouTube", "identifiant": "@LaChaineDuCrime", "preparation": "prive"},
}
EMPREINTE = re.compile("[0-9a-f]{64}")


def _verifier(ordre):
    if (not isinstance(ordre, dict) or set(ordre) != {"version", "lot", "archive_sha256", "envois"}
            or ordre["version"] != "0.5" or not isinstance(ordre["archive_sha256"], str)
            or not EMPREINTE.fullmatch(ordre["archive_sha256"])):
        raise ValueError("Format de diffusion invalide.")
    verifier_id(ordre["lot"])
    lignes = ordre["envois"]
    if not isinstance(lignes, list) or not 1 <= len(lignes) <= 150:
        raise ValueError("Liste de destinations invalide.")
    vus = set()
    for e in lignes:
        if not isinstance(e, dict) or set(e) != {"id", "cible", "mode", "titre", "texte"}:
            raise ValueError("Champs d'envoi incorrects.")
        verifier_id(e["id"])
        c = e["cible"]
        if not isinstance(c, str) or c not in CIBLES or e["mode"] not in ("preparation", "public"):
            raise ValueError("Compte ou mode non autorisé.")
        if (e["id"].lower(), c) in vus:
            raise ValueError("Destination répétée pour une vidéo.")
        vus.add((e["id"].lower(), c))
        titre, texte = e["titre"], e["texte"]
        if (not isinstance(titre, str) or not 1 <= len(titre.strip()) <= 100
                or any(k in titre for k in ("\r", "\n", "<", ">", "\0"))
                or not isinstance(texte, str) or len(texte) > 5000 or "\0" in texte):
            raise ValueError("Titre ou légende incorrect.")
    return ordre


def _nouveau(p, objet):
    with p.open("x", encoding="utf-8") as f:
        json.dump(objet, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def _nom_fiche(ordre):
    data = json.dumps(ordre, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return ordre["lot"] + "." + hashlib.sha256(data).hexdigest()[:16] + ".diffusion.json"


def fiche(archive, envois, dossier):
    """Associer une demande à un lot, avant ou après son rendu. Aucun envoi ici."""
    archive = Path(archive)
    if not archive.name.endswith(".prime.zip") or archive.is_symlink():
        raise ValueError("Archive Prime requise.")
    lot = archive.name[:-10]
    verifier_id(lot)
    with zipfile.ZipFile(archive) as z:
        if z.getinfo("commande.json").file_size > 100000:
            raise ValueError("Commande trop grande.")
        commande = json.loads(z.read("commande.json"), object_pairs_hook=distinct)
    ids = {x["id"] for x in commande["taches"] if x["format"] == "mp4"}
    if commande["lot"] != lot or not all(t["id"] in ids for t in envois):
        raise ValueError("La demande doit cibler un MP4 du lot.")
    ordre = _verifier(dict(version="0.5", lot=lot, archive_sha256=sha(archive), envois=envois))
    p = Path(dossier) / _nom_fiche(ordre)
    _nouveau(p, ordre)
    return p


def commander(nom, sources, videos, dossier, *, nombre=None, commun=None,
              destinations=(), mode="preparation"):
    """Une seule demande, de zéro à trois destinations explicites par vidéo."""
    from serie import preparer_serie
    if not isinstance(videos, list) or not videos or not all(isinstance(v, dict) for v in videos):
        raise ValueError("Liste de vidéos attendue.")
    if not isinstance(destinations, (list, tuple)) or mode not in ("public", "preparation"):
        raise ValueError("Paramètres de diffusion invalides.")
    travaux, ordres = [], {}
    for i, entree in enumerate(videos, 1):
        t = dict(entree)
        ident = t.setdefault("id", f"video-{i:03d}")
        verifier_id(ident)
        cibles = t.pop("destinations", destinations)
        choix = t.pop("mode", mode)
        titre, texte = t.pop("titre", ""), t.pop("texte", "")
        if not isinstance(cibles, (list, tuple)) or choix not in ("preparation", "public"):
            raise ValueError("Liste de destinations ou mode invalide.")
        if not isinstance(titre, str) or (choix == "public" and cibles and not titre.strip()):
            raise ValueError("Un titre est nécessaire avant une mise en public.")
        ordres[ident] = [dict(id=ident, cible=c, mode=choix, titre=titre or ident, texte=texte)
                          for c in cibles]
        travaux.append(t)
    dossier = Path(dossier)
    dossier.mkdir(parents=True, exist_ok=True)
    if dossier.is_symlink():
        raise ValueError("Destination symbolique refusée.")
    with tempfile.TemporaryDirectory(dir=dossier) as d:
        lots = preparer_serie(nom, sources, travaux, Path(d), nombre=nombre, commun=commun)
        fichiers = []
        for lot in lots:
            fichiers.append(lot)
            with zipfile.ZipFile(lot) as z:
                m = json.loads(z.read("commande.json"))
            lignes = [e for t in m["taches"] for e in ordres[t["id"]]]
            if lignes:
                fichiers.append(fiche(lot, lignes, d))
        cibles = [dossier / p.name for p in fichiers]
        occupes = {p.name.casefold() for p in dossier.iterdir()}
        if any(p.name.casefold() in occupes for p in cibles):
            raise FileExistsError("Référence de demande déjà réservée.")
        publies = []
        try:
            for src, dst in zip(fichiers, cibles):
                dst.hardlink_to(src)
                publies.append(dst)
        except Exception:
            for src, dst in zip(fichiers, publies):
                if dst.exists() and not dst.is_symlink() and dst.samefile(src):
                    dst.unlink()
            raise
        return cibles


def _cle(cible, empreinte):
    return cible + "-" + empreinte


def _historique(journal, cle, cible):
    etat = {}
    for type_ in ("depot", "preparation", "publication", "public"):
        p = journal / f"{cle}-{type_}.json"
        if p.is_symlink():
            raise ValueError("Journal lié.")
        if p.exists():
            note = lire(fichier(journal, p.name, 16384))
            if (note["cle"] != cle or note["etat"] != type_ or
                    note["compte"] != CIBLES[cible]["compte"] or not note["reference"]):
                raise ValueError("Historique incohérent.")
            etat[type_] = note
    if list(etat) != list(("depot", "preparation", "publication", "public")[:len(etat)]):
        raise ValueError("Historique incomplet, vérifier la plateforme.")
    return etat


def _suite(journal, cle, e):
    h = _historique(journal, cle, e["cible"])
    if "public" in h:
        return "deja_public", h["public"]["reference"]
    if "publication" in h:
        return "verifier_sans_republier", h["publication"]["reference"]
    if "preparation" in h:
        action = "publier_existant" if e["mode"] == "public" else "deja_prepare"
        return action, h["preparation"]["reference"]
    if "depot" in h:
        return "verifier_sans_renvoyer", h["depot"]["reference"]
    return "preparer", ""


def plan(chemin, resultats, journal, accord):
    """Le moteur cloud fournit l'empreinte autorisée indépendamment de la fiche."""
    chemin, resultats, journal = map(Path, (chemin, resultats, journal))
    if not journal.is_dir() or chemin.is_symlink() or journal.is_symlink() or resultats.is_symlink():
        raise ValueError("Journal local absent ou lien interdit.")
    p = fichier(chemin.parent, chemin.name, 2000000)
    if not isinstance(accord, str) or not EMPREINTE.fullmatch(accord) or sha(p) != accord:
        raise ValueError("Cette fiche ne correspond pas à la consigne enregistrée.")
    ordre = _verifier(lire(p))
    lot = ordre["lot"]
    if p.name != _nom_fiche(ordre) or sha(p) != accord:
        raise ValueError("Fiche renommée ou modifiée.")
    recu = lire(fichier(resultats, lot+"-recu.json", 2000000))
    if recu["lot"] != lot or recu["archive_sha256"] != ordre["archive_sha256"]:
        raise ValueError("Le reçu n'appartient pas au lot autorisé.")
    par_id = {s["id"]: s for s in recu["statuts"]}
    if len(par_id) != len(recu["statuts"]):
        raise ValueError("Identifiant répété dans les résultats.")
    controles, actions, vus = {}, [], set()
    for e in ordre["envois"]:
        ident, cible = e["id"], e["cible"]
        ligne = {**e, **CIBLES[cible], "lot": lot, "accord": accord}
        try:
            s = par_id[ident]
            nom = ident + ".mp4"
            if s["statut"] != "terminé":
                raise ValueError("Rendu non terminé.")
            f = s["sortie"]
            if f["nom"] != nom or recu["sorties"].count(f) != 1:
                raise ValueError("Sortie absente ou divergente.")
            mp4 = resultats / (lot+"-"+nom)
            if ident not in controles:
                controles[ident] = controler(mp4, f["octets"], f["sha256"], f["duree"])
            info = controles[ident]
            cle = _cle(cible, info["sha256"])
            action, ref = _suite(journal, cle, e)
            if cle in vus:
                action = "doublon_dans_la_serie"
            vus.add(cle)
            ligne.update(action=action, cle=cle, reference=ref, fichier=mp4.name, **info)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as ex:
            ligne.update(action="bloque", raison=str(ex)[:250])
        actions.append(ligne)
    return actions


def noter(journal, cle, etat, reference):
    """Une note unique par contenu, destination et étape. Ne rien écraser."""
    journal = Path(journal)
    cible, _, empreinte = cle.partition("-")
    if cible not in CIBLES or not EMPREINTE.fullmatch(empreinte) or journal.is_symlink():
        raise ValueError("Clé d'envoi invalide.")
    if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 512 or "\n" in reference:
        raise ValueError("Référence manquante ou invalide.")
    journal.mkdir(parents=True, exist_ok=True)
    h = _historique(journal, cle, cible)
    etapes = ("depot", "preparation", "publication", "public")
    if etat not in etapes or set(h) != set(etapes[:etapes.index(etat)]):
        raise ValueError("Étape déjà enregistrée ou prédécesseur manquant.")
    if etat == "publication" and reference != h["preparation"]["reference"]:
        raise ValueError("Référence différente du brouillon.")
    p = journal / f"{cle}-{etat}.json"
    _nouveau(p, dict(cle=cle, compte=CIBLES[cible]["compte"], etat=etat,
                     reference=reference, date=maintenant()))
    return p


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="À Bâbord Prime • série et diffusion cloud")
    sous = cli.add_subparsers(dest="action", required=True)
    for nom, champs in (("plan", "fiche resultats journal accord"), ("noter", "journal cle etat reference")):
        sub = sous.add_parser(nom)
        for champ in champs.split():
            sub.add_argument(champ)
    a = cli.parse_args()
    try:
        if a.action == "plan":
            print(json.dumps(plan(a.fiche, a.resultats, a.journal, a.accord), ensure_ascii=False, indent=2))
        else:
            print(noter(a.journal, a.cle, a.etat, a.reference))
    except Exception as exc:
        print(f"Diffusion suspendue : {exc}", file=sys.stderr)
        sys.exit(2)
