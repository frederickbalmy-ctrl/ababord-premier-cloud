import os,tempfile,subprocess,time,base64,json
from pathlib import Path
from fastapi.testclient import TestClient
with tempfile.TemporaryDirectory() as t:
    os.environ["PRIME_DATA"]=t+"/data"
    os.environ["PRIME_ACCESS_KEY"]="test-prime-access-key-123"
    import app
    h={"Authorization":"Bearer "+os.environ["PRIME_ACCESS_KEY"]}
    p=Path(t)/"test.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x90:r=15","-f","lavfi","-i","aevalsrc=0:s=48000","-t","2","-c:v","libx264","-c:a","aac",str(p)],check=True)
    with TestClient(app.app) as c:
        assert c.get("/health").json()["status"]=="ok"
        assert c.get("/api/projects").status_code==401
        assert c.get("/",headers=h).status_code==200
        assert c.get("/api/projects",headers=h).status_code==200
        project=c.post("/api/projects",json={"name":"Test réel"},headers=h).json()["id"]
        path=f"/api/projects/{project}"
        assert c.post(path+"/notes",json={"notes":"Note conservée"},headers=h).status_code==200
        with p.open("rb") as f: r=c.post(path+"/upload",files={"file":("test.mp4",f,"video/mp4")},headers=h)
        assert r.status_code==200,r.text
        id=r.json()["id"]
        assert c.get("/api/media/"+id,headers=h).content==p.read_bytes()
        assert c.post(path+"/jobs",json={"kind":"direct","url":"https://example.com/audio.mp3","extension":"mp3"},headers=h).status_code==400
        assert c.post(path+"/jobs",json={"kind":"drive","media":id},headers=h).status_code==409
        r=c.post(path+"/jobs",json={"kind":"montage","task":{"format":"mp4","segments":[{"source":id,"debut":0,"fin":1}]},"name":"Essai"},headers=h); assert r.status_code==200,r.text
        jid=r.json()["id"]
        for _ in range(60):
            info=c.get(path,headers=h).json(); job=next(j for j in info["jobs"] if j["id"]==jid)
            if job["state"] in ("terminé","échec"): break
            time.sleep(.25)
        assert job["state"]=="terminé",job
        result=next(m for m in info["media"] if m["kind"]=="résultat")
        assert c.get("/api/media/"+result["id"],headers=h).status_code==200
        assert info["project"]["notes"]=="Note conservée"
        r=c.post(path+"/jobs",json={"kind":"nettoyage","source":id},headers=h); assert r.status_code==200,r.text
        jid2=r.json()["id"]
        for _ in range(60):
            info=c.get(path,headers=h).json(); job=next(j for j in info["jobs"] if j["id"]==jid2)
            if job["state"] in ("terminé","échec"): break
            time.sleep(.25)
        assert job["state"]=="terminé",job
    with TestClient(app.app) as c:
        info=c.get(path,headers=h).json()
        assert info["project"]["notes"]=="Note conservée" and len(info["media"])==3
    print("OK : authentification, projet, note persistante, import, lecture, rendu MP4 réel, nettoyage MP3 réel, contrôle droits et Drive, redémarrage.")
