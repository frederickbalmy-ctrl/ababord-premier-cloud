"""Private archive selection. No network activity when displaying the catalogue."""
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException

LIMIT = 25
MIB = 1024 ** 2
RESERVE = 32 * MIB


def canonical(value):
    """Only public single-video URL shapes. Drop tracking, timestamps and playlist parameters."""
    if not isinstance(value, str) or len(value) > 2048 or not value.isascii() or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or parsed.port not in (443, None) or parsed.username is not None:
        raise ValueError
    host = parsed.hostname
    path = parsed.path.rstrip('/')
    if host in ('www.youtube.com', 'm.youtube.com', 'youtube.com', 'youtu.be'):
        if host == 'youtu.be':
            key = path[1:]
        elif path == '/watch':
            ids = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=40).get('v', [])
            key = ids[0] if len(ids) == 1 else ''
        else:
            key = re.sub(r'^/(shorts|embed|live)/', '', path)
        if re.fullmatch(r'[A-Za-z0-9_-]{11}', key):
            return 'https://www.youtube.com/watch?v=' + key
    elif host in ('www.dailymotion.com', 'dailymotion.com', 'dai.ly'):
        prefix = '/' if host == 'dai.ly' else '/video/'
        key = path[len(prefix):].split('_', 1)[0]
        if path.startswith(prefix) and re.fullmatch('[a-zA-Z0-9]{5,16}', key):
            return 'https://www.dailymotion.com/video/' + key
    raise ValueError


def normalize(items):
    if not isinstance(items, list) or not 1 <= len(items) <= LIMIT:
        raise ValueError
    clean = []
    for item in items:
        if not isinstance(item, dict) or set(item) != {'name','group','url'}:
            raise ValueError
        out = {'url': canonical(item['url'])}
        for field, top in (('group', 60), ('name', 90)):
            label = item[field]
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= top or not label.isprintable():
                raise ValueError
            out[field] = label.strip()
        clean.append(out)
    return clean


def catalogue():
    raw = os.environ.get('PRIME_ARCHIVES_JSON', '').strip()
    if not raw:
        return []
    try:
        return normalize(json.loads(raw))
    except (ValueError, RecursionError):
        raise HTTPException(503, 'Sélection privée mal configurée.') from None


def approval():
    """Only the exact list approved by the owner may run unattended."""
    token = os.environ.get('PRIME_ARCHIVES_APPROVED_SHA256', '')
    if not re.fullmatch('[0-9a-f]{64}', token):
        return ''
    data = json.dumps(catalogue(), ensure_ascii=True, sort_keys=True, separators=(',', ':'))
    return token if secrets.compare_digest(hashlib.sha256(data.encode()).hexdigest(), token) else ''


def project_id(key):
    return 'archives-' + key[:16] if key else None


def start_confirmed(connect):
    # Deployment config only. Neither GET nor changes to the list initiate downloads.
    if len(os.environ.get('PRIME_ACCESS_KEY','')) < 16:
        return
    key = approval()
    if not key:
        return
    items = catalogue()
    if not items:
        return
    result = schedule(connect, project_id(key), {'authorized': True, 'items': items}, receipt=key)
    print('PrimeBatch ready', 'added', result['added'], 'skipped', result['skipped'], flush=True)
    if not result['added'] and os.environ.get('PRIME_ARCHIVES_COMPACT_ONCE') == key:
        restore_compact(connect, key, items)


def restore_compact(connect, key, items):
    """One explicit, receipt-bound pass for technical failures only."""
    project = project_id(key)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        marker = db.execute('INSERT OR IGNORE INTO archive_batches VALUES(?,?)', ('compact-'+key, time.time()))
        if not marker.rowcount:
            return
        stored = [Path(p).stat().st_size for p, n in db.execute(
            "SELECT path,bytes FROM media WHERE project=? AND kind='source'", (project,))
            if Path(p).is_file() and Path(p).stat().st_size == n]
        print('PrimeBatch stored', len(stored), 'bytes', sum(stored), flush=True)
        seen = set()
        retry = []
        for jid, state, params, error in db.execute(
                "SELECT id,state,params,error FROM jobs WHERE project=? AND kind='plateforme' ORDER BY created DESC",
                (project,)):
            a = json.loads(params)
            url = a.get('url')
            if a.get('extension') != 'mp4' or url in seen:
                continue
            seen.add(url)
            if (state != 'échec' or a.get('authorized') is not True or a.get('archive') is not True
                    or a.get('compact') or not (error or '').startswith(
                    ('Fichier vide ou trop volumineux', 'Téléchargement impossible.', 'Vidéo trop volumineuse',
                     'Réseau indisponible', 'Délai de téléchargement'))):
                continue
            if not any(item['url']==url for item in items):
                continue
            a['compact'] = True
            retry.append((json.dumps(a, ensure_ascii=False), jid))
        for payload, jid in reversed(retry):
            db.execute("UPDATE jobs SET params=?,state='en attente',error=NULL,progress=0 WHERE id=? AND state='échec'",
                       (payload, jid))
        print('PrimeBatch compact', len(retry), flush=True)


