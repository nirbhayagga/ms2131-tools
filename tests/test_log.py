"""Genlock log rendering with fake registers; no device access."""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import patch_1440p as p  # noqa: E402


class LogTest(unittest.TestCase):
    def render(self, mark=p.STATE_MARK, gain=p.GAIN_BIG, passes=117):
        regs = {p.G: mark, p.S_P: passes, p.S_LOGI: (p.LOG + 4) & 255, p.G + 12: 1, p.S_GAIN: gain,
                p.S_FRAME: 800 & 255, p.S_FRAME + 1: 800 >> 8,
                p.LOG: 750 & 255, p.LOG + 1: 750 >> 8, p.LOG + 2: 5, p.LOG + 3: 2}
        if mark == 0xA7:                                    # up to v6 the frame count was at G+6
            regs[p.G + 6], regs[p.G + 7], regs[p.G + 8], regs[p.G + 9] = 900 & 255, 900 >> 8, 1, 2
        out = io.StringIO()
        with mock.patch.object(p, "card_regs", return_value=(lambda a: regs.get(a, 0), None)), \
                contextlib.redirect_stdout(out):
            p.show_log()
        return out.getvalue()

    def test_60_hz(self):
        out = self.render()
        for text in ("Output frames: 800.", "30 fps", "25.0 s", "~32 lines"):
            self.assertIn(text, out)

    def test_50_hz(self):
        out = self.render(gain=p.GAIN_BIG50, passes=143)
        for text in ("25 fps", "30.0 s", "~27 lines"):
            self.assertIn(text, out)

    def test_card_with_an_older_version(self):
        out = self.render(mark=0xA7, gain=p.GAIN_BIG50)     # G+16 meant something else then
        for text in ("Output frames: 900.", "30 fps", "25.0 s"):
            self.assertIn(text, out)

    def test_never_ran(self):
        with self.assertRaises(SystemExit):
            self.render(mark=0)

    def test_no_passes_counted(self):
        out = self.render(passes=0)
        self.assertIn("+5 passes", out)
        self.assertNotIn("lines)", out)


if __name__ == "__main__":
    unittest.main()
