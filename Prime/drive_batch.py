"""One private source per Drive item. Only receipts persist, never the media.

A short-lived, digest-bound relay can request a subset of a pre-authorised
manifest. It cannot change the manifest, browse Prime or obtain Google tokens.
The authorised Drive client checks folder, filename, size and digest before
acknowledging each upload. Keep unacknowledged files in a bounded temp spool.
"""
import hashlib
import hmac
import json
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

import archives
import montage

PREFIX = '/api/drive-batch'
IDENT = re.compile(r'[A-Za-z0-9_-]{10,160}')
DIGEST = re.compile(r'[a-f0-9]{64}')
MAX_PENDING = 3
CODES = ('Accès refusé', 'Fichier vide', 'Vidéo', 'Téléchargement impossible',
         'Espace', 'Réseau', 'Délai', 'La plateforme', 'yt-dlp')


def approved():
    raw = os.getenv('PRIME_DRIVE_BATCH', '')
    seal = os.getenv('PRIME_DRIVE_BATCH_APPROVED_SHA256', '')
    if not raw or not hmac.compare_digest(hashlib.sha256(raw.encode()).hexdigest(), seal):
        return None
    data = json.loads(raw)
    if not (IDENT.fullmatch(data['folder']) and DIGEST.fullmatch(data['client'])
            and isinstance(data['until'], int) and 1 <= len(data['items']) <= 80):
        raise ValueError
    names, urls = set(), set()
    for item in data['items']:
        name = item['name']
        url = archives.canonical(item['url'])
        if (not re.fullmatch('[a-zA-Z0-9_-]{1,60}', name) or url != item['url']
                or name.casefold() in names or url in urls):
            raise ValueError
        names.add(name.casefold())
        urls.add(url)
    # An interrupted client may already have verified an upload in Drive.
    # Accept only receipts bound to the exact approved manifest, never via
    # a request parameter. No network or storage access is granted by a receipt.
    recovered = data.get('recovered', {})
    if not isinstance(recovered, dict) or not set(recovered).issubset({i['name'] for i in data['items']}):
        raise ValueError
    seen_files, seen_hashes = set(), set()
    for entry in recovered.values():
        if (not IDENT.fullmatch(entry['file']) or not DIGEST.fullmatch(entry['sha256'])
                or entry['file'] in seen_files or entry['sha256'] in seen_hashes
                or type(entry['bytes']) is not int or not 0 < entry['bytes'] <= 320*archives.MIB
                or type(entry['seconds']) not in (float, int) or not math.isfinite(entry['seconds'])
                or entry['seconds'] <= 0):
            raise ValueError
        seen_files.add(entry['file'])
        seen_hashes.add(entry['sha256'])
    return data


def ref(url):
    return hashlib.sha256(url.encode()).hexdigest()


