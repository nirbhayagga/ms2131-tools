#!/usr/bin/env python3
"""Add real 2560x1440 capture at 30 fps to the MS2131 firmware build "Mar 05 2025" (code length 0xf915).

    patch_1440p.py <in.bin> <out.bin>

The input is your own backup, or an image made from it with "ms2131.py patch". Other builds are refused.

The factory firmware shrinks every picture to 1920x1080 in its memory. This adds a routine to the main loop that acts
only while the HDMI input and the USB capture are both 2560x1440 and the format is YUYV. It then
  - raises the memory clock from 180 to 210 MHz (the test card needs about 199 MHz at 30 fps),
  - joins the two frame buffers into one, which is needed to hold 2560x1440,
  - stores and reads the picture 1:1, with the half-pixel filter in front of the memory switched off,
  - sends one frame for every two input frames and keeps the tear line outside the picture (genlock).
In every other mode the factory settings are put back. The memory clock stays at 210 MHz until the card loses power.

Method, genlock and assembler from https://github.com/danilobreda/ms2131-1440p-firmware (MIT). Different here: the
addresses, the filter, shorter lines with a longer pause between frames, corrections that grow with the error and are
written later, and that all other modes keep the factory size limit. docs/firmware.md has the details.
"""
import sys

from ms2131 import HDR, check

CODE_LEN = 0xF915
MAX_LEN = 0xFBA0              # largest code length seen in vendor MS2131 firmware; the serial number is at file 0xfc40
CALL_SITE, NEXT = 0x540F, 0xE1A5     # last call of the main loop and its target
DELAY = 0xEEE2                # waits r7 microseconds, keeps r2 and dptr
WD_SITE, WD_CONT, WD_SKIP = 0xA12A, 0xA12D, 0xA15A   # output watchdog: check / continue / end
IN_SIZE, OUT_SIZE = 0x1BFB, 0x1C21   # XDATA: active size of the HDMI input and of the USB output (big-endian)
TIMING = 0x2B49               # ROM: start value of the 2560x1440 output timing record
OLD_TIMING = bytes.fromhex("070db005dc0a0005a07b30177002f0003b00080003")
NEW_TIMING = bytes.fromhex("070db005c80a0005a07b301770003c000a000a0005")   # 1480 lines, offsets 60/10, syncs 10/5
G = 0x5C00                    # genlock state (unused XDATA RAM)
HT, VT = 2636, 1518           # 120 MHz / (2636 * 1518) = 29.989 fps, between 59.94/2 and 60/2. A long pause between frames
                              # leaves room to hide the tear. An odd HT can shift the picture by one pixel; 2593 is too short.
GL_DEFAULTS = (117, 249, 0, 0, 1)    # passes per input frame, target phase (/256), dead band, unused, unused
WRITE_DELAY = 30              # main-loop passes (~0.14 ms) from the end of a picture to the vtotal write. The frame ends VT - 1450
                              # lines (~1.5 ms) after the picture; a shorter vtotal written in its last lines is missed by the
                              # line counter, which then runs to 65536 and freezes the stream for 1.46 s.
DEFAULTS = (0x00, 0x00, 0x00) + GL_DEFAULTS + (0x00, VT & 0xFF, 0x00, 0x00, VT & 0xFF, 0x00, VT & 0xFF)  # G+1..+15

GL_STATE = (0xA7,) + DEFAULTS
TABLE = [(0xF584, (0xFF, 0xFF, 0x1F)),                        # one frame buffer (f584-f586, f594-f596) ...
         (0xF594, (0x00, 0x00, 0x00, 0x00, 0x05, 0x00, 0x05)),   # ... and 2560 pixels per line (f597-f59a)
         # f601: column filter off (factory 4b); f604/f606: width in/out; f609: rows 1:1; f60c/f60e: height in/out
         (0xF601, (0x48, 0x00, 0x10, 0x00, 0x0A, 0x00, 0x0A, 0x11, 0x03, 0x00, 0x10, 0xA0, 0x05, 0xA0, 0x05)),
         (0xF600, (0x01,)),                                   # apply
         (0xF65B, (0x00, 0x10, 0x00, 0x10, 0x06, 0x00, 0x0A, 0xA0, 0x05)),   # read 1:1, stored size 2560x1440
         (0xF006, (0x03,)),                                   # output pixel clock 120 MHz
         (0xF622, (HT & 0xFF, HT >> 8, VT & 0xFF, VT >> 8)),
         (0xF620, (0x01,)),                                   # apply
         (G, GL_STATE)]
