import argparse
import hashlib
import json
import math
import os
import re
import shutil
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

from sources import NuvioSources, SourceChoice, direct_media_url
from time import monotonic

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 7014
CHILD_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
ID_PATTERN = r"tt[0-9]{7,}(?::[0-9]+:[0-9]+)?"
FPS = 10
FRAME_SIZE = 16 * 9
MAX_SHIFT = 5
WINDOW = 12
MANIFEST = {
    "id": "local.dublagem4k",
    "version": "0.3.1",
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


def audio_envelope(source, track, start, length):
    raw = run_tool("ffmpeg", [
        "-hide_banner", "-v", "error", "-nostdin", *input_options(source),
        "-ss", f"{start:.3f}", "-i", source, "-map", f"0:{track}", "-t", str(length),
        "-vn", "-sn", "-dn", "-ac", "1", "-af", "highpass=f=100,lowpass=f=600",
        "-ar", "2000", "-f", "s16le", "-",
    ], timeout=16)
    pcm = struct.unpack(f"<{len(raw) // 2}h", raw)
    return [
        math.log1p(sum(value * value for value in pcm[index:index + 40]) / 40)
        for index in range(0, len(pcm) - 39, 40)
    ]


def shared_audio_shift(reference, candidates):
    if len(reference) < 375 or len(candidates) <= len(reference):
        return None

    def center(window):
        mean = statistics.fmean(window)
        values = [value - mean for value in window]
        norm = math.sqrt(sum(value * value for value in values))
        return values, max(norm, 1e-9)

    pattern, reference_norm = center(reference)
    scores = []
    for index in range(len(candidates) - len(reference) + 1):
        window, norm = center(candidates[index:index + len(reference)])
        similarity = sum(a * b for a, b in zip(pattern, window)) / (reference_norm * norm)
        scores.append((similarity, index))

    score, index = max(scores)
    runner_up = max((value for value, other in scores if abs(other - index) > 10), default=score)
    if score >= 0.72 and score - runner_up >= 0.10:
        return MAX_SHIFT * 1000 - index * 20
    return None


def shared_audio_offset(video, dub, tracks, video_duration, dub_duration):
    common_duration = min(video_duration, dub_duration)
    if common_duration < 140:
        return None

    def match(fraction):
        start = round(common_duration * fraction, 3)
        try:
            reference = audio_envelope(video, tracks[0], start, 8)
            donor = audio_envelope(dub, tracks[1], start - MAX_SHIFT, 8 + 2 * MAX_SHIFT)
        except (MediaError, OSError, subprocess.TimeoutExpired):
            return None
        return shared_audio_shift(reference, donor)

    with ThreadPoolExecutor(max_workers=5) as pool:
        offsets = list(pool.map(match, (0.05, 0.25, 0.49, 0.72, 0.90)))
    matches = [offset for offset in offsets if offset is not None]
    if len(matches) < 3 or all(offset is None for offset in offsets[:2]) or all(offset is None for offset in offsets[-2:]):
        return None
    adjustment = round(statistics.median(matches))
    if max(matches) - min(matches) > 200 or abs(dub_duration + adjustment / 1000 - video_duration) > 3:
        raise MediaError("A faixa de áudio em comum indica diferenças de corte ou velocidade.")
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
    if offset is None:
        dub_image = video_stream(dub_info)
        if dub_image is None:
            raise MediaError("O alinhamento automático precisa da imagem na versão dublada. Use --offset-ms.")
        dub_video_duration = duration(dub_info, dub_image)
        if abs(video_duration - dub_video_duration) > MAX_SHIFT + 3:
            raise MediaError("As durações do vídeo indicam cortes ou velocidades diferentes.")
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Only a consistency guard, so it runs alongside the image check instead of before it.
            guard = None
            if label_confirms_audio and (shared := shared_audio_tracks(video_info, dub_info, selected)):
                guard = pool.submit(shared_audio_offset, video, dub, shared, video_duration, dub_video_duration)
            # The shared soundtrack can be delayed against its own video.
            offset = auto_offset(video, dub, image, dub_image, video_duration, dub_video_duration, parallel=label_confirms_audio)
            if guard:
                guard.result()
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
            base = f"http://{HOST}:{self.server.server_port}"
            streams = []
            if choice.pairs:
                # Align the best pair while the user is still picking a source.
                self.server.offsets.get(*choice.pairs[0])
                streams.append({
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR · TorBox · permite avançar",
                    "url": f"{base}/edl/{key}.edl",
                    "behaviorHints": {"notWebReady": True},
                })
                streams.append({
                    "name": "Dublagem 4K Local",
                    "description": "4K · PT-BR sob demanda · TorBox",
                    "url": f"{base}/live/{key}.mkv",
                    "behaviorHints": {"notWebReady": True},
                })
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

        self.send_error(404)

    def source_choice(self, media_type, identifier):
        sources = getattr(self.server, "sources", None)
        return sources.lookup(media_type, identifier) if sources else SourceChoice()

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
            with AddonServer((HOST, args.port), StremioHandler) as server:
                server.media_dir = args.media_dir.resolve()
                server.sources = NuvioSources()
                server.live_slots = BoundedSemaphore(2)
                server.offsets = Offsets(server.media_dir / "atrasos.json")
                print(f"Adicione no Nuvio ou no Stremio Desktop: http://{HOST}:{server.server_port}/manifest.json", flush=True)
                try:
                    server.serve_forever()
                finally:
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

