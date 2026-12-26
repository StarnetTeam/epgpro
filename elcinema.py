#!/usr/bin/env python3
"""TV guide from https://elcinema.com/tvguide/ (Arabic, with posters).
The site prints times in the VISITOR's time zone, so the offset is measured on every run:
the first programme of each channel page is the one on air now.
`python elcinema.py` tests access and parsing."""
import json, re, sys, threading, time, urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BASE = "https://elcinema.com"
WORKS = ROOT / "data" / "elcinema_works.json"     # posters by work id, kept for good
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
_lock, _next = threading.Lock(), [0.0]


def fetch(url):
    with _lock:
        at = max(time.time(), _next[0])
        _next[0] = at + 0.4
    time.sleep(max(0, at - time.time()))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ar"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3 * (attempt + 1))


class Tokens(HTMLParser):
    """Flattens a page into ('text', s) / ('work', id, text) / ('img', id, url)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.work, self.label = [], 0, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "a":
            m = re.search(r"/work/(\d+)", a.get("href") or "")
            self.work, self.label = (m.group(1) if m else None), []
        elif tag == "img":
            for k in ("data-src", "data-original", "src"):
                if "/uploads/" in (a.get(k) or ""):
                    self.out.append(("img", self.work, a[k]))
                    break

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag == "a" and self.work:
            text = " ".join(self.label).strip()
            if text:
                self.out.append(("work", self.work, text))
            self.work = None

    def handle_data(self, data):
        data = " ".join(data.split())
        if data and not self.skip:
            if self.work:
                self.label.append(data)
            else:
                self.out.append(("text", data))


TIME = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})\s*(صباح|مساء)[ًا]*")
DUR = re.compile(r"(\d{1,4})\s*دقيقة")
TYPE = re.compile(r"^(فيلم|مسلسل|برنامج|مسرحية)[^()]{0,40}\((\d{4})\)$")
NOISE = re.compile(r"^(\[|\]|مفضل|ذكرني|تقييمك|[\d.]+( نجم.*)?|\.{3}.*|.*اقرأ المزيد.*|#)$")


def parse(page):
    """[{clock (minutes of day), minutes, title, work, kind, year, desc, poster}] in page order."""
    p = Tokens()
    p.feed(page)
    toks = p.out
    marks = []  # (index of time token, index after duration, clock, minutes)
    for i, t in enumerate(toks):
        if t[0] != "text":
            continue
        m = TIME.search(t[1])
        if not m:
            continue
        for j in range(i, min(i + 4, len(toks))):
            d = DUR.search(toks[j][1]) if toks[j][0] == "text" else None
            if d:
                clock = int(m.group(1)) % 12 * 60 + int(m.group(2)) + (720 if m.group(3) == "مساء" else 0)
                marks.append((i, j + 1, clock, int(d.group(1))))
                break
    out, prev_end = [], 0
    for n, (start, after, clock, minutes) in enumerate(marks):
        end = marks[n + 1][0] if n + 1 < len(marks) else len(toks)
        seg = toks[after:end]
        entry = {"clock": clock, "minutes": minutes, "title": "", "work": "", "kind": "", "year": "",
                 "desc": "", "poster": ""}
        link = next((t for t in seg if t[0] == "work"), None)
        if link:
            entry["work"], entry["title"] = link[1], link[2]
            entry["poster"] = next((t[2] for t in seg if t[0] == "img" and t[1] in (link[1], None)), "")
            texts = [t[1] for t in seg if t[0] == "text"]
            for s in texts:
                k = TYPE.match(s)
                if k:
                    entry["kind"], entry["year"] = k.group(1), k.group(2)
                    break
            long = [s for s in texts if len(s) > 45 and "دقيقة" not in s]
            entry["desc"] = " ".join(long[:2]).replace("[...اقرأ المزيد]", " ")
        else:  # no linked work: the title is written just before the time
            for t in reversed(toks[prev_end:start]):
                if t[0] == "text" and not NOISE.match(t[1]) and not TIME.search(t[1]) and not DUR.search(t[1]):
                    entry["title"] = t[1] if len(t[1]) <= 80 else "برنامج"
                    break
        prev_end = after
        if entry["title"]:
            out.append(entry)
    return out


def find_offset(pages, now):
    """Minutes to add to UTC to get the site's clock; None if the pages do not agree."""
    firsts = [(e[0]["clock"], e[0]["minutes"]) for e in pages.values() if e]
    if len(firsts) < 5:
        return None
    score = {}
    for off in range(-720, 841, 30):
        local = now + timedelta(minutes=off)
        minute = local.hour * 60 + local.minute
        score[off] = sum((minute - c) % 1440 < d for c, d in firsts)
    best = max(score.values())
    good = [o for o, v in score.items() if v == best]
    # +14h and -10h look the same on a clock: keep the one nearest to UTC
    good = sorted({o for o in good}, key=abs)
    distinct = [o for o in good if (o - good[0]) % 1440]
    if best < 0.7 * len(firsts) or distinct:
        return None
    return good[0]