# The firmware writes these whenever it sets up a stream (f586: only this patch), so a difference means "apply again"
CHECKS = [(0xF006, 0x03), (0xF622, HT & 0xFF), (0xF586, 0x1F), (0xF607, 0x0A), (0xF661, 0x0A)]
RESTORE = [(0xF596, (0x10, 0xC0, 0x03, 0xC0, 0x03)), (0xF601, (0x4B,)), (0xF600, (0x01,)),
           (0xF586, (0x0F,))]                                 # factory values; f586 marks the mode, so it goes last


class Asm:
    """Two-pass 8051 byte assembler. Items: int, ('lbl', n), ('rel', n), ('abs', n), ('hi', n), ('lo', n)."""

    SIZE = {"rel": 1, "abs": 2, "hi": 1, "lo": 1}

    def __init__(self, org):
        self.org, self.items = org, []

    def emit(self, *xs):
        self.items.extend(xs)

    def label(self, name):
        self.items.append(("lbl", name))

    def assemble(self):
        labels, pc = {}, self.org
        for it in self.items:
            if isinstance(it, tuple):
                if it[0] == "lbl":
                    labels[it[1]] = pc
                else:
                    pc += self.SIZE[it[0]]
            else:
                pc += 1
        out, pc = bytearray(), self.org
        for it in self.items:
            if isinstance(it, tuple):
                kind, name = it
                if kind == "lbl":
                    continue
                t = labels[name]
                if kind == "rel":
                    d = t - (pc + 1)
                    if not -128 <= d <= 127:
                        raise SystemExit(f"relative jump out of range to {name} at {pc:#x}")
                    out.append(d & 0xFF)
                elif kind == "abs":
                    out += bytes([t >> 8, t & 0xFF])
                elif kind == "hi":
                    out.append(t >> 8)
                else:
                    out.append(t & 0xFF)
                pc += self.SIZE[kind]
            else:
                out.append(it)
                pc += 1
        return bytes(out), labels


def mov_dptr(a, v):
    a.emit(0x90, v >> 8, v & 0xFF)


