import json
import os
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

PROPERTIES_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([:=#! ]))")
RESOLUTION = re.compile(r"\b(2160p|4k|uhd|1080p|720p|480p)\b", re.I)
BRAZILIAN = re.compile(r"\b(?:pt.br|por.br|portuguese \(brazil\)|brasileir[oa]|brazilian|dublad[oa])\b|🇧🇷")
PORTUGUESE = re.compile(r"\b(?:portugues|portuguese|pt.audio|audio.pt)\b|🇵🇹")
EUROPEAN = re.compile(r"\b(?:pt.pt|por.pt|portugues europeu|portuguese \(portugal\))\b")
SUBTITLES = re.compile(r"\b(?:legendas?|legendad[oa]|subbed|subtitles?)\b")
HEIGHTS = {"4k": 2160, "uhd": 2160, "2160p": 2160, "1080p": 1080, "720p": 720, "480p": 480}


@dataclass(frozen=True)
class Candidate:
    url: str
    resolution: int
    portuguese: int
    cached: bool
    dual: bool
    edition: str
    release: str


@dataclass(frozen=True)
class SourceChoice:
    native: bool = False
    pairs: tuple = ()


def read_properties(path):
    try:
        lines = path.read_text(encoding="latin-1").splitlines()
    except OSError:
        return {}

    properties = {}
    for line in lines:
        if not line or line.startswith(("#", "!")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = PROPERTIES_ESCAPE.sub(lambda match: (
            chr(int(match[1], 16)) if match[1] else match[2]
        ), value)
        try:
            properties[key] = json.loads(value)
        except ValueError:
            continue
    return properties


def https_parts(value):
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    try:
        parts = urlsplit(value)
        if parts.hostname and not parts.username and not parts.password:
            if parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
                return parts
    except ValueError:
        pass
    return None


def configured_sources(profile_dir):
    if profile_dir is None:
        return []
    profiles = read_properties(profile_dir / "nuvio_profiles.properties").get("profiles", {})
    active = profiles.get("activeProfileIndex", 1)
    if any(p.get("profile_index") == active and p.get("uses_primary_addons") for p in profiles.get("profiles", [])):
        active = 1
    properties = read_properties(profile_dir / "nuvio_addons.properties")
    enabled = properties.get(f"addon_enabled_states_{active}", {})
    urls = properties.get(f"installed_addon_urls_{active}", [])
    return list(dict.fromkeys(url for url in urls if https_parts(url) and enabled.get(url, True)))


def find_resolution(*labels):
    for label in labels:
        if match := RESOLUTION.search(label):
            return HEIGHTS[match[1].lower()]
    return 0


def candidate(stream):
    if not isinstance(stream, dict):
        return None
    url = stream.get("url")
    if not https_parts(url):
        return None
    hints = stream.get("behaviorHints") or {}
    if not isinstance(hints, dict) or hints.get("proxyHeaders"):
        return None
    name, title, description, file = (
        value if isinstance(value, str) else ""
        for value in (stream.get("name"), stream.get("title"), stream.get("description"), hints.get("filename"))
    )
    resolution = find_resolution(name, file, title, description)
    if not resolution:
        return None
    label = " ".join((name, title, description, file)).lower()
    label = "".join(char for char in unicodedata.normalize("NFD", label) if not unicodedata.combining(char))
    language = 0
    if not EUROPEAN.search(label) and (not SUBTITLES.search(label) or re.search(r"\b(?:dublad[oa]|dual.audio)\b", label)):
        if BRAZILIAN.search(label):
            language = 2
        elif PORTUGUESE.search(label):
            language = 1
    edition = ""
    if re.search(r"\b(?:extended|extendid[ao]|estendid[ao])\b", label):
        edition = "extended"
    elif re.search(r"\b(?:international.cut|corte.internacional)\b", label):
        edition = "international"
    elif re.search(r"\b(?:theatrical.cut|corte.de.cinema)\b", label):
        edition = "theatrical"
    release = file.strip().casefold() or url
    return Candidate(url, resolution, language, "[tb+]" in label, bool(re.search(r"\bdual\b", label)), edition, release)


def choose_sources(streams):
    results = [choice for stream in streams if (choice := candidate(stream))]
    # Some providers use the Portugal flag for any Portuguese, including archive listings.
    if any(item.resolution == 2160 and item.portuguese == 2 for item in results):
        return SourceChoice(native=True)
    videos = {}
    donors = {}
    for item in results:
        if item.resolution == 2160 and item.cached:
            videos.setdefault(item.release, item)
        elif item.resolution < 2160 and item.portuguese:
            previous = donors.get(item.release)
            if previous is None or (item.cached, item.portuguese) > (previous.cached, previous.portuguese):
                donors[item.release] = item

    matches = [
        (video, dub)
        for video in list(videos.values())[:16]
        for dub in list(donors.values())[:16]
        if not (video.edition and dub.edition and video.edition != dub.edition)
    ]
    matches.sort(
        key=lambda pair: (
            bool(pair[0].edition and pair[0].edition == pair[1].edition),
            pair[1].cached, pair[1].dual, pair[1].portuguese, pair[1].resolution,
        ),
        reverse=True,
    )

    pairs = []
    used = {}
    for video, dub in matches:
        pair = (video.url, dub.url)
        if pair not in pairs and used.get(video.release, 0) < 2:
            pairs.append(pair)
            used[video.release] = used.get(video.release, 0) + 1
        if len(pairs) == 4:
            break
    return SourceChoice(pairs=tuple(pairs))


def direct_media_url(url):
    if not url.startswith("https://"):
        return url
    request = Request(url, headers={"Range": "bytes=0-0", "User-Agent": "Dublagem-4K-Local/0.2"})
    with urlopen(request, timeout=8) as response:
        direct = response.geturl()
    if not https_parts(direct):
        raise ValueError("A fonte não retornou um endereço HTTPS.")
    return direct


def fetch_streams(manifest, media_type, identifier):
    parts = urlsplit(manifest)
    base = parts.path.removesuffix("/manifest.json").rstrip("/")
    path = f"{base}/stream/{media_type}/{identifier}.json"
    url = urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))
    try:
        request = Request(url, headers={"User-Agent": "Dublagem-4K-Local/0.2", "Accept": "application/json"})
        with urlopen(request, timeout=4) as response:
            payload = json.loads(response.read(4 * 1024 * 1024 + 1))
        streams = payload.get("streams") if isinstance(payload, dict) else None
        return streams if isinstance(streams, list) else []
    except (OSError, ValueError, UnicodeError):
        return []


class NuvioSources:
    def __init__(self, profile_dir=None):
        appdata = os.getenv("APPDATA")
        self.profile_dir = profile_dir or (Path(appdata) / "Nuvio" if appdata else None)
        self.executor = ThreadPoolExecutor(max_workers=16)
        self.cache = {}
        self.lock = Lock()

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)

    def lookup(self, media_type, identifier):
        sources = configured_sources(self.profile_dir)
        key = (media_type, identifier, tuple(sources))
        with self.lock:
            now = time.monotonic()
            entry = self.cache.get(key)
            cached_until, futures = entry if entry else (0, ())
            if not entry or cached_until < now:
                self.cache = {k: value for k, value in self.cache.items() if value[0] >= now}
                if len(self.cache) >= 32:
                    self.cache.pop(next(iter(self.cache)))
                futures = [self.executor.submit(fetch_streams, src, media_type, identifier) for src in sources]
                self.cache[key] = (now + 40, futures)
        done, _ = wait(futures, timeout=4.5)
        return choose_sources(stream for future in futures if future in done for stream in future.result())

