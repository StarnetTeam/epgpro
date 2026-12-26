#!/usr/bin/env python3
"""Build per-satellite XMLTV guides (Arabic / English) from a .chl channel list and open-epg.com.
Standard library only."""
import argparse, collections, csv, gzip, html, io, json, os, re, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from zoneinfo import ZoneInfo

from identify import MARKETS, AUDIO, Directory, market_of, norm, site_keys, strip_tags
import elcinema
import osn
from translate import Translator

ROOT = Path(__file__).resolve().parent
BASE = os.environ.get("EPG_BASE", "https://www.open-epg.com").rstrip("/")
UA = "Mozilla/5.0 (compatible; chl-epg/1.0; personal EPG builder)"
CACHE = ROOT / ".cache"
LANGS = ("ar", "en")
DIRECTORY = os.environ.get("EPG_DIRECTORY") or "https://raw.githubusercontent.com/iptv-org/database/master/data"
PENDING = "برنامج (بانتظار الترجمة)"


def log(msg):
    print(msg, flush=True)


# ───────────────────────── channel list ─────────────────────────
def read_chl(path):
    """The .chl file is a stream of JSON objects written back to back."""
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    dec, i, objs = json.JSONDecoder(), 0, []
    while i < len(text):
        if text[i] in " \r\n\t\x00,":
            i += 1
            continue
        obj, i = dec.raw_decode(text, i)
        objs.append(obj)
    return objs


def load_channels(path, sats):
    objs = read_chl(path)
    sat_by_idx = {o["Index"]: o for o in objs if o.get("Type") == "sat"}
    tps = {o["Index"]: o for o in objs if o.get("Type") == "tp"}
    result = {key: {} for key in sats}
    tp_langs = {}
    for c in objs:
        if c.get("Type") == "ch":
            found = {AUDIO[a.get("Lang")] for a in c.get("Audio", []) if a.get("Lang") in AUDIO}
            tp_langs.setdefault(c.get("TPIndex"), collections.Counter()).update(found)
    for c in objs:
        if c.get("Type") != "ch" or c.get("TVType") != "TV":
            continue
        tp = tps.get(c.get("TPIndex"))
        sat = sat_by_idx.get(tp["SatIndex"]) if tp else None
        if not sat:
            continue
        for key, cfg in sats.items():
            if abs(sat["Angle"] - cfg["angle"]) <= 3:
                name = (c.get("Name") or "").strip()
                k = norm(name)
                if not k:
                    break
                entry = result[key].setdefault(k, {"name": name, "tunings": []})
                entry["tunings"].append({
                    "freq": tp.get("Freq"), "pol": tp.get("Pol"), "sr": tp.get("SR"),
                    "fec": tp.get("FEC"), "sid": c.get("SID"), "scrambled": bool(c.get("CA")),
                    "provider": c.get("Provider") or "", "audio": [a.get("Lang") for a in c.get("Audio", [])],
                    "tp_langs": tp_langs.get(c.get("TPIndex"), collections.Counter()).most_common()})
                break
    return result


# ───────────────────────── site channel lists ─────────────────────────
def index_entries(country, text, suffixes):
    """Lines look like  MBCDramaAr.eg;MBC Drama Arabic.eg  or  HBOHR.hr;HBO HR.hr"""
    for line in text.splitlines():
        if ";" not in line:
            continue
        cid, disp = (p.strip() for p in line.split(";", 1))
        name = re.sub(r"\.[a-z]{2,3}$", "", disp)
        base = re.sub(r"\.[a-z]{2,3}$", "", cid)
        hint, keys = None, {norm(name)}
        for ending, lang, word in (("Ar", "ar", "Arabic"), ("En", "en", "English")):
            if base.endswith(ending):
                hint = lang
                keys.add(norm(re.sub(rf"\s+{word}$", "", name)))
        plain_id = re.sub(r"(Ar|En)$", "", base)
        keys.add(norm(plain_id))
        keys.add(norm(re.sub(r"^20\d\d\s+", "", name)))  # "2023 Alkass 1" in the Qatar list
        for s in suffixes:  # "STAR Movies HR" is also findable as "STAR Movies" in that country
            short = re.sub(rf"\s+\(?{s}\)?$", "", name, flags=re.I)
            if short != name:
                keys.add(norm(short))
        yield {"country": country, "id": cid, "name": name, "hint": hint, "keys": keys - {""}}