def emit_mode(a):
    for base in (IN_SIZE, OUT_SIZE):                        # both 2560x1440?
        mov_dptr(a, base)
        a.emit(0xE0, 0xB4, 0x0A, ("rel", "NOMODE"))
        a.emit(0xA3, 0xA3, 0xE0, 0xB4, 0x05, ("rel", "NOMODE"))
        a.emit(0xA3, 0xE0, 0xB4, 0xA0, ("rel", "NOMODE"))
    a.emit(0xE5, 0x30, 0xB4, 0x02, ("rel", "NOMODE"))      # IRAM 0x30 == 2 (YUYV)
    mov_dptr(a, 0xF007)
    a.emit(0xE0, 0x54, 0x03, 0xB4, 0x03, ("rel", "DONE"))  # stream running
    a.emit(0x80, ("rel", "CHECKS"))
    a.label("NOMODE")                                       # other mode: factory values, once
    mov_dptr(a, 0xF586)
    a.emit(0xE0, 0xB4, 0x1F, ("rel", "DONE"))
    a.emit(0x7E, ("hi", "RTAB"), 0x7F, ("lo", "RTAB"), 0x02, ("abs", "TL"))
    a.label("DONE")
    a.emit(0x02, NEXT >> 8, NEXT & 0xFF)
    a.label("CHECKS")                                       # already configured?
    a.emit(0x7E, ("hi", "CTAB"), 0x7F, ("lo", "CTAB"))
    a.label("CL")
    a.emit(0x12, ("abs", "NEXTB"), 0x60, ("rel", "CEND"), 0xFA)
    a.emit(0x12, ("abs", "NEXTB"), 0xFB, 0x12, ("abs", "NEXTB"), 0xFC)
    a.emit(0x8A, 0x83, 0x8B, 0x82, 0xE0, 0x6C, 0x60, ("rel", "CL"))   # register == expected value?
    a.emit(0x80, ("rel", "APPLY"))
    a.label("CEND")
    a.emit(0x02, ("abs", "GL"))                             # configured: one genlock step
    a.label("APPLY")
    mov_dptr(a, 0xD123)
    a.emit(0xE0, 0x64, 0x45, 0x60, ("rel", "PIPE"))         # memory clock already at 210 MHz
    mov_dptr(a, 0xD121)
    a.emit(0xE0, 0xB4, 0x03, ("rel", "DONE"))               # unexpected divider: change nothing
    mov_dptr(a, 0xD122)
    a.emit(0x74, 0x01, 0xF0)
    a.emit(0xA3, 0x74, 0x45, 0xF0)                          # N=140: 168 MHz with P=5
    a.emit(0x12, ("abs", "DLY"))
    mov_dptr(a, 0xD124)
    a.emit(0xE0, 0x54, 0xF8, 0x44, 0x03, 0xF0)              # P=4: 210 MHz
    a.emit(0x12, ("abs", "DLY"))
    a.label("PIPE")
    a.emit(0x7E, ("hi", "TAB"), 0x7F, ("lo", "TAB"))
    a.label("TL")                                           # runs: address, count, values; address 00xx ends
    a.emit(0x12, ("abs", "NEXTB"), 0x60, ("rel", "DONE"), 0xFA)
    a.emit(0x12, ("abs", "NEXTB"), 0xFB, 0x12, ("abs", "NEXTB"), 0xFD)
    a.label("T2")
    a.emit(0x12, ("abs", "NEXTB"), 0x8A, 0x83, 0x8B, 0x82, 0xF0, 0x0B, 0xDD, ("rel", "T2"))
    a.emit(0x80, ("rel", "TL"))
    a.label("NEXTB")                                        # a = next table byte (r6:r7), flags from a
    a.emit(0x8E, 0x83, 0x8F, 0x82, 0xE4, 0x93, 0x0F, 0xBF, 0x00, 0x01, 0x0E, 0x22)
    a.label("DLY")                                          # about 10 ms: 50 x 200 us
    a.emit(0x7A, 50)
    a.label("DL1")
    a.emit(0x7F, 200, 0x12, DELAY >> 8, DELAY & 0xFF, 0xDA, ("rel", "DL1"))
    a.emit(0x22)
    for name, table in (("TAB", TABLE), ("RTAB", RESTORE)):
        a.label(name)
        for reg, values in table:
            a.emit(reg >> 8, reg & 0xFF, len(values), *values)
        a.emit(0x00)
    a.label("CTAB")
    for reg, val in CHECKS:
        a.emit(reg >> 8, reg & 0xFF, val)
    a.emit(0x00)


