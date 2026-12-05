"""HLS with fMP4 segments for players without mpv EDL, such as ExoPlayer on the Fire TV.

The video, the dub and the original mix are separate renditions. Each one is remuxed by its own
FFmpeg process that starts at the segment the player asks for, so seeking only waits for one new
process. Video segments start on the 4K file's Matroska cue points, which are keyframes, so a
segment cut by a process that started there has the same bytes as one cut by a process that
started earlier. All renditions share one timeline: T = 0 is the first 4K keyframe that has dub
audio, and the fragments carry T + BASE_TS in their tfdt, positive even when FFmpeg starts a
little before the target.
"""

import math
import re
import struct
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from urllib.request import Request, urlopen

BASE_TS = 10.0
VIDEO_SEGMENT = 4.0
AUDIO_SEGMENT = 4.0
AHEAD = 4  # segments a process may run ahead of the player before it waits
IDLE_SECONDS = 90
MOVFLAGS = ("delay_moov+empty_moov+frag_keyframe+default_base_moof+frag_discont+negative_cts_offsets"
            "+omit_tfhd_offset+skip_trailer+skip_sidx")
AUDIO_MOVFLAGS = "delay_moov+empty_moov+default_base_moof+frag_discont+omit_tfhd_offset+skip_trailer+skip_sidx"
COPY_AUDIO = {"aac": "mp4a.40.2", "ac3": "ac-3", "eac3": "ec-3", "flac": "fLaC", "opus": "Opus", "mp3": "mp4a.40.34"}


class HlsError(Exception):
    pass


# Matroska cue points

def _vint(data, pos, mask=True):
    first = data[pos]
    if not first:
        raise ValueError
    length, bit = 1, 0x80
    while not first & bit:
        bit >>= 1
        length += 1
    value = first & (bit - 1) if mask else first
    for index in range(1, length):
        value = (value << 8) | data[pos + index]
    return value, pos + length, length


def _elements(data, start=0, end=None):
    end = len(data) if end is None else min(end, len(data))
    pos = start
    while pos < end:
        try:
            ident, after_id, _ = _vint(data, pos, mask=False)
            size, payload, length = _vint(data, after_id)
        except (IndexError, ValueError):
            return
        if size == (1 << (7 * length)) - 1:  # unknown size, as in a live Segment
            size = end - payload
        yield ident, payload, size
        pos = payload + size


def _uint(data):
    return int.from_bytes(data, "big")


def _fetch(url, start, length):
    request = Request(url, headers={"Range": f"bytes={start}-{start + length - 1}", "User-Agent": "Dublagem-4K-Local/0.4"})
    with urlopen(request, timeout=15) as response:
        return response.read(length)


def _seek_entries(data, start, end):
    found = {}
    for ident, pos, size in _elements(data, start, end):
        if ident == 0x4DBB:
            target = offset = None
            for child, cpos, csize in _elements(data, pos, pos + size):
                if child == 0x53AB:
                    target = _uint(data[cpos:cpos + csize])
                elif child == 0x53AC:
                    offset = _uint(data[cpos:cpos + csize])
            if target is not None and offset is not None:
                found.setdefault(target, offset)
    return found


