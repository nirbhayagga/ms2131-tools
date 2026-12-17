"""Tests for audiocheck.py on generated tones (a few seconds each). Needs numpy; plays nothing."""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import audiocheck  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None


def tones(seconds=3.0, ppm=0.0):
    """The test tones as the card would deliver them, with the source's clock ppm fast: 16-bit steps, full scale 1."""
    t = np.arange(round(seconds * 48000)) / 48000 * (1 + ppm / 1e6)
    x = np.stack([np.sin(2 * np.pi * 997 * t), np.sin(2 * np.pi * 1499 * t)], 1) * audiocheck.LEVEL
    return np.round(x * 32767) / 32768


@unittest.skipIf(np is None, "numpy is not installed")
class CheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def check_file(self, path):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audiocheck.check(path)
        return code, out.getvalue()

    def test_clean_file_passes(self):
        path = os.path.join(self.dir, "tones.wav")
        with contextlib.redirect_stdout(io.StringIO()):
            audiocheck.make(path, 3)
        code, out = self.check_file(path)
        self.assertEqual(code, 0, out)
        self.assertIn("Verdict: OK", out)
        left, right = audiocheck.analyse(audiocheck.load(path))["channels"]
        self.assertEqual((left["nominal"], right["nominal"]), (997, 1499))
        for c in (left, right):
            self.assertAlmostEqual(c["level"], -20, delta=0.1)
            self.assertAlmostEqual(c["ppm"], 0, delta=1)
            self.assertLess(c["crosstalk"], -90)
            self.assertEqual((c["gaps"], c["clicks"]), ([], []))

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is not installed")
    def test_video_file_passes(self):
        # Black picture and AAC sound, decoded again by ffmpeg: the codec must not look like clicks
        path = os.path.join(self.dir, "tones.mkv")
        with contextlib.redirect_stdout(io.StringIO()):
            audiocheck.make(path, 3)
        code, out = self.check_file(path)
        self.assertEqual(code, 0, out)

    def test_swapped(self):
        result = audiocheck.analyse(tones()[:, ::-1])
        self.assertIn("left and right are swapped", audiocheck.verdict(result)[0])

    def test_mixed(self):
        x = tones()
        result = audiocheck.analyse(np.stack([x.mean(1)] * 2, 1))
        self.assertIn("left and right are mixed", audiocheck.verdict(result)[0])

    def test_gap(self):
        x = tones()
        x[72000:72960] = 0  # 20 ms at 1.5 s
        result = audiocheck.analyse(x)
        for c in result["channels"]:
            self.assertEqual(len(c["gaps"]), 1)
            self.assertAlmostEqual(c["gaps"][0][0], 1.5, delta=0.002)
            self.assertAlmostEqual(c["gaps"][0][1], 0.02, delta=0.002)
            self.assertEqual(c["clicks"], [])  # the edges of the gap are not counted again
        self.assertIn("1 gap on the left", audiocheck.verdict(result)[0])

    def test_click(self):
        x = tones()
        x[100000, 0] += 0.05  # one sample at 2.0833 s
        left, right = audiocheck.analyse(x)["channels"]
        self.assertEqual(len(left["clicks"]), 1)
        self.assertAlmostEqual(left["clicks"][0], 100000 / 48000, delta=0.0001)
        self.assertEqual(right["clicks"], [])

    def test_dropped_sample(self):
        x = np.delete(tones(), 60000, 0)
        self.assertEqual(len(audiocheck.analyse(x)["channels"][1]["clicks"]), 1)

    def test_clock_error(self):
        for c in audiocheck.analyse(tones(ppm=100))["channels"]:
            self.assertAlmostEqual(c["ppm"], 100, delta=10)

    def test_silence_around_the_tone_is_ignored(self):
        x = np.concatenate([np.zeros((96000, 2)), tones(), np.zeros((48000, 2))])
        result = audiocheck.analyse(x)
        self.assertAlmostEqual(result["tone"][0], 2, delta=0.02)
        self.assertEqual(audiocheck.verdict(result)[0], [])


class RecordTest(unittest.TestCase):
    """--record with ffmpeg mocked: records nothing and plays nothing."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "rec.wav")
        which = unittest.mock.patch.object(audiocheck.shutil, "which", return_value="/usr/bin/ffmpeg")
        which.start()
        self.addCleanup(which.stop)

    def ffmpeg(self, write=True, code=0, interrupt=False):
        """A fake ffmpeg that writes 3 s of tones to the output, as the card would deliver them."""
        test = self

        class Proc:
            def __init__(self, cmd):
                test.cmd = cmd
                self.calls = 0
                if write:
                    with contextlib.redirect_stdout(io.StringIO()):
                        audiocheck.write_wav(cmd[-1], 3)

            def wait(self):
                self.calls += 1
                if interrupt and self.calls == 1:
                    raise KeyboardInterrupt
                return code
        return unittest.mock.patch.object(audiocheck.subprocess, "Popen", Proc)

    def record(self, **kw):
        with self.ffmpeg(**kw), contextlib.redirect_stdout(io.StringIO()):
            audiocheck.record("hw:2", self.path, 310)

    def test_command(self):
        self.record()
        self.assertTrue(os.path.isfile(self.path))
        cmd = " ".join(self.cmd)
        for part in ("-f alsa", "-channels 2", "-sample_rate 48000", "-i hw:2", "-t 310", "-c:a pcm_s16le", "-n"):
            self.assertIn(part, cmd)
        self.assertEqual(self.cmd[-1], self.path)

    def test_ctrl_c_keeps_the_recording(self):
        self.record(interrupt=True, code=255)
        self.assertTrue(os.path.isfile(self.path))

    def test_ffmpeg_fails(self):
        with self.assertRaises(SystemExit) as e:
            self.record(write=False, code=1)
        self.assertIn("could not record from hw:2", str(e.exception.code))

    def test_refusals(self):
        open(self.path, "w").close()
        for path, words in ((self.path, "already exists"), (self.path[:-4] + ".mkv", "ending in .wav")):
            with self.assertRaises(SystemExit) as e:
                self.record() if path == self.path else audiocheck.record("hw:2", path, 310)
            self.assertIn(words, str(e.exception.code))

    @unittest.skipIf(np is None, "numpy is not installed")
    def test_record_then_check(self):
        with self.ffmpeg(), unittest.mock.patch.object(sys, "argv", ["audiocheck.py", "check", self.path, "--record",
                                                                     "hw:2", "--seconds", "1"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                audiocheck.main()
        self.assertEqual(e.exception.code, 0, out.getvalue())
        self.assertIn("-t 1 ", " ".join(self.cmd))
        self.assertIn("Verdict: OK", out.getvalue())


if __name__ == "__main__":
    unittest.main()
