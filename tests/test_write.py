"""Simulated-card tests for the write path. Needs no hardware and no vendor firmware."""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ms2131  # noqa: E402


def image(seed):
    code = bytes((i * seed + (i >> 8)) % 255 for i in range(0xF915))
    head = bytearray(b"\x3c\xc3\xf9\x15".ljust(0x30, b"\xff"))
    h = sum(b for i, b in enumerate(head) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    return (bytes(head) + code + h.to_bytes(2, "big") + (sum(code) & 0xFFFF).to_bytes(2, "big")).ljust(65536, b"\xff")


OLD, NEW = image(7), image(11)


class Sim(ms2131.Card):
    """Emulates the flash commands. Programming can only clear bits, like real NOR flash."""

    def __init__(self, bad_pages=0, drop_at=None, drop_in_verify=False, comes_back=True, dead_erase=False, hub=False,
                 drop_in_read=False, keeps_serial=False):
        self.flash, self.behind_hub, self.erases, self.alive = bytearray(OLD), hub, 0, True
        self.keeps_serial = keeps_serial  # open-ms2130 with keep-serial: the erase puts the serial number back
        self.bad_pages, self.drop_at, self.drop_in_verify = bad_pages, drop_at, drop_in_verify
        self.comes_back, self.dead_erase, self.drop_in_read = comes_back, dead_erase, drop_in_read
        self.reply, self.buf, self.w, self.programmed = bytes(8), bytes(256), None, False
        self.fd = -1

    def open(self):
        if not self.comes_back:
            raise OSError("gone")
        self.alive = True

    def send(self, *cmd):
        if not self.alive:
            raise OSError("dead handle")
        c = bytes(cmd).ljust(8, b"\0")
        addr = int.from_bytes(c[2:5], "big")
        if c[0] == 0xFE:
            self.erases += 1
            self.programmed = False
            if not self.dead_erase:
                serial = bytes(self.flash[ms2131.SERIAL])
                self.flash[:] = b"\xff" * 65536
                if self.keeps_serial and all(b <= 9 for b in serial):
                    self.flash[ms2131.SERIAL] = serial
        elif c[0] == 0xF7 and c[1]:
            if self.drop_in_read and not self.erases and addr == 0x8000:
                self.drop_in_read = self.alive = False
                raise TimeoutError(110, "Connection timed out")
            if self.drop_in_verify and self.programmed and addr == 0x2000:
                self.drop_in_verify = self.alive = False
                raise OSError("simulated drop")
            self.buf = bytes(self.flash[addr:addr + 256])
        elif c[0] == 0xF7:
            off = int.from_bytes(c[5:7], "big")
            self.reply = self.buf[off:off + 8]
        elif c[0] == 0xF8 and c[1]:
            if addr == self.drop_at:
                self.drop_at, self.alive = None, False
                raise OSError("simulated drop")
            self.w, self.programmed = [addr, 0], True
        elif c[0] == 0xF8:
            for b in c[2:]:
                if self.w[1] < 256:
                    self.flash[self.w[0] + self.w[1]] &= b
                    self.w[1] += 1
            if self.bad_pages and self.w == [0x8000, 256]:
                self.bad_pages -= 1
                self.flash[0x8000] ^= 0xFF
                self.w[1] = 257

    def recv(self):
        return self.reply


class WriteTest(unittest.TestCase):
    def run_write(self, sim, **kw):
        clock = iter(range(0, 10**6, 5))
        with tempfile.NamedTemporaryFile() as f, contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(ms2131.time, "sleep"), mock.patch.object(ms2131.signal, "signal"), \
                mock.patch.object(ms2131.time, "monotonic", lambda: next(clock)):
            f.write(NEW)
            f.flush()
            return ms2131.write(f.name, sim, **kw)

    def check(self, sim, code, flash, erases):
        self.assertEqual(self.run_write(sim), code)
        self.assertEqual(bytes(sim.flash), flash)
        self.assertEqual(sim.erases, erases)

    def test_clean(self):
        self.check(Sim(), 0, NEW, 1)

    def test_bad_page_is_retried(self):
        self.check(Sim(bad_pages=1), 0, NEW, 2)

    def test_three_failures_restore_old(self):
        self.check(Sim(bad_pages=3), 2, OLD, 4)

    def test_drop_while_programming(self):
        self.check(Sim(drop_at=0x4000), 0, NEW, 2)

    def test_drop_during_verify_does_not_erase_a_good_flash(self):
        # Happened on the first real flash, behind a USB hub
        self.check(Sim(drop_in_verify=True), 0, NEW, 1)

    def test_card_never_returns(self):
        sim = Sim(drop_at=0x4000, comes_back=False)
        self.assertEqual(self.run_write(sim), 3)
        self.assertEqual(sim.erases, 1)

    def test_erase_does_nothing(self):
        # The old firmware is untouched; the restore step notices only by trying, so just require no corruption
        sim = Sim(dead_erase=True)
        self.assertNotEqual(self.run_write(sim), 0)
        self.assertEqual(bytes(sim.flash), OLD)

    def test_drop_before_writing_stops_cleanly(self):
        # Happened on a real flash: the card reconnected during the reads before the erase
        sim = Sim(drop_in_read=True)
        with self.assertRaises(SystemExit) as e:
            self.run_write(sim)
        self.assertIn("nothing was written", str(e.exception.code))
        self.assertEqual((sim.erases, bytes(sim.flash)), (0, OLD))

    def test_serial_is_kept(self):
        # The card's own serial sits after the code; an image built elsewhere has none there
        sim = Sim()
        sim.flash[ms2131.SERIAL] = bytes([3, 1, 4, 1, 5, 9, 2, 6])
        want = bytearray(NEW)
        want[ms2131.SERIAL] = sim.flash[ms2131.SERIAL]
        self.check(sim, 0, bytes(want), 1)

    def test_image_with_its_own_serial_is_written_as_it_is(self):
        sim = Sim()
        sim.flash[ms2131.SERIAL] = bytes([3, 1, 4, 1, 5, 9, 2, 6])
        image = bytearray(NEW)
        image[ms2131.SERIAL] = bytes(8)
        self.assertEqual(ms2131.keep_serial(bytes(image), bytes(sim.flash)), bytes(image))

    def test_no_serial_on_the_card(self):
        old = bytearray(OLD)
        old[ms2131.SERIAL] = b"\x12" * 8  # not digits: leave the image alone
        self.assertEqual(ms2131.keep_serial(NEW, bytes(old)), NEW)

    def test_firmware_that_keeps_the_serial(self):
        # Happened on a real flash: the serial number's page never went blank, so the write and the restore failed
        sim = Sim(keeps_serial=True)
        sim.flash[ms2131.SERIAL] = bytes([3, 1, 4, 1, 5, 9, 2, 6])
        want = bytearray(NEW)
        want[ms2131.SERIAL] = sim.flash[ms2131.SERIAL]
        self.check(sim, 0, bytes(want), 1)

    def test_firmware_that_keeps_the_serial_and_an_image_with_another_one(self):
        sim = Sim(keeps_serial=True)
        sim.flash[ms2131.SERIAL] = bytes([3, 1, 4, 1, 5, 9, 2, 6])
        old = bytes(sim.flash)
        new = bytearray(NEW)
        new[ms2131.SERIAL] = bytes([2, 7, 1, 8, 2, 8, 1, 8])
        out = io.StringIO()
        clock = iter(range(0, 10**6, 5))
        with tempfile.NamedTemporaryFile() as f, contextlib.redirect_stdout(out), \
                mock.patch.object(ms2131.time, "sleep"), mock.patch.object(ms2131.signal, "signal"), \
                mock.patch.object(ms2131.time, "monotonic", lambda: next(clock)):
            f.write(new)
            f.flush()
            self.assertEqual(ms2131.write(f.name, sim), 2)
        self.assertEqual(bytes(sim.flash), old)
        self.assertIn("Only the serial number differs", out.getvalue())

    def test_hub_is_refused(self):
        sim = Sim(hub=True)
        with self.assertRaises(SystemExit):
            self.run_write(sim)
        self.assertEqual(sim.erases, 0)
        self.assertEqual(self.run_write(sim, allow_hub=True), 0)


class PickTest(unittest.TestCase):
    MS2131 = ("/sys/class/hidraw/hidraw2", "HID_ID=0003:0000345F:00002131\nHID_NAME=MS2131\n")
    ROM = ("/sys/class/hidraw/hidraw2", "HID_ID=0003:0000534D:00002130\n")
    OPEN = ("/sys/class/hidraw/hidraw3", "HID_ID=0003:0000345F:00002130\n")
    MOUSE = ("/sys/class/hidraw/hidraw0", "HID_ID=0003:0000046D:0000C077\n")

    def test_ms2131_and_boot_rom(self):
        self.assertEqual(ms2131.pick([self.MOUSE, self.MS2131]), ("MS2131", self.MS2131[0]))
        self.assertEqual(ms2131.pick([self.ROM])[0], "MS213x boot ROM")

    def test_2130_needs_the_flag(self):
        with self.assertRaises(SystemExit) as e:
            ms2131.pick([self.MOUSE, self.OPEN])
        self.assertIn("--allow-2130", str(e.exception.code))
        self.assertEqual(ms2131.pick([self.MOUSE, self.OPEN], allow_2130=True)[1], self.OPEN[0])

    def test_two_cards_are_refused(self):
        other = ("/sys/class/hidraw/hidraw7", self.MS2131[1])
        with mock.patch.object(ms2131, "usb_device", lambda path: None):
            for devices in ([self.MS2131, self.MOUSE, other], [self.ROM, other]):
                with self.assertRaises(SystemExit) as e:
                    ms2131.pick(devices)
                self.assertIn("Found 2 capture cards", str(e.exception.code))

    def test_one_card_with_two_hid_nodes(self):
        other = ("/sys/class/hidraw/hidraw7", self.MS2131[1])
        with mock.patch.object(ms2131, "usb_device", lambda path: "/sys/devices/usb4/4-1"):
            self.assertEqual(ms2131.pick([self.MS2131, other]), ("MS2131", self.MS2131[0]))

    def test_backup_takes_the_flag_it_asks_for(self):
        # pick() tells the user to add --allow-2130, so backup must accept it
        for argv, allow in ((["backup", "out.bin"], False), (["backup", "out.bin", "--allow-2130"], True)):
            with mock.patch.object(sys, "argv", ["ms2131.py", *argv]), mock.patch.object(ms2131, "backup") as backup:
                ms2131.main()
            backup.assert_called_once_with("out.bin", allow)

    def test_nothing_found(self):
        with self.assertRaises(SystemExit) as e:
            ms2131.pick([self.MOUSE])
        self.assertEqual(e.exception.code, "No MS2131 found")


class PortTest(unittest.TestCase):
    """Which card gets opened, on a fake /sys and /dev with real files and real locks."""
    PCI = "devices/pci0000:00/0000:00:14.0"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.realpath(tmp.name)
        for name in ("SYS", "DEV"):
            patch = mock.patch.object(ms2131, name, f"{self.root}/{name.lower()}")
            patch.start()
            self.addCleanup(patch.stop)
        for patch in (mock.patch.object(ms2131.time, "sleep"), mock.patch.object(ms2131.Card, "setup_spi")):
            patch.start()
            self.addCleanup(patch.stop)
        os.makedirs(f"{self.root}/dev")
        for n in (1, 2):  # port n of the USB 3 bus 4 and port n + 2 of the USB 2 bus 3 are one socket
            ports = [f"{self.root}/sys/{self.PCI}/usb4/4-0:1.0/usb4-port{n}",
                     f"{self.root}/sys/{self.PCI}/usb3/3-0:1.0/usb3-port{n + 2}"]
            for port in ports:
                os.makedirs(port)
            os.symlink(ports[1], ports[0] + "/peer")
            os.symlink(ports[0], ports[1] + "/peer")

    def plug(self, node, bus, n, ids="0000345F:00002131"):
        usb = f"{self.root}/sys/{self.PCI}/usb{bus}/{bus}-{n}"
        hid = f"{usb}/{bus}-{n}:1.4/0003.{node}"
        os.makedirs(f"{hid}/hidraw/{node}")
        os.makedirs(f"{self.root}/sys/class/hidraw", exist_ok=True)
        for name, text in ((f"{usb}/speed", "5000"), (f"{hid}/uevent", f"HID_ID=0003:{ids}"),
                           (f"{self.root}/dev/{node}", "")):
            with open(name, "w") as f:
                f.write(text + "\n")
        os.symlink(hid, f"{hid}/hidraw/{node}/device")
        os.symlink(f"{self.root}/sys/{self.PCI}/usb{bus}/{bus}-0:1.0/usb{bus}-port{n}", f"{usb}/port")
        os.symlink(f"{hid}/hidraw/{node}", f"{self.root}/sys/class/hidraw/{node}")

    def unplug(self, node, bus, n):
        os.unlink(f"{self.root}/sys/class/hidraw/{node}")
        os.unlink(f"{self.root}/dev/{node}")
        shutil.rmtree(f"{self.root}/sys/{self.PCI}/usb{bus}/{bus}-{n}")

    def card(self):
        with contextlib.redirect_stdout(io.StringIO()):
            card = ms2131.Card()
        self.addCleanup(self.close, card)
        return card

    def close(self, card):
        for fd in (card.fd, card.lock):
            with contextlib.suppress(OSError):
                os.close(fd)

    def reconnect(self, card):
        clock = iter(range(0, 10**6, 5))
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(ms2131.time, "monotonic", lambda: next(clock)):
            card.reconnect()

    def node(self, card):
        return os.path.basename(os.readlink(f"/proc/self/fd/{card.fd}"))

    def test_another_card_is_never_taken_for_the_lost_one(self):
        self.plug("hidraw2", 4, 1)
        card = self.card()
        self.unplug("hidraw2", 4, 1)
        self.plug("hidraw8", 4, 2)
        with self.assertRaises(OSError) as e:
            self.reconnect(card)
        self.assertIn("did not come back", str(e.exception))

    def test_the_lost_card_is_found_next_to_another_one(self):
        self.plug("hidraw2", 4, 1)
        card = self.card()
        self.unplug("hidraw2", 4, 1)
        self.plug("hidraw1", 4, 2)
        self.plug("hidraw3", 4, 1)
        self.reconnect(card)
        self.assertEqual(self.node(card), "hidraw3")

    def test_the_card_may_come_back_as_boot_rom_on_the_usb_2_twin(self):
        self.plug("hidraw2", 4, 1)
        card = self.card()
        self.unplug("hidraw2", 4, 1)
        self.plug("hidraw2", 3, 3, "0000534D:00002130")
        self.reconnect(card)
        self.assertEqual(self.node(card), "hidraw2")

    def test_second_program_is_refused(self):
        self.plug("hidraw2", 4, 1)
        card = self.card()
        with self.assertRaises(SystemExit) as e:
            self.card()
        self.assertIn("Another program is using the card", str(e.exception.code))
        # Still refused while the card reconnects, when the first program has no device open
        self.unplug("hidraw2", 4, 1)
        self.plug("hidraw3", 4, 1)
        with self.assertRaises(SystemExit):
            self.card()
        self.reconnect(card)
        self.close(card)
        self.card()  # free again once the first program is gone


if __name__ == "__main__":
    unittest.main()