def schedule(connect, project, body, *, receipt=None):
    if not isinstance(body, dict) or body.get('authorized') is not True:
        raise HTTPException(400, 'Confirme les droits sur les images et le son des vidéos choisies.')
    try:
        items = normalize(body.get('items'))
    except ValueError:
        raise HTTPException(400, 'Sélection invalide. Choisis de 1 à 25 vidéos YouTube ou Dailymotion.') from None
    allowed = catalogue()
    if any(item not in allowed for item in items):
        raise HTTPException(400, 'La liste a changé. Recharge les archives et vérifie ta sélection.')
    added = 0
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if receipt:
            db.execute('CREATE TABLE IF NOT EXISTS archive_batches (approval TEXT PRIMARY KEY, created REAL NOT NULL)')
            row = db.execute('INSERT OR IGNORE INTO archive_batches VALUES(?,?)', (receipt, time.time()))
            if row.rowcount != 1:
                return {'added': 0, 'skipped': len(items)}
            name = 'Archives vidéo · ' + str(len({item['group'] for item in items})) + ' dossiers'
            db.execute('INSERT INTO projects(id,name) VALUES(?,?)', (project, name))
        existing = set()
        for row in db.execute("""SELECT params FROM jobs WHERE project=? AND kind='plateforme'
                AND state IN ('terminé','en attente','en cours')""", (project,)):
            params = json.loads(row[0])
            if params.get('extension') == 'mp4':
                try:
                    existing.add(canonical(params.get('url')))
                except ValueError:
                    pass
        # Alternate groups so a large source from one dossier does not delay the rest.
        by_group = {}
        for item in items:
            by_group.setdefault(item['group'], []).append(item)
        ordered = [group[n] for n in range(max(map(len, by_group.values())))
                   for group in by_group.values() if n < len(group)]
        for item in ordered:
            if item['url'] in existing:
                continue
            existing.add(item['url'])
            title = item['group'] + ' — ' + item['name']
            args = dict(number=allowed.index(item)+1, name=title, group=item['group'], title=item['name'], url=item['url'], extension='mp4', authorized=True, archive=True)
            db.execute("INSERT INTO jobs(id,project,kind,params,state,created) VALUES(?,?,?,?,?,?)",
                       (secrets.token_hex(10), project, 'plateforme', json.dumps(args, ensure_ascii=False),
                        'en attente', time.time()))
            added += 1
    return {'added': added, 'skipped': len(items)-added}


def failure(log):
    # Never include upstream log lines, signed media URLs or secrets in a receipt.
    text = log.lower()
    if b'no space left' in text:
        return 'Espace temporaire insuffisant.'
    if b'timed out' in text or b'network is unreachable' in text or b'name resolution' in text:
        return 'Réseau indisponible sur le serveur.'
    if b'file is larger' in text or b'max-filesize' in text or b'maximum file size' in text:
        return 'Vidéo trop volumineuse pour la limite de stockage.'
    if any(v in text for v in (b'sign in', b'http error 403', b'http error 429', b'login required')):
        return 'Accès refusé par la plateforme. Utilise un fichier source autorisé.'
    if b'available' in text or b'removed' in text:
        return 'Vidéo ou format MP4 indisponible sur la plateforme.'
    if b'javascript' in text or b'challenge' in text:
        return 'La plateforme ne permet pas de lire ce flux sur le serveur.'
    return 'Téléchargement impossible. Vérifie la source et sa disponibilité.'


