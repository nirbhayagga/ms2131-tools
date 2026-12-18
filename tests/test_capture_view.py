"""Tests for capture-view on a fake /sys, with pw-dump and ffplay mocked. Opens no device and plays nothing."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
loader = importlib.machinery.SourceFileLoader("capture_view", os.path.join(HERE, "..", "capture-view"))
spec = importlib.util.spec_from_loader("capture_view", loader)
cv = importlib.util.module_from_spec(spec)
loader.exec_module(cv)

PCI = "devices/pci0000:00/0000:00:14.0"


class ViewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        patch = mock.patch.object(cv, "SYS", os.path.join(self.root, "sys"))
        patch.start()
        self.addCleanup(patch.stop)
        # A webcam first, so the card is not simply the first device found
        self.usb("3-6", "046d", "0825")
        self.video("video0", "3-6", "0")
        self.sound("card0", "3-6")

    def file(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text + "\n")

    def link(self, rel, target):
        path, target = os.path.join(self.root, rel), os.path.join(self.root, target)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, path)

    def usb(self, port, vid, pid):
        self.file(f"sys/{PCI}/{port}/idVendor", vid)
        self.file(f"sys/{PCI}/{port}/idProduct", pid)

    def video(self, name, port, index):
        self.link(f"sys/class/video4linux/{name}", f"sys/{PCI}/{port}/{port}:1.0/video4linux/{name}")
        self.file(f"sys/class/video4linux/{name}/index", index)

    def sound(self, name, port):
        self.link(f"sys/class/sound/{name}", f"sys/{PCI}/{port}/{port}:1.2/sound/{name}")

    def card(self):
        self.usb("4-1", "345f", "2131")
        self.video("video2", "4-1", "0")
        self.video("video3", "4-1", "1")  # UVC metadata node
        self.sound("card1", "4-1")

    def test_video_node_is_the_cards_first(self):
        self.card()
        self.assertEqual(cv.video_node(), "/dev/video2")

    def test_no_card(self):
        with self.assertRaises(SystemExit) as e:
            cv.video_node()
        self.assertIn("No MS2131", str(e.exception.code))

    def pw_dump(self, objects):
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(objects).encode())
        return mock.patch.object(cv.subprocess, "run", return_value=done)

    def test_audio_source_of_the_card(self):
        self.card()
        objects = [
            {"info": {"props": {"media.class": "Audio/Source", "api.alsa.pcm.card": 0, "node.name": "webcam"}}},
            {"info": {"props": {"media.class": "Audio/Sink", "api.alsa.pcm.card": 1, "node.name": "card-out"}}},
            {"info": {"props": {"media.class": "Audio/Source", "api.alsa.pcm.card": 1, "node.name": "card-in"}}},
            {"info": None},
        ]
        with self.pw_dump(objects):
            self.assertEqual(cv.audio_source(), "card-in")
        with self.pw_dump(objects[:2]):
            self.assertIsNone(cv.audio_source())

    def test_no_pipewire(self):
        self.card()
        with mock.patch.object(cv.subprocess, "run", side_effect=FileNotFoundError("pw-dump")):
            self.assertIsNone(cv.audio_source())

    def test_ffplay_command(self):
        self.card()
        with mock.patch.object(cv.shutil, "which", return_value="/usr/bin/ffplay"), \
                mock.patch.object(cv.sys, "argv", ["capture-view", "--size", "2560x1440", "--fps", "30", "--mute"]), \
                mock.patch.object(cv.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                mock.patch.object(cv.subprocess, "Popen") as popen:
            self.assertEqual(cv.main(), 0)
        popen.assert_not_called()  # --mute: no sound loopback
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[0], "ffplay")
        self.assertEqual(cmd[-1], "/dev/video2")
        for flag, value in (("-input_format", "yuyv422"), ("-video_size", "2560x1440"), ("-framerate", "30")):
            self.assertEqual(cmd[cmd.index(flag) + 1], value)

    def test_no_video_leaves_no_sound_running(self):
        # The card's sound can be there without its video device; nothing may be started then
        with mock.patch.object(cv.shutil, "which", return_value="/usr/bin/x"), \
                mock.patch.object(cv.sys, "argv", ["capture-view"]), \
                mock.patch.object(cv, "audio_source", return_value="card-in"), \
                mock.patch.object(cv.subprocess, "Popen") as popen, self.assertRaises(SystemExit):
            cv.main()
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