def mkv_cues(url, fetch=_fetch):
    """Times in seconds of the video cue points of a Matroska file, or None."""
    head = fetch(url, 0, 256 * 1024)
    segment = None
    scale = 1_000_000
    video_track = None
    seeks = {}
    for ident, pos, size in _elements(head):
        if ident != 0x18538067:
            continue
        segment = pos
        for child, cpos, csize in _elements(head, pos, pos + size):
            if child == 0x114D9B74:
                seeks.update(_seek_entries(head, cpos, cpos + csize))
            elif child == 0x1549A966:
                for item, ipos, isize in _elements(head, cpos, cpos + csize):
                    if item == 0x2AD7B1:
                        scale = _uint(head[ipos:ipos + isize])
            elif child == 0x1654AE6B:
                for entry, epos, esize in _elements(head, cpos, cpos + csize):
                    if entry != 0xAE:
                        continue
                    number = kind = None
                    for item, ipos, isize in _elements(head, epos, epos + esize):
                        if item == 0xD7:
                            number = _uint(head[ipos:ipos + isize])
                        elif item == 0x83:
                            kind = _uint(head[ipos:ipos + isize])
                    if kind == 1 and video_track is None:
                        video_track = number
            elif child == 0x1F43B675:  # first Cluster: the header is over
                break
        break
    if segment is None:
        return None
    if 0x1C53BB6B not in seeks and 0x114D9B74 in seeks:
        extra = fetch(url, segment + seeks[0x114D9B74], 64 * 1024)
        for ident, pos, size in _elements(extra):
            if ident == 0x114D9B74:
                seeks.update(_seek_entries(extra, pos, pos + size))
    if 0x1C53BB6B not in seeks:
        return None

    start = segment + seeks[0x1C53BB6B]
    data = fetch(url, start, 512 * 1024)
    ident, payload, size, = next(((i, p, s) for i, p, s in _elements(data)), (None, 0, 0))
    if ident != 0x1C53BB6B:
        return None
    if payload + size > len(data):
        if payload + size > 64 * 1024 * 1024:
            return None
        data += fetch(url, start + len(data), payload + size - len(data))
    times = []
    for point, pos, size in _elements(data, payload, payload + size):
        if point != 0xBB:
            continue
        moment, tracks = None, []
        for item, ipos, isize in _elements(data, pos, pos + size):
            if item == 0xB3:
                moment = _uint(data[ipos:ipos + isize])
            elif item == 0xB7:
                tracks += [_uint(data[p:p + s]) for c, p, s in _elements(data, ipos, ipos + isize) if c == 0xF7]
        if moment is not None and (video_track is None or not tracks or video_track in tracks):
            times.append(moment * scale / 1e9)
    return sorted(set(times)) or None


# Fragmented MP4 boxes

