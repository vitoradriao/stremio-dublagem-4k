import argparse
import hashlib
import json
import math
import operator
import os
import re
import shutil
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import unquote, urlsplit

import hls
from sources import NuvioSources, SourceChoice, direct_media_url
from time import monotonic

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
BIND = "0.0.0.0"
PORT = 7014
CHILD_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
ID_PATTERN = r"tt[0-9]{7,}(?::[0-9]+:[0-9]+)?"
FPS = 10
FRAME_SIZE = 16 * 9
MAX_SHIFT = 5
WINDOW = 12
MANIFEST = {
    "id": "local.dublagem4k",
    "version": "0.4.0",
    "name": "Dublagem 4K Local",
    "description": "Combina vídeo 4K e dublagem em português durante a reprodução.",
    "resources": ["stream"],
    "types": ["movie", "series"],
    "idPrefixes": ["tt"],
    "catalogs": [],
}


class MediaError(Exception):
    pass


def tool_path(name):
    if found := shutil.which(name):
        return found
    if local_app_data := os.environ.get("LOCALAPPDATA"):
        portable = Path(local_app_data) / "StremioDublagem4K" / "ffmpeg" / (name + ".exe")
        if portable.is_file():
            return str(portable)
    raise MediaError(f"{name} não encontrado. Veja os requisitos no README.")


def resolve_source(value):
    if value.startswith(("http://", "https://")):
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise MediaError("Use um arquivo local ou um link direto HTTPS.")
        return value
    path = Path(value).expanduser().resolve()
    if not path.is_file():
        raise MediaError(f"Arquivo de origem não encontrado: {path}")
    return str(path)


def input_options(source):
    if source.startswith("https://"):
        # The CDN sometimes drops the connection mid-read, which FFmpeg otherwise treats as the end of the file.
        return ["-protocol_whitelist", "https,tls,tcp", "-rw_timeout", "15000000",
                "-reconnect", "1", "-reconnect_on_network_error", "1", "-reconnect_delay_max", "5"]
    return ["-protocol_whitelist", "file"]


def run_tool(name, args, *, capture=True, timeout=None):
    completed = subprocess.run(
        [tool_path(name), *args],
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
        creationflags=CHILD_FLAGS,
    )
    if completed.returncode:
        message = completed.stderr.decode("utf-8", errors="replace").strip()
        message = re.sub(r"https?://[^\s]+", "[link HTTPS]", message)
        raise MediaError(f"{name} falhou. {message[-1400:]}")
    return completed.stdout


@lru_cache(maxsize=64)
def probe(source):
    result = run_tool("ffprobe", [
        "-v", "error", *input_options(source), "-show_streams", "-show_format",
        "-of", "json", "-i", source,
    ], timeout=25)
    return json.loads(result)


def video_stream(info):
    return next(
        (track for track in info["streams"]
         if track["codec_type"] == "video" and not track.get("disposition", {}).get("attached_pic")),
        None,
    )


def audio_streams(info):
    return [track for track in info["streams"] if track["codec_type"] == "audio"]


def audio_label(track):
    tags = track.get("tags", {})
    return f'{tags.get("language", "sem idioma")} · {tags.get("title", "sem título")} · {track["codec_name"]}'


def choose_audio(info, selected):
    tracks = audio_streams(info)
    if selected is not None:
        for track in tracks:
            if track["index"] == selected:
                return track
        raise MediaError(f"A origem dublada não tem uma faixa de áudio com índice {selected}.")

    brazilian = []
    portuguese = []
    for track in tracks:
        tags = track.get("tags", {})
        language = tags.get("language", "").lower().replace("_", "-")
        title = tags.get("title", "").lower().replace("_", "-")
        if language in {"pt-br", "por-br"} or re.search(r"\b(?:pt-br|por-br|brasil|brasileiro|brazilian)\b", title):
            brazilian.append(track)
        if language in {"pt", "por"}:
            portuguese.append(track)
    if len(brazilian) == 1:
        return brazilian[0]
    if not brazilian and len(portuguese) == 1:
        print("A origem indica Português. Confira se a faixa é PT-BR antes de preparar outros episódios.", file=sys.stderr)
        return portuguese[0]
    options = "\n".join(f'  {track["index"]}: {audio_label(track)}' for track in tracks)
    raise MediaError("Escolha a faixa PT-BR com --audio-track seguido do índice.\n" + options)