def transfer(args, dest, probe):
    """Store only a validated MP4. Keep separate audio/video and partial files off the volume."""
    if args.get('authorized') is not True:
        raise ValueError('Confirmation des droits absente.')
    url = canonical(args['url'])
    if not shutil.which('yt-dlp'):
        raise ValueError('yt-dlp absent.')
    # Drive media transits an isolated temp folder, never the persistent volume.
    relay = args.get('drive_format') is True and dest.parent.parent == Path('/tmp') and dest.parent.name.startswith('prime-drive-')
    free = shutil.disk_usage(dest.parent).free - RESERVE
    budget = min(320 * MIB, free // 3) if relay else min(100 * MIB, free)
    if budget < MIB:
        raise ValueError('Espace libre insuffisant. Les fichiers existants sont conservés.')
    with tempfile.TemporaryDirectory(prefix='prime-media-') as tmp:
        path = Path(tmp) / 'video.mp4'
        cmd = ['yt-dlp','--ignore-config','--no-cache-dir','--no-playlist','--no-progress',
               '--socket-timeout','20','--retries','1','--abort-on-unavailable-fragments',
               '--max-filesize',str(budget),'-o',str(path.with_suffix('.%(ext)s')),
               '-f','bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]',
               '--merge-output-format','mp4','--',url]
        if relay:
            # Prefer a complete, already muxed MP4. Otherwise select ordinary
            # video/audio tracks whose expected total fits the temp allowance.
            v = 'bv[height>=240][height<=720][ext=mp4]'
            a = 'ba[ext=m4a]'
            muxed = 'b[height>=240][height<=720][ext=mp4]'
            cmd[cmd.index('-f')+1] = '/'.join([
                f'{muxed}[filesize<={budget}]',
                f'{v}[filesize<={int(budget*.76)}]+{a}[filesize<={int(budget*.23)}]',
                f'{muxed}[filesize_approx<={budget}]',
                f'{v}[filesize_approx<={int(budget*.76)}]+{a}[filesize_approx<={int(budget*.23)}]',
                muxed, f'{v}+{a}'
            ])
            cmd[1:1] = ['--print','after_move:%(duration)s']
        elif args.get('compact'):
            # Ask for an entire smaller MP4. Preserve duration and a separate audio track if needed.
            # Known stream sizes are preferred, with the hard final file ceiling still enforced.
            video_max, audio_max = int(budget * .73), int(budget * .24)
            v = 'bv[height>=240][height<=480][ext=mp4]'
            a = 'ba[ext=m4a]'
            muxed = 'b[height>=240][height<=480][ext=mp4]'
            cmd[cmd.index('-f')+1] = '/'.join([
                f'{v}[filesize<={video_max}]+{a}[filesize<={audio_max}]',
                f'{muxed}[filesize<={budget}]',
                f'{v}[filesize_approx<={video_max}]+{a}[filesize_approx<={audio_max}]',
                f'{muxed}[filesize_approx<={budget}]',
                f'{v}+{a}', muxed
            ])
            cmd[1:1] = ['--format-sort-force', '-S', '+size,res:480', '--print', 'after_move:%(duration)s']
        env = {k: os.environ[k] for k in ('PATH','LANG','LC_ALL','SSL_CERT_FILE','SSL_CERT_DIR') if k in os.environ}
        env.update(HOME=tmp, DENO_DIR=str(Path(tmp)/'deno'))
        try:
            proc = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=600)
        except subprocess.TimeoutExpired:
            raise ValueError('Délai de téléchargement dépassé.') from None
        if not path.is_file() and proc.returncode == 0:
            raise ValueError('Fichier vide ou trop volumineux pour la limite disponible.')
        if proc.returncode or not path.is_file():
            raise ValueError(failure(proc.stderr))
        size = path.stat().st_size
        if not 0 < size <= budget:
            raise ValueError('Fichier vide ou trop volumineux pour la limite disponible.')
        video, audio, duration = probe(path)
        if not video or not audio or not duration:
            raise ValueError('Vidéo ou piste audio manquante.')
        if relay or args.get('compact'):
            reported = proc.stdout.strip().splitlines()
            if reported and re.fullmatch(rb'[0-9]+(?:[.][0-9]+)?', reported[-1]):
                expected = float(reported[-1])
                if expected > 0 and abs(expected-duration) > max(3, expected*.005):
                    raise ValueError('Vidéo incomplète. Aucun extrait coupé ne sera ajouté.')
        if shutil.disk_usage(dest.parent).free < size + RESERVE:
            raise ValueError('Espace libre insuffisant. Les fichiers existants sont conservés.')
        with dest.open('xb') as dst:
            try:
                with path.open('rb') as src:
                    shutil.copyfileobj(src, dst, length=MIB)
                dst.flush()
                os.fsync(dst.fileno())
            except Exception:
                dest.unlink(missing_ok=True)
                raise
        return size, round(duration, 2)
