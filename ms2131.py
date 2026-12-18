#!/usr/bin/env python3
"""Back up, rename, patch and flash a MacroSilicon MS2131 capture card (Linux, no dependencies).

    ms2131.py backup <out.bin> [--allow-2130]
                                  read the whole 64K flash twice, compare, check, save
    ms2131.py info <file.bin>     show checksums, build date, USB names and EDID of an image
    ms2131.py patch <in.bin> <out.bin> [--video NAME] [--audio NAME] [--maker NAME] [--hdmi NAME]
                                  [--no-sharpen] [--audio-48k] [--no-4k]
                                  build a modified image, offline
    ms2131.py write <file.bin> --yes [--allow-hub] [--allow-2130]
                                  erase, program and verify the flash; puts the old content back on failure
    ms2131.py doctor [--flash]    check the setup: card, permission, USB speed, hub, video and sound devices.
                                  Only reads /sys and /proc; --flash also reads the flash twice and shows its info

--video / --audio  USB device names, up to 15 characters
--maker            USB manufacturer name, up to 12 characters
--hdmi             monitor name the HDMI source sees, up to 13 characters
--no-sharpen       turn off the sharpening filter used for YUYV capture
--audio-48k        offer the HDMI source only 48 kHz 16-bit stereo, which is what USB delivers
--no-4k            stop offering 4K modes to the HDMI source (the chip scales them down anyway)
--allow-2130       also use a card that shows up as 345f:2130: only for an MS2131 running open-ms2130, to back it up
                   or put your backup back. A real MS2130 stick has the same ID, and an MS2131 image would break it.

Protocol from https://github.com/steve-m/ms213x_flash (MIT).
"""
import argparse
import fcntl
import glob
import hashlib
import os
import re
import signal
import sys
import time

IDS = {"0000345F:00002131": "MS2131", "0000534D:00002130": "MS213x boot ROM", "0000534D:00002131": "MS213x boot ROM"}
ID_2130 = "0000345F:00002130"   # a real MS2130 stick, or an MS2131 running an open-ms2130 MS2130 build
OPEN_MAKER = "open-ms2130"      # USB manufacturer name of open-ms2130, whose MS2131 build keeps 345f:2131
FLASH_SIZE, PAGE, HDR = 0x10000, 256, 0x30
SERIAL = slice(0xFC40, 0xFC48)  # the card's own serial number, one digit (0-9) per byte, after the code
SYS, DEV, PROC = "/sys", "/dev", "/proc"  # the tests point these at a fake tree


def ioc(nr, size):  # _IOC(READ|WRITE, 'H', nr, size)
    return (3 << 30) | (size << 16) | (ord("H") << 8) | nr


def hidraw_devices():
    """(sysfs path, uevent text) of every hidraw node."""
    out = []
    for path in sorted(glob.glob(SYS + "/class/hidraw/hidraw*")):
        with open(path + "/device/uevent") as f:
            out.append((path, f.read()))
    return out


def behind_hub(path):
    """True if the sysfs node is behind a USB hub: its USB port path is like 4-1.4, not 4-1."""
    port = re.findall(r"/(\d+-[\d.]+)(?=/)", os.path.realpath(path))
    return bool(port) and "." in port[-1]


def find_cards(devices, allow_2130=False):
    """(name, hidraw path) of every capture card among devices, one per USB device."""
    ids = {**IDS, ID_2130: "345f:2130 (open-ms2130)"} if allow_2130 else IDS
    found, seen = [], set()
    for path, uevent in devices:
        name = next((n for i, n in ids.items() if i in uevent), None)
        usb = usb_device(path) or path
        if name and usb not in seen:
            seen.add(usb)
            found.append((name, path))
    return found


