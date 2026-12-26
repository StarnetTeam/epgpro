#!/usr/bin/env python3
"""LAST STAGE: find a poster for every programme in output/*.xml and add it to the files.
Sources need no sign-up: elcinema, IMDb, TMDB (public search page), TVmaze, Wikipedia,
TheSportsDB (its public free key) for matches."""
import argparse, collections, csv, gzip, html, json, os, re, sys, threading, time, urllib.parse
import urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import quoteattr, escape, unescape

from identify import norm

ROOT = Path(__file__).resolve().parent
LIBRARY = ROOT / "data" / "posters_library.json"   # every poster ever found, never expires
FIXES = ROOT / "data" / "poster_fixes.json"        # your corrections: "title": "url" or "" (never)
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


class Ambiguous(Exception):
    """Several different works share this exact title and nothing tells them apart."""


class Hint:
    """What the guide itself says about the programme."""

    def __init__(self, kind="any", year=0, desc=""):
        self.kind, self.year, self.desc = kind, year, desc


SERIES_MARK = re.compile(r"(?i)\bs\d+\s*(e|ep)\s*\d+|season\s*\d+|episode|\bep\.?\s*\d+|مسلسل|الحلقة|حلقة|الموسم|"
                         r"series|serial|serija|seriali|sitcom|telenovela")
FILM_MARK = re.compile(r"(?i)فيلم|\bfilm\b|\bmovie\b|\bfilmi?\b|cinema|aflam|أفلام")


def hint_of(title, category, desc, channel, minutes):
    text = f"{title} {category}"
    if SERIES_MARK.search(text):
        kind = "series"
    elif FILM_MARK.search(text) or (minutes >= 80 and FILM_MARK.search(channel)):
        kind = "film"
    else:
        kind = "any"
    m = re.search(r"\((19[3-9]\d|20[0-3]\d)\)", f"{title} {desc}") or \
        re.search(r"(?:سنة|عام|إنتاج|year|godina|viti)\D{0,6}(19[3-9]\d|20[0-3]\d)", f"{category} {desc}", re.I)
    return Hint(kind, int(m.group(1)) if m else 0, desc)


def choose(cands, hint):
    """cands: dicts(url, kind, year, rank, people). Returns a url only when we can tell which work it is."""
    pool = [c for c in cands if hint.kind == "any" or c["kind"] in (hint.kind, "?")]
    if hint.year:
        pool = [c for c in pool if not c["year"] or abs(c["year"] - hint.year) <= 1]
    if not pool:
        return ""
    if len({c["url"] for c in pool}) == 1:
        return pool[0]["url"]
    if hint.year:
        exact = [c for c in pool if c["year"] == hint.year]
        if len(exact) == 1:
            return exact[0]["url"]
    cast = [c for c in pool if any(len(n) > 6 and n.lower() in hint.desc.lower() for n in c["people"])]
    if len(cast) == 1:
        return cast[0]["url"]
    ranked = sorted((c for c in pool if c["rank"]), key=lambda c: c["rank"])
    if len(ranked) == 1 or (len(ranked) > 1 and ranked[0]["rank"] * 5 < ranked[1]["rank"]):
        return ranked[0]["url"]  # one is far better known than all the others
    raise Ambiguous


def elcinema(title, lang, hint):
    page = ELCINEMA.get("https://elcinema.com/search/?" + urllib.parse.urlencode({"q": title}))
    ids = list(dict.fromkeys(re.findall(r'href="(?:https://elcinema\.com)?/(?:en/)?work/(\d+)/', page)))
    cands = []
    for wid in ids[:5]:
        work = ELCINEMA.get(f"https://elcinema.com/work/{wid}/")
        og = meta(work, "title")
        heads = re.split(r"\s+[-–|]\s+", og)
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", work, re.S)
        if h1:
            heads.append(re.sub(r"<[^>]+>|\s+", " ", html.unescape(h1.group(1))).strip())
        image = meta(work, "image")
        if "/uploads/" in image and any(same(h, title) for h in heads):
            year = re.search(r"\b(19[3-9]\d|20[0-3]\d)\b", og)
            kind = "series" if "مسلسل" in og else "film" if "فيلم" in og else "?"
            cands.append({"url": re.sub(r"/_\d+x\d+_", "/_315x420_", image), "kind": kind,
                          "year": int(year.group(1)) if year else 0, "rank": 0, "people": []})
    return choose(cands, hint)


