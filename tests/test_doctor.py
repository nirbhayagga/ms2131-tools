"""Tests for ms2131.py doctor on a fake /sys, /dev and /proc. Opens no device."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ms2131  # noqa: E402
import patch_1440p  # noqa: E402
from test_write import image  # noqa: E402

PCI = "devices/pci0000:00/0000:00:14.0"


class Tree:
    """A temporary directory laid out like /sys, /dev and /proc, with a mouse, a webcam and the onboard sound."""

    def __init__(self, root):
        self.root = root
        self.file(f"sys/{PCI}/usb4/speed", "5000")  # root hubs have a speed too
        self.file(f"sys/{PCI}/usb3/speed", "480")
        self.hidraw("hidraw0", f"usb3/3-2/3-2:1.0/0003:046D:C077.0001", "0003:0000046D:0000C077")
        self.file(f"sys/{PCI}/usb3/3-2/speed", "12")
        self.link("sys/class/video4linux/video0/device", f"sys/{PCI}/usb3/3-6/3-6:1.0")
        self.file("sys/class/video4linux/video0/index", "0")
        self.file(f"sys/{PCI}/usb3/3-6/speed", "480")
        self.link("sys/class/sound/card0/device", "sys/devices/pci0000:00/0000:00:1f.3")
        self.file("proc/asound/card0/id", "PCH")

    def path(self, rel):
        return os.path.join(self.root, rel)

    def file(self, rel, text=""):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w") as f:
            f.write(text + "\n")

    def link(self, rel, target):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        os.makedirs(self.path(target), exist_ok=True)
        os.symlink(self.path(target), self.path(rel))

    def hidraw(self, name, hid, hid_id):
        """A hidraw node whose HID device is at usb.../hid, as /sys/class/hidraw/<name> links it."""
        self.file(f"sys/{PCI}/{hid}/uevent", f"HID_ID={hid_id}\nHID_NAME=test")
        self.link(f"sys/{PCI}/{hid}/hidraw/{name}/device", f"sys/{PCI}/{hid}")
        self.link(f"sys/class/hidraw/{name}", f"sys/{PCI}/{hid}/hidraw/{name}")
        self.file(f"dev/{name}")

    def card(self, hid_id="0003:0000345F:00002131", port="4-1", speed="5000", video=True, sound=True,
             maker="MACROSILICON"):
        usb = f"{PCI}/usb4/{port}"
        self.file(f"sys/{usb}/speed", speed)
        self.file(f"sys/{usb}/manufacturer", maker)
        self.hidraw("hidraw3", f"usb4/{port}/{port}:1.4/0003:{hid_id[9:13]}:{hid_id[-4:]}.0007", hid_id)
        if video:
            for n, index in ((2, "0"), (3, "1")):  # UVC adds a metadata node too
                self.link(f"sys/class/video4linux/video{n}/device", f"sys/{usb}/{port}:1.0")
                self.file(f"sys/class/video4linux/video{n}/index", index)
        if sound:
            self.link("sys/class/sound/card1/device", f"sys/{usb}/{port}:1.2")
            self.file("proc/asound/card1/id", "MS2131")


class DoctorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tree = Tree(tmp.name)
        for name in ("SYS", "DEV", "PROC"):
            patch = mock.patch.object(ms2131, name, self.tree.path(name.lower()))
            patch.start()
            self.addCleanup(patch.stop)

    def run_doctor(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = ms2131.doctor(**kw)
        return code, out.getvalue()

    def levels(self):
        return {what: (level, text) for level, what, text in ms2131.diagnose()[1]}

    def test_no_card(self):
        code, out = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("FAIL  card", out)
        self.assertIn("no MS2131 found", out)

    def test_card_on_usb3_with_video_and_sound(self):
        self.tree.card()
        code, out = self.run_doctor()
        self.assertEqual(code, 0, out)
        found = self.levels()
        self.assertEqual({level for level, _ in found.values()}, {"OK"})
        self.assertIn("MS2131 (345f:2131)", found["card"][1])
        self.assertTrue(found["card"][1].endswith("/dev/hidraw3"))
        self.assertIn("5000", found["USB speed"][1])
        self.assertTrue(found["video"][1].endswith("/dev/video2"))
        self.assertEqual(found["sound"][1], "hw:1 (hw:CARD=MS2131)")

    def test_card_on_usb2(self):
        self.tree.card(speed="480")
        level, text = self.levels()["USB speed"]
        self.assertEqual(level, "WARN")
        self.assertIn("USB 3", text)
        self.assertEqual(self.run_doctor()[0], 0)  # a warning is not a failure

    def test_behind_a_hub(self):
        self.tree.card(port="4-1.3")
        self.assertEqual(self.levels()["hub"][0], "WARN")
        self.assertEqual(self.levels()["sound"][0], "OK")

    def test_boot_rom(self):
        self.tree.card(hid_id="0003:0000534D:00002131", video=False, sound=False)
        found = self.levels()
        self.assertEqual(found["card"][0], "FAIL")
        self.assertIn("recovery mode", found["card"][1])
        self.assertEqual((found["video"][0], found["sound"][0]), ("WARN", "WARN"))
        self.assertEqual(self.run_doctor()[0], 1)

    def test_open_firmware(self):
        self.tree.card(hid_id="0003:0000345F:00002130")
        level, text = self.levels()["card"]
        self.assertEqual(level, "WARN")
        self.assertIn("open-ms2130", text)

    def test_open_firmware_with_the_ms2131_id(self):
        # The MS2131 build of open-ms2130 keeps 345f:2131; only its manufacturer name tells it apart
        self.tree.card(maker="open-ms2130")
        level, text = self.levels()["card"]
        self.assertEqual(level, "OK")
        self.assertIn("running open-ms2130", text)
        self.assertEqual(self.run_doctor()[0], 0)

    def test_1440p_log_refuses_open_firmware(self):
        # open-ms2130 keeps no such genlock log, so log and target would only read and write unused RAM
        for hid_id, maker in (("0003:0000345F:00002131", "open-ms2130"), ("0003:0000345F:00002130", "open-ms2130")):
            with self.subTest(hid_id=hid_id):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                tree = Tree(tmp.name)
                tree.card(hid_id=hid_id, maker=maker)
                with mock.patch.object(ms2131, "SYS", tree.path("sys")), \
                        mock.patch.object(ms2131, "Card", side_effect=AssertionError("opened the card")):
                    with self.assertRaises(SystemExit) as e:
                        patch_1440p.card_regs()
                self.assertIn("runs open-ms2130", str(e.exception.code))

    def test_1440p_log_opens_a_factory_card(self):
        self.tree.card()
        with mock.patch.object(ms2131, "Card", side_effect=RuntimeError("opened")):
            with self.assertRaises(RuntimeError):
                patch_1440p.card_regs()

    def test_two_cards(self):
        self.tree.card()
        self.tree.file(f"sys/{PCI}/usb4/4-2/speed", "5000")
        self.tree.hidraw("hidraw4", "usb4/4-2/4-2:1.4/0003:345F:2131.0008", "0003:0000345F:00002131")
        level, text = self.levels()["card"]
        self.assertEqual(level, "FAIL")
        self.assertIn("2 capture cards plugged in", text)

    def test_no_permission(self):
        self.tree.card()
        with mock.patch.object(ms2131.os, "access", return_value=False):
            found = self.levels()
            code, out = self.run_doctor()
        self.assertEqual(found["permission"][0], "FAIL")
        self.assertIn("70-ms2131.rules", found["permission"][1])
        self.assertEqual(code, 1)

    def test_flash(self):
        self.tree.card()
        fw = image(7)

        class Card:
            def __init__(self, allow_2130):
                self.reads = iter([fw, fw if same else fw[:-1] + b"\0"])

            def setup_spi(self):
                pass

            def read_flash(self, label):
                return next(self.reads)

        with mock.patch.object(ms2131, "Card", Card):
            same = True
            code, out = self.run_doctor(flash=True)
            self.assertEqual(code, 0, out)
            self.assertIn("both reads match", out)
            self.assertIn("header checksum", out)
            same = False
            code, out = self.run_doctor(flash=True)
            self.assertEqual(code, 1)
            self.assertIn("the two reads differ", out)


class HubTest(unittest.TestCase):
    def test_port_paths(self):
        self.assertFalse(ms2131.behind_hub("/x/usb4/4-1/4-1:1.4/0003:345F:2131.0007/hidraw/hidraw3"))
        self.assertTrue(ms2131.behind_hub("/x/usb4/4-1/4-1.3/4-1.3:1.4/0003:345F:2131.0007/hidraw/hidraw3"))


if __name__ == "__main__":
    unittest.main()