# ───────────────────────── downloading ─────────────────────────
def fetch(url, timeout=60, retries=3):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404) or attempt == retries - 1:
                raise
        except Exception:
            if attempt == retries - 1:
                raise
        time.sleep(2 * (attempt + 1))


def cached(url, filename, max_age_hours):
    """The site allows 20 downloads per file per day, so reuse recent copies."""
    path = CACHE / filename
    if path.exists() and time.time() - path.stat().st_mtime < max_age_hours * 3600:
        return path.read_bytes()
    try:
        data = fetch(url)
        if data.lstrip()[:1] == b"<" and b"<html" in data[:500].lower():
            raise ValueError("got an HTML page instead of guide data")
        path.write_bytes(data)
        return data
    except Exception as e:
        if path.exists() and time.time() - path.stat().st_mtime < 36 * 3600:
            log(f"  ! {filename}: {e} (using cached copy)")
            return path.read_bytes()
        log(f"  ! {filename}: {e}")
        return None


# ───────────────────────── dates ─────────────────────────
WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
    "الاثنين": 0, "الإثنين": 0, "الثلاثاء": 1, "الاربعاء": 2, "الأربعاء": 2,
    "الخميس": 3, "الجمعة": 4, "السبت": 5, "الاحد": 6, "الأحد": 6}


def split_list(s):
    return [p.strip().lower() for p in re.split(r"[,،;]+", s or "") if p.strip()]


def parse_days(spec, today):
    days = set()
    for p in split_list(spec) or ["today", "tomorrow"]:
        if p in ("today", "اليوم", "النهارده"):
            days.add(today)
        elif p in ("tomorrow", "غدا", "بكرة", "بكره"):
            days.add(today + timedelta(1))
        elif p in WEEKDAYS:
            days.add(today + timedelta((WEEKDAYS[p] - today.weekday()) % 7))
        else:
            try:
                days.add(datetime.strptime(p, "%Y-%m-%d").date())
            except ValueError:
                sys.exit(f"Unknown day: {p!r} (use today, tomorrow, a weekday name or YYYY-MM-DD)")
    return sorted(days)


def parse_time(s):
    s = (s or "").strip()
    try:
        if len(s) > 14:
            return datetime.strptime(s.replace(" ", ""), "%Y%m%d%H%M%S%z")
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ───────────────────────── guide parsing ─────────────────────────
def parse_guide(data, wanted, days, tz):
    """Stream the XML and keep only wanted channels and selected days (low memory, fast)."""
    stream = io.BytesIO(data)
    if data[:2] == b"\x1f\x8b":
        stream = gzip.GzipFile(fileobj=stream)
    windows = [(datetime.combine(d, datetime.min.time(), tz),
                datetime.combine(d + timedelta(1), datetime.min.time(), tz)) for d in days]
    out = {}
    context = ET.iterparse(stream, events=("start", "end"))
    _, root = next(context)
    for event, el in context:
        if event != "end" or el.tag not in ("programme", "channel"):
            continue
        cid = el.get("channel")
        if el.tag == "programme" and cid in wanted:
            start, stop = parse_time(el.get("start")), parse_time(el.get("stop"))
            title = (el.findtext("title") or "").strip()
            if start and title:
                end = stop or start + timedelta(minutes=30)
                if any(start < b and end > a for a, b in windows):
                    icon = el.find("icon")
                    out.setdefault(cid, {})[start] = {
                        "start": start.astimezone(tz), "stop": end.astimezone(tz), "title": title,
                        "desc": (el.findtext("desc") or "").strip(),
                        "category": (el.findtext("category") or "").strip(),
                        "poster": icon.get("src", "") if icon is not None else ""}
        root.clear()
    return {cid: [v[k] for k in sorted(v)] for cid, v in out.items()}


def arabic_share(progs):
    hits = 0
    for p in progs:
        t = p["title"] + " " + p["desc"][:80]
        hits += len(re.findall(r"[\u0621-\u064a]", t)) > len(re.findall(r"[^\W\d_\u0600-\u06ff]", t))
    return hits / len(progs) if progs else 0