def duration(info, track):
    candidates = (track.get("duration"), track.get("tags", {}).get("DURATION"), info.get("format", {}).get("duration"))
    for value in candidates:
        if not value:
            continue
        try:
            if ":" in value:
                hours, minutes, seconds = map(float, value.split(":"))
                result = 3600 * hours + 60 * minutes + seconds
            else:
                result = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(result) and result > 0:
            return result
    raise MediaError("Não consegui ler a duração do arquivo.")


def gpu_format(track):
    # 4K HEVC on the CPU took 15-40 s per window and hit the 30 s timeout; D3D11 gives identical frames.
    return {"yuv420p10le": "p010le", "yuv420p": "nv12"}.get(track.get("pix_fmt")) if os.name == "nt" else None


def samples(source, track, start, stops, download=None):
    # Dropping to 10 fps before hwdownload avoids copying every 4K frame to system memory.
    decode = ["-hwaccel", "d3d11va", "-hwaccel_output_format", "d3d11"] if download else []
    copy = f"hwdownload,format={download}," if download else ""
    raw = run_tool("ffmpeg", [
        "-hide_banner", "-v", "error", "-nostdin", *input_options(source), *decode,
        "-ss", f"{start:.3f}", "-threads", "2", "-i", source, "-map", f"0:{track}",
        "-an", "-sn", "-dn", "-filter_threads", "1",
        "-vf", f"fps={FPS},{copy}scale=16:9:flags=area,format=gray",
        "-frames:v", str(stops), "-c:v", "rawvideo", "-threads", "1",
        "-f", "rawvideo", "-",
    ], timeout=30)
    frames = []
    for index in range(0, len(raw), FRAME_SIZE):
        frame = raw[index:index + FRAME_SIZE]
        mean = sum(frame) / FRAME_SIZE
        spread = math.sqrt(sum((pixel - mean) ** 2 for pixel in frame) / FRAME_SIZE)
        frames.append(tuple((pixel - mean) / max(spread, 8) for pixel in frame))
    return frames


def find_shift(reference, candidates, window=WINDOW):
    if len(reference) != window or len(candidates) < window + FPS:
        return None

    scores = []
    for index in range(len(candidates) - window + 1):
        score = sum(
            abs(original - alternate)
            for first, second in zip(reference, candidates[index:index + window])
            for original, alternate in zip(first, second)
        ) / (FRAME_SIZE * window)
        scores.append((score, index))

    score, best = min(scores)
    distant = min((value for value, index in scores if abs(index - best) > 2), default=math.inf)
    relative_gap = 0.15 if window == WINDOW else 0.08
    if score > 0.50 or distant - score < max(0.025, score * relative_gap):
        return None
    return best / FPS


def auto_offset(video, dub, video_track, dub_track, video_duration, dub_duration, *, parallel=False):
    if abs(video_duration - dub_duration) > MAX_SHIFT + 3:
        raise MediaError("As durações do vídeo indicam cortes ou velocidades diferentes.")
    common_duration = min(video_duration, dub_duration)
    first = MAX_SHIFT
    last = common_duration - MAX_SHIFT - WINDOW / FPS
    if last - first < 4:
        raise MediaError("Amostra curta para alinhar automaticamente. Use --offset-ms.")

    window = 6 * FPS if parallel and common_duration >= 180 else WINDOW
    if window == WINDOW:
        starts = [first + index * (last - first) / 4 for index in range(5)]
    else:
        starts = [min(last - window / FPS, max(first, common_duration * fraction))
                  # 0.90 lands in end credits, which differ between releases (dub credits, studio cards).
                  for fraction in (0.03, 0.25, 0.49, 0.71, 0.85)]

    print("Comparando cinco trechos da imagem para estimar o atraso...")

    def match_position(position):
        start = round(starts[position], 1)
        try:
            try:
                reference = samples(video, video_track["index"], start, window, gpu_format(video_track))
            except MediaError:
                if not gpu_format(video_track):
                    raise
                reference = samples(video, video_track["index"], start, window)
            candidates = samples(dub, dub_track["index"], start - MAX_SHIFT, 2 * MAX_SHIFT * FPS + window)
        except (MediaError, OSError, subprocess.TimeoutExpired):
            if parallel:
                return None
            raise
        shift = find_shift(reference, candidates, window)
        return None if shift is None else (position, round((MAX_SHIFT - shift) * 1000))

    if parallel:
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(match_position, range(5)))
    else:
        results = list(map(match_position, range(5)))
    matches = [result for result in results if result is not None]

    if len(matches) < 3 or matches[0][0] > 1 or matches[-1][0] < 3:
        raise MediaError("Não encontrei cenas equivalentes com confiança no começo, no meio e no fim. "
                         "Confira a edição. Para duas versões do mesmo corte, use --offset-ms se souber o atraso.")

    offsets = [shift for _, shift in matches]
    adjustment = round(statistics.median(offsets))
    if max(offsets) - min(offsets) > 200 or abs(dub_duration + adjustment / 1000 - video_duration) > 3:
        raise MediaError("O atraso muda ao longo do vídeo ou as durações divergem. "
                         "As versões podem ter cortes ou velocidades diferentes.")

    print(f"Ajuste estimado: {adjustment:+d} ms ({len(matches)} de 5 trechos conferidos).")
    return adjustment