def place(entries, offset, now):
    """Give every entry a real (UTC) start and stop."""
    if not entries:
        return []
    site_now = now + timedelta(minutes=offset)
    first = site_now.replace(hour=entries[0]["clock"] // 60, minute=entries[0]["clock"] % 60,
                             second=0, microsecond=0)
    if first > site_now:
        first -= timedelta(days=1)
    out, at, prev = [], first - timedelta(minutes=offset), entries[0]["clock"]
    for i, e in enumerate(entries):
        if i:
            step = (e["clock"] - prev) % 1440 or entries[i - 1]["minutes"]
            if step > 720:
                break  # list went backwards: stop rather than guess
            at, prev = at + timedelta(minutes=step), e["clock"]
        out.append({**e, "start": at, "stop": at + timedelta(minutes=e["minutes"])})
    for a, b in zip(out, out[1:]):
        a["stop"] = min(a["stop"], b["start"])
    return out


def channel_list():
    page = fetch(f"{BASE}/tvguide/")
    return dict(re.findall(r'href="(?:https://elcinema\.com)?/tvguide/(\d+)/?"[^>]*title="([^"]+)"', page))


def work_poster(work):
    page = fetch(f"{BASE}/work/{work}/")
    m = re.search(r'property="og:image"\s+content="([^"]+)"', page) or \
        re.search(r'content="([^"]+)"\s+property="og:image"', page)
    return m.group(1) if m and "/uploads/" in m.group(1) else ""


def big(url):
    return re.sub(r"/_\d+x\d+_", "/_315x420_", url)


def guides(ids, days, tz, log=print, offset_hours=None, report_dir=None):
    """{"elcinema": {channel id: [programmes]}} for the wanted channels and days."""
    def one(cid):
        try:
            page = fetch(f"{BASE}/tvguide/{cid}/")
            return cid, parse(page), page
        except Exception as e:
            log(f"  ! elcinema {cid}: {e}")
            return cid, [], ""

    with ThreadPoolExecutor(4) as pool:
        got = list(pool.map(one, sorted(ids)))
    pages = {cid: entries for cid, entries, _ in got}
    if report_dir and got and not any(pages.values()):
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        (Path(report_dir) / "elcinema_sample.html").write_text(got[0][2][:300000], encoding="utf-8")
        log("  ! elcinema: no programme could be read (sample saved in reports/elcinema_sample.html)")
        return {"elcinema": {}}
    now = datetime.now(timezone.utc)
    offset = int(offset_hours * 60) if offset_hours is not None else find_offset(pages, now)
    if offset is None:
        log("  ! elcinema: could not determine the site's time zone - source skipped this run")
        return {"elcinema": {}}
    log(f"elcinema: site clock is UTC{offset / 60:+g}")
    try:
        works = json.loads(WORKS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        works = {}
    placed = {}
    for cid, entries in pages.items():
        kept = [e for e in place(entries, offset, now)
                if e["start"].astimezone(tz).date() in days or e["stop"].astimezone(tz).date() in days]
        if kept:
            placed[cid] = kept
        for e in kept:
            if e["work"] and e["poster"]:
                works[e["work"]] = big(e["poster"])
    missing = list(dict.fromkeys(e["work"] for k in placed.values() for e in k
                                 if e["work"] and e["work"] not in works))[:600]

    def poster(work):
        try:
            url = work_poster(work)
            works[work] = big(url) if url else ""
        except Exception:
            pass

    log(f"elcinema: {len(missing)} new posters to read, {len(works)} already saved")
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(poster, missing))
    WORKS.parent.mkdir(exist_ok=True)
    WORKS.write_text(json.dumps(works, sort_keys=True), encoding="utf-8")
    out = {}
    for cid, kept in placed.items():
        out[cid] = [{"start": e["start"].astimezone(tz), "stop": e["stop"].astimezone(tz), "title": e["title"],
                     "desc": e["desc"].strip(), "category": f"{e['kind']} ({e['year']})" if e["year"] else e["kind"],
                     "poster": works.get(e["work"], "")} for e in kept]
    return {"elcinema": out}


if __name__ == "__main__":
    ids = list(json.loads((ROOT / "elcinema_map.json").read_text(encoding="utf-8")))
    ids = [i for i in ids if i.isdigit()][:12]
    pages = {i: parse(fetch(f"{BASE}/tvguide/{i}/")) for i in ids}
    off = find_offset(pages, datetime.now(timezone.utc))
    print(f"pages read: {sum(bool(v) for v in pages.values())}/{len(ids)}, site offset (minutes): {off}")
    for e in pages[ids[1]][:4]:
        print(f"  {e['clock'] // 60:02d}:{e['clock'] % 60:02d} {e['minutes']}m {e['title']} poster={bool(e['poster'])}")