def _read(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def read_box(stream):
    header = _read(stream, 8)
    if header is None:
        return None, None
    size, kind = struct.unpack(">I4s", header)
    if size == 1:
        extended = _read(stream, 8)
        if extended is None:
            return None, None
        size = struct.unpack(">Q", extended)[0]
        header += extended
    if size < len(header):
        return None, None
    body = _read(stream, size - len(header))
    return (kind, header + body) if body is not None else (None, None)


def _boxes(data, start, end):
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        header = 8
        if size == 1:
            size, header = struct.unpack(">Q", data[pos + 8:pos + 16])[0], 16
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def _find(data, path, start=None, end=None):
    start, end = (8, len(data)) if start is None else (start, end)
    for kind, pos, stop in _boxes(data, start, end):
        if kind == path[0]:
            return (pos, stop) if len(path) == 1 else _find(data, path[1:], pos, stop)
    return None


def timescale(moov):
    found = _find(moov, (b"trak", b"mdia", b"mdhd"))
    if not found:
        return 90000
    pos = found[0]
    return struct.unpack(">I", moov[pos + (20 if moov[pos] == 1 else 12):][:4])[0]


def fragment_time(moof, scale):
    found = _find(moof, (b"traf", b"tfdt"))
    if not found:
        return None
    pos = found[0]
    value = struct.unpack(">Q", moof[pos + 4:pos + 12])[0] if moof[pos] == 1 else struct.unpack(">I", moof[pos + 4:pos + 8])[0]
    return value / scale - BASE_TS


# One rendition

class Segment:
    __slots__ = ("chunks", "done", "dead")

    def __init__(self):
        self.chunks, self.done, self.dead = [], False, False


class Track:
    def __init__(self, ffmpeg, input_options, source, index, codec, channels, points, file_start, video):
        self.ffmpeg = ffmpeg
        self.input_options = input_options
        self.source = source
        self.index = index
        self.codec = codec
        self.channels = channels or 2
        self.points = points
        self.count = len(points) - 1
        self.file_start = file_start  # file time at T = 0
        self.video = video
        self.cond = threading.Condition()
        self.init = None
        self.segments = {}
        self.process = None
        self.worker = 0
        self.current = -1
        self.wanted = 0
        self.used = time.monotonic()
        self.closed = False

    @property
    def codec_tag(self):
        return COPY_AUDIO.get(self.codec, "ec-3" if self.channels > 2 else "mp4a.40.2")

    def command(self, index):
        position = self.file_start + self.points[index]
        seek = []
        if position > 0.001:
            # Just past the cue time, so the backward seek lands on that keyframe and not the one before.
            seek = ["-ss", f"{position + (0.015 if self.video else 0):.3f}"]
        if self.video:
            codec = ["-an", "-sn", "-dn", "-c:v", "copy"]
            muxer = ["-movflags", MOVFLAGS]
        else:
            if self.codec in COPY_AUDIO:
                encode = ["-c:a", "copy"]
            elif self.channels > 2:
                encode = ["-c:a", "eac3", "-b:a", "640k"]
            else:
                encode = ["-c:a", "aac", "-b:a", "256k"]
            codec = ["-vn", "-sn", "-dn", *encode, *(["-copypriorss:a:0", "0"] if seek else [])]
            muxer = ["-movflags", AUDIO_MOVFLAGS, "-frag_duration", "1000000"]
        return [
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-copyts",
            "-probesize", "1M", "-analyzeduration", "500000", *self.input_options(self.source),
            "-itsoffset", f"{BASE_TS - self.file_start:.6f}", *seek, "-i", self.source,
            "-map", f"0:{self.index}", "-map_chapters", "-1", "-map_metadata", "-1", *codec,
            "-avoid_negative_ts", "disabled", "-muxdelay", "0", "-muxpreload", "0",
            "-strict", "unofficial", "-f", "mp4", *muxer, "-",
        ]

    def _start(self, index):
        self._stop()
        self.worker += 1
        self.current = self.wanted = index
        self.segments = {key: value for key, value in self.segments.items()
                         if value.done and index - 2 <= key <= index + AHEAD}
        flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
        self.process = subprocess.Popen(self.command(index), stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, creationflags=flags)
        threading.Thread(target=self._read, args=(self.worker, self.process, index), daemon=True).start()

    def _stop(self):
        self.worker += 1
        for segment in self.segments.values():
            if not segment.done:
                segment.dead = True
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            self.process = None
        self.cond.notify_all()

    def _read(self, worker, process, index):
        header, scale, finished = [], None, False
        try:
            while True:
                with self.cond:
                    while not self.closed and worker == self.worker and index > self.wanted + AHEAD:
                        self.cond.wait(1)
                    if self.closed or worker != self.worker:
                        return
                kind, box = read_box(process.stdout)
                if kind is None:
                    finished = process.wait() == 0
                    break
                if kind in (b"ftyp", b"moov"):
                    header.append(box)
                    if kind == b"moov":
                        scale = timescale(box)
                        with self.cond:
                            self.init = self.init or b"".join(header)
                            self.cond.notify_all()
                    continue
                if kind != b"moof":
                    continue
                kind, data = read_box(process.stdout)
                if kind != b"mdat":
                    break
                moment = fragment_time(box, scale or 90000)
                with self.cond:
                    if worker != self.worker:
                        return
                    while moment is not None and index + 1 < self.count and moment >= self.points[index + 1] - 0.04:
                        if index in self.segments:
                            self.segments[index].done = True
                        index += 1
                        self.current = index
                    segment = self.segments.get(index)
                    if segment is None or segment.dead or segment.done:
                        segment = self.segments[index] = Segment()
                    segment.chunks.append(box + data)
                    self.segments = {key: value for key, value in self.segments.items()
                                     if key >= self.wanted - 2 or not value.done}
                    self.cond.notify_all()
        finally:
            if process.poll() is None:
                process.kill()
            process.stdout.close()
            process.wait()
            with self.cond:
                if worker == self.worker:
                    segment = self.segments.get(index)
                    if finished:
                        # The last process reached the end: what is left of the timeline is complete.
                        for rest in range(index, self.count):
                            self.segments.setdefault(rest, Segment()).done = True
                    elif segment is not None and not segment.done:
                        segment.dead = True
                    self.process = None
                    self.cond.notify_all()

    def get_init(self, timeout=40):
        deadline = time.monotonic() + timeout
        with self.cond:
            self.used = time.monotonic()
            if self.init is None and self.process is None:
                self._start(0)
            while self.init is None:
                left = deadline - time.monotonic()
                if self.closed or left <= 0 or self.process is None:
                    raise HlsError("Sem cabeçalho do fluxo.")
                self.cond.wait(min(left, 0.5))
            return self.init

    def get_segment(self, index, timeout=40):
        """The whole segment as bytes, or a generator of its pieces while it is still being cut."""
        if not 0 <= index < self.count:
            raise HlsError("Segmento fora do vídeo.")
        deadline = time.monotonic() + timeout
        with self.cond:
            self.used = time.monotonic()
            self.wanted = index
            self.cond.notify_all()
            segment = self.segments.get(index)
            if segment is None or segment.dead:
                if self.process is None or not self.current <= index <= self.current + 2:
                    self._start(index)
            while True:
                segment = self.segments.get(index)
                if segment is not None and not segment.dead and (segment.done or segment.chunks):
                    break
                left = deadline - time.monotonic()
                if self.closed or left <= 0 or (self.process is None and (segment is None or segment.dead)):
                    raise HlsError("O segmento não ficou pronto.")
                self.cond.wait(min(left, 0.5))
            if segment.done:
                return b"".join(segment.chunks)

        def pieces():
            sent = 0
            while True:
                with self.cond:
                    stall = time.monotonic() + 30
                    while sent >= len(segment.chunks) and not segment.done and not segment.dead and not self.closed:
                        if time.monotonic() > stall:
                            return
                        self.cond.wait(0.5)
                    batch = segment.chunks[sent:]
                    sent += len(batch)
                    over = not batch and (segment.done or segment.dead or self.closed)
                    self.used = time.monotonic()
                if over:
                    return
                yield from batch

        return pieces()

    def get_segment_bytes(self, index, timeout=120):
        """One whole segment, buffered, so the response can carry a Content-Length."""
        if not 0 <= index < self.count:
            raise HlsError("Segmento fora do vídeo.")
        deadline = time.monotonic() + timeout
        with self.cond:
            self.used = time.monotonic()
            self.wanted = index
            self.cond.notify_all()
            segment = self.segments.get(index)
            if segment is None or segment.dead:
                if self.process is None or not self.current <= index <= self.current + 2:
                    self._start(index)
            while True:
                segment = self.segments.get(index)
                if segment is not None and not segment.dead and segment.done:
                    return b"".join(segment.chunks)
                left = deadline - time.monotonic()
                if self.closed or left <= 0 or (self.process is None and (segment is None or segment.dead)):
                    raise HlsError("O segmento não ficou pronto.")
                self.cond.wait(min(left, 0.5))

    def idle(self):
        with self.cond:
            return time.monotonic() - self.used > IDLE_SECONDS

    def close(self):
        with self.cond:
            self.closed = True
            self._stop()
            self.segments.clear()


# Playlists

def video_codec(track):
    name = track.get("codec_name")
    level = int(track.get("level") or 0)
    profile = str(track.get("profile", ""))
    if name == "hevc":
        return f"hvc1.2.4.L{level or 153}.B0" if "10" in profile else f"hvc1.1.6.L{level or 153}.B0"
    if name == "h264":
        idc = {"Baseline": 0x42, "Constrained Baseline": 0x42, "Main": 0x4D, "High": 0x64, "High 10": 0x6E}.get(profile, 0x64)
        return f"avc1.{idc:02X}00{level or 51:02X}"
    return None


def language_tag(track, fallback):
    return re.sub(r"[^A-Za-z-]", "", track.get("tags", {}).get("language", "")) or fallback


def media_playlist(prefix, points):
    longest = max(points[index + 1] - points[index] for index in range(len(points) - 1))
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{max(1, math.ceil(longest))}",
             "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS",
             f'#EXT-X-MAP:URI="{prefix}_init.mp4"']
    for index in range(len(points) - 1):
        lines += [f"#EXTINF:{points[index + 1] - points[index]:.6f},", f"{prefix}_{index}.m4s"]
    return "\n".join(lines + ["#EXT-X-ENDLIST", ""])


