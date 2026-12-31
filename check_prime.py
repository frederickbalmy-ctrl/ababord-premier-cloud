"""Offline smoke test on temporary files, with no external requests."""
import asyncio, hashlib, os, subprocess, tempfile
from pathlib import Path
from unittest.mock import patch

async def run():
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(PRIME_DATA=tmp, PRIME_PROJECTS_JSON='[["test","Test"]]',
                          PRIME_DRIVE_EMAIL="test@example.invalid", PRIME_DRIVE_FOLDER="root")
        os.environ.pop("PRIME_ARCHIVES_APPROVED_SHA256", None)
        import app
        src=Path(tmp)/"source.mp4"
        subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=s=160x90:r=15",
                        "-f","lavfi","-i","sine=frequency=440","-t","1","-c:v","libx264","-c:a","aac",str(src)],check=True)
        media=app.add_media("test",src,"source.mp4","source")
        job=app.enqueue("test","montage",{"task":{"segments":[{"source":media,"fin":0.5},{"source":media,"fin":0.5}],"format":"mp4","voix":[{"source":media,"a":0.1}]}})["id"]
        app.status(job,"en cours",10)
        transfer=app.enqueue("test","drive",{"media":media})["id"]
        app.status(transfer,"en cours",1)
        async with app.lifespan(app.app):
            for _ in range(150):
                states={j["id"]:j["state"] for j in app.detail("test")["jobs"]}
                if states[job]=="terminé": break
                await asyncio.sleep(.2)
            assert states[job]=="terminé" and states[transfer]=="interrompu",states
            assert len(app.media_for("test"))==2
        dest=app.RESULT/(job+".mp4")
        subprocess.run(["ffmpeg","-v","error","-xerror","-i",str(dest),"-f","null","-"],check=True)
        account={"user":{"emailAddress":app.EXPECTED_EMAIL}}
        folder=dict(id="root",name="À Bâbord Prime",mimeType="application/vnd.google-apps.folder",shared=False,ownedByMe=True)
        child=dict(folder,id="results",name="Résultats",parents=["root"])
        same=dict(id="copy",parents=["results"],sha256Checksum=hashlib.sha256(dest.read_bytes()).hexdigest(),
                  size=str(dest.stat().st_size),shared=False,ownedByMe=True)
        with patch.object(app,"get_token",return_value="fake"),patch.object(app,"drive_json",
            side_effect=[account,folder,{"files":[child]},{"files":[same]}]):
            assert app.drive_upload(dest,"export.mp4")==same
        for replies in [[{"user":{"emailAddress":"wrong"}}],[account,dict(folder,shared=True)],
                        [account,folder,{"files":[dict(child,shared=True)]}]]:
            with patch.object(app,"drive_json",side_effect=replies):
                try: app.drive_destination("fake")
                except ValueError: pass
                else: raise AssertionError("Destination non vérifiée")
        print("Prime 0.8 - offline render, recovery and Drive safeguards OK")

asyncio.run(run())