def imdb(title, lang, hint):
    q = urllib.parse.quote(title.lower()[:60])
    data = json.loads(IMDB.get(f"https://v3.sg.media-imdb.com/suggestion/x/{q}.json"))
    kinds = {"movie": "film", "tvMovie": "film", "short": "film", "tvSeries": "series",
             "tvMiniSeries": "series", "tvSpecial": "?"}
    cands = [{"url": d["i"]["imageUrl"].replace("._V1_.", "._V1_QL75_UX400_."), "kind": kinds[d["qid"]],
              "year": d.get("y", 0), "rank": d.get("rank", 0), "people": d.get("s", "").split(", ")}
             for d in data.get("d", [])
             if d.get("qid") in kinds and d.get("i") and same(d.get("l", ""), title)]
    return choose(cands, hint)


def tmdb(title, lang, hint):
    params = {"query": title}
    if lang not in ("auto", "en"):
        params["language"] = lang
    page = TMDB.get("https://www.themoviedb.org/search?" + urllib.parse.urlencode(params))
    cands = []
    for m in re.finditer(r"<img\b[^>]*>", page):
        src = re.search(r'src="[^"]*/t/p/[^"]+?/([A-Za-z0-9]+\.(?:jpg|png))"', m.group(0))
        alt = re.search(r'alt="([^"]*)"', m.group(0))
        if src and alt and same(html.unescape(alt.group(1)), title):
            before = page[max(0, m.start() - 600):m.start()]
            links = re.findall(r'href="/(movie|tv)/', before)
            after = re.search(r"\b(19[3-9]\d|20[0-3]\d)\b", page[m.end():m.end() + 500])
            cands.append({"url": "https://image.tmdb.org/t/p/w500/" + src.group(1),
                          "kind": {"movie": "film", "tv": "series"}.get(links[-1], "?") if links else "?",
                          "year": int(after.group(1)) if after else 0, "rank": 0, "people": []})
    return choose(cands, hint)


def tvmaze(title, lang, hint):
    if hint.kind == "film":
        return ""  # TVmaze only knows TV shows
    rows = json.loads(TVMAZE.get("https://api.tvmaze.com/search/shows?" + urllib.parse.urlencode({"q": title})))
    cands = []
    for row in rows:
        show = row.get("show") or {}
        if same(show.get("name") or "", title) and show.get("image"):
            cands.append({"url": show["image"].get("medium", ""), "kind": "series",
                          "year": int((show.get("premiered") or "0")[:4]), "rank": 0, "people": []})
    return choose(cands, Hint("any", hint.year, hint.desc))


MEDIA = re.compile(r"film|movie|series|show|program|drama|sitcom|anime|cartoon|documentary|"
                   r"فيلم|مسلسل|برنامج|مسرحي|كرتون|أنمي|انمي|وثائقي", re.I)


def wikipedia(title, lang, hint):
    wl = "ar" if lang == "ar" else "en"
    q = {"action": "query", "format": "json", "generator": "search", "gsrsearch": title, "gsrlimit": 6,
         "prop": "pageimages|description", "piprop": "thumbnail", "pithumbsize": 342, "pilicense": "any"}
    data = json.loads(WIKI.get(f"https://{wl}.wikipedia.org/w/api.php?" + urllib.parse.urlencode(q)))
    cands = []
    for p in sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 9)):
        label = p.get("title", "") + " " + p.get("description", "")
        if same(p.get("title", ""), title) and MEDIA.search(label) and p.get("thumbnail"):
            year = re.search(r"\b(19[3-9]\d|20[0-3]\d)\b", label)
            kind = "series" if re.search(r"series|مسلسل", label, re.I) else \
                "film" if re.search(r"film|movie|فيلم", label, re.I) else "?"
            cands.append({"url": p["thumbnail"]["source"], "kind": kind,
                          "year": int(year.group(1)) if year else 0, "rank": 0, "people": []})
    return choose(cands, hint)


