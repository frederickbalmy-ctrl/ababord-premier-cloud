"""Conserver une demande privée prête à reprendre, puis créer ses exports dans l'ordre."""
from pathlib import Path
import tempfile, zipfile, shutil, sys, json, stat, os
from prime import valider, verifier_id, sha, traiter, ecrire, MIO, FORMATS


def preparer(lot, sources, taches, destination):
    """Chaque source est un fichier déjà récupéré et vérifié par Charlie."""
    verifier_id(lot)
    archive=Path(destination)/(lot+".prime.zip")
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)/lot
        base.mkdir()
        fiches={}
        for i,(ident,fichier) in enumerate(sources.items(),start=1):
            verifier_id(ident)
            f=Path(fichier)
            if f.is_symlink() or not f.is_file() or f.suffix[1:].lower() not in FORMATS:
                raise ValueError("Type de source refusé.")
            if f.stat().st_size>500*MIO:
                raise ValueError("Source supérieure à 500 Mio.")
            nom="s"+str(i)+f.suffix.lower()
            shutil.copyfile(f,base/nom)
            fiches[ident]={"nom":nom,"sha256":sha(base/nom)}
        ecrire(base/"commande.json",{"schema":2,"lot":lot,"sources":fiches,"taches":taches})
        valider(base)
        archive.parent.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(archive,"x",compression=zipfile.ZIP_STORED) as z:
            for f in sorted(base.iterdir()):
                if f.name == "commande.json" and not fiches:
                    # Même empreinte à chaque reprise d'une narration sans média.
                    z.writestr(zipfile.ZipInfo(f.name), f.read_bytes())
                else:
                    z.write(f,f.name)
    return archive


def ouvrir(archive, destination):
    archive=Path(archive)
    if not archive.name.endswith(".prime.zip") or archive.stat().st_size > 2049*MIO:
        raise ValueError("Lot Prime attendu.")
    lot=archive.name[:-10]
    verifier_id(lot)
    with tempfile.TemporaryDirectory() as tmp:
        base=Path(tmp)/lot
        base.mkdir()
        with zipfile.ZipFile(archive) as z:
            fichiers=z.infolist()
            if not 1<=len(fichiers)<=33 or sum(f.file_size for f in fichiers)>2048*MIO+100000:
                raise ValueError("Volume ou nombre de sources hors limites.")
            for f in fichiers:
                n=f.filename
                if f.flag_bits&1 or f.is_dir() or stat.S_ISLNK(f.external_attr>>16):
                    raise ValueError("Entrée ZIP refusée.")
                if n!="commande.json":
                    if n.count('.')!=1 or n.split('.')[1].lower() not in FORMATS:
                        raise ValueError("Média non pris en charge.")
                    verifier_id(n.split('.')[0])
                if f.file_size>(100000 if n=="commande.json" else 500*MIO):
                    raise ValueError("Taille de fichier incorrecte.")
                with z.open(f) as src,(base/n).open("xb") as dest:
                    shutil.copyfileobj(src,dest,length=1024**2)
        m,_,sources=valider(base)
        if set(base.iterdir()) != set(sources.values())|{base/"commande.json"}:
            raise ValueError("Le lot contient un fichier supplémentaire.")
        r=traiter(base,Path(destination)/lot)
        r["archive_sha256"]=sha(archive)
        ecrire(Path(destination)/lot/"recu.json",r)
        return r


if __name__=="__main__":
    try:
        if len(sys.argv)!=3:
            raise ValueError("Arguments attendus : archive.prime.zip et répertoire de résultats.")
        recu=ouvrir(sys.argv[1],sys.argv[2])
        print(json.dumps(recu,ensure_ascii=False,indent=2))
        sys.exit(recu["code"])
    except Exception as exc:
        print(str(exc),file=sys.stderr)
        sys.exit(2)
