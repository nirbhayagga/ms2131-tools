"""Tests for the image patcher on a synthetic image (no vendor firmware needed)."""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ms2131  # noqa: E402

EDID_AT, MAKER_AT, FUNC_AT, CALL_AT = 0x400, 0x1000, 0x2000, 0x3000


def edid():
    base = bytearray(128)
    base[:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    base[72:90] = b"\0\0\0\xfc\0OLD NAME\n    "
    base[126] = 1
    blocks = (bytes([0x43, 16, 95, 100]) + b"\x23\x09\x07\x07"
              + b"\x6e\x03\x0c\x00\x10\x00\x00\x3c\x20\x00\x80\x01\x02\x03\x04" + b"\xe5\x0e\x61\x60\x66\x65")
    cta = bytearray((bytes([2, 3, 4 + len(blocks), 0x70]) + blocks).ljust(128, b"\0"))
    for block in (base, cta):
        block[127] = -sum(block) % 256
    return bytes(base + cta)


def image():
    code = bytearray(0x4000)
    code[EDID_AT:EDID_AT + 256] = edid()
    code[MAKER_AT:MAKER_AT + 26] = b"\x1a\x03" + "MACROSILICON".encode("utf-16le")
    code[FUNC_AT:FUNC_AT + 9] = bytes.fromhex("ab077d017fb07ef602")
    code[CALL_AT:CALL_AT + 12] = bytes.fromhex("90f04ce054fdf07f0112") + FUNC_AT.to_bytes(2, "big")
    head = b"\x3c\xc3\x40\x00".ljust(0x30, b"\xff")
    h = sum(b for i, b in enumerate(head) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    return (head + code + h.to_bytes(2, "big") + (sum(code) & 0xFFFF).to_bytes(2, "big")).ljust(65536, b"\xff")


class PatchTest(unittest.TestCase):
    def patch(self, source=None, **options):
        args = dict(video=None, audio=None, maker=None, hdmi=None, no_sharpen=False, audio_48k=False, no_4k=False)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            src, dst = tmp + "/in", tmp + "/out"
            with open(src, "wb") as f:
                f.write(source or image())
            ms2131.patch(argparse.Namespace(**{**args, **options, "input": src, "output": dst}))
            with open(dst, "rb") as f:
                fw = f.read()
        self.assertTrue(ms2131.check(fw)[0])
        e = fw[0x30 + EDID_AT:0x30 + EDID_AT + 256]
        self.assertEqual((sum(e[:128]) % 256, sum(e[128:]) % 256), (0, 0))
        return fw, e

    def test_no_options_changes_nothing(self):
        self.assertEqual(self.patch()[0], image())

    def test_names(self):
        fw, e = self.patch(video="MS2131 Capture", audio="A" * 15, maker="Me", hdmi="M" * 13)
        self.assertEqual(fw[0x10:0x20], b"\x0fMS2131 Capture\xff")
        self.assertEqual(fw[0x20:0x30], b"\x10" + b"A" * 15)
        self.assertEqual(fw[0x30 + MAKER_AT:0x30 + MAKER_AT + 26], b"\x06\x03M\0e\0".ljust(26, b"\0"))
        self.assertEqual(e[72:90], b"\0\0\0\xfc\0" + b"M" * 13)

    def test_too_long_names_are_refused(self):
        for option, size in (("video", 16), ("audio", 16), ("maker", 13), ("hdmi", 14)):
            with self.assertRaises(SystemExit):
                self.patch(**{option: "x" * size})

    def test_4k_is_removed_in_place(self):
        _, e = self.patch(no_4k=True)
        self.assertEqual(e[132:136], bytes([0x43, 16, 33, 74]))
        self.assertEqual(e[140:155], b"\x6e\x03\x0c\x00\x10\x00\x00\x3c\x20\x00" + bytes(5))
        self.assertEqual(e[155:161], b"\xe5\x0f" + bytes(4))

    def test_audio(self):
        self.assertEqual(self.patch(audio_48k=True)[1][136:140], b"\x23\x09\x04\x01")

    def test_sharpen(self):
        fw, _ = self.patch(no_sharpen=True)
        self.assertEqual([i for i in range(0x30, 0x4030) if fw[i] != image()[i]], [0x30 + CALL_AT + 8])

    def test_unknown_firmware_is_refused(self):
        fw = bytearray(image())
        fw[0x30 + FUNC_AT] ^= 1
        fw[0x4032:0x4034] = (sum(fw[0x30:0x4030]) & 0xFFFF).to_bytes(2, "big")
        with self.assertRaises(SystemExit):
            self.patch(source=bytes(fw), no_sharpen=True)


if __name__ == "__main__":
    unittest.main()