def emit_genlock(a):
    """One genlock step per main-loop pass. Uses a, b, r0..r7, dptr. Exits to the original call target."""
    a.label("GL")
    mov_dptr(a, G + 14)                                     # pending vtotal write: count down
    a.emit(0xE0, 0x60, ("rel", "NOPEND"), 0x14, 0xF0, 0x70, ("rel", "NOPEND"))
    mov_dptr(a, G + 15)
    a.emit(0xE0)
    mov_dptr(a, 0xF624)
    a.emit(0xF0)                                            # vtotal low byte
    mov_dptr(a, 0xF620)
    a.emit(0x74, 0x01, 0xF0)                                # apply output timing
    a.label("NOPEND")
    mov_dptr(a, G + 3)                                      # CNT = passes since the last input edge
    a.emit(0xE0, 0x04, 0x70, ("rel", "C1"), 0x14)           # saturates at 0xff
    a.label("C1")
    a.emit(0xF0, 0xFF)                                      # r7 = CNT
    mov_dptr(a, 0xE160)                                     # input frame edge = toggle of e160 bit 0
    a.emit(0xE0, 0x54, 0x01, 0xFE)
    mov_dptr(a, G + 1)
    a.emit(0xE0, 0x6E, 0x60, ("rel", "NOIN"))
    a.emit(0xEE, 0xF0)
    mov_dptr(a, G + 3)
    a.emit(0xE4, 0xF0)                                      # CNT = 0
    mov_dptr(a, G + 4)
    a.emit(0xE0, 0xFD)                                      # r5 = P
    a.emit(0xC3, 0x13, 0xFC)                                # r4 = P/2
    a.emit(0xED, 0xC3, 0x9C, 0xFB)                          # r3 = P - P/2 (no borrow: C = 0)
    a.emit(0xEF, 0x9B, 0x40, ("rel", "IN0"))                # accept the interval only in P/2 .. 3P/2
    a.emit(0xED, 0x2C, 0x50, ("rel", "HOK"), 0x74, 0xFF)
    a.label("HOK")
    a.emit(0xC3, 0x9F, 0x40, ("rel", "IN0"))
    a.emit(0xEF, 0x9D, 0x60, ("rel", "IN0"))                # (C = 0 after the jc above)
    a.emit(0x40, ("rel", "PDEC"))                           # track P by +-1
    a.emit(0x0D, 0x80, ("rel", "PST"))
    a.label("PDEC")
    a.emit(0x1D)
    a.label("PST")
    mov_dptr(a, G + 4)
    a.emit(0xED, 0xF0)
    a.label("IN0")
    a.emit(0x7F, 0x00)
    a.label("NOIN")
    mov_dptr(a, 0xF1AC)                                     # output frame = change of f1ac
    a.emit(0xE0, 0xFE)
    mov_dptr(a, G + 2)
    a.emit(0xE0, 0x6E, 0x70, ("rel", "OUT1"))
    a.label("GEXIT")
    a.emit(0x02, NEXT >> 8, NEXT & 0xFF)
    a.label("INVN")
    a.emit(0x02, ("abs", "NOM"))
    a.label("INV")                                          # no valid reading this output frame:
    mov_dptr(a, G + 12)                                     # keep the last decision while HOLD > 0,
    a.emit(0xE0, 0x60, ("rel", "INVN"), 0x14, 0xF0, 0x80, ("rel", "GEXIT"))   # then nominal vtotal
    a.label("OUT1")
    a.emit(0xEE, 0xF0)
    mov_dptr(a, G + 4)
    a.emit(0xE0, 0xFD)                                      # r5 = P
    a.emit(0xEF, 0xC3, 0x9D, 0x40, ("rel", "DOK"))          # CNT < P: d = CNT
    a.emit(0xFF, 0xED, 0x13)                                # r7 = CNT - P; a = P/2 (C = 0 here)
    a.emit(0xD3, 0x9F, 0x40, ("rel", "INV"))                # CNT - P >= P/2 (also CNT saturated at 255)
    a.label("DOK")
    mov_dptr(a, G + 5)
    a.emit(0xE0, 0x8D, 0xF0, 0xA4, 0xAC, 0xF0)              # r4 = target * P / 256 (mul: C = 0)
    a.emit(0xEF, 0x13, 0xFF)                                # work in half passes
    a.emit(0xEC, 0xC3, 0x13, 0xFC)
    a.emit(0xED, 0xC3, 0x13, 0xFD)
    a.emit(0xEF, 0xC3, 0x9C, 0xFB)                          # r3 = error
    a.emit(0xED, 0xC3, 0x13, 0xFA)                          # wrap the error into -P/4 .. +P/4
    a.emit(0xEB, 0x64, 0x80, 0xF9)
    a.emit(0xEA, 0x24, 0x80, 0xF8)
    a.emit(0xE8, 0xC3, 0x99, 0x50, ("rel", "W1"))
    a.emit(0xEB, 0xC3, 0x9D, 0xFB, 0x80, ("rel", "W2"))
    a.label("W1")
    a.emit(0x74, 0x80, 0x9A, 0xF8)                          # (C = 0 after jnc; 0x80 - P/4 has no borrow)
    a.emit(0xE9, 0x98, 0x50, ("rel", "W2"))
    a.emit(0xEB, 0x2D, 0xFB)
    a.label("W2")
    mov_dptr(a, G + 11)
    a.emit(0xE0, 0xF9)                                      # r1 = previous error (last valid reading)
    a.emit(0xEB, 0xF0)                                      # last error = error
    a.emit(0x69, 0x20, 0xE7, ("rel", "H0"))                 # signs differ: HOLD = 0
    a.emit(0xEB, 0xC3, 0x99, 0x6B)                          # bit 7 = sign(err - prev) xor sign(err)
    a.emit(0x20, 0xE7, ("rel", "HX"))                       # set: err is the one closer to zero
    a.emit(0xE9, 0x80, ("rel", "HA"))                       # else prev
    a.label("HX")
    a.emit(0xEB)
    a.label("HA")
    a.emit(0x30, 0xE7, 0x02, 0xF4, 0x04)                    # a = min(|err|, |prev|)
    a.emit(0x23, 0x23, 0x80, ("rel", "HS"))                 # HOLD = 4 * min
    a.label("H0")
    a.emit(0xE4)
    a.label("HS")
    a.emit(0xA3, 0xF0)                                      # G+12
    a.emit(0x03, 0x03, 0x03, 0x54, 0x0E, 0x24, 0x02, 0xFC)  # r4 = correction: 2 lines + min/2, 16 at most (one byte of vtotal)
    mov_dptr(a, G + 6)
    a.emit(0xE0, 0xFA)                                      # r2 = dead band
    a.emit(0xEB, 0x64, 0x80, 0xF9)
    a.emit(0xEA, 0x24, 0x80, 0xC3, 0x99, 0x50, ("rel", "NL"))
    mov_dptr(a, G + 13)
    a.emit(0xE0, 0xC3, 0x9C, 0x80, ("rel", "SETV"))         # output late: shorter frames
    a.label("NL")
    a.emit(0x74, 0x80, 0x9A, 0xF8)                          # (C = 0 after jnc)
    a.emit(0xE9, 0xC3, 0x98, 0x50, ("rel", "NOM"))
    mov_dptr(a, G + 13)
    a.emit(0xE0, 0x2C, 0x80, ("rel", "SETV"))               # output early: longer frames
    a.label("NOM")
    mov_dptr(a, G + 13)
    a.emit(0xE0)                                            # nominal vtotal
    a.label("SETV")
    a.emit(0xF8)
    mov_dptr(a, G + 10)
    a.emit(0xE0, 0x68, 0x60, ("rel", "GEXIT2"))             # unchanged: nothing to do
    a.emit(0xE8, 0xF0)
    mov_dptr(a, G + 15)
    a.emit(0xF0)                                            # pending value
    mov_dptr(a, G + 14)
    a.emit(0x74, WRITE_DELAY, 0xF0)                         # write it WRITE_DELAY passes from now
    a.label("GEXIT2")
    a.emit(0x02, NEXT >> 8, NEXT & 0xFF)