def shared_audio_tracks(video_info, dub_info, selected):
    dialects = {"en": "eng", "it": "ita", "fr": "fra", "es": "spa", "ja": "jpn"}

    def tracks(info):
        by_language = {}
        for track in audio_streams(info):
            tags = track.get("tags", {})
            language = tags.get("language", "").lower()
            if not language or language in {"und", "mul", "mis", "zxx", "pt", "por"}:
                continue
            if re.search(r"comment|coment", tags.get("title", ""), re.I):
                continue
            language = dialects.get(language, language)
            by_language.setdefault(language, track)
        return by_language

    video_tracks, dub_tracks = tracks(video_info), tracks(dub_info)
    for language, track in dub_tracks.items():
        if track["index"] != selected["index"] and language in video_tracks:
            return video_tracks[language]["index"], track["index"]
    return None


FRAME = 0.02  # seconds per envelope value
AUDIO_SEARCH = 60  # seconds a release may start earlier or later than the 4K


def soundtrack_pairs(video_info, dub_info, selected):
    """Tracks to correlate: the same language on both sides first, then the dub against the original mix,
    which shares its music and effects."""
    pairs = [shared] if (shared := shared_audio_tracks(video_info, dub_info, selected)) else []
    original = next((track for track in audio_streams(video_info)
                     if not re.search(r"comment|coment", track.get("tags", {}).get("title", ""), re.I)), None)
    if original:
        pairs.append((original["index"], selected["index"]))
    return list(dict.fromkeys(pairs))


def audio_envelopes(source, track, start, length):
    """Log power every 20 ms of the whole mix and of the lows, where music and effects outweigh dialogue."""
    raw = run_tool("ffmpeg", [
        "-hide_banner", "-v", "error", "-nostdin", *input_options(source),
        "-ss", f"{start:.3f}", "-i", source, "-map", f"0:{track}", "-t", f"{length:.3f}", "-vn", "-sn", "-dn",
        # Resampling to 300 Hz is a much steeper low-pass than the biquad filters.
        "-af", "aformat=channel_layouts=mono,asplit[mix][low];[mix]aeval=val(0)*val(0),aresample=50,aformat=flt:50:mono[a];"
               "[low]aresample=300,aeval=val(0)*val(0),aresample=50,aformat=flt:50:mono[b];[a][b]amerge=inputs=2",
        "-f", "f32le", "-",
    ], timeout=60)
    values = struct.unpack(f"<{len(raw) // 4}f", raw)
    return [[math.log(max(value, 0.0) + 1e-7) for value in values[channel::2]] for channel in (0, 1)]


def correlate(reference, candidate, lags):
    """Normalized correlation of the reference against the candidate at each lag."""
    size = len(reference)
    mean = statistics.fmean(reference)
    pattern = [value - mean for value in reference]
    norm = math.sqrt(sum(value * value for value in pattern))
    sums, squares = [0.0], [0.0]
    for value in candidate:
        sums.append(sums[-1] + value)
        squares.append(squares[-1] + value * value)
    scores = {}
    for lag in lags:
        if 0 <= lag <= len(candidate) - size:
            total = sums[lag + size] - sums[lag]
            spread = squares[lag + size] - squares[lag] - total * total / size
            if norm > 1e-6 and spread > 1e-6:
                scores[lag] = sum(map(operator.mul, pattern, candidate[lag:lag + size])) / (norm * math.sqrt(spread))
    return scores