ENGLISH = {"the", "and", "of", "is", "with", "his", "her", "to", "in", "from", "this", "are", "on", "as"}
ENGLISH_SOURCES = {"osn-en", "egypt", "saudiarabia", "uae", "qatar", "palestine", "morocco"}


def guide_language(progs, cand):
    """'ar', 'en' or 'other' - judged from the text actually published."""
    fixed_language = {"elcinema": "ar", "osn-ar": "ar", "osn-en": "en"}.get(cand["country"])
    if fixed_language:  # Arabic guides keep foreign film titles in Latin letters
        return fixed_language
    if arabic_share(progs) >= 0.5:
        return "ar"
    words = re.findall(r"[^\W\d_]+", " ".join(p["desc"] for p in progs[:40]).lower())
    if len(words) >= 40:
        return "en" if sum(w in ENGLISH for w in words) / len(words) > 0.12 else "other"
    return "en" if cand["hint"] == "en" or cand["country"] in ENGLISH_SOURCES else "other"


def pick(cands, guides):
    """First (= most trusted) candidate per guide language."""
    best = {}
    for c in cands:
        progs = guides.get(c["country"], {}).get(c["id"])
        if progs:
            best.setdefault(guide_language(progs, c), (c, progs))
    return best


# ───────────────────────── saved programmes (only fetch what is missing) ─────────────────────────
STORE = CACHE / "store.json.gz"


def load_store(today, tz):
    start_of_today = datetime.combine(today, datetime.min.time(), tz)
    store = {}
    try:
        with gzip.open(STORE, "rt", encoding="utf-8") as f:
            for source, progs in json.load(f).items():
                for p in progs:
                    p["start"] = datetime.fromisoformat(p["start"]).astimezone(tz)
                    p["stop"] = datetime.fromisoformat(p["stop"]).astimezone(tz)
                kept = {p["start"]: p for p in progs if p["stop"] > start_of_today}
                if kept:
                    store[source] = kept
    except (OSError, ValueError):
        pass
    return store