def emit_watchdog(a):
    """Output watchdog: skipped while the single frame buffer is active (f586 == 1f), unchanged otherwise."""
    a.label("WD")
    mov_dptr(a, 0xF586)
    a.emit(0xE0, 0xB4, 0x1F, ("rel", "WDO"))
    a.emit(0x02, WD_SKIP >> 8, WD_SKIP & 0xFF)
    a.label("WDO")
    mov_dptr(a, 0xF620)                                     # the instruction replaced at WD_SITE
    a.emit(0x02, WD_CONT >> 8, WD_CONT & 0xFF)


def routine(org):
    a = Asm(org)
    emit_mode(a)
    emit_genlock(a)
    emit_watchdog(a)
    return a.assemble()


def build(image):
    ok, text = check(image)
    if not ok:
        sys.exit(f"Input image is not valid: {text}")
    fw = bytearray(image)
    expected = {CALL_SITE: bytes([0x12, NEXT >> 8, NEXT & 0xFF, 0x80]), WD_SITE: bytes.fromhex("90f620e030e0"),
                WD_SKIP: bytes.fromhex("907f02"), TIMING: OLD_TIMING}
    if int.from_bytes(fw[2:4], "big") != CODE_LEN or any(fw[HDR + a:HDR + a + len(v)] != v for a, v in expected.items()):
        sys.exit("This is not the firmware build the patch was made for (or it is already patched)")
    code, labels = routine(CODE_LEN)
    length = CODE_LEN + len(code)
    if length > MAX_LEN or any(b != 0xFF for b in fw[HDR + CODE_LEN + 4:HDR + length + 4]):
        sys.exit("No room for the routine")
    fw[HDR + CODE_LEN:HDR + length] = code
    fw[HDR + CALL_SITE + 1:HDR + CALL_SITE + 3] = CODE_LEN.to_bytes(2, "big")
    fw[HDR + WD_SITE:HDR + WD_SITE + 3] = b"\x02" + labels["WD"].to_bytes(2, "big")
    fw[HDR + TIMING:HDR + TIMING + 21] = NEW_TIMING
    fw[2:4] = length.to_bytes(2, "big")
    header = sum(b for i, b in enumerate(fw[:HDR]) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    end = HDR + length
    fw[end:end + 4] = header.to_bytes(2, "big") + (sum(fw[HDR:end]) & 0xFFFF).to_bytes(2, "big")
    return bytes(fw)


def main():
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[1], "rb") as f:
        fw = build(f.read())
    with open(sys.argv[2], "xb") as f:
        f.write(fw)
    print(f"Wrote {sys.argv[2]}: {check(fw)[1]}")


if __name__ == "__main__":
    main()
