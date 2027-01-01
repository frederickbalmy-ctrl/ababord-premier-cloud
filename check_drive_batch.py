"""Local integration test of an approved relay with synthetic media and Drive receipts."""
import json
import os
import secrets
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

def run():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        key = secrets.token_urlsafe(36)
        owner = secrets.token_urlsafe(32)
        os.environ.update(PRIME_DATA=tmp, PRIME_ACCESS_KEY=owner,
                          PRIME_PROJECTS_JSON='[["test","Test"]]',
                          PRIME_ARCHIVES_JSON='', PRIME_ARCHIVES_APPROVED_SHA256='')
        import app
        import drive_batch
        manifest = dict(folder='TestFolder0001', client=drive_batch.ref(key), until=int(time.time())+600,
                        items=[dict(name='Clip'+str(i),url='https://www.youtube.com/watch?v=TEST000000'+str(i))
                               for i in range(4)],
                        recovered={'Clip3':dict(file='DriveID0000003',sha256='f'*64,bytes=1000,seconds=1.5)})
        raw = json.dumps(manifest)
        os.environ.update(PRIME_DRIVE_BATCH=raw, PRIME_DRIVE_BATCH_APPROVED_SHA256='0'*64)
        assert not drive_batch.approved()
        os.environ['PRIME_DRIVE_BATCH_APPROVED_SHA256'] = drive_batch.ref(raw)
        j = app.enqueue('test','plateforme',dict(extension='mp4', url=manifest['items'][1]['url']))['id']
        app.status(j, 'terminé', 100)
        prefix = drive_batch.PREFIX
        sample = root / 'sample.mp4'
        subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','color=red:s=160x90:r=15',
                        '-f','lavfi','-i','sine=frequency=440','-t','1','-c:v','libx264','-c:a','aac',
                        str(sample)],check=True)
        def synthetic(args, path, probe):
            assert not path.is_relative_to(root)
            if args['url'].endswith('2'):
                raise ValueError('Accès refusé par la plateforme.')
            path.write_bytes(sample.read_bytes())
            assert probe(path)[1]
            return path.stat().st_size, 1
        with TestClient(app.app) as client, patch.object(app.archives,'transfer',synthetic):
            assert client.get(prefix+'/state').status_code==401
            client.headers['Authorization']='Bearer '+key
            assert client.get('/api/status').status_code==401
            assert client.get('/api/projects').status_code==401
            assert client.post(prefix+'/prepare',json={'name':'x'}).status_code==400
            assert client.post(prefix+'/prepare',json={'name':'Clip0'}, headers={'Origin':'https://example.invalid'}).status_code==401
            state=client.get(prefix+'/state').json()['items']
            assert state[1]['state']=='déjà dans Prime'
            assert state[3]['state']=='terminé' and state[3]['file']=='DriveID0000003'
            assert client.post(prefix+'/prepare',json={'name':'Clip3'}).status_code==409
            assert client.post(prefix+'/prepare',json={'name':'Clip1'}).status_code==409
            def prepare(index):
                assert client.post(prefix+'/prepare',json={'name':'Clip'+str(index)}).is_success
                for _ in range(100):
                    row=client.get(prefix+'/state').json()['items'][index]
                    if row['state']!='en cours':
                        return row
                    time.sleep(.05)
                raise AssertionError('timeout')
            row=prepare(0)
            assert row['state']=='à vérifier', row
            assert client.get(prefix+'/media/Clip0').content==sample.read_bytes()
            assert client.post(prefix+'/close').status_code==409
            ack=dict(name='Clip0', file='DriveID0000001', sha256=row['sha256'], bytes=row['bytes'])
            assert client.post(prefix+'/ack',json=dict(ack,bytes=1)).status_code==409
            assert client.post(prefix+'/ack',json=ack).is_success
            assert client.post(prefix+'/ack',json=ack).is_success
            assert client.get(prefix+'/media/Clip0').status_code==404
            assert client.post(prefix+'/prepare',json=dict(name='Clip0')).status_code==409
            assert prepare(2)['state']=='échec'
            assert client.post(prefix+'/close').is_success
            assert client.get(prefix+'/state').status_code==401
            assert not list(app.MEDIA.iterdir())
            again=drive_batch.Batch(app.con)
            again.init()
            assert again.state()['items'][2]['state']=='échec'
            assert not again.active()
            assert again.reserved(manifest['items'][0]['url'])
            assert not again.reserved(manifest['items'][2]['url'])
            assert again.state()['items'][0]['file']==ack['file']
            assert 'youtube' not in json.dumps(again.state())
            assert app.capabilities()['drive_batch']['active'] is False
        print('Drive relay OK')

if __name__ == '__main__':
    run()