def segment_points(total, cues=None, step=VIDEO_SEGMENT, start=0.0):
    points = [0.0]
    candidates = (cue - start for cue in cues) if cues is not None else (step * index for index in range(1, int(total / step) + 2))
    for moment in candidates:
        moment = round(moment, 6)
        if moment - points[-1] >= step and total - moment >= 1.0:
            points.append(moment)
    points.append(round(total, 6))
    return points


class Session:
    def __init__(self, tracks, master):
        self.tracks = tracks
        self.master = master

    def idle(self):
        return all(track.idle() for track in self.tracks.values())

    def close(self):
        for track in self.tracks.values():
            track.close()


def build_session(ffmpeg, input_options, video, dub, video_info, dub_info, video_track, dub_track, offset_ms, cues):
    """Plans the shared timeline: offset_ms = time in the 4K - time in the dub, as in the rest of the add-on."""
    offset = offset_ms / 1000
    first = next((cue for cue in cues if cue >= max(offset, 0) - 0.001), None)
    if first is None:
        raise HlsError("Sem ponto de corte no 4K depois do início da dublagem.")

    def length(info, track):
        for value in (track.get("duration"), track.get("tags", {}).get("DURATION"), info.get("format", {}).get("duration")):
            try:
                if value and ":" in value:
                    hours, minutes, seconds = map(float, value.split(":"))
                    return 3600 * hours + 60 * minutes + seconds
                if value:
                    return float(value)
            except ValueError:
                continue
        raise HlsError("Duração desconhecida.")

    total = min(length(video_info, video_track) - first, length(dub_info, dub_track) - (first - offset))
    if total < 30:
        raise HlsError("Trecho em comum curto demais.")
    video_points = segment_points(total, cues, VIDEO_SEGMENT, first)
    audio_points = segment_points(total, step=AUDIO_SEGMENT)
    tracks = {
        "video": Track(ffmpeg, input_options, video, video_track["index"], video_track["codec_name"], 0,
                       video_points, first, True),
        "dub": Track(ffmpeg, input_options, dub, dub_track["index"], dub_track.get("codec_name"),
                     dub_track.get("channels"), audio_points, first - offset, False),
    }
    originals = [track for track in video_info["streams"] if track["codec_type"] == "audio"
                 and not re.search(r"comment|coment", track.get("tags", {}).get("title", ""), re.I)]
    # A compatibility track (AC-3, E-AC-3) is copied; TrueHD and DTS would need encoding on the fly.
    original = next((track for track in originals if track.get("codec_name") in COPY_AUDIO), originals[0] if originals else None)
    if original is not None:
        tracks["orig"] = Track(ffmpeg, input_options, video, original["index"], original.get("codec_name"),
                               original.get("channels"), audio_points, first, False)

    codecs = [codec for codec in [video_codec(video_track)] if codec]
    codecs += list(dict.fromkeys(track.codec_tag for name, track in tracks.items() if name != "video"))
    rate = int(video_track.get("bit_rate") or video_info.get("format", {}).get("bit_rate") or 40_000_000)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS",
             '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Português (Brasil)",LANGUAGE="pt-BR",'
             'DEFAULT=YES,AUTOSELECT=YES,URI="dub.m3u8"']
    if original is not None:
        lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Original",LANGUAGE="{language_tag(original, "und")}",'
                     'DEFAULT=NO,AUTOSELECT=YES,URI="orig.m3u8"')
    attributes = [f"BANDWIDTH={rate + 1_000_000}", f'RESOLUTION={video_track.get("width")}x{video_track.get("height")}']
    if len(codecs) > 1:
        attributes.append(f'CODECS="{",".join(codecs)}"')
    lines += ["#EXT-X-STREAM-INF:" + ",".join(attributes + ['AUDIO="audio"']), "video.m3u8", ""]
    return Session(tracks, "\n".join(lines))