def save_store(store):
    data = {src: [{**p, "start": p["start"].isoformat(), "stop": p["stop"].isoformat()}
                  for _, p in sorted(progs.items())] for src, progs in store.items()}
    with gzip.open(STORE, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


def day_bounds(day, tz):
    return (datetime.combine(day, datetime.min.time(), tz),
            datetime.combine(day + timedelta(1), datetime.min.time(), tz))


def complete(progs, day, tz):
    """A day is complete when the saved programmes reach from its start to its end."""
    a, b = day_bounds(day, tz)
    inside = [p for p in progs.values() if p["start"] < b and p["stop"] > a]
    return bool(inside) and min(p["start"] for p in inside) <= a + timedelta(hours=3) \
        and max(p["stop"] for p in inside) >= b - timedelta(hours=1)


def merge_day(saved, fresh, day, tz):
    a, b = day_bounds(day, tz)
    new = [p for p in fresh if p["start"] < b and p["stop"] > a]
    if not new:
        return False
    old = [p for p in saved.values() if a <= p["start"] < b]
    if old and max(p["stop"] for p in new) < max(p["stop"] for p in old):
        return False
    for p in old:
        del saved[p["start"]]
    for p in new:
        if p["start"] >= a or not any(q["start"] < a < q["stop"] for q in saved.values()):
            saved[p["start"]] = p
    return True


def save_originals(results):
    """Titles before translation, for the posters stage."""
    data = {}
    for (_, lang), chans in results.items():
        for c in chans:
            for p in c["programmes"]:
                ref = f"{lang}|{c['id']}|{p['start']:%Y%m%d%H%M%S %z}"
                data[ref] = [p["title"], "ar" if c["glang"] == "ar" else c["code"], c["name"], p["category"],
                             p["desc"][:400], int((p["stop"] - p["start"]).total_seconds() // 60)]
    with gzip.open(CACHE / "originals.json.gz", "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


# ───────────────────────── translation ─────────────────────────
def translate_results(results, max_seconds):
    tr = Translator(ROOT / "data" / "translations.json.gz", max_seconds)
    todo = [p for (_, lang), chans in results.items() if lang == "ar"
            for c in chans if c["glang"] != "ar" for p in [{**x, "code": c["code"]} for x in c["programmes"]]]
    todo.sort(key=lambda p: p["start"])
    one = lambda t: " ".join(t.split())[:900]
    for field in ("title", "category", "desc"):  # titles first
        items = [(one(p[field]), p["code"]) for p in todo if p[field]]
        log(f"Translating {field}: {len(set(items))} unique texts")
        tr.run(items)
    pending = 0
    for (_, lang), chans in results.items():
        if lang != "ar":
            continue
        for c in chans:
            if c["glang"] == "ar":
                continue
            for p in c["programmes"]:
                title = tr.get(one(p["title"]), c["code"])
                pending += title is None
                p["title"] = title or PENDING
                for field in ("desc", "category"):
                    p[field] = (tr.get(one(p[field]), c["code"]) or "") if p[field] else ""
    tr.save()
    return pending


def write_database(out, sats, channels, used):
    """Every channel of the five satellites with what we know about it (rebuilt from the CHL each run)."""
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "channels_db.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["satellite", "name_in_chl", "real_name", "market", "language", "decided_by",
                    "freq", "pol", "sr", "sid", "guide_source", "guide_language"])
        for s in sats:
            for k, c in sorted(channels[s].items(), key=lambda kv: kv[1]["name"].casefold()):
                m = c.get("market")
                for t in c["tunings"]:
                    w.writerow([s, c["name"], c.get("real_name", ""), m or "",
                                MARKETS[m][2] if m else "", c.get("why", ""), t["freq"], t["pol"], t["sr"],
                                t["sid"], *used.get((s, k), ("", ""))])


# ───────────────────────── OSN package ─────────────────────────
def add_osn(sats, channels, matches, wanted, overrides, out):
    """Every Nilesat / Arabsat channel that is on osn.com (both platform options) uses it."""
    package = {}
    for s in sats:
        if s.startswith(("nilesat", "arabsat")):
            for k, ch in channels[s].items():
                package[s, k] = ch
    if not package:
        return 0
    try:
        listing = osn.channels(out / "reports", log)
    except Exception as e:
        log(f"  ! OSN channel list failed (blocked from this machine?): {e}")
        return 0
    by_name = {}
    for guid, title in listing:
        by_name.setdefault(norm(title), guid)
    names = {norm(k): v for k, v in overrides.get("osn_names", {}).items() if not k.startswith("_")}
    used = {}
    for (s, k), ch in package.items():
        alias = names.get(k)
        if alias and alias.startswith("id:"):
            guid = alias[3:]
        else:
            tries = [alias] if alias else []
            tries.append(ch["name"])
            if any(t["provider"].strip().lower() == "osn" for t in ch["tunings"]):
                tries += ["Alfa " + ch["name"], "OSNtv " + ch["name"]]  # only inside OSN's own package
            guid = next((by_name[norm(t)] for t in tries if norm(t) in by_name), None)
        if not guid:
            continue
        cands = [{"country": f"osn-{lang}", "id": guid, "hint": lang} for lang in ("ar", "en")]
        matches[s, k] = cands + matches.get((s, k), [])
        for c in cands:
            wanted.setdefault(c["country"], set()).add(guid)
        used.setdefault(guid, []).append(ch["name"])
    (out / "reports").mkdir(parents=True, exist_ok=True)
    with open(out / "reports" / "osn_channels.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["osn_id", "name_on_osn", "linked_to_your_channel"])
        for guid, title in listing:
            w.writerow([guid, title, " / ".join(used.get(guid, []))])
        for (s, k), ch in package.items():
            is_osn = any(t["provider"].strip().lower() == "osn" for t in ch["tunings"])
            if is_osn and not any(ch["name"] in v for v in used.values()):
                w.writerow(["", "NOT ON OSN GUIDE", ch["name"]])
    log(f"OSN: {len(used)} of its {len(listing)} channels are linked to your channels")
    return len(used)


# ───────────────────────── elcinema (highest priority) ─────────────────────────
def add_elcinema(sats, channels, matches, wanted, out):
    """Nilesat / Arabsat channels listed in elcinema_map.json take their Arabic guide from elcinema."""
    table = json.loads((ROOT / "elcinema_map.json").read_text(encoding="utf-8"))
    by_name = {norm(n): cid for cid, v in table.items() if cid.isdigit() for n in v["chl"]}
    used = {}
    for s in sats:
        if not s.startswith(("nilesat", "arabsat")):
            continue
        for k, ch in channels[s].items():
            cid = by_name.get(k)
            if cid:
                matches[s, k] = [{"country": "elcinema", "id": cid, "hint": "ar"}] + matches.get((s, k), [])
                wanted.setdefault("elcinema", set()).add(cid)
                used.setdefault(cid, set()).add(ch["name"])
    (out / "reports").mkdir(parents=True, exist_ok=True)
    with open(out / "reports" / "elcinema_channels.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["elcinema_id", "name_on_elcinema", "linked_to_your_channel"])
        for cid, v in table.items():
            if cid.isdigit():
                w.writerow([cid, v["name"], " / ".join(sorted(used.get(cid, [])))])
        try:
            for cid, name in elcinema.channel_list().items():
                if cid not in table:
                    w.writerow([cid, name, "NEW ON SITE - add to elcinema_map.json"])
        except Exception as e:
            log(f"  ! elcinema channel list: {e}")
    log(f"elcinema: {len(used)} channels linked")


# ───────────────────────── writing ─────────────────────────
def xml_safe(s):
    return re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", str(s))


def x(s):
    return escape(xml_safe(s))


def info_line(sat, ch):
    parts = []
    if ch.get("real_name") and norm(ch["real_name"]) != norm(ch["name"]):
        sat = f"{ch['real_name']} | {sat}"
    for t in ch["tunings"]:
        enc = "مشفرة" if t["scrambled"] else "مفتوحة"
        parts.append(f"{t['freq']} {t['pol']} {t['sr']} FEC {t['fec']} SID {t['sid']} ({enc})")
    return f"{sat} | " + " ، ".join(parts)


def write_xml(path, sat, lang, channels):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv generator-info-name="chl-epg">']
    for c in channels:
        out += [f'  <channel id={quoteattr(xml_safe(c["id"]))}>',
                f'    <display-name lang="{lang}">{x(c["name"])}</display-name>',
                f'    <display-name lang="{lang}">{x(c["name"] + " | " + info_line(sat, c))}</display-name>',
                '  </channel>']
    for c in channels:
        note = xml_safe(c["name"] + " | " + info_line(sat, c)).replace("--", "- ")
        out.append(f"  <!-- ═══ {note} ═══ -->")
        for p in c["programmes"]:
            out.append(f'  <programme start="{p["start"]:%Y%m%d%H%M%S %z}" stop="{p["stop"]:%Y%m%d%H%M%S %z}" '
                       f'channel={quoteattr(xml_safe(c["id"]))}>')
            out.append(f'    <title lang="{lang}">{x(p["title"])}</title>')
            if p["desc"]:
                out.append(f'    <desc lang="{lang}">{x(p["desc"])}</desc>')
            if p["category"]:
                out.append(f'    <category lang="{lang}">{x(p["category"])}</category>')
            if p["poster"].startswith("http"):
                out.append(f'    <icon src={quoteattr(xml_safe(p["poster"]))}/>')
                out.append(f'    <poster>{x(p["poster"])}</poster>')
            else:
                out.append("    <poster/>")
            out.append("  </programme>")
    out.append("</tv>\n")
    path.write_text("\n".join(out), encoding="utf-8")


PAGE = """<!doctype html><html lang="{lang}" dir="{dir}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
:root{{color-scheme:light dark}}body{{font-family:system-ui,sans-serif;max-width:900px;margin:auto;padding:12px}}
details{{border:1px solid #8886;border-radius:8px;margin:8px 0;padding:8px 12px}}summary b{{font-size:1.1em}}
summary small{{display:block;opacity:.7}}.p{{display:flex;gap:10px;padding:8px 0;border-top:1px solid #8883}}
.p img,.ph{{width:56px;height:80px;object-fit:cover;border-radius:4px;flex:none;background:#8883}}
.p time{{opacity:.7;font-size:.85em}}.p p{{margin:4px 0;font-size:.9em}}</style></head><body><h1>{title}</h1>
"""


def write_html(path, sat, lang, channels):
    e = lambda s: html.escape(str(s), quote=True)
    out = [PAGE.format(lang=lang, dir="rtl" if lang == "ar" else "ltr", title=e(f"{sat} {lang} epg"))]
    for c in channels:
        out.append(f'<details><summary><b>{e(c["name"])}</b><small dir="auto">{e(info_line(sat, c))}</small></summary>')
        for p in c["programmes"]:
            img = (f'<img loading="lazy" alt="" src="{e(p["poster"])}">'
                   if p["poster"].startswith("http") else
                   f'<div class="ph" data-k="{e(c["id"])}|{p["start"]:%Y%m%d%H%M%S %z}"></div>')
            out.append(f'<div class="p">{img}<div dir="auto"><time dir="ltr">{p["start"]:%Y-%m-%d %H:%M} - '
                       f'{p["stop"]:%H:%M}</time><br><b>{e(p["title"])}</b><p>{e(p["desc"])}</p></div></div>')
        out.append("</details>")
    out.append("</body></html>\n")
    path.write_text("\n".join(out), encoding="utf-8")


# ───────────────────────── main ─────────────────────────
def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chl", default=str(ROOT / "channels.chl"))
    ap.add_argument("--days", default=os.environ.get("EPG_DAYS", ""))
    ap.add_argument("--sats", default=os.environ.get("EPG_SATS", ""), help="e.g. nilesat,hotbird")
    ap.add_argument("--refresh", action="store_true", default=os.environ.get("EPG_REFRESH") == "true",
                    help="ignore saved programmes and fetch every day again")
    ap.add_argument("--out", default=str(ROOT / "output"))
    args = ap.parse_args()
    started = time.time()

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    tz = ZoneInfo(cfg["timezone"])
    today = datetime.now(tz).date()

    run_days = split_list(os.environ.get("RUN_DAYS", ""))
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and run_days:
        unknown = [d for d in run_days if d not in WEEKDAYS]
        if unknown:
            sys.exit(f"RUN_DAYS has unknown names: {unknown}")
        if today.weekday() not in {WEEKDAYS[d] for d in run_days}:
            log("Today is not in RUN_DAYS - nothing to do.")
            return

    days = parse_days(args.days, today)
    sats = cfg["satellites"]
    wanted_sats = split_list(args.sats)
    if wanted_sats and wanted_sats != ["all"]:
        sats = {k: v for k, v in sats.items() if any(w in k for w in wanted_sats)}
    if not sats:
        sys.exit("No matching satellite")
    CACHE.mkdir(exist_ok=True)
    log(f"Days: {', '.join(map(str, days))}")

    channels = load_channels(args.chl, sats)
    for s in sats:
        log(f"  {s}: {len(channels[s])} TV channels in chl")

    # 1) identify every channel, then find it on the site
    overrides = json.loads((ROOT / "aliases.json").read_text(encoding="utf-8"))
    rewrites = overrides.get("rewrites", [])
    manual = {norm(k): v for k, v in overrides.get("names", {}).items()}
    with ThreadPoolExecutor(2) as pool:
        files = list(pool.map(lambda n: cached(f"{DIRECTORY}/{n}.csv", f"dir_{n}.csv", 24 * 7),
                              ("channels", "feeds")))
    directory = Directory(*[(f or b"").decode("utf-8", "replace") for f in files]) if all(files) else None

    countries = sorted({c for s in sats.values() for c in s["countries"]}
                       | {c for m in MARKETS.values() for c in m[0]})
    suffix = collections.defaultdict(set)
    for m in MARKETS.values():
        if m[3]:
            suffix[m[0][0]].update(m[3])
    with ThreadPoolExecutor(8) as pool:
        texts = dict(zip(countries, pool.map(
            lambda c: cached(f"{BASE}/merged/{c}.xml.txt", f"{c}.txt", 12), countries)))
    lookup = {}
    for c, data in texts.items():
        table = lookup.setdefault(c, {})
        for entry in index_entries(c, (data or b"").decode("utf-8", "replace"), suffix.get(c, ())):
            for k in entry["keys"]:
                table.setdefault(k, []).append(entry)

    fixed = {f"{key.split('|')[0]}|{norm(key.split('|')[1])}": v
             for key, v in overrides.get("fixed", {}).items()}
    matches, wanted = {}, {}
    for s, scfg in sats.items():
        for k, ch in channels[s].items():
            market, why = market_of(ch["name"], ch["tunings"], s)
            forced = manual.get(k)
            extra = [forced] if forced else []
            rec, scope = (None, "")
            if directory:
                rec, scope = directory.find(site_keys(ch["name"], market, rewrites, extra), market)
            if rec:
                extra += [rec["name"]] + rec["alt"]
            ch.update(market=market, why=why, real_name=rec["name"] if rec else "",
                      languages=rec["languages"] if rec else [])
            keys = site_keys(ch["name"], market, rewrites, extra)
            if forced:  # your name for the channel is tried before anything else
                keys = list(dict.fromkeys([norm(forced)] + keys))
            found, seen = [], set()
            markets = MARKETS[market][0] if market else scfg["countries"]
            if market == "arab":  # most specific name first, whichever Arab list has it
                order = [(c, key) for key in keys for c in markets]
            else:
                order = [(c, key) for c in markets for key in keys]
            pinned = fixed.get(f"{s.split()[0]}|{k}")
            if pinned is not None:  # a binding written by hand wins; "" means: no guide
                c, _, cid = pinned.partition(":")
                found = [e for es in lookup.get(c, {}).values() for e in es if e["id"] == cid][:1]
                if found:
                    wanted.setdefault(c, set()).add(cid)
                order = []
            for c, key in order:
                for entry in lookup.get(c, {}).get(key, []):
                    if (c, entry["id"]) not in seen:
                        seen.add((c, entry["id"]))
                        found.append(entry)
                        wanted.setdefault(c, set()).add(entry["id"])
            if not found and pinned is None and len(ch["name"]) >= 26:  # receivers cut long names off
                for c in (MARKETS[market][0] if market else scfg["countries"]):
                    ids = {e["id"]: e for key, es in lookup.get(c, {}).items() if key.startswith(k) for e in es}
                    if len(ids) == 1:
                        entry = next(iter(ids.values()))
                        found = [entry]
                        wanted.setdefault(c, set()).add(entry["id"])
                        break
            if found:
                matches[s, k] = found
    osn_sats = add_osn(sats, channels, matches, wanted, overrides, Path(args.out))
    add_elcinema(sats, channels, matches, wanted, Path(args.out))
    log(f"Identified markets; matched {len(matches)} channels to the site lists")
    if not wanted:
        write_database(Path(args.out), sats, channels, {})
        sys.exit("No channel matched - check the downloads above. Old output was kept.")

    # 2) keep the days we already hold; download only the countries that still miss a day
    store = {} if args.refresh else load_store(today, tz)
    need = {}
    for c, ids in wanted.items():
        for cid in ids:
            missing = [d for d in days if not complete(store.get(f"{c}:{cid}", {}), d, tz)]
            if missing:
                need.setdefault(c, {})[cid] = missing
    held = sum(len(v) for v in wanted.values()) * len(days)
    missing_total = sum(len(m) for v in need.values() for m in v.values())
    log(f"Already saved: {held - missing_total} channel-days. To fetch: {missing_total}")

    osn_guides = {}
    osn_need = {cid for c, ids in need.items() if c.startswith("osn-") for cid in ids}
    if osn_need:
        osn_days = sorted({d for c, ids in need.items() if c.startswith("osn-") for m in ids.values() for d in m})
        try:
            osn_guides = osn.guides(osn_need, osn_days, tz, log)
        except Exception as e:
            log(f"  ! OSN guide failed: {e}")

    cinema_guides = {}
    if need.get("elcinema"):
        cinema_days = {d for m in need["elcinema"].values() for d in m}
        try:
            cinema_guides = elcinema.guides(set(need["elcinema"]), cinema_days, tz, log,
                                            cfg.get("elcinema_utc_offset"), Path(args.out) / "reports")
        except Exception as e:
            log(f"  ! elcinema failed: {e}")

    def load(c):
        if c == "elcinema":
            return c, cinema_guides.get(c) or None
        if c.startswith("osn-"):
            return c, osn_guides.get(c) or None
        data = cached(f"{BASE}/files/{c}.xml.gz", f"{c}.xml.gz", 6)
        if data is None:
            return c, None
        try:
            return c, parse_guide(data, set(need[c]), days, tz)
        except Exception as e:
            log(f"  ! {c}: bad guide file: {e}")
            (CACHE / f"{c}.xml.gz").unlink(missing_ok=True)
            return c, None

    with ThreadPoolExecutor(6) as pool:
        loaded = dict(pool.map(load, need))
    added = 0
    for c, ids in need.items():
        for cid, missing in ids.items():
            fresh = (loaded.get(c) or {}).get(cid)
            if fresh:
                saved = store.setdefault(f"{c}:{cid}", {})
                added += sum(merge_day(saved, fresh, d, tz) for d in missing)
    save_store(store)
    log(f"Added {added} new channel-days")

    guides = {}
    windows = [day_bounds(d, tz) for d in days]
    for c, ids in wanted.items():
        for cid in ids:
            progs = [p for _, p in sorted(store.get(f"{c}:{cid}", {}).items())
                     if any(p["start"] < b and p["stop"] > a for a, b in windows)]
            if progs:
                guides.setdefault(c, {})[cid] = progs
    if not guides:
        sys.exit("All guide downloads failed. Old output was kept.")

    # 3) assemble: Arabic guide as is; English kept and translated; any other language Arabic only
    results, unmatched, got_days, used = {}, {}, set(), {}
    for s in sats:
        rows = {"ar": [], "en": []}
        for k, ch in sorted(channels[s].items(), key=lambda kv: kv[1]["name"].casefold()):
            best = pick(matches.get((s, k), []), guides)
            if not best:
                continue
            cid = f"{k}.{ch['tunings'][0]['sid']}.{s.split()[0]}"
            src_lang = next(g for g in ("ar", "en", "other") if g in best)
            chosen = {"ar": src_lang}
            if "en" in best:
                chosen["en"] = "en"
            for lang, glang in chosen.items():
                src, progs = best[glang]
                got_days.update(p["start"].date() for p in progs)
                code = "en" if glang == "en" else MARKETS[ch["market"]][2] if ch["market"] else "auto"
                if code == "ar":
                    code = "auto"
                rows[lang].append({**ch, "id": cid, "glang": glang, "code": code,
                                   "programmes": [dict(p) for p in progs]})
            src = best[src_lang][0]
            used[s, k] = (f"{src['country']}:{src['id']}", src_lang)
        results[s, "ar"], results[s, "en"] = rows["ar"], rows["en"]
        unmatched[s] = [c for k, c in channels[s].items() if (s, k) not in used]
    write_database(Path(args.out), sats, channels, used)
    if not any(results.values()):
        sys.exit("No programmes for the selected days (the site publishes about 2 days). Old output was kept.")

    save_originals(results)
    pending = translate_results(results, cfg["translation"]["max_seconds"])

    out = Path(args.out)
    for sub in ("", "html", "reports"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    summary = ["## EPG", "", f"Days: {', '.join(map(str, days))}", "",
               "| satellite | in chl | Arabic | English | no guide |", "|---|---|---|---|---|"]
    for s, scfg in sats.items():
        from_osn = s.startswith(("nilesat", "arabsat")) and any(c == "elcinema" or c.startswith("osn-") for c in guides)
        if not from_osn and not any(c in guides for c in scfg["countries"]):
            log(f"  ! {s}: no source downloaded, keeping old files")
            continue
        for lang in LANGS:
            write_xml(out / f"{s} {lang} epg.xml", s, lang, results[s, lang])
            write_html(out / "html" / f"{s} {lang} epg.html", s, lang, results[s, lang])
        with open(out / "reports" / f"{s} unmatched.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["name", "tuning"])
            for c in sorted(unmatched[s], key=lambda c: c["name"].casefold()):
                w.writerow([c["name"], info_line(s, c)])
        summary.append(f"| {s} | {len(channels[s])} | {len(results[s, 'ar'])} | "
                       f"{len(results[s, 'en'])} | {len(unmatched[s])} |")
    missing = [str(d) for d in days if d not in got_days]
    if missing:
        summary += ["", f"**No data published for:** {', '.join(missing)}"]
    failed = sorted(c for c in set(countries) if texts[c] is None or (c in need and loaded.get(c) is None))
    if failed:
        summary += ["", f"**Failed downloads:** {', '.join(failed)}"]
    if pending:
        summary += ["", f"**Programmes still waiting for translation:** {pending} (run again to finish)"]
    summary += ["", f"Finished in {time.time() - started:.0f}s"]
    log("\n".join(summary))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write("\n".join(summary) + "\n")


if __name__ == "__main__":
    main()