def find_lag(reference, candidate):
    """Lag in frames where both reference envelopes best fit the candidate ones, its score and its lead."""
    def scores(references, candidates, lags):
        mix, bass = (correlate(r, c, lags) for r, c in zip(references, candidates))
        return {lag: (mix[lag] + bass[lag]) / 2 for lag in mix.keys() & bass.keys()}

    def coarse(values):
        # Ten values per second keep a two-minute search fast in pure Python.
        return [statistics.fmean(values[index:index + 5]) for index in range(0, len(values) - 4, 5)]

    rough = scores([coarse(v) for v in reference], [coarse(v) for v in candidate], range(len(candidate[0]) // 5 + 1))
    if not rough:
        return None
    best = max(rough, key=rough.get)
    runner_up = max((score for lag, score in rough.items() if abs(lag - best) > 5), default=-1.0)
    fine = scores(reference, candidate, range(5 * best - 5, 5 * best + 6))
    if not fine:
        return None
    lag = max(fine, key=fine.get)
    return lag, fine[lag], rough[best] - runner_up


def audio_offset(video, dub, tracks, video_duration, dub_duration):
    """Delay in ms that puts the dub on the 4K timeline, or None when the soundtracks do not match clearly."""
    if min(video_duration, dub_duration) < 300:
        return None

    def measure(fraction, expected, search, length):
        start = video_duration * fraction
        dub_start = max(0.0, start - expected - search)
        try:
            reference = audio_envelopes(video, tracks[0], start, length)
            candidate = audio_envelopes(dub, tracks[1], dub_start, start - expected + search + length - dub_start)
        except (MediaError, OSError, subprocess.TimeoutExpired):
            return None
        found = find_lag(reference, candidate)
        if found is None or found[1] < 0.3:
            return None
        lag, _, lead = found
        return fraction, start - dub_start - lag * FRAME, lead

    print("Comparando o áudio das duas versões para estimar o atraso...")
    with ThreadPoolExecutor(max_workers=3) as pool:
        # A wide search needs 20 s and a clear lead: 0.12 kept every right answer and no wrong one on real releases.
        wide = [found for found in pool.map(lambda fraction: measure(fraction, 0, AUDIO_SEARCH, 20), (0.3, 0.5))
                if found and found[2] >= 0.12]
        if not wide:
            return None
        expected = statistics.median(offset for _, offset, _ in wide)
        narrow = [found for found in pool.map(lambda fraction: measure(fraction, expected, 1, 10), (0.1, 0.7, 0.85))
                  if found]
    # Different mixes of the same cut disagree by up to ~0.12 s; a different cut jumps by seconds.
    matches = [(fraction, offset) for fraction, offset, _ in wide + narrow if abs(offset - expected) <= 0.2]
    offsets = [offset for _, offset in matches]
    fractions = [fraction for fraction, _ in matches]
    if len(matches) < 3 or min(fractions) > 0.3 or max(fractions) < 0.7 or max(offsets) - min(offsets) > 0.2:
        return None
    adjustment = round(statistics.median(offsets) * 1000)
    print(f"Ajuste estimado pelo áudio: {adjustment:+d} ms ({len(matches)} de 5 trechos conferidos).")
    return adjustment


def mux_arguments(video, dub, selected=None, offset=None, *, label_confirms_audio=False):
    video, dub = resolve_source(video), resolve_source(dub)
    if label_confirms_audio:
        with ThreadPoolExecutor(max_workers=2) as pool:
            video_info, dub_info = pool.map(probe, (video, dub))
    else:
        video_info, dub_info = probe(video), probe(dub)
    image = video_stream(video_info)
    if image is None or image.get("width", 0) < 3800:
        raise MediaError("O primeiro arquivo precisa conter vídeo 4K (largura de pelo menos 3800 px).")

    tracks = audio_streams(dub_info)
    if label_confirms_audio and selected is None and len(tracks) == 1:
        tags = tracks[0].get("tags", {})
        if tags.get("language", "und").lower() in {"", "und", "mis"}:
            selected = tracks[0]["index"]
    selected = choose_audio(dub_info, selected)
    video_duration = duration(video_info, image)
    for tracks in soundtrack_pairs(video_info, dub_info, selected) if offset is None else ():
        if (offset := audio_offset(video, dub, tracks, video_duration, duration(dub_info, selected))) is not None:
            break
    if offset is None:
        dub_image = video_stream(dub_info)
        if dub_image is None:
            raise MediaError("O alinhamento automático precisa da imagem na versão dublada. Use --offset-ms.")
        dub_video_duration = duration(dub_info, dub_image)
        if abs(video_duration - dub_video_duration) > MAX_SHIFT + 3:
            raise MediaError("As durações do vídeo indicam cortes ou velocidades diferentes.")
        offset = auto_offset(video, dub, image, dub_image, video_duration, dub_video_duration, parallel=label_confirms_audio)
    dub_duration = duration(dub_info, selected)
    offset_seconds = offset / 1000
    if not -dub_duration < offset_seconds < video_duration:
        raise MediaError("Com esse ajuste, o áudio fica fora da duração do vídeo.")

    # Discard prior audio packets after a negative shift to keep the video timeline at zero.
    if offset < 0:
        dub_input = ["-ss", f"{-offset_seconds:.3f}"]
        dub_output = ["-copypriorss:a:0", "0"]
    else:
        dub_input = ["-itsoffset", f"{offset_seconds:.3f}"]
        dub_output = []

    original_duration = duration(video_info, {})
    trim = ["-t", f"{original_duration:.6f}"] if dub_duration + offset_seconds > original_duration + 0.25 else []
    duration_metadata = ["-metadata", f"DURATION={original_duration:.6f}"] if label_confirms_audio else []
    return [
        "-hide_banner", "-loglevel", "error", "-nostdin", *input_options(video), "-i", video,
        *input_options(dub), *dub_input, "-i", dub,
        "-map", f'0:{image["index"]}', "-map", f'1:{selected["index"]}', "-map", "0:a?",
        "-map_metadata", "0", "-map_chapters", "0",
        "-c", "copy", *dub_output, "-abort_on", "empty_output_stream",
        "-disposition:a", "-default", "-disposition:a:0", "+default",
        "-metadata:s:a:0", "language=por", "-metadata:s:a:0", "title=Português (Brasil)",
        "-avoid_negative_ts", "disabled", *trim, *duration_metadata,
    ], offset


@lru_cache(maxsize=12)
def live_arguments(video, dub, _cache_period):
    with ThreadPoolExecutor(max_workers=2) as pool:
        video, dub = pool.map(direct_media_url, (video, dub))
    return mux_arguments(video, dub, label_confirms_audio=True)


class Offsets:
    """Delay per pair of releases, kept on disk so replays and resume skip the alignment."""

    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.running = {}
        try:
            self.saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.saved = {}

    def get(self, video, dub):
        # Hashed so the TorBox key inside the add-on URLs never reaches the disk.
        key = hashlib.sha256(f"{video}\n{dub}".encode()).hexdigest()
        with self.lock:
            if key in self.saved:
                known = Future()
                known.set_result(self.saved[key])
                return known
            task, started = self.running.get(key, (None, 0))
            # Keep a failure for two minutes so mpv's retry through yt-dlp does not align again.
            if task is None or (task.done() and monotonic() - started > 120):
                task, started = self.pool.submit(self.measure, key, video, dub), monotonic()
                self.running[key] = (task, started)
            return task

    def measure(self, key, video, dub):
        _, offset = live_arguments(video, dub, int(monotonic() // 180))
        with self.lock:
            self.saved[key] = offset
            self.running.pop(key, None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.saved), encoding="utf-8")
            temporary.replace(self.path)
        return offset

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)


def edl_document(video, dub, offset):
    # mpv ignores a negative start, so a dub that must play later starts the 4K video later instead.
    lines = ["# mpv EDL v0"]
    for url, start in ((video, max(offset, 0)), (dub, max(-offset, 0))):
        lines += ["!new_stream", f"%{len(url.encode())}%{url},start={start / 1000:.3f}"]
    return "\n".join(lines) + "\n"


def build_hls_session(server, identifier):
    """Builds the HLS plan for the first pair that can be aligned, with direct links."""
    media_type = "series" if ":" in identifier else "movie"
    choice = server.sources.lookup(media_type, identifier) if server.sources else SourceChoice()
    if not choice.pairs:
        raise hls.HlsError("As fontes para esta combinação não estão disponíveis.")
    error = None
    for video, dub in choice.pairs:
        try:
            offset = int(server.offsets.get(video, dub).result())
            video, dub = direct_media_url(video), direct_media_url(dub)
            with ThreadPoolExecutor(max_workers=2) as pool:
                video_info, dub_info = pool.map(probe, (video, dub))
            image = video_stream(video_info)
            if image is None:
                raise MediaError("A fonte 4K não tem vídeo.")
            tracks = audio_streams(dub_info)
            selected = None
            if len(tracks) == 1 and tracks[0].get("tags", {}).get("language", "und").lower() in {"", "und", "mis"}:
                selected = tracks[0]["index"]
            selected = choose_audio(dub_info, selected)
            cues = hls.mkv_cues(video)
            if not cues:
                raise hls.HlsError("A fonte 4K não tem pontos de corte para o HLS.")
            return hls.build_session(
                tool_path("ffmpeg"), input_options, video, dub, video_info, dub_info,
                image, selected, offset, cues,
            )
        except (hls.HlsError, MediaError, OSError, ValueError, subprocess.TimeoutExpired) as caught:
            error = caught
    raise hls.HlsError(str(error) if error else "Nenhuma fonte pôde ser preparada para o HLS.")


def lan_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 80))
            address = probe.getsockname()[0]
        return None if address.startswith("127.") else address
    except OSError:
        return None


