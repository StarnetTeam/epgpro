"""Free translation to Arabic (no API key) with a persistent cache."""
import gzip, json, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0"
MAX_CHARS = 3500


def google(text, source):
    body = urllib.parse.urlencode({"q": text}).encode()
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&dt=t&tl=ar&sl="
           + urllib.parse.quote(source))
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.load(r)
    return "".join(part[0] for part in data[0] if part[0])


def mymemory(text, source):
    if source == "auto" or len(text) > 450:
        raise ValueError("not supported by fallback")
    url = "https://api.mymemory.translated.net/get?" + urllib.parse.urlencode(
        {"q": text, "langpair": f"{source}|ar"})
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
        data = json.load(r)
    if str(data.get("responseStatus")) != "200":
        raise ValueError(data.get("responseDetails"))
    return data["responseData"]["translatedText"]


class Translator:
    def __init__(self, path, max_seconds):
        self.path, self.max_seconds = path, max_seconds
        try:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                self.cache = json.load(f)
        except (OSError, ValueError):
            self.cache = {}
        self.lock = threading.Lock()
        self.failures = 0
        self.next_slot = 0.0

    @staticmethod
    def key(text, source):
        return f"{source}|{text}"

    def get(self, text, source):
        hit = self.cache.get(self.key(text, source))
        if not hit:
            return None
        hit[1] = int(time.time())
        return hit[0]

    def _pause(self):
        with self.lock:
            now = time.time()
            at = max(now, self.next_slot)
            self.next_slot = at + 0.35
        time.sleep(at - now)

    def _store(self, source, texts, results):
        with self.lock:
            for t, r in zip(texts, results):
                if r.strip():
                    self.cache[self.key(t, source)] = [r.strip(), int(time.time())]

    def _batch(self, source, texts, deadline):
        if time.time() > deadline or self.failures > 15:
            return
        self._pause()
        try:
            lines = google("\n".join(texts), source).split("\n")
            self.failures = 0
            if len(lines) == len(texts):
                self._store(source, texts, lines)
            elif len(texts) > 1:  # lines got merged: split the batch and retry
                half = len(texts) // 2
                self._batch(source, texts[:half], deadline)
                self._batch(source, texts[half:], deadline)
            else:
                self._store(source, texts, [" ".join(lines)])
        except Exception:
            self.failures += 1
            if len(texts) == 1:
                try:
                    self._store(source, texts, [mymemory(texts[0], source)])
                except Exception:
                    pass
            time.sleep(min(2 * self.failures, 20))

    def run(self, items):
        """items: iterable of (text, source_language), most important first."""
        deadline = time.time() + self.max_seconds
        todo = {}
        for text, source in dict.fromkeys(items):
            if text and self.get(text, source) is None:
                todo.setdefault(source, []).append(text)
        batches = []
        for source, texts in todo.items():
            batch, size = [], 0
            for t in texts:
                if batch and size + len(t) > MAX_CHARS:
                    batches.append((source, batch))
                    batch, size = [], 0
                batch.append(t)
                size += len(t) + 1
            if batch:
                batches.append((source, batch))
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda b: self._batch(b[0], b[1], deadline), batches))

    def save(self):
        limit = time.time() - 30 * 86400
        self.cache = {k: v for k, v in self.cache.items() if v[1] > limit}
        self.path.parent.mkdir(exist_ok=True)
        with gzip.open(self.path, "wt", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False)
