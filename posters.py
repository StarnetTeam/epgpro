#!/usr/bin/env python3
"""LAST STAGE: find a poster for every programme in output/*.xml and add it to the files.
Sources need no sign-up: elcinema, IMDb, TMDB (public search page), TVmaze, Wikipedia,
TheSportsDB (its public free key) for matches."""
import argparse, collections, gzip, html, json, os, re, sys, threading, time, urllib.parse
import urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import quoteattr, escape, unescape

from identify import norm

ROOT = Path(__file__).resolve().parent
CACHE_FILE = ROOT / "data" / "posters_v2.json"
ORIGINALS = ROOT / ".cache" / "originals.json.gz"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


class Source:
    """Per-site pacing; switches itself off for the run if the site keeps refusing us."""

    def __init__(self, name, interval):
        self.name, self.interval = name, interval
        self.lock, self.next, self.streak = threading.Lock(), 0.0, 0
        self.found = self.errors = 0
        self.last_error = ""

    @property
    def dead(self):
        return self.streak >= 8

    def get(self, url, data=None):
        if self.dead:
            raise ConnectionError(self.name + " disabled")
        with self.lock:
            now = time.time()
            at = max(now, self.next)
            self.next = at + self.interval
        time.sleep(at - now)
        req = urllib.request.Request(url, data=data, headers={
            "User-Agent": UA, "Accept-Language": "ar,en;q=0.8", "Accept": "text/html,application/json,*/*"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read().decode("utf-8", "replace")
            self.streak = 0
            return body
        except Exception as e:
            self.errors += 1
            self.streak += 1
            self.last_error = str(e)[:80]
            if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                time.sleep(20)
            raise


ELCINEMA = Source("elcinema", 1.0)
IMDB = Source("imdb", 0.15)
TMDB = Source("tmdb", 0.5)
TVMAZE = Source("tvmaze", 0.55)
WIKI = Source("wikipedia", 0.25)
SPORTS = Source("thesportsdb", 2.2)
NAMES = Source("team-names", 0.4)
ALL = (ELCINEMA, IMDB, TMDB, TVMAZE, WIKI, SPORTS)


def same(a, b):
    """Strict title equality - a missing poster is better than a wrong one."""
    drop = lambda s: norm(re.sub(r"[\(\[].*?[\)\]]", " ", re.sub(r"^\s*(فيلم|مسلسل|برنامج|مسرحية)\s+", "", s)))
    return bool(drop(a)) and drop(a) == drop(b)


# ───────────── films / series / programmes ─────────────
def meta(page, prop):
    for pat in (rf'<meta[^>]+property="og:{prop}"[^>]+content="([^"]*)"',
                rf'<meta[^>]+content="([^"]*)"[^>]+property="og:{prop}"'):
        m = re.search(pat, page)
        if m:
            return html.unescape(m.group(1))
    return ""


def elcinema(title, lang):
    page = ELCINEMA.get("https://elcinema.com/search/?" + urllib.parse.urlencode({"q": title}))
    ids = list(dict.fromkeys(re.findall(r'href="(?:https://elcinema\.com)?/(?:en/)?work/(\d+)/', page)))
    for wid in ids[:3]:
        work = ELCINEMA.get(f"https://elcinema.com/work/{wid}/")
        # og:title looks like:  فيلم - الاسم - 2010 ...   so compare each segment
        heads = re.split(r"\s+[-–|]\s+", meta(work, "title"))
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", work, re.S)
        if h1:
            heads.append(re.sub(r"<[^>]+>|\s+", " ", html.unescape(h1.group(1))).strip())
        image = meta(work, "image")
        if "/uploads/" in image and any(same(h, title) for h in heads):
            return re.sub(r"/_\d+x\d+_", "/_315x420_", image)
    return ""


def imdb(title, lang):
    q = urllib.parse.quote(title.lower()[:60])
    data = json.loads(IMDB.get(f"https://v3.sg.media-imdb.com/suggestion/x/{q}.json"))
    for d in data.get("d", []):
        if d.get("qid") in ("movie", "tvSeries", "tvMiniSeries", "tvMovie", "tvSpecial", "short") \
                and same(d.get("l", ""), title) and d.get("i"):
            return d["i"]["imageUrl"].replace("._V1_.", "._V1_QL75_UX400_.")
    return ""


def tmdb(title, lang):
    params = {"query": title}
    if lang not in ("auto", "en"):
        params["language"] = lang  # shows the local title, so it can be compared
    page = TMDB.get("https://www.themoviedb.org/search?" + urllib.parse.urlencode(params))
    for tag in re.findall(r"<img\b[^>]*>", page):
        src = re.search(r'src="([^"]*/t/p/[^"]+?/([A-Za-z0-9]+\.(?:jpg|png)))"', tag)
        alt = re.search(r'alt="([^"]*)"', tag)
        if src and alt and same(html.unescape(alt.group(1)), title):
            return "https://image.tmdb.org/t/p/w500/" + src.group(2)
    return ""


def tvmaze(title, lang):
    for row in json.loads(TVMAZE.get("https://api.tvmaze.com/search/shows?" + urllib.parse.urlencode({"q": title}))):
        show = row.get("show") or {}
        if same(show.get("name") or "", title) and show.get("image"):
            return show["image"].get("medium", "")
    return ""


MEDIA = re.compile(r"film|movie|series|show|program|drama|sitcom|anime|cartoon|documentary|"
                   r"فيلم|مسلسل|برنامج|مسرحي|كرتون|أنمي|انمي|وثائقي", re.I)


def wikipedia(title, lang):
    wl = "ar" if lang == "ar" else "en"
    q = {"action": "query", "format": "json", "generator": "search", "gsrsearch": title, "gsrlimit": 4,
         "prop": "pageimages|description", "piprop": "thumbnail", "pithumbsize": 342, "pilicense": "any"}
    data = json.loads(WIKI.get(f"https://{wl}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(q)))
    for p in sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 9)):
        if same(p.get("title", ""), title) and MEDIA.search(p.get("title", "") + p.get("description", "")) \
                and p.get("thumbnail"):
            return p["thumbnail"]["source"]
    return ""


def title_variants(title):
    """Full title first, then without episode numbers / prefixes / sub-titles."""
    inner = re.findall(r"\(([^)\d]{3,})\)", title)  # often the original film title
    t = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    t = re.sub(r"(?i)\b(s\d+\s*(e|ep)\s*\d+|s\d+$|season\s*\d+|episode\s*\d+|ep\.\s*\d+|live|new)\b", " ", t)
    t = re.sub(r"(الحلقة|الحلقه|حلقة|الموسم|موسم|الجزء)\s*[\d٠-٩]*|\b(مباشر|مترجم|مدبلج)\b", " ", t)
    t = re.sub(r"^\s*(فيلم|مسلسل|برنامج|مسرحية|film|movie|serija|seriali|serial)\s*[:\-]?\s+", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -:|–.,")
    out = [t] + inner
    head = re.split(r"\s+[-–|]\s+|:\s+", t)[0].strip()
    if head != t and len(head) >= 4:
        out.append(head)
    t2 = re.sub(r"\s+[\d٠-٩]{1,4}$", "", t)  # "Series 12"
    if t2 != t and len(t2) >= 4:
        out.append(t2)
    return [v for v in dict.fromkeys(out) if len(v) >= 2]


def find_show(title, lang):
    chain = (elcinema, wikipedia, tmdb, imdb) if lang == "ar" else (imdb, tmdb, tvmaze, wikipedia, elcinema)
    failed = False
    for variant in title_variants(title):
        for fn in chain:
            try:
                url = fn(variant, lang)
            except Exception:
                failed = True
                continue
            if url:
                {"elcinema": ELCINEMA, "imdb": IMDB, "tmdb": TMDB, "tvmaze": TVMAZE,
                 "wikipedia": WIKI}[fn.__name__].found += 1
                return url
    if failed:
        raise ConnectionError("some sources failed")  # do not cache a miss
    return ""


# ───────────── matches ─────────────
SPORTY = re.compile(r"sport|bein|kass|كأس|الكاس|رياض|ssc|arena|^ss[- ]?\d|^sk[ \d]|dazn|eurosport|max ?sport|"
                    r"premier|liga|league|دوري|مباراة|football|futbol|nogomet|مباريات", re.I)


def teams_of(title, channel, category):
    """('Home', 'Away') if the programme is a match, else None."""
    context = f"{title} {channel} {category}"
    t = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    t = re.sub(r"(?i)^\s*(uzivo|live|direkt|drejtpërdrejt|en vivo|na żywo|مباشر)\s*[:,\-]?\s*", "", t)
    seps = r"vs\.?|v\.|ضد|×"
    if SPORTY.search(context):
        seps += r"|x|-|–"
    for part in re.split(r":\s+|,\s+|\|", t)[::-1]:
        m = re.match(rf"^\s*(.{{3,40}}?)\s+(?:{seps})\s+(.{{3,40}}?)\s*$", part, re.I)
        if m:
            a, b = (re.sub(r"^(مباراة|مباراه)\s+", "", s).strip(" .") for s in m.groups())
            if not re.search(r"\d{2}", a + b):
                return a, b
    return None


def english_name(text):
    """Team names must be Latin for TheSportsDB."""
    if not re.search(r"[^\x00-\u024f]", text):
        return text
    url = "https://translate.googleapis.com/translate_a/single?client=gtx&dt=t&sl=auto&tl=en"
    data = json.loads(NAMES.get(url, urllib.parse.urlencode({"q": text}).encode()))
    return "".join(p[0] for p in data[0] if p[0]).strip()


def find_match(home, away, date):
    api = "https://www.thesportsdb.com/api/v1/json/123/"
    home, away = english_name(home), english_name(away)
    for a, b in ((home, away), (away, home)):
        q = urllib.parse.urlencode({"e": f"{a}_vs_{b}".replace(" ", "_"), "d": date})
        for ev in json.loads(SPORTS.get(api + "searchevents.php?" + q)).get("event") or []:
            url = ev.get("strPoster") or ev.get("strThumb") or ev.get("strSquare")
            if url:
                SPORTS.found += 1
                return url
    # no artwork for this fixture: use the home team's badge
    q = urllib.parse.urlencode({"t": home})
    for team in json.loads(SPORTS.get(api + "searchteams.php?" + q)).get("teams") or []:
        if team.get("strSport") == "Soccer" and team.get("strBadge"):
            SPORTS.found += 1
            return team["strBadge"]
    return ""


# ───────────── apply to the output files ─────────────
PROG = re.compile(r'<programme start="([^"]+)" stop="[^"]+" channel="([^"]+)">(.*?)\n  </programme>', re.S)


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_cache(cache):
    CACHE_FILE.parent.mkdir(exist_ok=True)
    limit = time.time() - 120 * 86400
    CACHE_FILE.write_text(json.dumps({k: v for k, v in dict(cache).items() if v["ts"] > limit},
                                     ensure_ascii=False, sort_keys=True), encoding="utf-8")


def file_lang(path):
    return "ar" if path.name.endswith(" ar epg.xml") else "en"


def jobs_from(out, originals, cache):
    """Unique lookups, most frequent first; also the cache key of every programme."""
    jobs, keys, count = {}, {}, collections.Counter()
    for path in sorted(out.glob("* epg.xml")):
        fl = file_lang(path)
        for start, cid, body in PROG.findall(path.read_text(encoding="utf-8")):
            ref = f"{fl}|{unescape(cid)}|{start}"
            if ref not in originals:
                continue
            title, lang, channel, category = originals[ref]
            match = teams_of(title, channel, category)
            if match:
                date = f"{start[:4]}-{start[4:6]}-{start[6:8]}"
                key = f"match|{norm(match[0])}|{norm(match[1])}|{date}"
                jobs[key] = ("match", match[0], match[1], date)
            else:
                variants = title_variants(title)
                if not variants:
                    continue
                kind = "ar" if lang == "ar" else "x"
                key = f"show|{kind}|{norm(title_variants(title)[0])}"
                jobs[key] = ("show", title, lang)
            keys[ref] = key
            count[key] += 1
    retry = time.time() - 3 * 86400
    todo = [(k, jobs[k]) for k, _ in count.most_common()
            if k not in cache or (not cache[k]["url"] and cache[k]["ts"] < retry)]
    return todo, keys


def apply(out, keys, cache):
    total = with_poster = 0
    for path in sorted(out.glob("* epg.xml")):
        fl = file_lang(path)

        def block(m):
            nonlocal total, with_poster
            start, cid, body = m.groups()
            old = re.search(r"<icon src=(\"[^\"]*\"|'[^']*')/>", body)
            url = cache.get(keys.get(f"{fl}|{unescape(cid)}|{start}"), {}).get("url", "")
            if not url and old:
                url = unescape(old.group(1)[1:-1], {"&quot;": '"'})
            body = re.sub(r"\n    (<icon [^>]*/>|<poster>.*?</poster>|<poster/>)", "", body)
            total += 1
            with_poster += bool(url)
            if url:
                body += f"\n    <icon src={quoteattr(url)}/>\n    <poster>{escape(url)}</poster>"
            else:
                body += "\n    <poster/>"
            return m.group(0).replace(m.group(3), body, 1)

        path.write_text(PROG.sub(block, path.read_text(encoding="utf-8")), encoding="utf-8")
        page = out / "html" / (path.stem + ".html")
        if page.exists():
            def img(m):
                url = cache.get(keys.get(f"{fl}|{html.unescape(m.group(1))}"), {}).get("url")
                return (f'<img loading="lazy" alt="" data-k="{m.group(1)}" src="{html.escape(url)}">'
                        if url else m.group(0))
            page.write_text(re.sub(r'<div class="ph" data-k="([^"]*)"></div>', img,
                                   page.read_text(encoding="utf-8")), encoding="utf-8")
    return total, with_poster


def check():
    """Which sources answer from this machine?"""
    lines = ["## Poster sources check", "", "| source | result |", "|---|---|"]
    tests = [(ELCINEMA, lambda: elcinema("الفيل الأزرق", "ar")), (IMDB, lambda: imdb("Titanic", "en")),
             (TMDB, lambda: tmdb("Titanic", "en")), (TVMAZE, lambda: tvmaze("Friends", "en")),
             (WIKI, lambda: wikipedia("Titanic", "en")),
             (SPORTS, lambda: find_match("Arsenal", "Chelsea", "2015-04-26"))]
    for src, test in tests:
        try:
            url = test()
            lines.append(f"| {src.name} | {'OK ' + url if url else 'answered, but no poster was read'} |")
        except Exception as e:
            lines.append(f"| {src.name} | FAILED: {e} |")
    report(lines)


def report(lines):
    print("\n".join(lines), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", default=str(ROOT / "output"))
    ap.add_argument("--check", action="store_true", help="only test the sources")
    args = ap.parse_args()
    if args.check:
        return check()
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))["posters"]
    if not cfg["enabled"]:
        return
    try:
        with gzip.open(ORIGINALS, "rt", encoding="utf-8") as f:
            originals = json.load(f)
    except OSError:
        sys.exit("Run epg.py first: the posters stage needs the titles it saved.")
    cache = load_cache()
    out = Path(args.out)
    todo, keys = jobs_from(out, originals, cache)
    print(f"Posters: {len(todo)} new titles/matches to search", flush=True)
    deadline = time.time() + cfg["max_seconds"]
    done = [0]

    def run(item):
        key, job = item
        if time.time() > deadline:
            return
        try:
            url = find_match(*job[1:]) if job[0] == "match" else find_show(*job[1:])
            cache[key] = {"url": url, "ts": int(time.time())}
        except Exception:
            pass  # try again next run
        done[0] += 1
        if done[0] % 200 == 0:
            print(f"  {done[0]}/{len(todo)}", flush=True)
            save_cache(cache)

    matches = [j for j in todo if j[1][0] == "match"]
    shows = [j for j in todo if j[1][0] != "match"]
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(run, matches[:150] + shows + matches[150:]))
    save_cache(cache)
    total, with_poster = apply(out, keys, cache)
    lines = ["## Posters", "", f"{with_poster} of {total} programmes have a poster. "
             f"Searched {done[0]} of {len(todo)} new titles (the rest continue next run).", "",
             "| source | posters found | errors | last error |", "|---|---|---|---|"]
    lines += [f"| {s.name}{' (switched off)' if s.dead else ''} | {s.found} | {s.errors} | {s.last_error} |"
              for s in ALL]
    report(lines)


if __name__ == "__main__":
    main()