def mux(args, destination):
    if destination.exists():
        raise MediaError(f"Já existe uma versão pronta em {destination}.")
    arguments, _ = mux_arguments(args.video, args.dub, args.audio_track, args.offset_ms)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".processando-", dir=destination.parent) as temporary:
        result = Path(temporary) / "video.mkv"
        print("Montando MKV com o vídeo original...")
        run_tool("ffmpeg", [*arguments, str(result)], capture=False)
        if os.name == "nt":
            result.rename(destination)
        else:
            os.link(result, destination)
    print(f"Pronto: {destination}")


def parse_range(header, size):
    if not header:
        return 0, size - 1
    matched = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
    if not matched or not size:
        raise ValueError
    start, end = matched.groups()
    if not start:
        if not end or not int(end):
            raise ValueError
        return max(0, size - int(end)), size - 1
    first, last = int(start), min(int(end), size - 1) if end else size - 1
    if first > last:
        raise ValueError
    return first, last


class AddonServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hls = hls.Sessions()
        self.lan_address = lan_address()



class StremioHandler(BaseHTTPRequestHandler):
    def cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Expose-Headers", "Accept-Ranges, Content-Range")

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def do_GET(self):
        self.serve_request(body=True)

    def do_HEAD(self):
        self.serve_request(body=False)

    def serve_request(self, body):
        path = unquote(urlsplit(self.path).path)
        if path == "/manifest.json":
            self.send_json(MANIFEST, body)
            return

        if match := re.fullmatch(rf"/stream/(movie|series)/({ID_PATTERN})\.json", path):
            media_type, identifier = match.groups()
            if (media_type == "series") != (":" in identifier):
                self.send_json({"streams": []}, body)
                return
            key = identifier.replace(":", "_")
            file = self.server.media_dir / (key + ".mkv")
            choice = self.source_choice(media_type, identifier)
            base = self.base_url()
            streams = []
            if choice.pairs:
                # Align the best pair while the user is still picking a source.
                self.server.offsets.get(*choice.pairs[0])
                hls_stream = {
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR · HLS · permite avançar",
                    "url": f"{base}/hls/{key}/master.m3u8",
                    "behaviorHints": {"notWebReady": True},
                }
                edl_stream = {
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR · TorBox · permite avançar",
                    "url": f"{base}/edl/{key}.edl",
                    "behaviorHints": {"notWebReady": True},
                }
                live_stream = {
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR sob demanda · TorBox",
                    "url": f"{base}/live/{key}.mkv",
                    "behaviorHints": {"notWebReady": True},
                }
                if self.is_remote():
                    # ExoPlayer on the TV reads HLS, not the mpv EDL.
                    streams += [hls_stream, edl_stream, live_stream]
                    server, title = self.server, identifier
                    server.hls.plan(key, lambda: build_hls_session(server, title))
                else:
                    streams += [edl_stream, live_stream, hls_stream]
            if not choice.native and file.is_file():
                streams.append({
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR · arquivo preparado",
                    "url": f"{base}/media/{key}.mkv",
                    "behaviorHints": {"filename": file.name, "notWebReady": True},
                })
            self.send_json({"streams": streams}, body)
            return

        if match := re.fullmatch(r"/live/(tt[0-9]{7,}(?:_[0-9]+_[0-9]+)?)\.mkv", path):
            identifier = match[1].replace("_", ":")
            self.send_live(identifier, body)
            return

        if match := re.fullmatch(r"/edl/(tt[0-9]{7,}(?:_[0-9]+_[0-9]+)?)\.edl", path):
            self.send_edl(match[1].replace("_", ":"), body)
            return

        if match := re.fullmatch(r"/media/(tt[0-9]{7,}(?:_[0-9]+_[0-9]+)?\.mkv)", path):
            self.send_media(self.server.media_dir / match[1], body)
            return

        hls_key = r"tt[0-9]{7,}(?:_[0-9]+_[0-9]+)?"
        if match := re.fullmatch(rf"/hls/({hls_key})/master\.m3u8", path):
            self.send_hls_master(match[1].replace("_", ":"), body)
            return

        if match := re.fullmatch(rf"/hls/({hls_key})/(video|dub|orig)\.m3u8", path):
            self.send_hls_playlist(match[1].replace("_", ":"), match[2], body)
            return

        if match := re.fullmatch(rf"/hls/({hls_key})/(video|dub|orig)_init\.mp4", path):
            self.send_hls_init(match[1].replace("_", ":"), match[2], body)
            return

        if match := re.fullmatch(rf"/hls/({hls_key})/(video|dub|orig)_([0-9]+)\.m4s", path):
            self.send_hls_segment(match[1].replace("_", ":"), match[2], int(match[3]), body)
            return

        self.send_error(404)

    def source_choice(self, media_type, identifier):
        sources = getattr(self.server, "sources", None)
        return sources.lookup(media_type, identifier) if sources else SourceChoice()

    def base_url(self):
        # The TV must receive the LAN address, the PC the loopback one; both come from the request.
        host = self.headers.get("Host") or f"{HOST}:{self.server.server_port}"
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
            host = f"{HOST}:{self.server.server_port}"
        return f"http://{host}"

    def is_remote(self):
        # The PC can use its own LAN address; only another device has a different source IP.
        return self.client_address[0] not in {"127.0.0.1", "::1", getattr(self.server, "lan_address", None)}

    def hls_session(self, identifier):
        key = identifier.replace(":", "_")
        return self.server.hls.session(key, lambda: build_hls_session(self.server, identifier))

    def send_hls_error(self, error):
        message = re.sub(r"https?://[^\s]+", "[link HTTPS]", str(error))
        self.send_error(502, message[-240:] or "O fluxo HLS não ficou pronto.")

    def send_hls_master(self, identifier, body):
        try:
            session = self.hls_session(identifier)
        except (hls.HlsError, MediaError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.send_hls_error(error)
            return
        self.send_bytes(session.master.encode("utf-8"), "application/vnd.apple.mpegurl", body)

    def send_hls_playlist(self, identifier, name, body):
        try:
            session = self.hls_session(identifier)
        except (hls.HlsError, MediaError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.send_hls_error(error)
            return
        track = session.tracks.get(name)
        if track is None:
            self.send_error(404)
            return
        playlist = hls.media_playlist(name, track.points)
        self.send_bytes(playlist.encode("utf-8"), "application/vnd.apple.mpegurl", body)

    def send_hls_init(self, identifier, name, body):
        try:
            session = self.hls_session(identifier)
        except (hls.HlsError, MediaError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.send_hls_error(error)
            return
        track = session.tracks.get(name)
        if track is None:
            self.send_error(404)
            return
        try:
            data = track.get_init(timeout=60)
        except hls.HlsError as error:
            self.send_hls_error(error)
            return
        self.send_bytes(data, "video/mp4", body)

    def send_hls_segment(self, identifier, name, index, body):
        try:
            session = self.hls_session(identifier)
        except (hls.HlsError, MediaError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            self.send_hls_error(error)
            return
        track = session.tracks.get(name)
        if track is None or not 0 <= index < track.count:
            self.send_error(404)
            return
        try:
            data = track.get_segment_bytes(index, timeout=120)
        except hls.HlsError as error:
            self.send_hls_error(error)
            return
        self.send_bytes(data, "video/iso.segment", body)

    def live_headers(self):
        self.close_connection = True
        self.send_response(200)
        self.cors()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "video/x-matroska")
        self.send_header("Accept-Ranges", "none")
        self.send_header("Connection", "close")
        self.end_headers()

    def send_live(self, identifier, body):
        if not body:
            self.live_headers()
            return

        choice = self.source_choice("series" if ":" in identifier else "movie", identifier)
        if not choice.pairs:
            self.send_error(404, "As fontes para esta combinação não estão disponíveis.")
            return
        if not self.server.live_slots.acquire(blocking=False):
            self.send_error(503, "Há duas reproduções em andamento. Tente novamente.")
            return

        try:
            for video, dub in choice.pairs:
                try:
                    arguments, _ = live_arguments(video, dub, int(monotonic() // 180))
                    if self.pipe_live(arguments):
                        return
                except (MediaError, OSError, subprocess.TimeoutExpired, ValueError):
                    continue
            self.send_error(502, "Nenhuma faixa disponível pôde ser sincronizada.")
        finally:
            self.server.live_slots.release()

    def send_edl(self, identifier, body):
        if not body:
            self.send_bytes(b"", "text/plain; charset=utf-8", body)
            return
        choice = self.source_choice("series" if ":" in identifier else "movie", identifier)
        for video, dub in choice.pairs:
            try:
                offset = self.server.offsets.get(video, dub).result()
            except (MediaError, OSError, subprocess.TimeoutExpired, ValueError):
                continue
            self.send_bytes(edl_document(video, dub, offset).encode("utf-8"), "text/plain; charset=utf-8", body)
            return
        self.send_error(502, "Nenhuma faixa disponível pôde ser sincronizada.")

    def pipe_live(self, arguments):
        process = subprocess.Popen(
            [tool_path("ffmpeg"), *arguments, "-flush_packets", "1", "-f", "matroska", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=CHILD_FLAGS,
        )
        try:
            first = process.stdout.read1(128 * 1024)
            if not first:
                return False
            try:
                self.live_headers()
                self.wfile.write(first)
                shutil.copyfileobj(process.stdout, self.wfile, length=128 * 1024)
            except OSError:
                pass
            return True
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            process.wait()

    def send_json(self, data, body):
        self.send_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", body)

    def send_bytes(self, content, content_type, body):
        self.send_response(200)
        self.cors()
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        if body:
            self.wfile.write(content)

    def send_media(self, path, body):
        try:
            file = path.open("rb")
        except (FileNotFoundError, PermissionError):
            self.send_error(404)
            return

        with file:
            size = os.fstat(file.fileno()).st_size
            requested_range = self.headers.get("Range")
            try:
                first, last = parse_range(requested_range, size)
            except ValueError:
                self.send_response(416)
                self.cors()
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            remaining = last - first + 1
            self.send_response(206 if requested_range else 200)
            self.cors()
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(remaining))
            if requested_range:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.end_headers()
            if not body:
                return

            file.seek(first)
            try:
                while remaining > 0 and (chunk := file.read(min(256 * 1024, remaining))):
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def log_message(self, *_):
        pass


def main():
    parser = argparse.ArgumentParser(description="Junta vídeo 4K e áudio PT-BR para o Stremio Desktop.")
    parser.add_argument("--media-dir", type=Path, default=ROOT / "media", help="Pasta dos vídeos prontos.")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Publica o add-on neste computador.")
    serve.add_argument("--port", type=int, default=PORT)

    tracks = commands.add_parser("tracks", help="Lista os índices das faixas de áudio.")
    tracks.add_argument("source")
    prepare = commands.add_parser("preparar", help="Gera e registra a versão no add-on.")
    prepare.add_argument("--id", required=True, help="IMDb do filme ou IMDb:temporada:episódio.")
    prepare.add_argument("--video", required=True, help="Arquivo ou link HTTPS do vídeo 4K.")
    prepare.add_argument("--dub", required=True, help="Arquivo ou link HTTPS da versão dublada.")
    prepare.add_argument("--audio-track", type=int, help="Índice da faixa exibido por tracks.")
    prepare.add_argument("--offset-ms", type=int, help="Ajuste manual. Positivo atrasa a dublagem e negativo adianta.")
    args = parser.parse_args()

    try:
        if args.command == "tracks":
            for track in audio_streams(probe(resolve_source(args.source))):
                print(f'{track["index"]}: {audio_label(track)}')
        elif args.command == "preparar":
            if not re.fullmatch(ID_PATTERN, args.id):
                raise MediaError("ID inválido. Use tt1234567 ou tt1234567:2:5, sem zeros à esquerda nas partes.")
            if ":" in args.id:
                imdb, season, episode = args.id.split(":")
                args.id = f"{imdb}:{int(season)}:{int(episode)}"
            mux(args, args.media_dir.resolve() / (args.id.replace(":", "_") + ".mkv"))
        else:
            with AddonServer((BIND, args.port), StremioHandler) as server:
                server.media_dir = args.media_dir.resolve()
                server.sources = NuvioSources()
                server.live_slots = BoundedSemaphore(2)
                server.offsets = Offsets(server.media_dir / "atrasos.json")
                local = f"http://{HOST}:{server.server_port}/manifest.json"
                print(f"No PC: {local}", flush=True)
                if address := server.lan_address:
                    print(f"Na TV (mesma rede): http://{address}:{server.server_port}/manifest.json", flush=True)
                try:
                    server.serve_forever()
                finally:
                    server.hls.close()
                    server.sources.close()
                    server.offsets.close()
    except subprocess.TimeoutExpired:
        print("Erro: a leitura da fonte excedeu o tempo disponível.", file=sys.stderr)
        return 1
    except (MediaError, OSError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())