class Sessions:
    """Plans per title, prepared while the source list is open, and the running sessions."""

    def __init__(self, limit=2):
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.plans = {}
        self.active = {}
        self.limit = limit
        self.janitor = threading.Thread(target=self._sweep, daemon=True)
        self.janitor.start()

    def plan(self, key, build):
        """Future of the session for key; build runs once, again after a failure."""
        with self.lock:
            future = self.plans.get(key)
            if future is None or (future.done() and future.exception() is not None):
                future = self.plans[key] = self.pool.submit(build)
            return future

    def session(self, key, build):
        with self.lock:
            current = self.active.get(key)
            if current is not None:
                return current
        session = self.plan(key, build).result()
        with self.lock:
            if key in self.active:
                return self.active[key]
            while len(self.active) >= self.limit:
                oldest = next(iter(self.active))
                self.active.pop(oldest).close()
                self.plans.pop(oldest, None)
            self.active[key] = session
            return session

    def get(self, key):
        with self.lock:
            return self.active.get(key)

    def _sweep(self):
        while True:
            time.sleep(15)
            with self.lock:
                for key in [key for key, session in self.active.items() if session.idle()]:
                    self.active.pop(key).close()
                    # Direct links expire: the next play plans again.
                    self.plans.pop(key, None)

    def close(self):
        with self.lock:
            for session in self.active.values():
                session.close()
            self.active.clear()
        self.pool.shutdown(wait=False, cancel_futures=True)
