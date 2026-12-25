"""Work out which market/language every CHL channel belongs to, its real name,
and every name it may carry on the guide site. Everything is derived from the CHL
itself (tags, audio languages, provider, transponder neighbours) so a new CHL
file updates itself."""
import collections, csv, io, json, re, unicodedata

ARAB_CC = ["EG", "SA", "AE", "QA", "LB", "IQ", "JO", "KW", "OM", "BH", "PS", "SY", "LY", "TN", "DZ", "MA", "SD", "YE"]
# market -> (guide countries in priority order, ISO codes in iptv-org, language, name suffixes used by the site)
MARKETS = {
    "arab": (["egypt", "saudiarabia", "uae", "qatar", "palestine", "morocco"], ARAB_CC, "ar", []),
    "al": (["albania", "macedonia", "montenegro"], ["AL", "XK"], "sq", ["al"]),
    "hr": (["croatia", "bosnia"], ["HR", "BA"], "hr", ["hr"]),
    "rs": (["serbia", "montenegro", "bosnia"], ["RS", "BA", "ME"], "sr", ["rs", "srb"]),
    "si": (["slovenia"], ["SI"], "sl", ["slo", "si"]),
    "mk": (["macedonia", "serbia"], ["MK"], "mk", ["mk"]),
    "cz": (["czech", "slovakia"], ["CZ"], "cs", ["cz"]),
    "sk": (["slovakia", "czech"], ["SK"], "sk", ["sk"]),
    "bg": (["bulgaria"], ["BG"], "bg", ["bg"]),
    "ro": (["romania"], ["RO", "MD"], "ro", ["ro"]),
    "hu": (["hungary"], ["HU"], "hu", ["hu"]),
    "pl": (["poland"], ["PL"], "pl", ["pl"]),
    "it": (["italy", "switzerland"], ["IT"], "it", ["it"]),
    "fr": (["france", "switzerland"], ["FR"], "fr", ["fr"]),
    "de": (["germany", "austria", "switzerland"], ["DE", "AT"], "de", ["de"]),
    "gr": (["greece", "cyprus"], ["GR", "CY"], "el", ["gr"]),
    "es": (["spain"], ["ES"], "es", ["es"]),
    "pt": (["portugal"], ["PT"], "pt", ["pt"]),
}
NAME_TAGS = [(r"(?<!^)\b(HRV|HR|CRO)\b", "hr"), (r"\b(SRB)\b", "rs"), (r"(?<!^)\bSLO\b", "si"),
             (r"\bBH\b", "hr"), (r"(?<!^)\bCy\b", "gr")]
STRONG_PROVIDER = {"digitalb": "al", "pink": "rs", "telekom srbija": "rs", "t-ht": "hr", "a1 hr": "hr",
                   "oiv": "hr", "hdt": "hu", "skyitalia": "it", "mediaset": "it", "rai": "it",
                   "cyfrowy polsat": "pl", "tvn wbd": "pl", "vivacom": "bg", "nova": "gr"}
AUDIO = {"alb": "al", "hrv": "hr", "scr": "hr", "scc": "rs", "slv": "si", "mac": "mk", "cze": "cz", "ces": "cz",
         "slo": "sk", "slk": "sk", "bul": "bg", "rum": "ro", "ron": "ro", "hun": "hu", "pol": "pl",
         "ita": "it", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de", "gre": "gr", "ell": "gr",
         "spa": "es", "cat": "es", "por": "pt", "ara": "arab"}


