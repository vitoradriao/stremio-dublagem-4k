import json
import random
import wave
from array import array
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from threading import BoundedSemaphore, Thread
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import addon
from sources import SourceChoice, choose_sources


class DublagemTest(unittest.TestCase):
    def test_remux_e_stremio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media = root / "media"
            video, dub, cut = [root / f"{name}.mkv" for name in ("4k", "dublado", "outro-corte")]

            randomizer = random.Random(12)
            frames = [randomizer.randbytes(32 * 18) for _ in range(200)]
            self.make_clip(video, frames[:180], "3840:2160", "eng", 0, hdr=True)
            self.make_clip(dub, frames[:6] + frames[:174], "1920:1080", "por", 6.6, audio_tail=8)
            self.make_clip(cut, frames[:90] + frames[110:200], "1920:1080", "por", 6)

            result = self.cli(media, "tt1234567:2:5", video, dub)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("-600 ms", result.stdout)
            merged = media / "tt1234567_2_5.mkv"
            original_hashes = self.video_hashes(video)
            self.assertTrue(original_hashes)
            self.assertEqual(original_hashes, self.video_hashes(merged))
            info = addon.probe(str(merged))
            image = addon.video_stream(info)
            self.assertEqual(image["width"], 3840)
            self.assertEqual(image["codec_name"], "hevc")
            self.assertEqual(image["pix_fmt"], "yuv420p10le")
            self.assertAlmostEqual(float(info["format"]["duration"]), 18.0, delta=0.05)
            self.assertEqual(image["color_transfer"], "smpte2084")
            audio = addon.audio_streams(info)
            self.assertEqual([item["tags"]["language"] for item in audio], ["por", "eng"])
            self.assertEqual([item["disposition"]["default"] for item in audio], [1, 0])
            self.assertAlmostEqual(self.first_tone(merged), 6.0, delta=0.05)

            manual = self.cli(media, "tt2345678", video, dub, "--offset-ms", "350")
            self.assertEqual(manual.returncode, 0, manual.stdout + manual.stderr)
            self.assertAlmostEqual(self.first_tone(media / "tt2345678.mkv"), 6.95, delta=0.05)

            repeat = self.cli(media, "tt1234567:2:5", video, dub, "--offset-ms", "0")
            self.assertNotEqual(repeat.returncode, 0)
            self.assertIn("Já existe uma versão pronta", repeat.stderr)
            self.assertEqual(original_hashes, self.video_hashes(merged))

            wrong_cut = self.cli(media, "tt1234567:2:6", video, cut)
            self.assertNotEqual(wrong_cut.returncode, 0)
            self.assertFalse((media / "tt1234567_2_6.mkv").exists())
            self.assertIn("corte", wrong_cut.stderr.lower())
            self.check_addon(media, merged, video, dub)

    def test_fallback_torbox(self):
        root = "https://example.org/"
        video = {"name": "[TB+] Torrentio\n4k", "title": "The.Wire.S01E01.2160p", "url": root + "video"}
        stereo = {"name": "720p dublado", "url": root + "stereo"}
        dual = {"name": "[TB+] Torrentio\n720p", "title": "Dual Audio / 🇬🇧 / 🇵🇹", "url": root + "dual"}
        captions = {"name": "4K", "title": "Legendado em português", "url": root + "subs"}
        native = {"name": "2160p", "title": "PT-BR", "url": root + "native"}
        ambiguous = {"name": "[TB+] 4K", "title": "Blu-ray disc · 🇬🇧 / 🇵🇹", "url": root + "disc"}
        self.assertEqual(choose_sources([video, stereo, dual, captions]).pairs[0], (video["url"], dual["url"]))
        self.assertEqual(choose_sources([video, dual, native]), SourceChoice(native=True))
        self.assertEqual(choose_sources([video, dual, ambiguous]).pairs[0], (video["url"], dual["url"]))
        self.assertFalse(choose_sources([video, captions]).pairs)
        self.assertFalse(choose_sources([dict(video, name="[TB download] Torrentio"), dual]).pairs)

    def test_usa_outra_edicao_4k_compativel(self):
        base = "https://example.org/"
        video = {"name": "[TB+] 4K", "title": "International Cut", "url": base + "intl"}
        extended = dict(video, title="Extended 2160p", url=base + "extended")
        audio = {"name": "[TB+] 1080p", "title": "Versão Extendida · Dublado", "url": base + "dub",
                 "behaviorHints": {"filename": "extended-dual.mkv"}}
        mirror = dict(audio, url=base + "mirror")
        unknown = {"name": "720p · Dublado", "url": base + "unknown"}
        pairs = choose_sources([video, extended, audio, mirror, unknown]).pairs
        self.assertEqual(pairs[0], (extended["url"], audio["url"]))
        self.assertNotIn((video["url"], audio["url"]), pairs)
        self.assertTrue(all(mirror["url"] not in pair for pair in pairs))

    def test_acha_o_trecho_pelo_envelope_do_audio(self):
        randomizer = random.Random(14)
        candidate = [[randomizer.gauss(0, 1) for _ in range(7000)] for _ in range(2)]
        lag, score, lead = addon.find_lag([feature[2302:3302] for feature in candidate], candidate)
        self.assertEqual(lag, 2302)
        self.assertGreater(score, 0.99)
        # Noise that is not smooth loses part of the rough score when the lag falls between blocks.
        self.assertGreater(lead, 0.3)
        self.assertIsNone(addon.find_lag([[1.0] * 1000] * 2, candidate))

    def test_alinha_pelo_audio_quando_a_dublada_tem_logos_a_mais(self):
        randomizer = random.Random(21)
        gains = [randomizer.choice((200, 1500, 6000, 20000)) for _ in range(3600 + 137)]
        with tempfile.TemporaryDirectory() as directory:
            original, dubbed = Path(directory) / "original.wav", Path(directory) / "dublado.wav"
            self.noise_track(original, gains[137:])
            self.noise_track(dubbed, gains)
            offset = addon.audio_offset(str(original), str(dubbed), (0, 0), 360, 373.7)
        self.assertAlmostEqual(offset, -13700, delta=20)

    def noise_track(self, path, gains, rate=4000):
        randomizer = random.Random(len(gains))
        samples = array("h", (int(gain * randomizer.uniform(-1, 1)) for gain in gains for _ in range(rate // 10)))
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(samples.tobytes())

    def test_audio_decide_e_imagem_fica_de_reserva(self):
        image = {"index": 0, "codec_type": "video", "width": 3840, "duration": "1000"}
        english = {"index": 1, "codec_type": "audio", "tags": {"language": "eng"}}
        portuguese = {"index": 2, "codec_type": "audio", "tags": {"language": "pt-BR"}}
        source = {"streams": [image, english], "format": {"duration": "1000"}}
        donor = {"streams": [image, english, portuguese], "format": {"duration": "1000"}}
        video_url, dub_url = "https://example.org/video", "https://example.org/dub"
        inputs = {video_url: source, dub_url: donor}
        with (
            patch.object(addon, "probe", side_effect=inputs.__getitem__),
            patch.object(addon, "audio_offset", side_effect=[None, 13700]) as by_sound,
            patch.object(addon, "auto_offset", return_value=-750) as by_image,
        ):
            args, offset = addon.mux_arguments(video_url, dub_url, label_confirms_audio=True)
        self.assertEqual([call.args[2] for call in by_sound.call_args_list], [(1, 1), (1, 2)])
        by_image.assert_not_called()
        self.assertEqual((offset, args[args.index("-itsoffset") + 1]), (13700, "13.700"))

        with (
            patch.object(addon, "probe", side_effect=inputs.__getitem__),
            patch.object(addon, "audio_offset", return_value=None),
            patch.object(addon, "auto_offset", return_value=-750) as by_image,
        ):
            args, offset = addon.mux_arguments(video_url, dub_url, label_confirms_audio=True)
        by_image.assert_called_once()
        self.assertEqual(args[args.index("-ss") + 1], "0.750")
        self.assertNotIn("-itsoffset", args)
        self.assertEqual(offset, -750)

    def test_edl_atrasa_video_ou_audio(self):
        video, dub = "https://a/v", "https://a/d,x"
        self.assertEqual(addon.edl_document(video, dub, 350), "# mpv EDL v0\n!new_stream\n%11%https://a/v,start=0.350\n"
                         "!new_stream\n%13%https://a/d,x,start=0.000\n")
        self.assertIn("%13%https://a/d,x,start=0.600\n", addon.edl_document(video, dub, -600))
        self.assertIn("%11%https://a/v,start=0.000\n", addon.edl_document(video, dub, -600))

    def test_alinhamento_volta_para_cpu_sem_gpu(self):
        randomizer = random.Random(3)
        frames = [tuple(randomizer.uniform(-2, 2) for _ in range(addon.FRAME_SIZE)) for _ in range(400)]
        modes = set()

        def fake_samples(source, track, start, stops, download=None):
            modes.add(download)
            if download:
                raise addon.MediaError("d3d11va indisponível")
            first = round(start * addon.FPS)
            return frames[first:first + stops]

        image = {"index": 0, "pix_fmt": "yuv420p10le"}
        with patch.object(addon, "samples", side_effect=fake_samples):
            self.assertEqual(addon.auto_offset("v", "d", image, image, 30, 30), 0)
        self.assertEqual(modes, {None, addon.gpu_format(image)})

    def cli(self, media, identifier, video, dub, *extra):
        return subprocess.run(
            [sys.executable, str(addon.ROOT / "addon.py"), "--media-dir", str(media), "preparar",
             "--id", identifier, "--video", str(video), "--dub", str(dub), *extra],
            capture_output=True, text=True, encoding="utf-8",
            env={**addon.os.environ, "PYTHONIOENCODING": "utf-8"},
        )

    def make_clip(self, target, frames, resolution, language, tone_start, hdr=False, audio_tail=0):
        raw = target.with_suffix(".raw")
        raw.write_bytes(b"".join(frames))
        expression = f"if(gte(t,{tone_start}),0.5*sin(2*PI*440*t),0)"
        codec = ["-c:v", "libx264", "-crf", "26"]
        pixel_format = "yuv420p"
        if hdr:
            codec = [
                "-c:v", "libx265", "-crf", "28",
                "-x265-params", "pools=3:frame-threads=2:log-level=error:hdr10=1:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
                "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
            ]
            pixel_format = "yuv420p10le"
        addon.run_tool("ffmpeg", [
            "-v", "error", "-nostdin", "-f", "rawvideo", "-pix_fmt", "gray", "-video_size", "32x18",
            "-framerate", "10", "-i", str(raw), "-f", "lavfi", "-i", f"aevalsrc='{expression}':s=48000:d={len(frames) / 10 + audio_tail}",
            "-filter_threads", "1", "-vf", f"scale={resolution}:flags=neighbor,format={pixel_format}",
            *codec, "-preset", "ultrafast", "-g", "10", "-threads", "3",
            "-c:a", "aac", "-metadata:s:a:0", f"language={language}", str(target),
        ], capture=False)

    def video_hashes(self, path):
        payload = addon.run_tool("ffprobe", [
            "-v", "error", "-select_streams", "v:0", "-show_packets", "-show_data_hash", "SHA256",
            "-show_entries", "packet=data_hash", "-of", "json", str(path),
        ])
        return [item["data_hash"] for item in json.loads(payload)["packets"]]

    def first_tone(self, path):
        payload = addon.run_tool("ffmpeg", [
            "-v", "error", "-i", str(path), "-map", "0:a:0", "-af", "aresample=8000:async=1:first_pts=0",
            "-ac", "1", "-f", "s16le", "-",
        ])
        pcm = memoryview(payload).cast("h")
        first = next(index for index, amplitude in enumerate(pcm) if abs(amplitude) > 2000)
        return first / 8000

    def check_addon(self, media, file, video, dub):
        with addon.ThreadingHTTPServer((addon.HOST, 0), addon.StremioHandler) as server:
            server.media_dir = media
            process = Thread(target=server.serve_forever, daemon=True)
            process.start()
            try:
                url = f"http://{addon.HOST}:{server.server_port}"
                with urlopen(url + "/manifest.json") as response:
                    self.assertEqual(json.load(response)["id"], "local.dublagem4k")
                    self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
                with urlopen(url + "/stream/series/tt1234567%3A2%3A5.json") as response:
                    stream_url = json.load(response)["streams"][0]["url"]
                playback = addon.run_tool("ffprobe", [
                    "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", stream_url,
                ])
                tracks = json.loads(playback)["streams"]
                self.assertEqual([track["codec_type"] for track in tracks], ["video", "audio", "audio"])
                self.assertEqual(tracks[0]["codec_name"], "hevc")
                with urlopen(url + "/stream/series/tt1234567:2:6.json") as response:
                    self.assertEqual(json.load(response)["streams"], [])
                with urlopen(url + "/stream/movie/tt2345678.json") as response:
                    self.assertEqual(len(json.load(response)["streams"]), 1)
                with urlopen(Request(stream_url, method="HEAD")) as response:
                    self.assertEqual(int(response.headers["Content-Length"]), file.stat().st_size)
                    self.assertEqual(response.headers["Accept-Ranges"], "bytes")
                with urlopen(Request(stream_url, headers={"Range": "bytes=100-199"})) as response:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.headers["Content-Range"], f"bytes 100-199/{file.stat().st_size}")
                    with file.open("rb") as local:
                        local.seek(100)
                        self.assertEqual(response.read(), local.read(100))
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(stream_url, headers={"Range": "bytes=999999999999-"}))
                with error.exception as response:
                    self.assertEqual(response.code, 416)

                server.live_slots = BoundedSemaphore(2)
                server.offsets = addon.Offsets(media / "atrasos.json")
                server.sources = SimpleNamespace(lookup=lambda *args: SourceChoice(pairs=((str(video), str(dub)),)))
                with urlopen(url + "/stream/series/tt1234567:2:5.json") as response:
                    edl_url, stream_url = [item["url"] for item in json.load(response)["streams"][:2]]
                    self.assertIn("/live/", stream_url)
                expected = f"%{len(str(dub))}%{dub},start=0.600"
                with urlopen(edl_url, timeout=60) as response:
                    self.assertIn(expected, response.read().decode("utf-8"))
                saved = (media / "atrasos.json").read_text(encoding="utf-8")
                self.assertEqual(list(json.loads(saved).values()), [-600])
                self.assertNotIn(str(dub), saved)
                # A restart reads the saved delay instead of aligning again.
                server.offsets = addon.Offsets(media / "atrasos.json")
                with patch.object(addon, "live_arguments", side_effect=AssertionError("alinhou de novo")):
                    with urlopen(edl_url, timeout=5) as response:
                        self.assertIn(expected, response.read().decode("utf-8"))
                with urlopen(Request(stream_url, method="HEAD")) as response:
                    self.assertEqual(response.headers["Accept-Ranges"], "none")
                with urlopen(stream_url, timeout=30) as response:
                    self.assertIsNone(response.headers.get("Content-Length"))
                    self.assertTrue(response.read(4).startswith(b"\x1a\x45\xdf\xa3"))
                playback = addon.run_tool("ffprobe", [
                    "-v", "error", "-show_entries", "stream=codec_name,width,height:stream_tags=language:format=duration",
                    "-of", "json", stream_url,
                ], timeout=30)
                stream_info = json.loads(playback)
                self.assertAlmostEqual(float(stream_info["format"]["duration"]), 18.0, delta=0.05)
                tracks = stream_info["streams"]
                self.assertEqual((tracks[0]["width"], tracks[0]["height"]), (3840, 2160))
                self.assertEqual([track["tags"]["language"] for track in tracks[1:]], ["por", "eng"])
                self.assertEqual(sorted(path.name for path in media.iterdir()), ["atrasos.json", "tt1234567_2_5.mkv", "tt2345678.mkv"])

                server.sources.lookup = lambda *args: SourceChoice(native=True)
                with urlopen(url + "/stream/series/tt1234567:2:5.json") as response:
                    self.assertEqual(json.load(response)["streams"], [])
            finally:
                server.shutdown()
                process.join()

    def test_hls_http(self):
        import hls

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video, dub = root / "hls-video.mkv", root / "hls-dub.mkv"
            addon.run_tool("ffmpeg", [
                "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=36",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "48",
                "-keyint_min", "48", "-sc_threshold", "0", str(video),
            ], capture=False)
            addon.run_tool("ffmpeg", [
                "-v", "error", "-f", "lavfi", "-i", "sine=f=440:r=48000:d=36",
                "-c:a", "aac", str(dub),
            ], capture=False)
            video_info, dub_info = addon.probe(str(video)), addon.probe(str(dub))
            image = addon.video_stream(video_info)
            dub_track = addon.audio_streams(dub_info)[0]
            cues = [float(index * 4) for index in range(10)]
            session = hls.build_session(
                addon.tool_path("ffmpeg"), addon.input_options, str(video), str(dub),
                video_info, dub_info, image, dub_track, 0, cues,
            )
            server = addon.AddonServer((addon.HOST, 0), addon.StremioHandler)
            server.media_dir = root
            process = Thread(target=server.serve_forever, daemon=True)
            process.start()
            try:
                with patch.object(addon, "build_hls_session", return_value=session):
                    url = f"http://{addon.HOST}:{server.server_port}/hls/tt1234567"
                    with urlopen(url + "/master.m3u8") as response:
                        master = response.read().decode("utf-8")
                        self.assertEqual(response.status, 200)
                    self.assertIn('AUDIO="audio"', master)
                    self.assertIn("video.m3u8", master)
                    with urlopen(url + "/video.m3u8") as response:
                        playlist = response.read().decode("utf-8")
                    self.assertIn('#EXT-X-MAP:URI="video_init.mp4"', playlist)
                    self.assertEqual(playlist.count("#EXTINF:"), len(cues) - 1)
                    with urlopen(url + "/video_init.mp4") as response:
                        init = response.read()
                    self.assertEqual(init[4:8], b"ftyp")
                    with urlopen(url + "/video_0.m4s") as response:
                        segment = response.read()
                        self.assertEqual(int(response.headers["Content-Length"]), len(segment))
                    self.assertEqual(segment[4:8], b"moof")
                    with urlopen(url + "/dub_0.m4s") as response:
                        self.assertGreater(len(response.read()), 0)
                    with urlopen(Request(url + "/master.m3u8", method="HEAD")) as response:
                        self.assertGreater(int(response.headers["Content-Length"]), 0)
                    with self.assertRaises(HTTPError) as error:
                        urlopen(url + "/video_9999.m4s")
                    with error.exception as response:
                        self.assertEqual(response.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                server.hls.close()
                session.close()
                process.join()


if __name__ == "__main__":
    unittest.main()

