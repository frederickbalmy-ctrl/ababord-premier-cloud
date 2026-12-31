"""À Bâbord Prime 0.7 test — traitement de médias privés dans le cloud."""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from montage import rendre, _sonder

MIO = 1024**2
FORMATS = {"mid", "midi", "mp4", "mov", "mkv", "webm", "m4v", "avi", "mp3", "wav", "aac", "flac", "ogg", "m4a"}
RESERVES = {"con", "aux", "prn", "nul"} | {n+str(i) for n in ("com","lpt") for i in range(10)}
ID = re.compile(r"[A-Za-z0-9_-]{1,60}")


def verifier_id(nom):
    if not isinstance(nom, str) or not ID.fullmatch(nom) or nom.lower() in RESERVES:
        raise ValueError("Identifiant de lot, de tâche ou de source incorrect.")


def sha(fichier):
    with fichier.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def maintenant():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def ecrire(path, objet):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8",
                                     suffix=".tmp", delete=False) as f:
        temp = Path(f.name)
        json.dump(objet, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def distinct(paires):
    d = dict(paires)
    if len(d) != len(paires):
        raise ValueError("Clé JSON répétée.")
    return d


def fichier(dossier, nom, maxi):
    p = dossier / nom
    if p.is_symlink() or p.resolve().parent != dossier.resolve():
        raise ValueError("Lien ou chemin externe refusé.")
    infos = p.stat()
    if not stat.S_ISREG(infos.st_mode) or not 1 <= infos.st_size <= maxi:
        raise ValueError(f"Taille ou type incorrect pour {nom}.")
    return p


def lire(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=distinct,
                      parse_constant=lambda _: None)


def valider(dossier):
    verifier_id(dossier.name)
    if dossier.is_symlink():
        raise ValueError("Un dossier de lot ne peut pas être un lien.")
    cmd = fichier(dossier, "commande.json", 100_000)
    empreinte = sha(cmd)
    m = lire(cmd)
    if (not isinstance(m, dict) or set(m) != {"lot","schema","sources","taches"}
            or type(m["schema"]) is not int or m["schema"] != 2 or m["lot"] != dossier.name):
        raise ValueError("Commande incompatible ou nom de lot différent du dossier.")
    src, jobs = m["sources"], m["taches"]
    if not isinstance(src, dict) or len(src) > 32:
        raise ValueError("Il faut un dictionnaire de 32 sources au maximum.")
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 50:
        raise ValueError("Il faut entre 1 et 50 tâches.")
    ids = set()
    for t in jobs:
        if not isinstance(t, dict) or t.get("format") not in ("mp4","mp3"):
            raise ValueError("Format de tâche inconnu.")
        if not src and (t["format"] != "mp3" or "synthese" not in t
                        or any(k in t for k in ("source", "segments", "narration", "musique", "voix"))):
            raise ValueError("Seule une narration MP3 peut être préparée sans aucun média.")
        if "synthese" in t:
            import narration
            narration.valider(t)
        verifier_id(t.get("id"))
        if t["id"].lower() in ids:
            raise ValueError("Identifiant de tâche répété.")
        ids.add(t["id"].lower())
    medias, taille = {}, 0
    for cle, fiche in src.items():
        verifier_id(cle)
        if not isinstance(fiche,dict) or set(fiche) != {"nom","sha256"}:
            raise ValueError("Fiche source incorrecte.")
        nom, h = fiche["nom"], fiche["sha256"]
        if not isinstance(nom,str) or nom.count(".") != 1 or nom.rsplit(".",1)[1].lower() not in FORMATS:
            raise ValueError("Nom ou extension de source incorrecte.")
        verifier_id(nom.split(".")[0])
        if not isinstance(h,str) or not re.fullmatch("[0-9a-f]{64}",h):
            raise ValueError("Empreinte de source incorrecte.")
        p = fichier(dossier,nom,500*MIO)
        taille += p.stat().st_size
        if taille > 2048*MIO:
            raise ValueError("Lot supérieur à 2 Gio.")
        if sha(p) != h:
            raise ValueError(f"Le contenu de {nom} ne correspond pas à la demande.")
        medias[cle] = p
    if sha(cmd) != empreinte:
        raise ValueError("Commande modifiée pendant la lecture.")
    return m, empreinte, medias


def traiter(dossier, resultat):
    """Lot unique. Les reprises sont limitées à la même commande et aux mêmes entrées."""
    dossier, dest = Path(dossier), Path(resultat)
    if dest.is_symlink() or dossier.resolve() == dest.resolve() or dossier.resolve() in dest.resolve().parents:
        raise ValueError("Les résultats doivent rester en dehors des sources.")
    m, empreinte, medias = valider(dossier)
    for outil in ("ffmpeg","ffprobe"):
        if not shutil.which(outil):
            raise RuntimeError(f"{outil} est introuvable. Vérifiez le PATH.")
    dest.mkdir(parents=True, exist_ok=True)
    etat, recu = dest/"etat.json", dest/"recu.json"
    if etat.is_symlink() or recu.is_symlink():
        raise ValueError("Lien interdit dans les résultats.")
    precedent = {}
    if etat.exists() or recu.exists():
        p = lire(etat if etat.exists() else recu)
        if p.get("commande_sha256") != empreinte:
            raise ValueError("Ce résultat appartient à une autre demande. Changez le nom du lot.")
        precedent = {r["id"]:r for r in p["statuts"]}
    rows = []
    for t in m["taches"]:
        ident = t["id"]
        nom = ident+"."+t["format"]
        out = dest/nom
        row = precedent.get(ident, {})
        if out.is_symlink():
            raise ValueError("Lien interdit dans les résultats.")
        if out.exists():
            if row.get("statut") not in {"terminé","vérifié"} or sha(out) != row["sortie"]["sha256"]:
                raise ValueError(f"Sortie déjà présente ou modifiée, conservée sans écrasement ({nom}).")
            row.update(statut="terminé",progression=100)
            rows.append(row)
        else:
            rows.append({"id":ident,"statut":"en attente","progression":0})
    if recu.exists() and all(r["statut"]=="terminé" for r in rows):
        ancien = lire(recu)
        if ancien.get("code") == 0 and ancien.get("commande_sha256") == empreinte:
            return ancien
    rapport = {"version":"0.7-test","lot":m["lot"],"commande_sha256":empreinte,
               "sources":m["sources"],"statuts":rows}
    ecrire(etat,rapport)
    for t, ligne in zip(m["taches"],rows):
        if ligne["statut"] == "terminé":
            continue
        def maj(pct):
            ligne.update(statut="en cours", progression=pct)
            ecrire(etat,rapport)
        maj(0)
        sortie = dest/(t["id"]+"."+t["format"])
        try:
            with tempfile.TemporaryDirectory(prefix=".rendu-",dir=dest) as tmp:
                etape = Path(tmp)/sortie.name
                travail = dict(medias)
                clefs = [plan.get("source") for plan in t.get("segments",[t]) if isinstance(plan,dict)]
                clefs.extend([t.get("musique"), t.get("narration")])
                for cle in set(clefs):
                    if cle in medias and medias[cle].suffix.lower() in (".mid",".midi"):
                        from instruments import convertir
                        travail[cle] = Path(tmp)/("partition_"+cle+".wav")
                        convertir(medias[cle], travail[cle])
                if "synthese" in t:
                    import narration
                    ligne["synthese"] = narration.rendre(t, travail, etape, maj, dest)
                else:
                    rendre(t, travail, etape, maj)
                _, _, duree = _sonder(etape)
                info = {"nom":sortie.name,"sha256":sha(etape),"octets":etape.stat().st_size,
                        "duree":round(duree,5)}
                # Enregistrer l'empreinte avant le déplacement afin de reprendre après coupure.
                ligne.update(statut="vérifié",progression=99,sortie=info)
                ecrire(etat,rapport)
                if sortie.exists() or sortie.is_symlink():
                    raise FileExistsError("Destination occupée.")
                os.replace(etape,sortie)
                ligne.update(statut="terminé",progression=100)
        except Exception as exc:
            ligne.pop("sortie",None)
            detail = str(exc).replace(str(dossier.resolve()),"sources").replace(str(dest.resolve()),"résultats")
            ligne.update(statut="échec",erreur=detail[-900:])
        ecrire(etat,rapport)
    rapport.update(horodatage_utc=maintenant(),sorties=[l["sortie"] for l in rows if "sortie" in l],
                   code=int(any(r["statut"]!="terminé" for r in rows)))
    ecrire(etat,rapport)
    ecrire(recu,rapport)
    return rapport


def main():
    parser = argparse.ArgumentParser(description="Traiter un dossier de montage À Bâbord Prime")
    parser.add_argument("dossier", type=Path, help="Dossier contenant commande.json et les médias")
    parser.add_argument("resultat", type=Path, help="Dossier réservé aux sorties de ce lot")
    a = parser.parse_args()
    try:
        r = traiter(a.dossier, a.resultat)
        print(json.dumps(r,ensure_ascii=False,indent=2))
        return r["code"]
    except Exception as e:
        print(f"Demande en attente ou invalide : {e}",file=sys.stderr)
        return 2

if __name__=="__main__":
    sys.exit(main())