GENERIC = {norm(t) for t in (
    "news|the news|film|movie|movies|cinema|series|serial|sport|sports|music|program|programme|to be announced|"
    "teleshopping|tele shopping|info|informacije|lajme|vijesti|dnevnik|wiadomości|telejornal|noticias|"
    "الأخبار|أخبار|نشرة الأخبار|موجز الأخبار|فيلم|فيلم عربي|فيلم أجنبي|مسلسل|برنامج|منوعات|أغاني|"
    "القرآن الكريم|قرآن كريم|الأذان|فاصل|إعلانات").split("|")}


def title_variants(title):
    """The full title (without episode numbers). A shorter head is added only by find_show for series."""
    inner = [v for v in re.findall(r"\(([^)\d]{4,})\)", title) if re.search(r"[A-Za-z]{4}", v)]
    t = re.sub(r"[\(\[].*?[\)\]]", " ", title)
    t = re.sub(r"(?i)\b(s\d+\s*(e|ep)\s*\d+|s\d+$|season\s*\d+|episode\s*\d+|ep\.\s*\d+|live|new)\b", " ", t)
    t = re.sub(r"(الحلقة|الحلقه|حلقة|الموسم|موسم)\s*[\d٠-٩]*|\b(مباشر|مترجم|مدبلج)\b", " ", t)
    t = re.sub(r"^\s*(فيلم|مسلسل|برنامج|مسرحية|film|movie|serija|seriali|serial)\s*[:\-]?\s+", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -:|–.,")
    return [v for v in dict.fromkeys([t] + inner) if len(v) >= 2 and norm(v) not in GENERIC]


SOURCES = {}


def find_show(title, lang, hint):
    """(url, source name, searched title). Raises Ambiguous or ConnectionError."""
    chain = (elcinema, wikipedia, tmdb, imdb) if lang == "ar" else (imdb, tmdb, tvmaze, wikipedia, elcinema)
    variants = [(v, hint) for v in title_variants(title)]
    head = re.split(r"\s+[-–|]\s+|:\s+", variants[0][0])[0] if variants else ""
    if hint.kind == "series" and variants and head != variants[0][0] and len(head) >= 4:
        variants.append((head, Hint("series", hint.year, hint.desc)))  # "Show - episode title"
    failed = ambiguous = False
    for variant, h in variants:
        for fn in chain:
            try:
                url = fn(variant, lang, h)
            except Ambiguous:
                ambiguous = True
                continue
            except Exception:
                failed = True
                continue
            if url:
                SOURCES[fn.__name__].found += 1
                return url, fn.__name__, variant
    if failed:
        raise ConnectionError("some sources failed")  # do not remember a miss
    if ambiguous:
        raise Ambiguous
    return "", "", ""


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


def same_team(a, b):
    a, b = norm(a), norm(b)
    return bool(a and b) and (a in b or b in a)


def find_match(home, away, date):
    """Artwork of this very fixture only: both teams and the date must agree."""
    api = "https://www.thesportsdb.com/api/v1/json/123/"
    home, away = english_name(home), english_name(away)
    wanted = datetime.strptime(date, "%Y-%m-%d")
    for a, b in ((home, away), (away, home)):
        q = urllib.parse.urlencode({"e": f"{a}_vs_{b}".replace(" ", "_"), "d": date})
        for ev in json.loads(SPORTS.get(api + "searchevents.php?" + q)).get("event") or []:
            day = ev.get("dateEvent") or ""
            if not day or abs((datetime.strptime(day, "%Y-%m-%d") - wanted).days) > 1:
                continue
            if not (same_team(ev.get("strHomeTeam"), a) and same_team(ev.get("strAwayTeam"), b)):
                continue
            url = ev.get("strPoster") or ev.get("strThumb") or ev.get("strSquare")
            if url:
                SPORTS.found += 1
                return url, "thesportsdb", f"{a} vs {b} {day}"
    return "", "", ""


# ───────────── apply to the output files ─────────────
PROG = re.compile(r'<programme start="([^"]+)" stop="[^"]+" channel="([^"]+)">(.*?)\n  </programme>', re.S)


def load_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_library(library):
    """The library only grows: found posters are kept for good."""
    LIBRARY.parent.mkdir(exist_ok=True)
    data = dict(library)
    tmp = LIBRARY.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=0), encoding="utf-8")
    tmp.replace(LIBRARY)
    with open(LIBRARY.with_suffix(".csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["title", "searched_as", "source", "poster"])
        for v in sorted((v for v in data.values() if v["url"]), key=lambda v: v.get("title", "")):
            w.writerow([v.get("title", ""), v.get("as", ""), v.get("source", ""), v["url"]])


def file_lang(path):
    return "ar" if path.name.endswith(" ar epg.xml") else "en"


def jobs_from(out, originals, library):
    """Unique lookups, most frequent first; also the library key of every programme."""
    jobs, keys, count = {}, {}, collections.Counter()
    learned = collections.defaultdict(set)  # artwork already shipped by elcinema / OSN
    fixes = {norm(k): v for k, v in load_json(FIXES).items() if not k.startswith("_")}
    for path in sorted(out.glob("* epg.xml")):
        fl = file_lang(path)
        for start, cid, body in PROG.findall(path.read_text(encoding="utf-8")):
            ref = f"{fl}|{unescape(cid)}|{start}"
            if ref not in originals:
                continue
            art = re.search(r"<icon src=\"([^\"]+)\"/>", body)
            if art:  # remember it in the library for other channels and later days
                title, lang, channel, category, desc, minutes = originals[ref]
                variants = title_variants(title)
                if variants and not teams_of(title, channel, category):
                    hint = hint_of(title, category, desc, channel, minutes)
                    learned[f"src|{norm(variants[0])}|{hint.year or ''}"].add((unescape(art.group(1)), title, hint.kind))
                continue
            title, lang, channel, category, desc, minutes = originals[ref]
            match = teams_of(title, channel, category)
            if match:
                date = f"{start[:4]}-{start[4:6]}-{start[6:8]}"
                key = f"match|{norm(match[0])}|{norm(match[1])}|{date}"
                jobs[key] = ("match", title, (match[0], match[1], date))
            else:
                variants = title_variants(title)
                if not variants:
                    continue
                hint = hint_of(title, category, desc, channel, minutes)
                kind = "ar" if lang == "ar" else "x"
                key = f"show|{kind}|{norm(variants[0])}|{hint.kind}|{hint.year or ''}"
                jobs[key] = ("show", title, (title, lang, hint))
            fix = fixes.get(norm(title))
            if fix is not None:
                library[key] = {"url": fix, "ts": int(time.time()), "title": title, "source": "manual"}
            keys[ref] = key
            count[key] += 1
    for key, seen in learned.items():
        urls = {u for u, _, _ in seen}
        url, title, kind = sorted(seen)[0]
        if len(urls) == 1 or all(k == "series" for _, _, k in seen):
            library.setdefault(key, {"url": url, "ts": int(time.time()), "title": title, "source": "guide"})
        else:  # different pictures under one title: not safe to reuse
            library[key] = {"url": "", "ts": int(time.time()), "title": title, "source": "manual"}
    for key, job in jobs.items():
        if job[0] == "show" and not library.get(key, {}).get("url"):
            _, _, norm_title, _, year = key.split("|")
            saved = library.get(f"src|{norm_title}|{year}")
            if saved and saved["url"]:
                library[key] = {**saved, "ts": int(time.time())}
    retry = time.time() - 3 * 86400
    todo = [(k, jobs[k]) for k, _ in count.most_common()
            if k not in library or (not library[k]["url"] and library[k]["ts"] < retry
                                    and library[k].get("source") != "manual")]
    reused = sum(1 for k in count if library.get(k, {}).get("url"))
    return todo, keys, jobs, count, reused


def write_missing(out, jobs, count, library):
    (out / "reports").mkdir(exist_ok=True)
    with open(out / "reports" / "no_poster.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["title", "times", "reason"])
        for key, n in count.most_common():
            entry = library.get(key)
            if not entry:
                w.writerow([jobs[key][1], n, "not searched yet / source error"])
            elif not entry["url"]:
                w.writerow([jobs[key][1], n, entry.get("why", "not found")])


def apply(out, keys, cache):
    total = with_poster = 0
    for path in sorted(out.glob("* epg.xml")):
        fl = file_lang(path)

        def block(m):
            nonlocal total, with_poster
            start, cid, body = m.groups()
            old = re.search(r"<icon src=(\"[^\"]*\"|'[^']*')/>", body)
            if old:
                url = unescape(old.group(1)[1:-1], {"&quot;": '"'})
            else:
                url = cache.get(keys.get(f"{fl}|{unescape(cid)}|{start}"), {}).get("url", "")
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
    film = Hint("film", 1997)
    tests = [(ELCINEMA, lambda: elcinema("الفيل الأزرق", "ar", Hint("film", 2014))),
             (IMDB, lambda: imdb("Titanic", "en", film)), (TMDB, lambda: tmdb("Titanic", "en", film)),
             (TVMAZE, lambda: tvmaze("Friends", "en", Hint("series", 1994))),
             (WIKI, lambda: wikipedia("Titanic", "en", film)),
             (SPORTS, lambda: find_match("Arsenal", "Chelsea", "2015-04-26")[0])]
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


SOURCES.update(elcinema=ELCINEMA, imdb=IMDB, tmdb=TMDB, tvmaze=TVMAZE, wikipedia=WIKI)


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
    library = load_json(LIBRARY)
    out = Path(args.out)
    todo, keys, jobs, count, reused = jobs_from(out, originals, library)
    print(f"Posters: {reused} titles taken from the library, {len(todo)} to search", flush=True)
    deadline = time.time() + cfg["max_seconds"]
    done = [0]
    lock = threading.Lock()

    def run(item):
        key, (kind, title, params) = item
        if time.time() > deadline:
            return
        entry = {"url": "", "ts": int(time.time()), "title": title}
        try:
            entry["url"], entry["source"], entry["as"] = (find_match if kind == "match" else find_show)(*params)
        except Ambiguous:
            entry["why"] = "several works share this title"
        except Exception:
            return  # try again next run
        with lock:
            library[key] = entry
            done[0] += 1
            if done[0] % 200 == 0:
                print(f"  {done[0]}/{len(todo)}", flush=True)
                save_library(library)

    matches = [j for j in todo if j[1][0] == "match"]
    shows = [j for j in todo if j[1][0] != "match"]
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(run, matches[:150] + shows + matches[150:]))
    save_library(library)
    write_missing(out, jobs, count, library)
    total, with_poster = apply(out, keys, library)
    lines = ["## Posters", "", f"{with_poster} of {total} programmes have a poster. "
             f"{reused} titles reused from the library, searched {done[0]} of {len(todo)} new ones "
             "(the rest continue next run). Titles without a poster: output/reports/no_poster.csv", "",
             "| source | posters found | errors | last error |", "|---|---|---|---|"]
    lines += [f"| {s.name}{' (switched off)' if s.dead else ''} | {s.found} | {s.errors} | {s.last_error} |"
              for s in ALL]
    report(lines)


if __name__ == "__main__":
    main()