def pick(devices, allow_2130=False):
    """devices: (hidraw path, uevent text) pairs. Return (name, path) of the card to use, or exit with the reason.
    With more than one card plugged in it exits too, so that a write can't go to the wrong one."""
    found = find_cards(devices, allow_2130)
    if len(found) > 1:
        sys.exit(f"Found {len(found)} capture cards ({', '.join(os.path.basename(p) for _, p in found)}). "
                 "Unplug all but the one to use.")
    if found:
        return found[0]
    if any(ID_2130 in uevent for _, uevent in devices):
        sys.exit("Found a 345f:2130 device: a real MS2130 stick, or an MS2131 running open-ms2130. An MS2131 image\n"
                 "would break a real MS2130. Only if this is your MS2131 running open-ms2130, add --allow-2130.")
    sys.exit("No MS2131 found")


def usb_port(path):
    """sysfs directory of the USB port a sysfs node is plugged into. A USB 3 port has a USB 2 twin, and a card can
    come back on the other one after an error, so both give the same answer."""
    usb = usb_device(path)
    if not usb or not os.path.isdir(usb + "/port"):
        return usb
    port = os.path.realpath(usb + "/port")
    return min(port, os.path.realpath(port + "/peer")) if os.path.isdir(port + "/peer") else port


def lock_port(port):
    """Keep other programs that use this class off the card until this one ends, also while the card reconnects.
    Two at once mix up each other's commands and answers. Return the lock's file descriptor."""
    if not port:
        return None
    fd = os.open(port, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        sys.exit("Another program is using the card (ms2131.py, or patch_1440p.py log). Wait until it is done.")
    return fd


class Card:
    def __init__(self, allow_2130=False):
        self.allow_2130 = allow_2130
        self.port = None  # set by the first open
        self.open()

    def open(self):
        """Open the card. After the first time, only a card on the same USB port is accepted: during a write,
        another one must never get this one's flash."""
        devices = hidraw_devices()
        if self.port:
            devices = [d for d in devices if usb_port(d[0]) == self.port]
        name, path = pick(devices, self.allow_2130)
        if not self.port:
            port = usb_port(path)
            self.lock = lock_port(port)
            self.port = port
        node = f"{DEV}/{os.path.basename(path)}"
        try:
            self.fd = os.open(node, os.O_RDWR)
        except PermissionError:
            sys.exit(f"{name} is at {node}, but you may not open it. Install 70-ms2131.rules and re-plug.")
        print(f"Found {name} at {node}")
        self.behind_hub = behind_hub(path)

    def reconnect(self):
        """After a USB error: drop the dead handle and wait for the card to come back."""
        try:
            os.close(self.fd)
        except OSError:
            pass
        deadline = time.monotonic() + 60
        while True:
            try:
                self.open()
                self.setup_spi()
                return
            except (OSError, SystemExit):
                if time.monotonic() > deadline:
                    raise OSError("the card did not come back within 60 s") from None
                time.sleep(1)

    def send(self, *cmd):
        # Leading 0: the interface uses unnumbered 8-byte feature reports
        fcntl.ioctl(self.fd, ioc(0x06, 9), bytearray([0, *cmd]).ljust(9, b"\0"))

    def recv(self):
        buf = bytearray(9)
        n = fcntl.ioctl(self.fd, ioc(0x07, 9), buf)
        if n != 9:
            raise IOError(f"short feature report: {n} bytes")
        return bytes(buf[1:])

    def read_sfr(self, addr):
        self.send(0xC5, addr)
        return self.recv()[2]

    def setup_spi(self):
        """Route the flash pins. Volatile registers, reset by re-plugging."""
        self.send(0xB6, 0xF0, 0x1F, 0x00)
        self.send(0xC6, 0xB0, (self.read_sfr(0xB0) | 0x20) & ~0x1C & 0xFF)
        self.send(0xC6, 0xA0, self.read_sfr(0xA0) | 0x1C)
        self.send(0xB6, 0xF0, 0x1F, 0x10)

    def read_page(self, addr):
        out = bytearray()
        self.send(0xF7, 0x01, addr >> 16, addr >> 8 & 0xFF, addr & 0xFF, PAGE >> 8, PAGE & 0xFF)
        for off in range(0, PAGE, 8):
            self.send(0xF7, 0, 0, 0, 0, off >> 8, off & 0xFF)
            out += self.recv()
        return bytes(out)

    def write_page(self, addr, data):
        # 43 packets of 6 bytes; the 2 bytes past the page are ignored, as in ms213x_flash
        self.send(0xF8, 0x01, addr >> 16, addr >> 8 & 0xFF, addr & 0xFF, PAGE >> 8, PAGE & 0xFF)
        data = data.ljust(PAGE + 2, b"\xff")
        for off in range(0, PAGE, 6):
            self.send(0xF8, 0x00, *data[off:off + 6])

    def program(self, image):
        """Erase, wait until blank, program, read back. True if the flash now equals the image.
        open-ms2130 with keep-serial writes the card's serial number back right after the erase, so its page is
        not waited for, and those 8 bytes are never programmed over (that would mix two serial numbers)."""
        blank, pages = b"\xff" * PAGE, range(0, len(image.rstrip(b"\xff")), PAGE)
        serial_page = SERIAL.start - SERIAL.start % PAGE
        last = max((a for a in pages if a != serial_page), default=0)
        print("Erasing")
        self.send(0xFE)
        deadline = time.monotonic() + 30
        while not all(self.read_page(a) == blank for a in (0, last)):
            if time.monotonic() > deadline:
                print("The flash did not go blank within 30 s")
                return False
            time.sleep(0.2)
        data = {a: image[a:a + PAGE] for a in pages}
        at = slice(SERIAL.start - serial_page, SERIAL.stop - serial_page)
        if serial_page in data and self.read_page(serial_page)[at] != blank[at]:
            page = bytearray(data[serial_page])
            page[at] = blank[at]  # programming 0xFF changes nothing
            data[serial_page] = bytes(page)
        todo = [a for a in pages if a != serial_page or data[a] != blank]
        print(f"Programming {len(todo)} pages")
        for addr in todo:
            self.write_page(addr, data[addr])
        back = self.read_flash("Verify")
        bad = [i for i, (a, b) in enumerate(zip(back, image)) if a != b]
        if bad:
            print(f"Verify failed: {len(bad)} bytes differ")
            if all(SERIAL.start <= i < SERIAL.stop for i in bad):
                print("Only the serial number differs: the card's firmware puts its own serial number back after an\n"
                      "erase, and this image has a different one")
        return not bad

    def read_flash(self, label):
        out = bytearray()
        for addr in range(0, FLASH_SIZE, PAGE):
            out += self.read_page(addr)
            if sys.stdout.isatty():
                print(f"\r{label}: {len(out) * 100 // FLASH_SIZE}%", end="", flush=True)
        print(f"\r{label}: done")
        return bytes(out)


def check(fw):
    """Return (ok, text) for the signature and both checksums."""
    if fw[:2] != b"\x3c\xc3":
        return False, f"bad signature {fw[:2].hex()} (expected 3cc3)"
    end = HDR + int.from_bytes(fw[2:4], "big")
    if end + 4 > len(fw):
        return False, "image shorter than its code length"
    header = sum(b for i, b in enumerate(fw[:HDR]) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    code = sum(fw[HDR:end]) & 0xFFFF
    h_ok = header == int.from_bytes(fw[end:end + 2], "big")
    c_ok = code == int.from_bytes(fw[end + 2:end + 4], "big")
    return h_ok and c_ok, (f"code length {end - HDR:#x}, header checksum {header:04x} {'ok' if h_ok else 'BAD'}, "
                           f"code checksum {code:04x} {'ok' if c_ok else 'BAD'}")


def info(fw):
    ok, text = check(fw)
    print(f"size {len(fw)}, sha256 {hashlib.sha256(fw).hexdigest()}")
    print(text)
    print("header 0x04-0x2f:", fw[4:HDR].hex(" "))
    date = re.search(rb"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) [ \d]\d 20\d\d", fw)
    print("build date:", date.group().decode() if date else "not found")
    for m in re.finditer(rb"([\x04-\x7e])\x03((?:[ -~]\0)+)", fw):
        text = m.group(2)[:m.group(1)[0] - 2]
        if len(text) == m.group(1)[0] - 2:
            print(f"USB string at {m.start():#06x}, {len(text) // 2} chars: {text.decode('utf-16le')!r}")
    for m in re.finditer(bytes.fromhex("00ffffffffffff00"), fw):
        edid = fw[m.start():m.start() + 256]
        name = re.search(rb"\0\0\0\xfc\0([ -~]{1,13})", edid[:128])
        sums = [sum(edid[i:i + 128]) % 256 == 0 for i in (0, 128)]
        print(f"EDID at {m.start():#06x}, monitor name {name.group(1).decode().strip() if name else None!r}, "
              f"block checksums {['BAD', 'ok'][sums[0]]}/{['BAD', 'ok'][sums[1]]}")
    return ok


def backup(path, allow_2130=False):
    if os.path.exists(path):
        sys.exit(f"{path} already exists, not overwriting it")
    card = Card(allow_2130)
    card.setup_spi()
    first, second = card.read_flash("Read 1 of 2"), card.read_flash("Read 2 of 2")
    if first != second:
        sys.exit("The two reads differ, so nothing was saved. Re-plug the card and try again.")
    ok, text = check(first)
    if not ok:
        sys.exit(f"Both reads match but the image is not valid, so nothing was saved: {text}")
    with open(path, "xb") as f:
        f.write(first)
    os.chmod(path, 0o444)
    print(f"Saved {path}. Re-plug the card before using it.\n")
    info(first)


def one(pattern, fw, what):
    found = list(re.finditer(pattern, fw, re.S))
    if len(found) != 1:
        sys.exit(f"Expected exactly one {what} in this firmware, found {len(found)}. Nothing was written.")
    return found[0]


def remove_4k(edid):
    """Replace every 4K entry with a same-size harmless one, so that nothing in the EDID moves."""
    at = 132
    spare = [33, 74]  # 1080p25, 1080p30: not listed by the stock EDID
    while at < 128 + edid[130]:
        tag, size = edid[at] >> 5, edid[at] & 31
        body = range(at + 1, at + 1 + size)
        if tag == 2:  # video modes; 93-107 and 114-120 are 2160p, 194 and up are 4K/8K
            for i in body:
                if 93 <= edid[i] <= 107 or 114 <= edid[i] <= 120 or edid[i] >= 194:
                    if not spare:
                        sys.exit("More 4K modes than expected in the EDID")
                    edid[i] = spare.pop(0)
        elif tag == 3 and bytes(edid[at + 1:at + 4]) == b"\x03\x0c\x00" and size == 14:  # HDMI block: 4K30 list
            if edid[at + 8] != 0x20 or edid[at + 10] != 0x80:
                sys.exit("HDMI block of the EDID is not laid out as expected")
            edid[at + 10:at + 15] = bytes(5)
        elif tag == 7 and edid[at + 1] == 0x0E:  # modes that need 4:2:0 (4K60) -> "4:2:0 possible for: none"
            edid[at + 1:at + 1 + size] = b"\x0f" + bytes(size - 1)
        at += 1 + size


def patch(args):
    with open(args.input, "rb") as f:
        fw = bytearray(f.read())
    ok, text = check(fw)
    if not ok:
        sys.exit(f"Input image is not valid: {text}")
    for name, limit in ((args.video, 15), (args.audio, 15), (args.maker, 12), (args.hdmi, 13)):
        if name is not None and not (0 < len(name) <= limit and name.isascii() and name.isprintable()):
            sys.exit(f"{name!r} must be 1 to {limit} plain ASCII characters")

    # USB names: length + 1, then text, padded with ff
    for offset, name in ((0x10, args.video), (0x20, args.audio)):
        if name is not None:
            fw[offset:offset + 16] = (bytes([len(name) + 1]) + name.encode()).ljust(16, b"\xff")

    if args.maker is not None:
        # 26-byte string descriptor that the start-up code copies to RAM; the first byte is its length
        at = one(b"\x1a\x03" + re.escape("MACROSILICON".encode("utf-16le")), fw, "manufacturer name").start()
        text = args.maker.encode("utf-16le")
        fw[at:at + 26] = (bytes([len(text) + 2, 3]) + text).ljust(26, b"\0")

    if args.hdmi is not None or args.audio_48k or args.no_4k:
        start = one(b"\x00\xff\xff\xff\xff\xff\xff\x00", fw, "EDID").start()
        edid = fw[start:start + 256]
        if sum(edid[:128]) % 256 or sum(edid[128:]) % 256 or edid[126] != 1 or edid[128] != 2:
            sys.exit("EDID is not the expected base block plus CTA block")
        if args.hdmi is not None:
            at = next((a for a in range(54, 126, 18) if edid[a:a + 5] == b"\0\0\0\xfc\0"), None)
            if at is None:
                sys.exit("EDID has no monitor name descriptor")
            text = args.hdmi.encode()
            edid[at + 5:at + 18] = (text + b"\n" if len(text) < 13 else text).ljust(13)
        if args.audio_48k:
            at, done = 132, False
            while at < 128 + edid[130]:
                if edid[at] == 0x23 and edid[at + 1] == 0x09:  # one audio format: 2-channel PCM
                    edid[at + 2:at + 4] = b"\x04\x01"  # 48 kHz, 16 bit
                    done = True
                at += 1 + (edid[at] & 31)
            if not done:
                sys.exit("EDID has no stereo PCM entry")
        if args.no_4k:
            remove_4k(edid)
        for block in (0, 128):
            edid[block + 127] = -sum(edid[block:block + 127]) % 256
        fw[start:start + 256] = edid

    if args.no_sharpen:
        func = one(rb"\xab\x07\x7d\x01\x7f\xb0\x7e\xf6\x02", fw, "sharpening function").start() - HDR
        call = rb"\x90\xf0\x4c\xe0\x54\xfd\xf0\x7f\x01\x12" + re.escape(func.to_bytes(2, "big"))
        fw[one(call, fw, "sharpening call").start() + 8] = 0

    end = HDR + int.from_bytes(fw[2:4], "big")
    header = sum(b for i, b in enumerate(fw[:HDR]) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    fw[end:end + 4] = header.to_bytes(2, "big") + (sum(fw[HDR:end]) & 0xFFFF).to_bytes(2, "big")
    with open(args.output, "xb") as f:
        f.write(fw)
    print(f"Wrote {args.output}")
    info(bytes(fw))


def keep_serial(image, old):
    """Copy the card's serial number into an image that has none (e.g. one built elsewhere), so the write
    doesn't erase it. An image that has its own bytes there is written as it is."""
    serial = old[SERIAL]
    end = HDR + int.from_bytes(image[2:4], "big") + 4
    if image[SERIAL] != b"\xff" * 8 or not all(b <= 9 for b in serial) or end > SERIAL.start:
        return image
    print("Keeping the card's serial number (the image has none)")
    return image[:SERIAL.start] + serial + image[SERIAL.stop:]


def flash(card, target):
    """Program target, up to 3 times. Never erases before checking what is on the flash after a USB error."""
    lost = False
    for _ in range(3):
        try:
            if lost:
                card.reconnect()
                lost = False
                if card.read_flash("Check after reconnect") == target:
                    print("The write had already finished before the connection dropped")
                    return True
            if card.program(target):
                return True
        except OSError as e:
            print(f"USB error: {e}")
            lost = True
    if lost:  # the last attempt may have completed as well
        try:
            card.reconnect()
            return card.read_flash("Check after reconnect") == target
        except OSError as e:
            print(f"USB error: {e}")
    return False


def write(path, card=None, allow_hub=False, allow_2130=False):
    with open(path, "rb") as f:
        image = f.read()
    if len(image) > FLASH_SIZE:
        sys.exit("Image is larger than the flash")
    ok, text = check(image)
    if not ok:
        sys.exit(f"Image is not valid, nothing was written: {text}")
    image = image.ljust(FLASH_SIZE, b"\xff")
    card = card or Card(allow_2130)
    if card.behind_hub and not allow_hub:
        sys.exit("The card is behind a USB hub, nothing was written. Plug it straight into the computer, because a\n"
                 "dropped connection can interrupt the write (--allow-hub overrides this).")
    try:
        card.setup_spi()
        old = card.read_flash("Read current")
        same = old == card.read_flash("Read current again")
    except OSError as e:
        sys.exit(f"USB error while reading the card ({e}), nothing was written. Re-plug the card and try again.")
    if not same:
        sys.exit("The two reads differ, nothing was written. Re-plug the card and try again.")
    image = keep_serial(image, old)
    if old == image:
        print("The card already has this image")
        return 0
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C now would leave a half-written flash
    print("DO NOT UNPLUG THE CARD")
    if flash(card, image):
        print("Written and verified. Re-plug the card to start the new firmware.")
        return 0
    print("Writing failed, putting the previous firmware back")
    if flash(card, old):
        print("The previous firmware is back and verified.")
        return 2
    print("COULD NOT RESTORE THE FLASH. Leave the card plugged in and run the write again.")
    return 3


def sysfs(path):
    """Contents of a small sysfs or procfs file, or None."""
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def usb_device(path):
    """sysfs directory of the USB device a sysfs node belongs to: the nearest one up that has a speed."""
    path, top = os.path.realpath(path), os.path.realpath(SYS)
    while path.startswith(top + "/"):
        if os.path.isfile(path + "/speed"):
            return path
        path = os.path.dirname(path)
    return None


def open_firmware(name, path):
    """True if the card (name and hidraw path as find_cards gives them) runs open-ms2130: the MS2130 build shows up
    as 345f:2130, the MS2131 build as 345f:2131 with open-ms2130 as its manufacturer."""
    usb = usb_device(path)
    return name.startswith("345f:2130") or bool(usb) and sysfs(usb + "/manufacturer") == OPEN_MAKER


def on_device(pattern, usb):
    """Names (such as video2) of the sysfs class entries whose device sits on the USB device usb, in number order."""
    found = [p for p in glob.glob(pattern) if usb and os.path.realpath(p + "/device").startswith(usb + "/")]
    return [os.path.basename(p) for p in sorted(found, key=lambda p: int(re.search(r"\d+$", p).group()))]


def diagnose():
    """Check the setup from sysfs and procfs only, without talking to the card. Return the card's hidraw sysfs path
    (None if there is no card) and a list of (level, check, text), level being OK, WARN or FAIL."""
    devices = hidraw_devices()
    found = find_cards(devices, allow_2130=True)
    if len(found) > 1:
        return None, [("FAIL", "card", f"{len(found)} capture cards plugged in "
                                       f"({', '.join(os.path.basename(p) for _, p in found)}). Unplug all but one")]
    if not found:
        return None, [("FAIL", "card", "no MS2131 found. Plug it in; lsusb should list 345f:2131")]
    name, path = found[0]
    vid, pid = re.search(r"HID_ID=\w+:0000(\w{4}):0000(\w{4})", dict(devices)[path]).groups()
    node, usb_id = f"{DEV}/{os.path.basename(path)}", f"{vid}:{pid}".lower()
    if name == "MS2131" and open_firmware(name, path):
        out = [("OK", "card", f"MS2131 running open-ms2130 ({usb_id}) at {node}. Change its settings with "
                              "open-ms2130-ctl; patch and patch_1440p.py are for the factory firmware")]
    elif name == "MS2131":
        out = [("OK", "card", f"MS2131 ({usb_id}) at {node}")]
    elif name == "MS213x boot ROM":
        out = [("FAIL", "card", f"MS213x boot ROM ({usb_id}) at {node}: recovery mode, the flash is blank or not "
                                "valid. Write your backup: ./ms2131.py write original.bin --yes")]
    else:
        out = [("WARN", "card", f"{usb_id} at {node}: an MS2131 running open-ms2130, or a real MS2130 stick. write "
                                "needs --allow-2130, and only for an MS2131")]

    if not os.path.exists(node):
        out.append(("FAIL", "permission", f"{node} does not exist. Re-plug the card"))
    elif os.access(node, os.R_OK | os.W_OK):
        out.append(("OK", "permission", f"you may read and write {node}"))
    else:
        out.append(("FAIL", "permission", f"you may not open {node}. Install the udev rule: sudo install -m 644 "
                                          "70-ms2131.rules /etc/udev/rules.d/ && sudo udevadm control --reload, "
                                          "then re-plug the card"))

    usb = usb_device(path)
    speed = sysfs(usb + "/speed") if usb else None
    if not speed or not re.fullmatch(r"[\d.]+", speed):
        out.append(("WARN", "USB speed", "could not find the card's USB device in /sys"))
    elif float(speed) >= 5000:
        out.append(("OK", "USB speed", f"USB 3, {speed} Mb/s"))
    else:
        out.append(("WARN", "USB speed", f"USB 2, {speed} Mb/s: 1440p and 1080p60 raw need a USB 3 port and cable"))

    if behind_hub(path):
        out.append(("WARN", "hub", "the card is behind a USB hub. Plug it straight into the computer for backup and "
                                   "write"))
    else:
        out.append(("OK", "hub", "no USB hub in between"))

    videos = on_device(SYS + "/class/video4linux/video[0-9]*", usb)
    first = [v for v in videos if sysfs(f"{SYS}/class/video4linux/{v}/index") in ("0", None)] or videos
    if first:
        out.append(("OK", "video", f"{DEV}/{first[0]}"))
    else:
        out.append(("WARN", "video", "no video device for the card. Re-plug it; lsmod should list uvcvideo"))

    cards = on_device(SYS + "/class/sound/card[0-9]*", usb)
    if cards:
        n = cards[0][4:]
        alsa = sysfs(f"{PROC}/asound/card{n}/id")
        out.append(("OK", "sound", f"hw:{n}" + (f" (hw:CARD={alsa})" if alsa else "")))
    else:
        out.append(("WARN", "sound", "no sound device for the card. Re-plug it; lsmod should list snd_usb_audio"))
    return path, out


def doctor(flash=False):
    """Print one line per check. With flash, also read the flash twice and show its info. 0 if nothing failed."""
    path, results = diagnose()
    for level, what, text in results:
        print(f"{level:<4}  {what:<10}  {text}")
    failed = any(level == "FAIL" for level, _, _ in results)
    if not flash or path is None:
        return int(failed)
    try:
        card = Card(allow_2130=True)
        card.setup_spi()
        first, second = card.read_flash("Read 1 of 2"), card.read_flash("Read 2 of 2")
    except (OSError, SystemExit) as e:
        print(f"FAIL  flash       could not read it: {e}")
        return 1
    if first != second:
        print("FAIL  flash       the two reads differ. Re-plug the card and try again")
        return 1
    print("OK    flash       both reads match. Re-plug the card before using it\n")
    return int(not info(first) or failed)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("backup")
    p.add_argument("output")
    p.add_argument("--allow-2130", action="store_true")
    sub.add_parser("info").add_argument("input")
    p = sub.add_parser("patch")
    p.add_argument("input")
    p.add_argument("output")
    for flag in ("--video", "--audio", "--maker", "--hdmi"):
        p.add_argument(flag, metavar="NAME")
    p.add_argument("--no-sharpen", action="store_true")
    p.add_argument("--audio-48k", action="store_true")
    p.add_argument("--no-4k", action="store_true")
    p = sub.add_parser("write")
    p.add_argument("input")
    p.add_argument("--yes", action="store_true", required=True)
    p.add_argument("--allow-hub", action="store_true")
    p.add_argument("--allow-2130", action="store_true")
    sub.add_parser("doctor").add_argument("--flash", action="store_true")
    args = ap.parse_args()
    if args.cmd == "backup":
        backup(args.output, args.allow_2130)
    elif args.cmd == "info":
        sys.exit(0 if info(open(args.input, "rb").read()) else 1)
    elif args.cmd == "patch":
        patch(args)
    elif args.cmd == "doctor":
        sys.exit(doctor(args.flash))
    else:
        sys.exit(write(args.input, allow_hub=args.allow_hub, allow_2130=args.allow_2130))


if __name__ == "__main__":
    main()
