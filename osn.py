#!/usr/bin/env python3
"""OSN TV guide (the same requests https://www.osn.com/ar-eg/watch/tv-schedule makes).
Requests and answers are AES encrypted; we use the openssl tool that ships with GitHub runners.
Request format taken from the open-source iptv-org/epg project.
Run `python osn.py` to test access and print the channel list."""
import base64, json, re, shutil, subprocess, time, urllib.request
from datetime import datetime, timedelta
from pathlib import Path

API = "https://www.osn.com/apidata"
KEY = "65a04b9b5591f27c837fac433274b494403e0eec5b43698060c28e1162d4460f"
IV = "b7cc0a48d6d023bc1a2a670953ec5622"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def aes(data, decrypt=False):
    if not shutil.which("openssl"):
        raise RuntimeError("openssl is not installed")
    cmd = ["openssl", "enc", "-aes-256-cbc", "-K", KEY, "-iv", IV] + (["-d"] if decrypt else [])
    return subprocess.run(cmd, input=data, capture_output=True, check=True).stdout


def call(url, payload=None):
    headers = {"User-Agent": UA, "Accept": "application/json",
               "Referer": "https://www.osn.com/ar-eg/watch/tv-schedule"}
    if payload:
        headers["X-Encrypted-Data"] = base64.b64encode(
            aes(json.dumps(payload, separators=(",", ":")).encode())).decode()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=40) as r:
                data = json.loads(r.read())
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))  # the API answers 406 when asked too fast
    if isinstance(data, dict) and data.get("encrypted"):
        data = json.loads(aes(base64.b64decode(data["encrypted"]), decrypt=True))
    return data


PLATFORMS = ["Android", "Others", "Other", "others"]


def discover_platforms():
    """Read the values of the "Android box / Others" selector from the site's own scripts."""
    found, notes = [], []
    try:
        def get(url):
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        page = get("https://www.osn.com/ar-eg/watch/tv-schedule")
        for src in list(dict.fromkeys(re.findall(r'src="(/_next/static/[^"]+\.js)"', page)))[:60]:
            js = get("https://www.osn.com" + src)
            for m in re.finditer(r"apidata/channels|platform=|boxAndroid", js):
                notes.append(js[max(0, m.start() - 300):m.end() + 300])
            found += re.findall(r"platform=([A-Za-z]+)", js)
            found += re.findall(r'value:\s*"(Others?|STB|Satellite|DTH|Cable)"', js)
    except Exception as e:
        notes.append(f"discovery failed: {e}")
    return list(dict.fromkeys(found)), notes


def channels(report_dir=None, log=print):
    """[(guid, title)] - the union of every platform on OSN's guide."""
    found, notes = discover_platforms()
    seen, error = {}, None
    for platform in dict.fromkeys(PLATFORMS + found):
        try:
            items = call(f"{API}/channels?platform={platform}")
            new = 0
            for c in items:
                if str(c["guid"]) not in seen:
                    seen[str(c["guid"])] = c["title"]
                    new += 1
            log(f"OSN platform {platform}: {len(items)} channels ({new} not seen before)")
            notes.append(f"PLATFORM {platform}: {len(items)} channels, {new} new")
        except Exception as e:
            error = e
            notes.append(f"PLATFORM {platform}: {e}")
    if report_dir:
        Path(report_dir).mkdir(parents=True, exist_ok=True)
        (Path(report_dir) / "osn_debug.txt").write_text("\n\n".join(notes)[:200000], encoding="utf-8")
    if not seen:
        raise error or RuntimeError("no channels returned")
    return list(seen.items())


def text(program, field, lang):
    return ((program.get(field) or {}).get(lang) or "").strip()


def convert(listing, lang, tz):
    p = listing.get("program") or {}
    episode = text(p, "titleLocalized", lang)
    series = text(p, "osnprogram$seriesTitleLocalized", lang)
    desc = text(p, "descriptionLocalized", lang)
    title = series or episode
    if not title:
        return None
    if series and episode and episode != series:
        desc = f"{episode} - {desc}" if desc else episode
    thumbs = p.get("thumbnails") or {}
    art = ""
    for key in (f"posterImage-{lang}", f"landscapeTitleImage-{lang}", f"landscapeImage-{lang}"):
        art = (thumbs.get(key) or {}).get("url", "")
        if art:
            break
    tags = [text(t, "titleLocalized", lang) for t in p.get("tags") or []]
    return {"start": datetime.fromtimestamp(listing["startTime"] / 1000, tz),
            "stop": datetime.fromtimestamp(listing["endTime"] / 1000, tz),
            "title": title, "desc": desc, "category": next((t for t in tags if t), ""), "poster": art}


def guides(ids, days, tz, log=print):
    """{"osn-ar": {guid: [programmes]}, "osn-en": {...}} for the wanted channels and days."""
    ids = sorted(ids)
    out = {"osn-ar": {}, "osn-en": {}}
    batch = 0
    for day in days:
        start = int(datetime.combine(day, datetime.min.time(), tz).timestamp() * 1000)
        end = int(datetime.combine(day + timedelta(1), datetime.min.time(), tz).timestamp() * 1000)
        for i in range(0, len(ids), 5):  # the API accepts 5 channels at most
            batch += 1
            try:
                data = call(f"{API}/tv-schedule-timeline?t=batch{batch}-time{start}-{end}-boxAndroid",
                            {"channelGuid": "|".join(ids[i:i + 5]), "startTime": start, "endTime": end})
            except Exception as e:
                log(f"  ! OSN {day} batch {batch}: {e}")
                continue
            for entry in (data or {}).get("entries") or []:
                guid = str(entry.get("guid"))
                for listing in entry.get("listings") or []:
                    for lang in ("ar", "en"):
                        prog = convert(listing, lang, tz)
                        if prog:
                            out[f"osn-{lang}"].setdefault(guid, {})[prog["start"]] = prog
            time.sleep(1)
    return {src: {g: [v[k] for k in sorted(v)] for g, v in chans.items()} for src, chans in out.items()}


if __name__ == "__main__":
    for guid, title in channels():
        print(guid, title)
