"""Private Prime web/API bridge to the existing 0.7 engine."""
import os, sys, json, sqlite3, shutil, secrets, hmac, hashlib, subprocess, threading, time, urllib.parse, urllib.request, re
from pathlib import Path
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBasicCredentials
import base64

BASE=Path(__file__).parent
sys.path.insert(0,str(BASE/"Prime"))
import montage, lots, telechargements, instruments, narration, archives, drive_batch
DATA=Path(os.environ.get("PRIME_DATA",BASE/"data")).resolve()
MEDIA=DATA/"medias"; RESULT=DATA/"resultats"; DEMANDES=DATA/"demandes"
DB=DATA/"prime.sqlite"
for p in (DATA,MEDIA,RESULT,DEMANDES): p.mkdir(parents=True,exist_ok=True)
MAX=100*1024**2
EXT={"mp4","mov","m4v","mkv","webm","avi","mp3","wav","m4a","aac","flac","ogg","opus","mid","midi"}
DRIVE_FOLDER=os.environ.get("PRIME_DRIVE_FOLDER","")
EXPECTED_EMAIL=os.environ.get("PRIME_DRIVE_EMAIL","")
TOKEN_FILE=DATA/"drive-oauth.json"
PROJECTS=json.loads(os.environ.get("PRIME_PROJECTS_JSON",' [["studio","Studio musical"]] ' ))
def con():
    c=sqlite3.connect(DB,timeout=20); c.row_factory=sqlite3.Row; return c
def execute(q,params=()):
    with con() as c: c.execute(q,params)
def rows(q,params=()):
    with con() as c: return [dict(r) for r in c.execute(q,params)]
with con() as c:
    c.executescript("""CREATE TABLE IF NOT EXISTS projects(id TEXT PRIMARY KEY, name TEXT NOT NULL, notes TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY,project TEXT NOT NULL,name TEXT NOT NULL,path TEXT NOT NULL,kind TEXT NOT NULL,bytes INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,project TEXT NOT NULL,kind TEXT NOT NULL,params TEXT NOT NULL,state TEXT NOT NULL,progress INTEGER NOT NULL DEFAULT 0,error TEXT,created REAL NOT NULL);""")
    c.executemany("INSERT OR IGNORE INTO projects(id,name) VALUES(?,?)",PROJECTS)
def project_ok(p):
    if not rows("SELECT id FROM projects WHERE id=?",(p,)): raise HTTPException(404,"Projet inconnu")
def media_for(p):
    return {m["id"]:Path(m["path"]) for m in rows("SELECT id,path FROM media WHERE project=?",(p,))}
def add_media(p,path,name,kind):
    id=secrets.token_hex(10)
    path=Path(path).resolve()
    execute("INSERT INTO media VALUES(?,?,?,?,?,?)",(id,p,name,path.as_posix(),kind,path.stat().st_size))
    return id
def media_path(id):
    found=rows("SELECT * FROM media WHERE id=?",(id,))
    if not found: raise HTTPException(404,"Fichier inconnu")
    m=found[0]; p=Path(m["path"])
    if not p.is_file(): raise HTTPException(410,"Fichier manquant")
    return m,p
def status(id,state,progress,error=None):
    execute("UPDATE jobs SET state=?,progress=?,error=? WHERE id=?",(state,progress,error,id))
def enqueue(p,kind,params):
    project_ok(p); id=secrets.token_hex(10)
    execute("INSERT INTO jobs(id,project,kind,params,state,created) VALUES(?,?,?,?,?,?)",(id,p,kind,json.dumps(params,ensure_ascii=False),"en attente",time.time()))
    return {"id":id}
def get_token():
    if not TOKEN_FILE.exists(): raise ValueError("Google Drive n’est pas encore autorisé.")
    token=json.loads(TOKEN_FILE.read_text())
    if token.get("expires",0)>time.time()+60: return token["access_token"]
    refreshed=oauth_token({"grant_type":"refresh_token","refresh_token":token["refresh_token"]})
    token.update(access_token=refreshed["access_token"],expires=time.time()+refreshed.get("expires_in",3600))
    write_token(token); return token["access_token"]