def plain(s):
    """Lower-case, no accents/diacritics, unified Arabic letters."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return s.translate(str.maketrans("ةىـ", "هي "))


def norm(name):
    s = plain(name).replace("+", " plus ").replace("&", " and ").replace("_", " ")
    s = re.sub(r"\bm[ou]sa?lsa?lat\b", "mosalsalat", s)  # Moslslat / Musalsalat / Mosalsalat
    s = re.sub(r"\bhevc\s+sat\b", " ", s)
    s = re.sub(r"(?<![^\W\d_])(fhd|uhd|hd|sd|4k|hevc|h265)(?![^\W\d_])", " ", s)
    s = re.sub(r"\b(channel|قناه)\b", " ", s)
    no_tv = re.sub(r"\btv\b", " ", s)
    short = re.sub(r"[\W_]+", "", no_tv)
    if len(short) >= 2 and not short.isdigit():
        return short
    return re.sub(r"[\W_]+", "", s)


def strip_tags(name):
    for pattern, _ in NAME_TAGS:
        name = re.sub(pattern, " ", name)
    return name.strip(" .")


def market_of(name, tunings, sat_key):
    """Returns (market, how we know). tunings carry audio langs, provider and transponder stats."""
    if sat_key.startswith(("nilesat", "arabsat")):
        return "arab", "satellite"
    for pattern, m in NAME_TAGS:
        if re.search(pattern, name):
            return m, "name tag"
    providers = [t["provider"].strip().lower() for t in tunings]
    audio = {AUDIO[a] for t in tunings for a in t["audio"] if a in AUDIO}
    for p in providers:
        if p in STRONG_PROVIDER:
            return STRONG_PROVIDER[p], "provider " + p
    if any(p == "total tv" for p in providers):
        # one Balkan platform for three countries; "slo" here means Slovenian
        if "sk" in audio or "si" in audio:
            return "si", "Total TV audio"
        return ("hr", "Total TV audio") if "hr" in audio and "rs" not in audio else ("rs", "Total TV")
    if len(audio) >= 3:  # one international feed carrying many languages
        return None, "multi-language feed"
    if len(audio) == 1:
        return next(iter(audio)), "audio language"
    for t in tunings:
        top = [m for m, _ in t["tp_langs"] if not audio or m in audio]
        if top:
            return top[0], "transponder neighbours"
    for p in providers:
        if p == "canal+" and "pl" in audio:
            return "pl", "provider"
    return (sorted(audio)[0], "audio language") if audio else (None, "unknown")


def site_keys(name, market, rewrites, extra_names):
    """All normalised names to try, best first."""
    names = [name, strip_tags(name)]
    for rule in rewrites:
        if rule.get("market") in (None, market):
            new = re.sub(rule["from"], rule["to"], strip_tags(name), flags=re.I)
            if new != strip_tags(name):
                names.insert(0, new)
    suffixes = MARKETS[market][3] if market else []
    keys = []
    for n in names + extra_names:
        base = norm(n)
        for key in [base] + [norm(f"{strip_tags(n)} {s}") for s in suffixes]:
            if key and key not in keys:
                keys.append(key)
    return keys


class Directory:
    """Public channel database (iptv-org): official names, alternative names, languages."""

    def __init__(self, channels_csv, feeds_csv):
        self.by_key = collections.defaultdict(list)
        langs = collections.defaultdict(list)
        for r in csv.DictReader(io.StringIO(feeds_csv)):
            if r.get("is_main") == "TRUE":
                langs[r["channel"]] = [x for x in r.get("languages", "").split(";") if x]
        for r in csv.DictReader(io.StringIO(channels_csv)):
            if r.get("closed"):
                continue
            rec = {"name": r["name"], "alt": [a for a in r.get("alt_names", "").split(";") if a],
                   "country": r.get("country", ""), "languages": langs.get(r["id"], [])}
            for n in [rec["name"]] + rec["alt"]:
                k = norm(n)
                if len(k) >= 2:
                    self.by_key[k].append(rec)

    def find(self, keys, market):
        codes = MARKETS[market][1] if market else []
        for k in keys:
            for code in codes:
                for rec in self.by_key.get(k, []):
                    if rec["country"] == code:
                        return rec, "local"
        for k in keys:
            hits = self.by_key.get(k, [])
            if len(hits) == 1:
                return hits[0], "international"
        return None, ""
