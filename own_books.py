import base64
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path


def local_track(url):
    return bool(re.fullmatch(r'own:[0-9a-f]{64}\.(mp3|m4b)', url))


def copy_book(title, files, folder, path_for, open_file):
    tracks = []
    def order(item):
        return [int(s) if i % 2 else s.casefold()
                for i, s in enumerate(re.split(r'(\d+)', item[0]))]
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        staged = []
        for i, (name, source) in enumerate(sorted(files, key=order)):
            ext = Path(name).suffix.lower()
            if ext not in ('.mp3', '.m4b'):
                continue
            digest = hashlib.sha256()
            dest = Path(temp) / str(i)
            with open_file(source) as stream, dest.open('wb') as out:
                while chunk := stream.read(1024 * 1024):
                    out.write(chunk)
                    digest.update(chunk)
            if not dest.stat().st_size:
                raise ValueError(f'Leeg audiobestand: {name}')
            track = dict(title=Path(name).stem, url='own:' + digest.hexdigest() + ext)
            staged.append((dest, path_for(track)))
            tracks.append(track)
        if not tracks:
            raise ValueError('Geen MP3- of M4B-bestanden gevonden.')
        for src, dst in staged:
            if not dst.is_file():
                os.replace(src, dst)
    key = hashlib.sha256('\n'.join(t['url'] for t in tracks).encode()).hexdigest()
    return 'own-book:' + key, tracks, title


def share_code(book, track, seconds):
    raw = json.dumps([book, track, round(seconds, 3)], separators=(',', ':')).encode()
    return 'LV1.' + base64.urlsafe_b64encode(raw).decode().rstrip('=')


def read_code(text):
    text = text.strip()
    if not text.startswith('LV1.') or len(text) > 16000:
        raise ValueError('Ongeldige luisterplekcode.')
    try:
        book, track, seconds = json.loads(base64.urlsafe_b64decode(text[4:] + '==='))
        if not all(isinstance(s, str) and s for s in (book, track)):
            raise ValueError
        if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError('Ongeldige luisterplekcode.') from error
    return book, track, seconds