def write_token(token):
    t=TOKEN_FILE.with_suffix(".tmp"); t.write_text(json.dumps(token)); t.chmod(0o600); t.replace(TOKEN_FILE)
def oauth_token(data):
    data.update(client_id=os.environ["GOOGLE_CLIENT_ID"],client_secret=os.environ["GOOGLE_CLIENT_SECRET"])
    req=urllib.request.Request("https://oauth2.googleapis.com/token",data=urllib.parse.urlencode(data).encode(),method="POST")
    with urllib.request.urlopen(req,timeout=20) as r: return json.load(r)
def drive_json(url,token,method="GET",data=None,headers=None):
    h={"Authorization":"Bearer "+token,**(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url,method=method,data=data,headers=h),timeout=90) as r: return json.load(r)
def drive_verify(token):
    if not DRIVE_FOLDER or not EXPECTED_EMAIL: raise ValueError("Destination Drive non configurée.")
    info=drive_json("https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)",token)
    if info.get("user",{}).get("emailAddress","").lower()!=EXPECTED_EMAIL.lower(): raise ValueError("Le compte Drive autorisé n’est pas le compte 68.")
    folder=drive_json("https://www.googleapis.com/drive/v3/files/"+urllib.parse.quote(DRIVE_FOLDER,safe="")+"?fields=id,name,mimeType,trashed,ownedByMe,shared",token)
    if folder.get("mimeType")!="application/vnd.google-apps.folder" or folder.get("trashed") or not folder.get("ownedByMe") or folder.get("shared") is not False or folder.get("id")!=DRIVE_FOLDER: raise ValueError("Dossier Drive privé non vérifié.")
    return folder
def drive_destination(token):
    folder=drive_verify(token)
    if folder["name"]=="Résultats":
        return DRIVE_FOLDER
    if folder["name"]!="À Bâbord Prime":
        raise ValueError("Dossier Prime attendu.")
    matches=drive_children(token,DRIVE_FOLDER,"Résultats")
    if len(matches)!=1 or matches[0].get("mimeType")!="application/vnd.google-apps.folder":
        raise ValueError("Dossier Résultats absent ou ambigu.")
    return matches[0]["id"]

