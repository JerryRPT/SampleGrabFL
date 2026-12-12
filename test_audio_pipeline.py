import hashlib
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import backend


class DownloadTests(unittest.TestCase):
    def test_keeps_native_file_and_uses_downloader_reported_path(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "actual.opus")
            source.write_bytes(b"original compressed audio")
            downloader = Mock()
            downloader.extract_info.return_value = {
                "requested_downloads": [{"filepath": str(source)}]
            }
            module = Mock()
            module.YoutubeDL.return_value.__enter__ = Mock(return_value=downloader)
            module.YoutubeDL.return_value.__exit__ = Mock(return_value=False)

            result = backend.download_best_audio("https://example.com/audio", "unused.%(ext)s", Mock(), module)

            self.assertEqual(result, str(source))
            self.assertEqual(source.read_bytes(), b"original compressed audio")
            options = module.YoutubeDL.call_args.args[0]
            self.assertEqual(options["format"], "bestaudio/best")
            self.assertFalse(options.get("postprocessors"))
            downloader.prepare_filename.assert_not_called()

    def test_bestaudio_does_not_restrict_to_a_lower_quality_extension(self):
        import yt_dlp

        formats = [
            {"format_id": "140", "url": "https://example.com/a.m4a", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
            {"format_id": "251", "url": "https://example.com/a.webm", "ext": "webm", "vcodec": "none", "acodec": "opus", "abr": 160},
        ]
        for available, expected in [(formats, "251"), (formats[:1], "140")]:
            with yt_dlp.YoutubeDL({"format": "bestaudio/best", "quiet": True}) as downloader:
                info = downloader.process_ie_result({"id": "test", "title": "test", "formats": available}, download=False)
            self.assertEqual(info["format_id"], expected)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
class CompatibilityTests(unittest.TestCase):
    def test_download_analysis_and_history_use_wav_and_preserve_original(self):
        class QuietHandler(SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "test.webm")
            subprocess.run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                "-i", "aevalsrc=0.1*sin(2*PI*440*t)+0.1*sin(2*PI*554.365*t)+0.1*sin(2*PI*659.255*t):s=48000:d=5",
                "-ac", "2", "-c:a", "libopus", str(source),
            ], check=True, capture_output=True)
            server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=folder))
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                completed = subprocess.run([
                    sys.executable, str(Path(backend.__file__).resolve()),
                    f"http://127.0.0.1:{server.server_port}/test.webm", str(Path(folder, "downloads")),
                ], capture_output=True, text=True, timeout=90, env={**os.environ, "APPDATA": folder})
            finally:
                server.shutdown()
                server.server_close()
                worker.join()

            self.assertEqual(completed.returncode, 0, completed.stderr)
            events = [json.loads(line) for line in completed.stdout.splitlines() if line.startswith("{")]
            result = events[-1]
            self.assertNotIn("error", result, result)
            self.assertTrue(result["file"].endswith("_FL.wav"))
            self.assertTrue(result["source_file"].endswith(".webm"))
            self.assertEqual(Path(result["source_file"]).read_bytes(), source.read_bytes())
            self.assertGreater(result["bpm"], 0)
            self.assertTrue(result["key"])
            history = json.loads(Path(folder, "jerryrpt", "SampleGrab", "history.json").read_text())
            self.assertEqual(history[0], result)

    def test_opus_and_aac_decode_without_changing_samples_rate_or_channels(self):
        import numpy as np
        import soundfile as sf

        with tempfile.TemporaryDirectory() as folder:
            for extension, codec, rate in [("webm", "libopus", 48000), ("m4a", "aac", 44100)]:
                with self.subTest(codec=codec):
                    source = Path(folder, f"source.{extension}")
                    subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration=0.5",
                        "-ac", "2", "-c:a", codec, str(source),
                    ], check=True, capture_output=True)
                    original_hash = hashlib.sha256(source.read_bytes()).digest()

                    output = backend.prepare_fl_audio(str(source))
                    samples, actual_rate = sf.read(output, dtype="float32", always_2d=True)
                    reference = subprocess.run([
                        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(source),
                        "-map", "0:a:0", "-f", "f32le", "-c:a", "pcm_f32le", "pipe:1",
                    ], check=True, capture_output=True).stdout

                    self.assertEqual(actual_rate, rate)
                    self.assertEqual(samples.shape[1], 2)
                    self.assertEqual(sf.info(output).subtype, "FLOAT")
                    np.testing.assert_array_equal(samples.ravel(), np.frombuffer(reference, dtype="<f4"))
                    self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original_hash)

    def test_float_headroom_is_not_clipped(self):
        import numpy as np
        import soundfile as sf

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "over.wav")
            samples = np.array([0.0, 1.2, -1.2, 0.5], dtype="float32")
            sf.write(source, samples, 48000, subtype="FLOAT")
            result, rate = sf.read(backend.prepare_fl_audio(str(source)), dtype="float32")
            np.testing.assert_array_equal(result, samples)
            self.assertEqual(rate, 48000)

    def test_failed_decode_keeps_source_and_previous_wav_and_cleans_temp_file(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "broken.webm")
            source.write_bytes(b"invalid media")
            previous = Path(folder, "broken_FL.wav")
            previous.write_bytes(b"previous successful output")

            with self.assertRaisesRegex(RuntimeError, "FFmpeg"):
                backend.prepare_fl_audio(str(source))

            self.assertEqual(source.read_bytes(), b"invalid media")
            self.assertEqual(previous.read_bytes(), b"previous successful output")
            self.assertEqual(sorted(os.listdir(folder)), ["broken.webm", "broken_FL.wav"])


if __name__ == "__main__":
    unittest.main()