class Batch:
    def __init__(self, connect):
        self.connect = connect
        self.lock = threading.RLock()
        self.router = APIRouter(prefix=PREFIX)
        self.router.add_api_route('/state', self.state, methods=['GET'])
        self.router.add_api_route('/prepare', self.prepare, methods=['POST'])
        self.router.add_api_route('/media/{name}', self.media, methods=['GET'])
        self.router.add_api_route('/ack', self.ack, methods=['POST'])
        self.router.add_api_route('/close', self.close, methods=['POST'])
        self.config = None
        self.closed = True
        self.running = False
        self.pending = {}
        self.items = {}
        self.urls = {}

    def init(self):
        conf = approved()
        if not conf or len(os.getenv('PRIME_ACCESS_KEY', '')) < 16:
            return
        with self.lock, self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS drive_sources (
                ref TEXT PRIMARY KEY, folder TEXT NOT NULL, name TEXT NOT NULL,
                file TEXT NOT NULL UNIQUE, sha TEXT NOT NULL UNIQUE,
                size INTEGER NOT NULL, seconds REAL NOT NULL, UNIQUE(folder,name))''')
            db.execute('CREATE TABLE IF NOT EXISTS closed_relays (client TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS drive_failures (
                client TEXT NOT NULL, ref TEXT NOT NULL, reason TEXT NOT NULL, PRIMARY KEY(client,ref))''')
            self.closed = bool(db.execute('SELECT 1 FROM closed_relays WHERE client=?',
                                          (conf['client'],)).fetchone())
            self.urls = {i['name']: i['url'] for i in conf['items']}
            self.items = {n: dict(name=n, state='en attente') for n in self.urls}
            for name, url in self.urls.items():
                if self.existing(db, name, url, conf['folder']):
                    continue
                receipt = conf.get('recovered', {}).get(name)
                if receipt:
                    saved = db.execute('INSERT OR IGNORE INTO drive_sources VALUES (?,?,?,?,?,?,?)',
                        (ref(url), conf['folder'], name, receipt['file'], receipt['sha256'],
                         receipt['bytes'], receipt['seconds']))
                    if not saved.rowcount or not self.existing(db, name, url, conf['folder']):
                        self.items[name].update(state='échec', error='Reçu incompatible. Vérifier Drive.')
                    continue
                failed = db.execute('SELECT reason FROM drive_failures WHERE client=? AND ref=?',
                                    (conf['client'], ref(url))).fetchone()
                if failed:
                    self.items[name].update(state='échec', error=failed['reason'])
            self.config = conf

    def existing(self, db, name, url, folder):
        item = self.items[name]
        r = db.execute('SELECT * FROM drive_sources WHERE ref=? OR (folder=? AND name=?)',
                       (ref(url), folder, name)).fetchone()
        if r:
            if r['ref'] == ref(url) and r['folder'] == folder and r['name'] == name:
                item.update(state='terminé', file=r['file'], sha256=r['sha'],
                            bytes=r['size'], seconds=r['seconds'])
            else:
                item.update(state='échec', error='Référence déjà enregistrée. Vérifier Drive.')
            return True
        for row in db.execute("""SELECT params FROM jobs WHERE kind='plateforme'
                              AND state IN ('terminé','en attente','en cours')"""):
            args = json.loads(row['params'])
            if args.get('extension') == 'mp4':
                try:
                    if archives.canonical(args.get('url')) == url:
                        item.update(state='déjà dans Prime')
                        return True
                except ValueError:
                    pass
        return False

    def active(self):
        return bool(self.config and not self.closed and time.time() < self.config['until'])

    def reserved(self, url):
        if not self.config:
            return False
        try:
            canonical = archives.canonical(url)
        except ValueError:
            return False
        if self.active() and canonical in self.urls.values():
            return True
        with self.connect() as db:
            return bool(db.execute('SELECT 1 FROM drive_sources WHERE ref=?', (ref(canonical),)).fetchone())

    def permitted(self, req):
        if not self.active() or req.headers.get('origin') or req.method not in ('GET','POST'):
            return False
        expected = {('GET','state'), ('POST','prepare'), ('POST','ack'), ('POST','close')}
        path = req.url.path
        if not path.startswith(PREFIX + '/'):
            return False
        suffix = path[len(PREFIX)+1:]
        if (req.method, suffix) not in expected and not (
                req.method == 'GET' and suffix.startswith('media/') and suffix[6:] in self.urls):
            return False
        auth = req.headers.get('authorization', '')
        if not auth.startswith('Bearer ') or len(auth) < 39 or len(auth) > 160:
            return False
        return hmac.compare_digest(ref(auth[7:]), self.config['client'])

    def state(self):
        with self.lock:
            if not self.config:
                return None
            return dict(active=self.active(), folder=self.config['folder'],
                        items=[dict(item) for item in self.items.values()])

    async def body(self, req):
        data = bytearray()
        async for part in req.stream():
            if len(data)+len(part) > 1024:
                raise HTTPException(413)
            data.extend(part)
        try:
            obj = json.loads(data)
            if isinstance(obj, dict) and isinstance(obj.get('name'), str) and obj['name'] in self.urls:
                return obj
        except (ValueError, RecursionError):
            pass
        raise HTTPException(400)

    async def prepare(self, req: Request):
        data = await self.body(req)
        name = data['name']
        with self.lock:
            if not self.active() or self.running or len(self.pending) >= MAX_PENDING:
                raise HTTPException(409)
            item = self.items[name]
            if item['state'] != 'en attente':
                raise HTTPException(409)
            with self.connect() as db:
                if self.existing(db, name, self.urls[name], self.config['folder']):
                    return {'ok': True}
            self.running = True
            item.update(state='en cours')
            threading.Thread(target=self.process, args=(name,), daemon=True).start()
            return {'ok': True}

    def process(self, name):
        tmp = None
        try:
            tmp = tempfile.TemporaryDirectory(prefix='prime-drive-', dir='/tmp')
            path = Path(tmp.name) / 'source.mp4'
            args = dict(url=self.urls[name], authorized=True, drive_format=True)
            size, duration = archives.transfer(args, path, montage._sonder)
            with path.open('rb') as stream:
                sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            with self.lock, self.connect() as db:
                if not self.active():
                    raise ValueError
                if db.execute('SELECT 1 FROM drive_sources WHERE sha=?', (sha,)).fetchone() or any(
                        self.items[key].get('sha256') == sha for key in self.pending):
                    self.items[name].update(state='échec', error='Contenu identique détecté. Vérifier Drive.')
                    return
                self.items[name].update(state='à vérifier', bytes=size, seconds=duration, sha256=sha)
                self.pending[name] = (tmp, path)
                tmp = None
        except Exception as exc:
            with self.lock:
                reason = next((s for s in CODES if str(exc).startswith(s)), None)
                msg = str(exc) if reason and isinstance(exc, ValueError) and 'http' not in str(exc).lower() else 'Préparation impossible.'
                self.items[name].update(state='échec', error=msg[:150])
                with self.connect() as db:
                    db.execute('INSERT OR IGNORE INTO drive_failures VALUES (?,?,?)',
                               (self.config['client'], ref(self.urls[name]), msg[:150]))
        finally:
            if tmp:
                tmp.cleanup()
            with self.lock:
                self.running = False

    def media(self, name: str):
        with self.lock:
            if name not in self.pending or not self.active():
                raise HTTPException(404)
            return FileResponse(self.pending[name][1], media_type='video/mp4')

    async def ack(self, req: Request):
        data = await self.body(req)
        name = data['name']
        with self.lock:
            item = self.items[name]
            if (not self.active() or not isinstance(data.get('file'), str)
                    or not IDENT.fullmatch(data['file']) or not item.get('sha256')
                    or data.get('sha256') != item['sha256'] or data.get('bytes') != item['bytes']):
                raise HTTPException(409)
            if item.get('file') == data['file']:
                return {'ok': True}
            if name not in self.pending:
                raise HTTPException(409)
            with self.connect() as db:
                inserted = db.execute('INSERT OR IGNORE INTO drive_sources VALUES (?,?,?,?,?,?,?)',
                    (ref(self.urls[name]), self.config['folder'], name, data['file'],
                     item['sha256'], item['bytes'], item['seconds']))
                if inserted.rowcount != 1:
                    raise HTTPException(409)
            item.update(state='terminé', file=data['file'])
            self.pending.pop(name)[0].cleanup()
            return {'ok': True}

    def close(self):
        with self.lock, self.connect() as db:
            if not self.config or self.running or self.pending:
                raise HTTPException(409)
            db.execute('INSERT OR IGNORE INTO closed_relays VALUES (?)', (self.config['client'],))
            self.closed = True
            return {'ok': True}

    def expire(self, stop):
        while not stop.wait(30):
            with self.lock:
                if self.active():
                    continue
                while self.pending:
                    name, (tmp, _) = self.pending.popitem()
                    tmp.cleanup()
                    self.items[name].update(state='échec', error='Transfert expiré.')
                return
