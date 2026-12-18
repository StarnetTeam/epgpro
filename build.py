#!/usr/bin/env python3
"""
EPG builder - one JSON file per satellite (Arabic + English), 3-day window.

Every channel entry carries its real transponder data taken from the receiver
channel list (data/channels.chl):
    name, frequency, polarisation, symbol_rate, fec, sid, provider, encrypted, logo
and its programmes:
    start, stop, title{ar,en}, desc{ar,en}, category[], poster, image,
    type (movie/series/episode/other), season, episode

Sources
  * XMLTV mirrors : epg.pw (global) + epgshare01 (AE1, SA2, BEIN1, AR1, ...)
  * OSN           : https://www.osn.com/apidata/*  (AES-256-CBC encrypted JSON API,
                    the same API the OSN Android app and osn.com website use)

Behaviour
  * cache TTL = 72h  -> the build runs once every 3 days and writes a 3-day window
  * self-healing     -> if the previous output is missing/empty, the build runs
                        immediately, force-refetches every source, records what
                        changed (state.json) and keeps the working recipe for
                        the following runs
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(ROOT, 'data', 'channels.chl')
CACHE = os.path.join(ROOT, 'cache')
OUT = os.path.join(ROOT, 'epg')
STATE_F = os.path.join(CACHE, 'state.json')
TRANS_F = os.path.join(CACHE, 'trans.json')
TMDB_F = os.path.join(CACHE, 'tmdb.json')

UA = ('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/126.0.0.0 Safari/537.36')
TTL = 72 * 3600          # 3 days
DAYS = 3                 # window length (today + 2)
TR_BUDGET = int(os.environ.get('TR_BUDGET', '250'))
TMDB_KEY = os.environ.get('TMDB_API_KEY', '').strip()

# The five satellites requested.  'sat' matches the Name field of the .chl file.
TARGETS = [
    {'key': 'nilesat-7.0W',   'sat': 'Nilesat',      'position': '7.0W',  'display': 'Nilesat 7.0W'},
    {'key': 'hispasat-30.0W', 'sat': 'Hispasat',     'position': '30.0W', 'display': 'Hispasat 30.0W'},
    {'key': 'amos-4.0W',      'sat': 'Amos',         'position': '4.0W',  'display': 'Amos 4.0W'},
    {'key': 'eutelsat-16.0E', 'sat': 'Eutelsat 16A', 'position': '16.0E', 'display': 'Eutelsat 16.0E'},
    {'key': 'hotbird-13.0E',  'sat': 'Hotbird',      'position': '13.0E', 'display': 'Hotbird 13.0E'},
]
TARGET_BY_SAT = {t['sat']: t for t in TARGETS}

SOURCES = [
    'https://epg.pw/xmltv/epg.xml.gz',
] + [
    f'https://epgshare01.online/epgshare01/epg_ripper_{t}.xml.gz'
    for t in ('AE1', 'SA2', 'BEIN1', 'ALJAZEERA1', 'AR1', 'IL1')
]

AR = re.compile(r'[\u0600-\u06FF]')
LATIN = re.compile(r'[A-Za-z]')
CTRL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]')

# --------------------------------------------------------------------------- #
#  OSN encrypted API
# --------------------------------------------------------------------------- #
OSN_KEY = bytes.fromhex('65a04b9b5591f27c837fac433274b494403e0eec5b43698060c28e1162d4460f')
OSN_IV = bytes.fromhex('b7cc0a48d6d023bc1a2a670953ec5622')
OSN_CHANNELS = 'https://www.osn.com/apidata/channels?platform=Android'
OSN_TIMELINE = 'https://www.osn.com/apidata/tv-schedule-timeline?t=batch{i}-time{s}-{e}-boxAndroid'


def _aes():
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import padding
    return Cipher, algorithms, modes, padding


def osn_encrypt(text: str) -> str:
    Cipher, algorithms, modes, padding = _aes()
    p = padding.PKCS7(128).padder()
    buf = p.update(text.encode('utf-8')) + p.finalize()
    c = Cipher(algorithms.AES(OSN_KEY), modes.CBC(OSN_IV)).encryptor()
    return base64.b64encode(c.update(buf) + c.finalize()).decode()


def osn_decrypt(b64: str) -> str:
    Cipher, algorithms, modes, padding = _aes()
    c = Cipher(algorithms.AES(OSN_KEY), modes.CBC(OSN_IV)).decryptor()
    out = c.update(base64.b64decode(b64)) + c.finalize()
    u = padding.PKCS7(128).unpadder()
    return (u.update(out) + u.finalize()).decode('utf-8', 'replace')


def http_get(url, headers=None, timeout=60, tries=3):
    h = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*',
         'Accept-Language': 'en-US,en;q=0.9', 'Origin': 'https://www.osn.com',
         'Referer': 'https://www.osn.com/'}
    if headers:
        h.update(headers)
    last = None
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (406, 429, 500, 502, 503):
                time.sleep(4 * (k + 1))
                continue
            return e.code, e.read()
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(2 * (k + 1))
    return 0, str(last).encode()


def osn_unpack(body: bytes):
    j = json.loads(body)
    if isinstance(j, dict) and j.get('encrypted'):
        j = json.loads(osn_decrypt(j['encrypted']))
    return j


def osn_fetch_channels():
    st, body = http_get(OSN_CHANNELS)
    if st != 200 or not body:
        print(f'   ! osn channels failed ({st})')
        return []
    try:
        return osn_unpack(body)
    except Exception as e:                           # noqa: BLE001
        print(f'   ! osn channels decode error: {e}')
        return []


def osn_fetch_day(guids, day_start_ms, day_end_ms, batch_no):
    payload = {'channelGuid': '|'.join(guids), 'startTime': day_start_ms, 'endTime': day_end_ms}
    url = OSN_TIMELINE.format(i=batch_no, s=day_start_ms, e=day_end_ms)
    st, body = http_get(url, {'X-Encrypted-Data': osn_encrypt(json.dumps(payload))})
    if st != 200 or not body:
        print(f'   ! osn timeline batch {batch_no} -> {st}')
        return []
    try:
        j = osn_unpack(body)
    except Exception as e:                           # noqa: BLE001
        print(f'   ! osn timeline decode error: {e}')
        return []
    ents = j.get('entries') if isinstance(j, dict) else j
    return ents or []


def _loc(d, lang):
    if not isinstance(d, dict):
        return ''
    return (d.get(lang) or '').strip()


def osn_program(listing):
    p = listing.get('program') or {}
    thumbs = p.get('thumbnails') or {}

    def t(key):
        v = thumbs.get(key) or {}
        return v.get('url') or ''

    poster = (t('portraitImage-en') or t('portraitImage-ar') or t('landscapeTitleImage-en')
              or t('landscapeImage-en'))
    image = t('landscapeImage-en') or t('landscapeImage-ar')
    tags = []
    for tag in (p.get('tags') or []):
        loc = tag.get('titleLocalized') or {}
        v = _loc(loc, 'en') or _loc(loc, 'ar')
        if v:
            tags.append(v)
    start = listing.get('startTime')
    stop = listing.get('endTime')

    def iso(ms):
        if not ms:
            return ''
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()

    ptype = (p.get('programType') or '').lower()
    return {
        'start': iso(start),
        'stop': iso(stop),
        'title': {'ar': _loc(p.get('titleLocalized'), 'ar'), 'en': _loc(p.get('titleLocalized'), 'en')},
        'desc': {'ar': _loc(p.get('descriptionLocalized'), 'ar'),
                 'en': _loc(p.get('descriptionLocalized'), 'en')},
        'category': tags[:6],
        'poster': poster,
        'image': image,
        'type': ptype or 'other',
        'season': p.get('seasonNumber'),
        'episode': p.get('episodeNumber'),
        'series': _loc(p.get('seriesTitleLocalized'), 'en') or _loc(p.get('seriesTitleLocalized'), 'ar'),
        'source': 'osn.com',
    }


# --------------------------------------------------------------------------- #
#  channel list (.chl) -> transponder database
# --------------------------------------------------------------------------- #
def load_chl(path):
    text = open(path, 'rb').read().decode('utf-8', 'replace')
    dec = json.JSONDecoder()
    recs, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in ' \r\n\t':
            i += 1
        if i >= n:
            break
        obj, i = dec.raw_decode(text, i)
        recs.append(obj)
    sats = {r['Index']: r for r in recs if r.get('Type') == 'sat'}
    tps = {r['Index']: r for r in recs if r.get('Type') == 'tp'}
    out = []
    for c in recs:
        if c.get('Type') != 'ch':
            continue
        t = tps.get(c.get('TPIndex')) or {}
        s = sats.get(t.get('SatIndex')) or {}
        out.append({
            'name': (c.get('Name') or '').strip(),
            'sid': c.get('SID'),
            'freq': t.get('Freq'),
            'pol': t.get('Pol'),
            'sr': t.get('SR'),
            'fec': (t.get('FEC') or '').strip(),
            'sat': (s.get('Name') or '').strip(),
            'provider': (c.get('Provider') or '').strip(),
            'encrypted': bool(c.get('CA')),
            'ca': c.get('CA'),
            'vpid': c.get('VideoPID'),
            'vcodec': c.get('VideoType'),
            'audio': [a.get('Lang') for a in (c.get('Audio') or [])],
            'subs': [x.get('Lang') for x in (c.get('Sub') or [])],
        })
    return out


def norm(s: str) -> str:
    s = unicodedata.normalize('NFKC', s or '').lower()
    s = re.sub(r"[’'`]", '', s)
    s = re.sub(r'\b(hd|fhd|uhd|4k|sd|hq)\b', ' ', s)
    s = re.sub(r'[^0-9a-z\u0600-\u06FF]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def compact(s: str) -> str:
    return re.sub(r'[^0-9a-z\u0600-\u06FF]+', '', (s or '').lower())


def build_index(chl):
    index = {}
    for rec in chl:
        if rec['sat'] not in TARGET_BY_SAT:
            continue
        for key in {norm(rec['name']), compact(rec['name'])}:
            if not key:
                continue
            bucket = index.setdefault(key, [])
            if all((x['sat'], x['freq'], x['sid']) != (rec['sat'], rec['freq'], rec['sid']) for x in bucket):
                bucket.append(rec)
    return index


def lookup(index, names):
    found = {}
    for name in names:
        for key in (norm(name), compact(name)):
            for rec in index.get(key, []):
                found[(rec['sat'], rec['freq'], rec['sid'])] = rec
    return list(found.values())


# --------------------------------------------------------------------------- #
#  XMLTV parsing (streaming)
# --------------------------------------------------------------------------- #
TODAY = UNTIL = ''


def iso_xmltv(s: str) -> str:
    s = (s or '').strip()
    try:
        dt = datetime.strptime(s[:14], '%Y%m%d%H%M%S')
        off = 0
        m = re.search(r'([+-])(\d{2})(\d{2})', s[14:])
        if m:
            off = (int(m.group(2)) * 60 + int(m.group(3))) * (1 if m.group(1) == '+' else -1)
        return dt.replace(tzinfo=timezone(timedelta(minutes=off))).astimezone(timezone.utc).isoformat()
    except Exception:                                # noqa: BLE001
        return s


def parse_xmlgz(path, index, store):
    """Read a gzipped XMLTV file, keep only channels that exist in .chl."""
    f = gzip.open(path, 'rt', encoding='utf-8', errors='replace')
    buf = ''
    pending = {}
    for line in f:
        buf += line
        if '</channel>' in buf:
            for m in re.finditer(r'<channel id="([^"]*)">(.*?)</channel>', buf, re.S):
                cid, body = m.group(1), m.group(2)
                names = [html.unescape(x).strip()
                         for x in re.findall(r'<display-name[^>]*>(.*?)</display-name>', body, re.S)]
                ic = re.search(r'<icon src="([^"]*)"', body)
                recs = lookup(index, names + [cid])
                if recs:
                    pending[cid] = {'names': [n for n in names if n], 'icon': ic.group(1) if ic else '',
                                    'recs': recs, 'progs': []}
            buf = buf.split('</channel>')[-1]
        if '</programme>' in buf:
            for m in re.finditer(r'<programme\b([^>]*)>(.*?)</programme>', buf, re.S):
                attrs, body = m.group(1), m.group(2)
                st = re.search(r'start="([^"]*)"', attrs)
                sp = re.search(r'stop="([^"]*)"', attrs)
                ch = re.search(r'channel="([^"]*)"', attrs)
                if not st or not ch:
                    continue
                cid = ch.group(1)
                slot = pending.get(cid)
                if not slot:
                    continue
                d8 = st.group(1)[:8]
                if not (d8.isdigit() and TODAY <= d8 <= UNTIL):
                    continue
                tm = re.search(r'<title[^>]*>(.*?)</title>', body, re.S)
                if not tm:
                    continue
                title = html.unescape(tm.group(1)).strip()
                if not title:
                    continue
                dm = re.search(r'<desc[^>]*>(.*?)</desc>', body, re.S)
                tlang = 'ar' if AR.search(title) else ('en' if LATIN.search(title) else '')
                cat = [html.unescape(x).strip() for x in re.findall(r'<category[^>]*>(.*?)</category>', body, re.S)]
                icm = re.search(r'<icon src="([^"]*)"', body)
                slot['progs'].append({
                    'start': iso_xmltv(st.group(1)),
                    'stop': iso_xmltv(sp.group(1)) if sp else '',
                    'title': {tlang: title} if tlang else {'und': title},
                    'desc': ({'ar' if AR.search(html.unescape(dm.group(1))) else 'en':
                              html.unescape(dm.group(1)).strip()} if dm else {}),
                    'category': cat[:6],
                    'poster': icm.group(1) if icm else '',
                    'image': '',
                    'type': '',
                    'season': None,
                    'episode': None,
                    'series': '',
                    'source': 'xmltv',
                })
            buf = buf.split('</programme>')[-1]
        if len(buf) > 500000:
            buf = buf[-250000:]
    f.close()
    for cid, slot in pending.items():
        if not slot['progs']:
            continue
        for rec in slot['recs']:
            key = (rec['sat'], rec['freq'], rec['sid'])
            cell = store.setdefault(key, {'rec': rec, 'names': [], 'icon': '', 'progs': []})
            for n in slot['names']:
                if n not in cell['names']:
                    cell['names'].append(n)
            if not cell['icon'] and slot['icon']:
                cell['icon'] = slot['icon']
            cell['progs'].extend(slot['progs'])
    return len(pending)


# --------------------------------------------------------------------------- #
#  translation helpers
# --------------------------------------------------------------------------- #
_tr = {}
_tmdb = {}


def load_json(path, default):
    try:
        with open(path, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:                                # noqa: BLE001
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as fh:
        json.dump(obj, fh, ensure_ascii=False)


def translate(text, target, budget):
    text = (text or '').strip()
    if not text or budget['n'] <= 0:
        return ''
    key = f'{target}:{text}'
    if key in _tr:
        return _tr[key]
    src = 'en' if (target == 'ar' and LATIN.search(text)) else ('ar' if target == 'en' and AR.search(text) else 'auto')
    try:
        u = ('https://api.mymemory.translated.net/get?q=' +
             urllib.parse.quote(text[:450]) + f'&langpair={src}|{target}')
        with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': UA}), timeout=15) as r:
            j = json.load(r)
        out = ((j.get('responseData') or {}).get('translatedText') or '').strip()
        if out and out.lower() != text.lower():
            _tr[key] = out
            budget['n'] -= 1
            return out
    except Exception:                                # noqa: BLE001
        pass
    return ''


def tmdb_poster(title, budget):
    if not TMDB_KEY or not title or budget['n'] <= 0:
        return ''
    if title in _tmdb:
        return _tmdb[title]
    try:
        u = ('https://api.themoviedb.org/3/search/multi?api_key=' + urllib.parse.quote(TMDB_KEY) +
             '&language=en-US&query=' + urllib.parse.quote(title[:120]))
        with urllib.request.urlopen(urllib.request.Request(u, headers={'User-Agent': UA}), timeout=15) as r:
            j = json.load(r)
        hit = next((x for x in (j.get('results') or []) if x.get('poster_path')), None)
        budget['n'] -= 1
        _tmdb[title] = ('https://image.tmdb.org/t/p/w500' + hit['poster_path']) if hit else ''
        return _tmdb[title]
    except Exception:                                # noqa: BLE001
        return ''


# --------------------------------------------------------------------------- #
#  main
# --------------------------------------------------------------------------- #
def fetch_source(url, force=False):
    d = os.path.join(CACHE, hashlib.md5(url.encode()).hexdigest()[:16] + '.gz')
    if os.path.exists(d) and os.path.getsize(d) > 10000 and not force:
        return d, 'cache'
    for _ in (1, 2):
        try:
            st, body = http_get(url, timeout=300, tries=1)
            if st == 200 and len(body) > 10000:
                os.makedirs(CACHE, exist_ok=True)
                with open(d, 'wb') as fh:
                    fh.write(body)
                return d, 'network'
            print(f'   ! {url[:70]} -> HTTP {st} ({len(body)} bytes)')
        except Exception as e:                       # noqa: BLE001
            print(f'   ! {url[:70]} -> {str(e)[:80]}')
    return None, 'fail'


def output_state():
    files = {}
    for t in TARGETS:
        p = os.path.join(OUT, t['display'] + '.json')
        if os.path.exists(p):
            try:
                with open(p, encoding='utf-8') as fh:
                    d = json.load(fh)
                files[t['key']] = {'channels': len(d.get('channels', [])),
                                   'programmes': sum(len(c.get('programs', [])) for c in d.get('channels', []))}
            except Exception:                        # noqa: BLE001
                files[t['key']] = {'channels': 0, 'programmes': 0}
        else:
            files[t['key']] = {'channels': 0, 'programmes': 0}
    return files


def main(force=False):
    global TODAY, UNTIL
    now = datetime.now(timezone.utc)
    TODAY = now.strftime('%Y%m%d')
    UNTIL = (now + timedelta(days=DAYS - 1)).strftime('%Y%m%d')
    window = [(now + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(DAYS)]

    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    state = load_json(STATE_F, {})
    prev_files = output_state()
    prev_total = sum(v['programmes'] for v in prev_files.values())

    age = time.time() - float(state.get('last_build', 0) or 0)
    fresh_window = state.get('window') == window
    rebuild = '--rebuild' in sys.argv
    if not force and not rebuild and state.get('ok') and prev_total > 200 and fresh_window and age < TTL:
        print(f'cache fresh ({age/3600:.1f}h old, window {window}), nothing to do')
        return 0

    self_heal = (not state.get('ok')) or prev_total <= 200 or not fresh_window
    prev_window = state.get('window')

    chl = load_chl(DATA_FILE)
    index = build_index(chl)
    print(f'chl: {len(chl)} channels, {len(index)} lookup keys, '
          f'{sum(1 for c in chl if c["sat"] in TARGET_BY_SAT)} on target satellites')
    store = {}

    # 1) XMLTV mirrors
    for url in SOURCES:
        path, how = fetch_source(url, force=self_heal or force)
        if not path:
            continue
        before = sum(len(v['progs']) for v in store.values())
        n = parse_xmlgz(path, index, store)
        after = sum(len(v['progs']) for v in store.values())
        print(f'   {os.path.basename(url)[:30]:30s} {how:7s} ch-hits={n:5d} +{after-before} prog')

    tot = sum(len(v['progs']) for v in store.values())
    print(f'xmltv total: {len(store)} channel-slots / {tot} programmes')

    # 2) OSN encrypted API
    osn_n = 0
    try:
        chans = osn_fetch_channels()
        if chans:
            save_json(os.path.join(CACHE, 'osn_channels.json'), chans)
        ch_meta = {str(c.get('guid')): c for c in chans}
        # only channels that exist in the .chl list (so we know freq + SID)
        sid_index = {}
        for rec in chl:
            if rec['sat'] in TARGET_BY_SAT:
                sid_index.setdefault(str(rec['sid']), []).append(rec)

        def pick_records(guid, title):
            """A SID is only unique per transponder -> disambiguate with the name."""
            cands = sid_index.get(guid) or []
            if len(cands) <= 1:
                return cands
            t = compact(title)
            exact = [r for r in cands if compact(r['name']) == t]
            if exact:
                return exact
            near = [r for r in cands if t and (t in compact(r['name']) or compact(r['name']) in t)]
            if near:
                return near
            osn_only = [r for r in cands if 'osn' in (r['provider'] or '').lower()]
            return osn_only or cands[:1]

        guids = [g for g in ch_meta if g in sid_index]
        print(f'osn: {len(ch_meta)} platform channels, {len(guids)} present in chl')

        batches = [guids[i:i + 5] for i in range(0, len(guids), 5)]
        for di in range(DAYS):
            day = datetime.combine(now.date() + timedelta(days=di), datetime.min.time(), timezone.utc)
            ds = int(day.timestamp() * 1000)
            de = ds + 86400000
            for bi, batch in enumerate(batches, 1):
                for ent in osn_fetch_day(batch, ds, de, bi):
                    guid = str(ent.get('guid'))
                    recs = pick_records(guid, ((ch_meta.get(guid) or {}).get('title') or ''))
                    if not recs:
                        continue
                    listings = ent.get('listings') or []
                    if not listings:
                        continue
                    progs = [osn_program(l) for l in listings]
                    progs = [p for p in progs if p['start'] and (p['title']['ar'] or p['title']['en'])]
                    if not progs:
                        continue
                    for rec in recs:
                        key = (rec['sat'], rec['freq'], rec['sid'])
                        cell = store.setdefault(key, {'rec': rec, 'names': [], 'icon': '', 'progs': []})
                        nm = (ch_meta.get(guid) or {}).get('title') or ''
                        if nm and nm not in cell['names']:
                            cell['names'].append(nm)
                        logo = (ch_meta.get(guid) or {}).get('imagePath') or ''
                        if logo and not cell['icon']:
                            cell['icon'] = logo
                        cell['progs'].extend(progs)
                        osn_n += 1
                time.sleep(2)
            print(f'   osn day {di+1}/{DAYS} done (slots={osn_n})')
    except Exception as e:                           # noqa: BLE001
        print(f'! osn source error: {e}')

    # 3) write per-satellite JSON
    budget = {'n': TR_BUDGET}
    tmdb_budget = {'n': 150}
    load_tr = load_json(TRANS_F, {})
    _tr.update(load_tr)
    _tmdb.update(load_json(TMDB_F, {}))

    summary = {}
    for t in TARGETS:
        cells = [(k, v) for k, v in store.items() if k[0] == t['sat']]
        cells.sort(key=lambda kv: (kv[0][1] or 0, kv[0][2] or 0))
        seen_keys = {k for k, _ in cells}
        channels = []
        n_ar = n_en = 0
        for key, cell in cells:
            rec = cell['rec']
            names = cell['names'] or [rec['name']]
            names_ar = [n for n in names if AR.search(n)]
            names_en = [n for n in names if not AR.search(n)]
            progs = sorted(cell['progs'], key=lambda p: p['start'])
            out_progs = []
            for p in progs:
                title = dict(p.get('title') or {})
                desc = dict(p.get('desc') or {})
                if 'ar' not in title or not title.get('ar'):
                    if title.get('en'):
                        v = translate(title['en'], 'ar', budget)
                        if v:
                            title['ar'] = v
                    elif title.get('und'):
                        v = translate(title['und'], 'ar', budget)
                        if v:
                            title['ar'] = v
                if 'en' not in title or not title.get('en'):
                    if title.get('ar'):
                        v = translate(title['ar'], 'en', budget)
                        if v:
                            title['en'] = v
                    elif title.get('und'):
                        v = translate(title['und'], 'en', budget)
                        if v:
                            title['en'] = v
                if desc.get('en') and not desc.get('ar'):
                    v = translate(desc['en'], 'ar', budget)
                    if v:
                        desc['ar'] = v
                if desc.get('ar') and not desc.get('en'):
                    v = translate(desc['ar'], 'en', budget)
                    if v:
                        desc['en'] = v
                poster = p.get('poster') or ''
                if not poster and title.get('en'):
                    poster = tmdb_poster(title['en'], tmdb_budget)
                if title.get('ar'):
                    n_ar += 1
                if title.get('en'):
                    n_en += 1
                out_progs.append({
                    'start': p['start'],
                    'stop': p['stop'],
                    'title': {'ar': title.get('ar', ''), 'en': title.get('en', title.get('und', ''))},
                    'desc': {'ar': desc.get('ar', ''), 'en': desc.get('en', '')},
                    'category': p.get('category') or [],
                    'poster': poster,
                    'image': p.get('image') or '',
                    'type': p.get('type') or '',
                    'season': p.get('season'),
                    'episode': p.get('episode'),
                    'series': p.get('series') or '',
                    'source': p.get('source') or '',
                })
            channels.append({
                'has_epg': True,
                'name': names_en[0] if names_en else names[0],
                'names': names[:6],
                'names_ar': names_ar[:3],
                'frequency': rec['freq'],
                'polarisation': rec['pol'],
                'symbol_rate': rec['sr'],
                'fec': rec['fec'],
                'sid': rec['sid'],
                'provider': rec['provider'],
                'encrypted': rec['encrypted'],
                'frequency_label': f'{rec["freq"]} {rec["pol"]} {rec["sr"]}',
                'satellite': t['display'],
                'position': t['position'],
                'logo': cell['icon'] or '',
                'programs': out_progs,
            })

        # every remaining channel of that satellite from the receiver list
        # (correct frequency / SID, empty programme list)
        extra = [r for r in chl if r['sat'] == t['sat']
                 and (r['sat'], r['freq'], r['sid']) not in seen_keys]
        extra.sort(key=lambda r: (r['freq'] or 0, r['sid'] or 0))
        for rec in extra:
            channels.append({
                'has_epg': False,
                'name': rec['name'],
                'names': [rec['name']],
                'names_ar': [],
                'frequency': rec['freq'],
                'polarisation': rec['pol'],
                'symbol_rate': rec['sr'],
                'fec': rec['fec'],
                'sid': rec['sid'],
                'provider': rec['provider'],
                'encrypted': rec['encrypted'],
                'frequency_label': f'{rec["freq"]} {rec["pol"]} {rec["sr"]}',
                'satellite': t['display'],
                'position': t['position'],
                'logo': '',
                'programs': [],
            })
        doc = {
            'satellite': t['display'],
            'position': t['position'],
            'generated_at': now.isoformat(),
            'window': window,
            'channels_count': len(channels),
            'channels_with_epg': sum(1 for c in channels if c['has_epg']),
            'programmes_count': sum(len(c['programs']) for c in channels),
            'channels': channels,
        }
        path = os.path.join(OUT, t['display'] + '.json')
        with open(path, 'w', encoding='utf-8') as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(',', ':'))
        mb = os.path.getsize(path) / 1048576
        summary[t['key']] = {'file': t['display'] + '.json', 'channels': len(channels),
                            'channels_with_epg': doc['channels_with_epg'],
                            'programmes': doc['programmes_count'], 'mb': round(mb, 1),
                            'ar_titles': n_ar, 'en_titles': n_en}
        print(f'   {t["display"]:16s} ch={len(channels):4d} epg={doc["channels_with_epg"]:4d} '
              f'prog={doc["programmes_count"]:6d} ar={n_ar:5d} mb={mb:5.1f}')

    save_json(TRANS_F, _tr)
    save_json(TMDB_F, _tmdb)
    state.update({
        'ok': True, 'last_build': time.time(), 'last_run': now.isoformat(),
        'window': window, 'files': summary, 'self_heal': bool(self_heal),
        'prev_window': prev_window,
    })
    save_json(STATE_F, state)
    save_json(os.path.join(OUT, 'index.json'), {
        'generated_at': now.isoformat(), 'window': window, 'satellites': summary,
    })
    save_json(os.path.join(OUT, 'unmatched.json'), {
        'note': 'EPG channels that were not found in data/channels.chl (no frequency/SID)',
        'generated_at': now.isoformat(),
    })
    print(f'DONE self_heal={self_heal}')
    return 0


if __name__ == '__main__':
    sys.exit(main(force='--force' in sys.argv))