def drive_children(token,parent,name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+",parent):
        raise ValueError("Identifiant de dossier incorrect.")
    escaped=name.replace(chr(92),chr(92)*2).replace("'",chr(92)+"'")
    query=urllib.parse.urlencode({"q":f"'{parent}' in parents and name = '{escaped}' and trashed = false",
        "fields":"nextPageToken,files(id,mimeType,parents,ownedByMe,shared,sha256Checksum,size)"})
    page=drive_json("https://www.googleapis.com/drive/v3/files?"+query,token)
    if page.get("nextPageToken"): raise ValueError("Plusieurs résultats Drive.")
    for item in page["files"]:
        if item.get("parents")!=[parent] or item.get("ownedByMe") is not True or item.get("shared") is not False:
            raise ValueError("Destination Drive privée non confirmée.")
    return page["files"]

def drive_upload(path,name):
    token=get_token()
    parent=drive_destination(token)
    with path.open("rb") as stream:
        digest=hashlib.file_digest(stream,"sha256").hexdigest()
    def verified(item):
        return item.get("sha256Checksum")==digest and item.get("size")==str(path.stat().st_size)
    existing=drive_children(token,parent,name)
    if existing:
        if len(existing)==1 and verified(existing[0]): return existing[0]
        raise ValueError("Ce nom existe déjà sur Drive avec un contenu différent ou non vérifié.")
    meta=json.dumps({"name":name,"parents":[parent]}).encode()
    req=urllib.request.Request("https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,name",data=meta,headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","X-Upload-Content-Length":str(path.stat().st_size),"X-Upload-Content-Type":"application/octet-stream"},method="POST")
    with urllib.request.urlopen(req,timeout=30) as r: url=r.headers["Location"]
    u=urllib.parse.urlsplit(url)
    if u.scheme!="https" or u.hostname not in ("www.googleapis.com","googleapis.com","upload.googleapis.com"): raise ValueError("Adresse de transfert Drive inattendue.")
    with path.open("rb") as f:
        req=urllib.request.Request(url,data=f,method="PUT",headers={"Authorization":"Bearer "+token,"Content-Length":str(path.stat().st_size),"Content-Type":"application/octet-stream"})
        with urllib.request.urlopen(req,timeout=300) as r: result=json.load(r)
    copies=drive_children(token,parent,name)
    if len(copies)!=1 or copies[0]["id"]!=result["id"] or not verified(copies[0]):
        raise ValueError("Envoi effectué, copie Drive à vérifier avant toute relance.")
    return result
def worker(stop):
    while not stop.is_set():
        try:
            with con() as c:
                c.execute("BEGIN IMMEDIATE")
                job=c.execute("SELECT * FROM jobs WHERE state='en attente' ORDER BY created LIMIT 1").fetchone()
                if job: c.execute("UPDATE jobs SET state='en cours',progress=1 WHERE id=?",(job["id"],))
            if not job: stop.wait(.8); continue
            id,p,k=job["id"],job["project"],job["kind"]; a=json.loads(job["params"]); sources=media_for(p)
            def progress(n): status(id,"en cours",max(1,min(99,int(n))))
            try:
                if k=="montage":
                    task=a["task"]; fmt=task.get("format","mp4")
                    if fmt not in ("mp4","mp3"): raise ValueError("Format invalide")
                    dest=RESULT/(id+"."+fmt)
                    montage.rendre(task,sources,dest,progress)
                    add_media(p,dest,a.get("name","Montage")+"."+fmt,"résultat")
                elif k=="nettoyage":
                    src=sources[a["source"]]; dest=RESULT/(id+".mp3")
                    montage._sonder(src)
                    # Preserve timbre, reduce rumble and noise, normalize levels.
                    subprocess.run(["ffmpeg","-v","error","-nostdin","-n",*montage._OPTIONS,"-i",str(src),"-vn","-af","highpass=f=65,afftdn=nf=-28,dynaudnorm=f=250:g=9:p=0.85,alimiter=limit=0.85,aresample=48000","-c:a","libmp3lame","-q:a","2",str(dest)],check=True,timeout=600)
                    add_media(p,dest,"Voix nettoyée.mp3","résultat")
                elif k=="midi":
                    dest=RESULT/(id+".wav"); instruments.convertir(sources[a["source"]],dest)
                    add_media(p,dest,"Rendu MIDI.wav","résultat")
                elif k=="direct":
                    ext=a["extension"]; path=MEDIA/(id+"."+ext)
                    receipt=telechargements.telecharger([{"id":id,"url":a["url"],"extension":ext}],MEDIA)[0]
                    if receipt["statut"]!="terminé": raise ValueError(receipt.get("erreur","Transfert impossible"))
                    add_media(p,path,a.get("name","Téléchargement")+"."+ext,"source")
                elif k=="plateforme" and a.get("archive") is True:
                    dest=MEDIA/(id+".mp4")
                    metrics=archives.transfer(a,dest,montage._sonder)
                    try:
                        add_media(p,dest,a["name"]+".mp4","source")
                    except Exception:
                        dest.unlink(missing_ok=True)
                        raise
                elif k=="plateforme":
                    u=urllib.parse.urlsplit(a["url"]); host=u.hostname
                    if u.scheme!="https" or u.username or u.password or u.port not in (443,None) or host not in ("youtube.com","www.youtube.com","m.youtube.com","youtu.be","www.dailymotion.com","dailymotion.com","dai.ly"): raise ValueError("Lien de plateforme non admis.")
                    if not shutil.which("yt-dlp"): raise ValueError("yt-dlp absent")
                    fmt=a["extension"]; dest=MEDIA/(id+"."+fmt)
                    command=["yt-dlp","--ignore-config","--no-playlist","--no-cache-dir","--max-filesize","100M","--socket-timeout","20","--retries","1","--no-progress","--restrict-filenames","-o",str(MEDIA/(id+".%(ext)s"))]
                    if fmt=="mp3": command+=["-x","--audio-format","mp3"]
                    else: command+=["-f","bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]","--merge-output-format","mp4"]
                    subprocess.run(command+["--",a["url"]],check=True,timeout=600,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    if not dest.is_file() or dest.stat().st_size>MAX: raise ValueError("Média incomplet ou trop volumineux")
                    montage._sonder(dest); add_media(p,dest,a.get("name","Archive")+"."+fmt,"source")
                elif k=="lot":
                    # Existing Prime ZIP protocol, without changing its manifest.
                    archive=Path(a["path"]); receipt=lots.ouvrir(archive,RESULT)
                    if receipt.get("code")!=0: raise ValueError("Le lot contient un échec; consulter le reçu.")
                    for f in (RESULT/archive.name[:-10]).iterdir():
                        if f.is_file() and f.suffix.lower() in (".mp4",".mp3"): add_media(p,f,f.name,"résultat")
                elif k=="synthese":
                    fmt="mp3"; task={"id":"narration","format":fmt,"synthese":{"texte":a["texte"],"moteur":a["moteur"]}}
                    archive=lots.preparer(id,{},[task],DEMANDES); rec=lots.ouvrir(archive,RESULT)
                    if rec.get("code")!=0: raise ValueError("Moteur vocal ou référence indisponible.")
                    for f in (RESULT/id).glob("*.mp3"): add_media(p,f,f.name,"résultat")
                elif k=="drive":
                    m,path=media_path(a["media"])
                    if m["project"]!=p or m["kind"]!="résultat" or path.suffix.lower()!=".mp4":
                        raise ValueError("Seuls les montages MP4 sont livrables.")
                    drive_upload(path,m["name"])
                else: raise ValueError("Type de tâche inconnu.")
                status(id,"terminé",100)
                if k=="plateforme" and a.get("archive") is True:
                    print("PrimeBatch verified", a.get("number"), "bytes", metrics[0], "seconds", metrics[1], flush=True)
            except Exception as exc:
                # Avoid recording secrets or signed links in error text.
                msg=str(exc) if isinstance(exc,ValueError) else "Échec technique : "+type(exc).__name__
                status(id,"échec",0,msg[:170] if "http" not in msg.lower() else "Transfert impossible.")
                if k=="plateforme" and a.get("archive") is True:
                    # Emit just the index and a fixed diagnostic category, never links or titles.
                    known=("Accès","Fichier","Vidéo","Téléchargement","Espace","Réseau","Délai","La plateforme","yt-dlp")
                    reason=next((x for x in known if msg.startswith(x)),type(exc).__name__)
                    print("PrimeBatch failed", a.get("number"), reason, flush=True)
        except Exception: stop.wait(1)
relay=drive_batch.Batch(con)
@asynccontextmanager
async def lifespan(app):
    # Retry a local render once after a process interruption. Never repeat a delivery.
    with con() as c:
        c.execute("CREATE TABLE IF NOT EXISTS recovered(id TEXT PRIMARY KEY)")
        for row in c.execute("SELECT id,params FROM jobs WHERE state='en cours' AND kind='montage'").fetchall():
            jid=row["id"]
            fmt=json.loads(row["params"]).get("task",{}).get("format","mp4")
            if fmt not in ("mp4","mp3"): continue
            path=RESULT/(jid+"."+fmt)
            if path.is_file() and c.execute("SELECT 1 FROM media WHERE path=?",(str(path),)).fetchone():
                c.execute("UPDATE jobs SET state='terminé',progress=100,error=NULL WHERE id=?",(jid,))
            elif not path.exists() and c.execute("INSERT OR IGNORE INTO recovered VALUES(?)",(jid,)).rowcount:
                c.execute("UPDATE jobs SET state='en attente',progress=0,error=NULL WHERE id=?",(jid,))
    execute("UPDATE jobs SET state='interrompu',error='Redémarrage du service : relancer la tâche.' WHERE state='en cours'")
    try:
        archives.start_confirmed(con)
    except Exception as exc:
        print("PrimeBatch configuration error", type(exc).__name__, flush=True)
    stop=threading.Event(); thread=threading.Thread(target=worker,args=(stop,),daemon=True); thread.start()
    try:
        relay.init()
        if relay.active():
            threading.Thread(target=relay.expire,args=(stop,),daemon=True).start()
    except Exception as exc:
        print("Drive batch configuration error", type(exc).__name__, flush=True)
    yield
    stop.set()
app=FastAPI(title="À Bâbord Prime",docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
app.include_router(relay.router)
@app.middleware("http")
async def secure(req:Request,call_next):
    if req.url.path=="/health": return await call_next(req)
    key=os.environ.get("PRIME_ACCESS_KEY","")
    if len(key)<16: return HTMLResponse("<h2>À Bâbord Prime est verrouillé.</h2><p>Configure PRIME_ACCESS_KEY dans Railway (16 caractères minimum).</p>",503)
    auth=req.headers.get("authorization",""); valid=False
    try:
        if auth.startswith("Basic "):
            user,pwd=base64.b64decode(auth[6:],validate=True).decode().split(":",1)
            valid=hmac.compare_digest(user,"prime") and hmac.compare_digest(pwd,key)
        elif auth.startswith("Bearer "): valid=hmac.compare_digest(auth[7:],key)
    except Exception: pass
    if not valid: valid=relay.permitted(req)
    if not valid: return JSONResponse({"detail":"Connexion privée requise"},401,headers={"WWW-Authenticate":'Basic realm="A Babord Prime", charset="UTF-8"'})
    # Explicit same-origin protection for browser mutations (API bearer clients can omit Origin).
    origin=req.headers.get("origin")
    if req.method not in ("GET","HEAD","OPTIONS") and origin:
        if urllib.parse.urlsplit(origin).netloc!=req.headers.get("host"): return JSONResponse({"detail":"Origine refusée"},403)
    r=await call_next(req); r.headers["Cache-Control"]="no-store"; r.headers["X-Content-Type-Options"]="nosniff"; r.headers["Referrer-Policy"]="no-referrer"; r.headers["X-Frame-Options"]="DENY"; return r
@app.get("/health")
def health(): return {"status":"ok","version":"0.8","configured":len(os.environ.get("PRIME_ACCESS_KEY",""))>=16}
@app.get("/")
def home(): return FileResponse(BASE/"index.html",media_type="text/html")
@app.get("/api/status")
def capabilities():
    engines={}
    for engine in ("qwen","chatterbox"):
        cache=os.environ.get("PRIME_CACHE_"+engine.upper()) or os.environ.get("PRIME_CACHE_VOIX","")
        ref=Path(os.environ.get("PRIME_VOIX_FREDERICK","/nonexistent"))
        engines[engine]=bool(cache and (Path(cache)/".venv/bin/python").is_file() and ref.is_file() and narration.ORIGINAL)
    try:
        approved=archives.approval()
    except HTTPException:
        approved=""
    return {"drive_batch":relay.state(),"archives_project":archives.project_id(approved), "archives_approved":bool(approved),
            "ffmpeg":bool(shutil.which("ffmpeg")),"yt_dlp":bool(shutil.which("yt-dlp")),
            "midi":instruments.BANQUE.is_file(),"engines":engines,"drive":TOKEN_FILE.is_file(),
            "drive_configured":bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET") and os.environ.get("PRIME_PUBLIC_URL") and DRIVE_FOLDER and EXPECTED_EMAIL),
            "persistent":bool(os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")),"free_mb":shutil.disk_usage(DATA).free//(1024**2)}
@app.get("/api/projects")
def projects(): return rows("SELECT * FROM projects ORDER BY rowid")
@app.post("/api/projects")
async def new_project(req:Request):
    x=await req.json(); name=str(x.get("name","")).strip()[:100]
    if not name: raise HTTPException(400,"Nom requis")
    id=secrets.token_hex(8); execute("INSERT INTO projects(id,name) VALUES(?,?)",(id,name)); return {"id":id}
@app.post("/api/projects/{p}/notes")
async def notes(p:str,req:Request):
    project_ok(p); x=await req.json(); execute("UPDATE projects SET notes=? WHERE id=?",(str(x.get("notes",""))[:30000],p)); return {"ok":True}
@app.get("/api/projects/{p}")
def detail(p:str):
    project_ok(p)
    jobs=rows("SELECT id,kind,state,progress,error,created,params FROM jobs WHERE project=? ORDER BY created DESC",(p,))
    for job in jobs:
        raw = job.pop("params")
        if job["kind"] == "plateforme":
            params=json.loads(raw)
            if params.get("archive") is True:
                job.update(label=params.get("name"), archive=archives.canonical(params["url"]))
    return {"project":rows("SELECT * FROM projects WHERE id=?",(p,))[0],
            "media":rows("SELECT id,name,kind,bytes FROM media WHERE project=? ORDER BY rowid DESC",(p,)),
            "jobs":jobs}

@app.get("/api/archives")
def archive_list():
    return archives.catalogue()

@app.post("/api/projects/{p}/archives")
async def archive_batch(p:str,req:Request):
    project_ok(p)
    if req.headers.get("content-type","").split(";")[0].strip().lower()!="application/json":
        raise HTTPException(415,"Sélection JSON attendue.")
    raw=bytearray()
    async for chunk in req.stream():
        if len(raw)+len(chunk)>65536:
            raise HTTPException(413,"Sélection trop volumineuse.")
        raw.extend(chunk)
    try:
        body=json.loads(raw)
    except (ValueError,RecursionError):
        raise HTTPException(400,"Sélection illisible.") from None
    if isinstance(body,dict) and isinstance(body.get('items'),list):
        items=body['items']
        if any(isinstance(i,dict) and relay.reserved(i.get('url')) for i in items):
            raise HTTPException(409,"Une vidéo est déjà dans Drive ou réservée au transfert. Désélectionne-la.")
    return archives.schedule(con,p,body)

@app.get("/api/media/{id}")
def download(id:str,attachment:bool=False):
    m,path=media_path(id); return FileResponse(path,filename=m["name"],content_disposition_type="attachment" if attachment else "inline")
@app.post("/api/projects/{p}/upload")
async def upload(p:str,file:UploadFile=File(...)):
    project_ok(p); name=Path(file.filename or "média").name[:140]; ext=name.rsplit(".",1)[-1].lower()
    if ext not in EXT: raise HTTPException(400,"Format non accepté")
    id=secrets.token_hex(12); dest=MEDIA/(id+"."+ext)
    try:
        with dest.open("xb") as f:
            n=0
            while b:=await file.read(256*1024):
                n+=len(b)
                if n>MAX: raise HTTPException(413,"100 Mio maximum par fichier")
                f.write(b)
        if ext not in ("mid","midi"): montage._sonder(dest)
        else: instruments._lire(dest)
        return {"id":add_media(p,dest,name,"source")}
    except Exception as e:
        dest.unlink(missing_ok=True)
        if isinstance(e,HTTPException): raise
        raise HTTPException(400,"Média invalide")
@app.post("/api/projects/{p}/lot")
async def upload_lot(p:str,file:UploadFile=File(...)):
    project_ok(p); name=Path(file.filename or "").name
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}\.prime\.zip",name): raise HTTPException(400,"Archive .prime.zip attendue")
    d=DEMANDES/secrets.token_hex(10); d.mkdir(); dest=d/name
    try:
        with dest.open("xb") as f:
            n=0
            while b:=await file.read(256*1024):
                n+=len(b)
                if n>MAX: raise HTTPException(413,"100 Mio maximum")
                f.write(b)
        return enqueue(p,"lot",{"path":str(dest)})
    except Exception: shutil.rmtree(d); raise
@app.post("/api/projects/{p}/jobs")
async def launch(p:str,req:Request):
    project_ok(p); a=await req.json(); k=a.pop("kind",None)
    a.pop("archive",None)
    if k not in ("montage","nettoyage","midi","direct","plateforme","synthese","drive"): raise HTTPException(400,"Tâche inconnue")
    if k in ("direct","plateforme"):
        if not a.get("authorized"): raise HTTPException(400,"Confirme les droits sur ce média (y compris la musique).")
        if a.get("extension")=="mp4" and relay.reserved(a.get("url")):
            raise HTTPException(409,"Vidéo déjà dans Drive ou réservée au transfert.")
        if a.get("extension") not in (telechargements.EXT if k=="direct" else {"mp4","mp3"}): raise HTTPException(400,"Extension invalide")
        if not isinstance(a.get("url"),str) or len(a["url"])>8192: raise HTTPException(400,"Lien invalide")
    if k=="drive":
        m,_=media_path(a.get("media"))
        if m["project"]!=p: raise HTTPException(400,"Média hors projet")
        if m["kind"]!="résultat" or not m["name"].lower().endswith(".mp4"): raise HTTPException(409,"Seuls les montages MP4 sont livrables.")
        if not TOKEN_FILE.exists(): raise HTTPException(409,"Drive non autorisé")
    if k=="synthese":
        engine=a.get("moteur")
        if engine not in ("qwen","chatterbox") or not capabilities()["engines"][engine]: raise HTTPException(409,"Moteur vocal ou référence privée non installé")
        try: narration.valider({"id":"narration","format":"mp3","synthese":{"texte":a["texte"],"moteur":engine}})
        except Exception: raise HTTPException(400,"Texte invalide")
    if k in ("nettoyage","midi") and a.get("source") not in media_for(p): raise HTTPException(400,"Média absent")
    if k=="montage" and not isinstance(a.get("task"),dict): raise HTTPException(400,"Montage absent")
    return enqueue(p,k,a)
@app.post("/api/jobs/{id}/retry")
def retry(id:str):
    job=rows("SELECT * FROM jobs WHERE id=?",(id,))
    if not job or job[0]["state"] not in ("échec","interrompu"): raise HTTPException(409,"Tâche non relançable")
    j=job[0]; params=json.loads(j["params"])
    if j["kind"] in ("direct","plateforme") and params.get("extension")=="mp4" and relay.reserved(params.get("url")):
        raise HTTPException(409,"Vidéo déjà dans Drive ou réservée au transfert.")
    if j["kind"]=="plateforme" and params.get("archive") is True:
        # Retry an already approved video through the same duplicate check.
        row={"group":params.get("group","Archives"),"name":params.get("title","Vidéo"),"url":params["url"]}
        return archives.schedule(con,j["project"],{"authorized":params.get("authorized"),"items":[row]})
    return enqueue(j["project"],j["kind"],params)
@app.get("/api/drive/check")
def check_drive():
    if not capabilities()["drive_configured"]:
        raise HTTPException(409,"Configuration OAuth Google incomplète sur Railway.")
    try: drive_destination(get_token())
    except Exception: raise HTTPException(409,"Vérifie le compte, l’autorisation Google et le dossier privé Résultats.")
    return {"ok":True}

@app.get("/api/drive/start")
def drive_start():
    if not capabilities()["drive_configured"]: raise HTTPException(409,"Identifiants OAuth Google à configurer dans Railway")
    state=secrets.token_urlsafe(32)
    url="https://accounts.google.com/o/oauth2/v2/auth?"+urllib.parse.urlencode({"client_id":os.environ["GOOGLE_CLIENT_ID"],"redirect_uri":os.environ["PRIME_PUBLIC_URL"].rstrip("/")+"/api/drive/callback","response_type":"code","scope":"https://www.googleapis.com/auth/drive","access_type":"offline","prompt":"consent","state":state,"login_hint":EXPECTED_EMAIL})
    r=RedirectResponse(url); r.set_cookie("prime_oauth_state",state,max_age=600,secure=True,httponly=True,samesite="lax"); return r
@app.get("/api/drive/callback")
def drive_callback(req:Request,code:str="",state:str=""):
    if not state or not hmac.compare_digest(state,req.cookies.get("prime_oauth_state","")): raise HTTPException(400,"Autorisation invalide")
    try:
        token=oauth_token({"grant_type":"authorization_code","code":code,"redirect_uri":os.environ["PRIME_PUBLIC_URL"].rstrip("/")+"/api/drive/callback"})
        drive_destination(token["access_token"])
        if not token.get("refresh_token"): raise ValueError("Autorisation persistante absente")
        token["expires"]=time.time()+token.get("expires_in",3600); write_token(token)
    except Exception: raise HTTPException(400,"Autorisation Drive non validée (compte ou dossier privé).")
    r=RedirectResponse("/"); r.delete_cookie("prime_oauth_state"); return r
