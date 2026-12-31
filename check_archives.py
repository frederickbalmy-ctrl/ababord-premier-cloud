"""Offline batch regression test. Uses synthetic media and URLs in an isolated database."""
import asyncio
import contextlib
import hashlib
import io
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException


async def run():
    with tempfile.TemporaryDirectory() as tmp:
        rows = [dict(group='Dossier exemple', name='Plan '+str(n),
                     url='https://www.youtube.com/watch?v=TEST000000'+str(n)) for n in range(3)]
        data = json.dumps(rows, ensure_ascii=True, sort_keys=True, separators=(',', ':'))
        os.environ.update(PRIME_DATA=tmp, PRIME_ACCESS_KEY=secrets.token_urlsafe(24),
                          PRIME_ARCHIVES_JSON=data, PRIME_PROJECTS_JSON='[["test","Test"]]',
                          PRIME_ARCHIVES_APPROVED_SHA256='0'*64)
        import app
        import archives

        archives.start_confirmed(app.con)
        assert not app.detail('test')['jobs']
        assert len(app.projects()) == 1
        for bad in (dict(items=rows),dict(authorized='true',items=rows),
                    dict(authorized=True,items=[rows[0],dict(rows[1],url='https://example.invalid/x')])):
            try:
                archives.schedule(app.con,'test',bad)
            except HTTPException as e:
                assert e.status_code==400
            else:
                raise AssertionError('Invalid batch accepted')
        assert not app.detail('test')['jobs']
        assert 'url' not in json.dumps(app.health())
        sample = Path(tmp)/'video.mp4'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=blue:s=160x90:r=15',
                        '-f','lavfi','-i','sine=frequency=440','-t','0.5','-c:v','libx264','-c:a','aac',
                        str(sample)],check=True)
        reference=sample.read_bytes()
        original=subprocess.run
        def fake(cmd,**kwargs):
            if cmd[0] != 'yt-dlp':
                return original(cmd,**kwargs)
            assert not any(k.startswith('PRIME_') for k in kwargs['env'])
            assert '--no-playlist' in cmd
            path=Path(cmd[cmd.index('-o')+1].replace('%(ext)s','mp4'))
            if cmd[-1]==rows[1]['url']:
                path.with_suffix('.part').write_bytes(b'partial')
                return subprocess.CompletedProcess(cmd,1,stderr=b'HTTP Error 403 private-value')
            path.write_bytes(reference)
            return subprocess.CompletedProcess(cmd,0,stderr=b'')
        os.environ['PRIME_ARCHIVES_APPROVED_SHA256']=hashlib.sha256(data.encode()).hexdigest()
        project=archives.project_id(archives.approval())
        output=io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(archives.shutil,'which',return_value='installed'), \
             patch.object(archives.subprocess,'run',side_effect=fake):
            async with app.lifespan(app.app):
                for _ in range(180):
                    jobs=app.detail(project)['jobs']
                    if len(jobs)==3 and all(j['state'] in ('terminé','échec') for j in jobs):
                        break
                    await asyncio.sleep(.1)
            assert [j['state'] for j in reversed(jobs)]==['terminé','échec','terminé'], jobs
            archives.start_confirmed(app.con)
            assert len(app.detail(project)['jobs'])==3
            assert len(app.media_for(project))==2
            assert all(p.read_bytes()==reference for p in app.media_for(project).values())
            assert 'private-value' not in json.dumps(jobs)+output.getvalue()
            assert 'TEST000000' not in output.getvalue()
            assert archives.schedule(app.con, project, dict(authorized=True,items=rows))==dict(added=1,skipped=2)
            assert archives.schedule(app.con, project, dict(authorized=True,items=rows))==dict(added=0,skipped=3)
        print('Prime archive checks OK')

if __name__=='__main__':
    asyncio.run(run())
