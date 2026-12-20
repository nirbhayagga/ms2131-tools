#!/usr/bin/env python3
"""Add real 2560x1440 capture at 30 fps to the MS2131 firmware build "Mar 05 2025" (code length 0xf915).

    patch_1440p.py <in.bin> <out.bin> [--hdr]
    patch_1440p.py log              show what the genlock did in the last capture
    patch_1440p.py target <0-255>   change the target phase until the next capture starts (for calibration)

The input is your own backup, or an image made from it with "ms2131.py patch". Other builds are refused.

The factory firmware shrinks every picture to 1920x1080 in its memory. This adds a routine to the main loop that acts
only while the HDMI input and the USB capture are both 2560x1440 and the format is YUYV. It then
  - raises the memory clock from 180 to 210 MHz (the test card needs about 199 MHz at 30 fps),
  - joins the two frame buffers into one, which is needed to hold 2560x1440,
  - stores and reads the picture 1:1, with the half-pixel filter in front of the memory switched off,
  - sends one frame for every two input frames (25 fps from a 50 Hz source) and keeps the tear line outside the
    picture (genlock).
In every other mode the factory settings are put back. The memory clock stays at 210 MHz until the card loses power.

With --hdr, a monitor on HDMI OUT that supports HDR is offered to the source as HDR capable, and the source's HDR
metadata (DRM InfoFrame) is passed on to it. Off by default: the capture gets HDR video as it is, which looks washed out.

Method and assembler from https://github.com/danilobreda/ms2131-1440p-firmware (MIT). Different here: the addresses,
the filter, shorter lines with a longer pause between frames, that all other modes keep the factory size limit, and the
genlock: it takes input frames from the AVI InfoFrame flag (0xef82 bit 2) and output frame starts from the 0xf620 flag
(found by https://github.com/columna1/open-ms2130), writes the frame length right after a frame start, fixes a big error
in one step (at once if the output is late, after a second reading if it seems early), and keeps a small log.
docs/firmware.md has the details.
"""
import sys

from ms2131 import HDR, check

CODE_LEN = 0xF915
MAX_LEN = 0xFBA0              # largest code length seen in vendor MS2131 firmware; the serial number is at file 0xfc40
CALL_SITE, NEXT = 0x540F, 0xE1A5     # last call of the main loop and its target
DELAY = 0xEEE2                # waits r7 microseconds, keeps r2 and dptr
JOB_SITE, JOB_TICKS = 0x53F3, 0x2C   # main loop: "job due?" test; IRAM: timer 0 ticks (5 ms) since the job ran, 16-bit
JOB_TEST = bytes.fromhex("c3e52d9404e52c9400400b122e8a")   # clr c; 2c:2d - 4; jc over it; lcall the job
JOB_FROM, JOB_TO = 32, 80     # passes after an input frame in which the job may start while 1440p runs: after the output
                              # frame start (12..15), and early enough to end before the next input frame (100 or more)
WD_SITE, WD_CONT, WD_SKIP = 0xA12A, 0xA12D, 0xA15A   # output watchdog: check / continue / end
IN_SIZE, OUT_SIZE = 0x1BFB, 0x1C21   # XDATA: active size of the HDMI input and of the USB output (big-endian)
TIMING = 0x2B49               # ROM: start value of the 2560x1440 output timing record
OLD_TIMING = bytes.fromhex("070db005dc0a0005a07b30177002f0003b00080003")
NEW_TIMING = bytes.fromhex("070db005c80a0005a07b301770003c000a000a0005")   # 1480 lines, offsets 60/10, syncs 10/5
G = 0x5C00                    # genlock state and log (XDATA RAM the firmware does not use)
HT, VT = 2636, 1518           # 120 MHz / (2636 * 1518) = 29.989 fps, between 59.94/2 and 60/2. A long pause between frames
                              # leaves room to hide the tear. An odd HT can shift the picture by one pixel; 2593 is too short.
HT50 = 3164                   # 50 Hz sources: 24.985 fps, between 49.96/2 and 50/2. Longer lines rather than more of them,
                              # so the output frame takes 1.2 times as long in every part, as the input frame does
IN_PERIOD = 0xE160            # input frame period in 24 MHz ticks (32-bit); bits 23:16 are 7 from 45.8 to 52.3 Hz
S_CNT, S_P, S_TGT = G + 3, G + 4, G + 5   # passes since the last input frame, passes per input
                              # frame, target phase of the output frame start in 1/256 of an input frame
S_SETTLE, S_FLAG, S_FRAME = G + 6, G + 7, G + 8         # frames to wait, last reading was big, output frames (16-bit).
                              # The routine steps through G+3..G+10 with inc dptr, so keep the order
S_LOGI = G + 10               # low byte of the next log entry; G+11..G+13 count the log codes 1..3 (up to 255)
LOG = G + 0x40                # 48 entries: output frame (16-bit), error (passes, signed), code
P0, TARGET = 117, 26          # main-loop passes per input frame (tracked by 1 a frame), and the target phase: 16..36 had no torn
                              # frames on the tested card (12 some, 40 all), from a laptop at 2560x1440 60 Hz
P_WINDOW = 40                 # readings further off are not tracked (a 45-pass stall); 50 Hz is about 140, 23 off
BIG, LATE_MAX = 5, 7          # errors from BIG passes on are big; late by up to LATE_MAX passes is fixed by a shorter frame
GAIN_SMALL, GAIN_BIG = 3, 6   # lines per pass of error: about half the error, and the whole error (~6.5 lines per pass)
S_GAIN = G + 16               # big gain picked at setup (G+14 is the v7 pass counter, G+15 the HDR step's)
GAIN_BIG50 = GAIN_BIG - 1     # at 50 Hz a pass is ~5.4 lines: 6 would overshoot
LATE_VT = VT + VT // 2 - 5    # late by more than LATE_MAX passes: this minus error * gain. One input frame is VT / 2 lines at any
                              # rate; 5 less because the gain is a little low, which puts errors of 8..30 passes right
SETTLE = 2                    # output frames to wait after a big correction (it may take effect one frame later); also used
                              # as log code 2, so keep it
STATE_MARK = 0xA8             # G: the genlock state is set, and its layout
GL_STATE = (STATE_MARK, 0, 0, 0, P0, TARGET, 0, 0, 0, 0, LOG & 0xFF, 0, 0, 0)    # G..G+13
TABLE = [(0xF584, (0xFF, 0xFF, 0x1F)),                        # one frame buffer (f584-f586, f594-f596) ...
         (0xF594, (0x00, 0x00, 0x00, 0x00, 0x05, 0x00, 0x05)),   # ... and 2560 pixels per line (f597-f59a)
         # f601: column filter off (factory 4b); f604/f606: width in/out; f609: rows 1:1; f60c/f60e: height in/out
         (0xF601, (0x48, 0x00, 0x10, 0x00, 0x0A, 0x00, 0x0A, 0x11, 0x03, 0x00, 0x10, 0xA0, 0x05, 0xA0, 0x05)),
         (0xF600, (0x01,)),                                   # apply
         (0xF65B, (0x00, 0x10, 0x00, 0x10, 0x06, 0x00, 0x0A, 0xA0, 0x05)),   # read 1:1, stored size 2560x1440
         (0xF006, (0x03,)),                                   # output pixel clock 120 MHz
         (0xF624, (VT & 0xFF, VT >> 8)),                       # f622 (line length) is set just before, by rate
         (0xF620, (0x01,)),                                   # apply
         (G, GL_STATE)]
# The firmware writes these whenever it sets up a stream (f586: only this patch), so a difference means "apply again"
CHECKS = [(0xF006, 0x03), (0xF586, 0x1F), (0xF607, 0x0A), (0xF661, 0x0A)]   # not 0xf622: it depends on the rate
RESTORE = [(0xF596, (0x10, 0xC0, 0x03, 0xC0, 0x03)), (0xF601, (0x4B,)), (0xF600, (0x01,)),
           (0xF586, (0x0F,))]                                 # factory values; f586 marks the mode, so it goes last


class Asm:
    """Two-pass 8051 byte assembler. Items: int, ('lbl', n), ('rel', n), ('abs', n), ('hi', n), ('lo', n), ('acall', n),
    ('ajmp', n)."""

    SIZE = {"rel": 1, "abs": 2, "hi": 1, "lo": 1, "acall": 2, "ajmp": 2}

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
                elif kind in ("acall", "ajmp"):
                    if (pc + 2) & 0xF800 != t & 0xF800:
                        raise SystemExit(f"{kind} out of the 2 KB page to {name} at {pc:#x}")
                    out += bytes([(t >> 3) & 0xE0 | (0x11 if kind == "acall" else 0x01), t & 0xFF])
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


def emit_mode(a, dly):
    for base in (IN_SIZE, OUT_SIZE):                        # both 2560x1440?
        mov_dptr(a, base)
        a.emit(("acall", "SZ"), 0x70, ("rel", "NOMODE"))
    a.emit(0xE5, 0x30, 0xB4, 0x02, ("rel", "NOMODE"))      # IRAM 0x30 == 2 (YUYV)
    mov_dptr(a, 0xF007)
    a.emit(0xE0, 0x54, 0x03, 0xB4, 0x03, ("rel", "DONE"))  # stream running
    a.emit(0x80, ("rel", "CHECKS"))
    a.label("NOMODE")                                       # other mode: factory values, once
    mov_dptr(a, 0xF586)
    a.emit(0xE0, 0xB4, 0x1F, ("rel", "DONE"))
    a.emit(0x7E, ("hi", "RTAB"), 0x7F, ("lo", "RTAB"), ("ajmp", "TL"))
    a.label("DONE")
    a.emit(0x02, NEXT >> 8, NEXT & 0xFF)
    a.label("CHECKS")                                       # already configured?
    a.emit(0x7E, ("hi", "CTAB"), 0x7F, ("lo", "CTAB"))
    a.label("CL")
    a.emit(("acall", "NEXTB"), 0x60, ("rel", "CEND"), 0xFA)
    a.emit(("acall", "NEXTB"), 0xFB, ("acall", "NEXTB"), 0xFC)
    a.emit(0x8A, 0x83, 0x8B, 0x82, 0xE0, 0x6C, 0x60, ("rel", "CL"))   # register == expected value?
    a.emit(0x80, ("rel", "APPLY"))
    a.label("CEND")
    a.emit(("ajmp", "GL"))                                 # configured: one genlock step
    a.label("APPLY")
    mov_dptr(a, 0xD123)
    a.emit(0xE0, 0x64, 0x45, 0x60, ("rel", "PIPE"))         # memory clock already at 210 MHz
    mov_dptr(a, 0xD121)
    a.emit(0xE0, 0xB4, 0x03, ("rel", "DONE"))               # unexpected divider: change nothing
    a.emit(0xA3, 0x74, 0x01, 0xF0)                          # 0xd122
    a.emit(0xA3, 0x74, 0x45, 0xF0)                          # N=140: 168 MHz with P=5
    a.emit(0x12, dly >> 8, dly & 0xFF)
    a.emit(0xA3, 0xE0, 0x54, 0xF8, 0x44, 0x03, 0xF0)        # 0xd124, P=4: 210 MHz
    a.emit(0x12, dly >> 8, dly & 0xFF)
    a.label("PIPE")
    mov_dptr(a, IN_PERIOD)
    a.emit(0xE0, 0xA3, 0xA3, 0xE0, 0x64, 0x07, 0x24, 0xFF)  # bits 23:16 of the input frame period (reading the first
                                                            # byte of the word latches the rest); C = not 50 Hz
    mov_dptr(a, 0xF622)                                     # line length, applied with the table. Set only here, not at
    a.emit(0x74, HT50 & 0xFF, 0x50, 0x02, 0x74, HT & 0xFF, 0xF0, 0xA3)   # every frame start, so the running genlock
    a.emit(0x74, HT50 >> 8, 0x50, 0x02, 0x74, HT >> 8, 0xF0)             # touches no more registers than before
    a.emit(0xE4, 0x34, GAIN_BIG50)                          # big gain: GAIN_BIG50 + C
    mov_dptr(a, S_GAIN)
    a.emit(0xF0)
    a.emit(0x7E, ("hi", "TAB"), 0x7F, ("lo", "TAB"))
    a.label("TL")                                           # runs: address, count, values; address 00xx ends
    a.emit(("acall", "NEXTB"), 0x60, ("rel", "DONE"), 0xFA)
    a.emit(("acall", "NEXTB"), 0xFB, ("acall", "NEXTB"), 0xFD)
    a.label("T2")
    a.emit(("acall", "NEXTB"), 0x8A, 0x83, 0x8B, 0x82, 0xF0, 0x0B, 0xDD, ("rel", "T2"))
    a.emit(0x80, ("rel", "TL"))
    a.label("NEXTB")                                        # a = next table byte (r6:r7), flags from a
    a.emit(0x8E, 0x83, 0x8F, 0x82, 0xE4, 0x93, 0x0F, 0xBF, 0x00, 0x01, 0x0E, 0x22)
    a.label("SZ")                                           # size at dptr (big-endian) 2560x1440: a = 0
    a.emit(0xE0, 0x64, 0x0A, 0x70, ("rel", "SZR"))
    a.emit(0xA3, 0xA3, 0xE0, 0x64, 0x05, 0x70, ("rel", "SZR"))
    a.emit(0xA3, 0xE0, 0x64, 0xA0)
    a.label("SZR")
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
    """One genlock step per main-loop pass. Uses a, b, r0..r7, dptr. Exits to the original call target.

    Input frames come from the "AVI InfoFrame received" flag of the HDMI receiver, which a source sends once per frame
    (the frame counter at 0xe346 stops at ffff, after 18 minutes at 60 Hz). Output frame starts come from the 0xf620
    flag, which clears at every output frame start once it is set. At each start the routine measures where it fell
    inside the input frame, in main-loop passes, and writes the length of the next frame right away, while the line
    counter is near 0."""
    a.label("GL")
    mov_dptr(a, S_CNT)                                      # CNT = passes since the last input frame, at most 255
    a.emit(0xE0, 0x04, 0x70, ("rel", "C1"), 0x14)
    a.label("C1")
    a.emit(0xF0, 0xFF)                                      # r7 = CNT
    mov_dptr(a, 0xEF80)                                     # reading the word's first byte latches the rest
    a.emit(0xE0, 0xA3, 0xA3, 0xE0, 0x30, 0xE2, ("rel", "NOIN"))   # bit 18: AVI InfoFrame received
    mov_dptr(a, 0xEF88)                                     # a new input frame: clear only this flag (the word is
    a.emit(0xE4, 0xF0, 0xA3, 0xF0, 0xA3, 0x74, 0x04, 0xF0, 0xA3, 0xE4, 0xF0)   # written with its last byte)
    mov_dptr(a, S_CNT)
    a.emit(0xE4, 0xF0)                                      # CNT = 0
    a.emit(0xA3, 0xE0, 0xFD)                                     # r5 = P
    a.emit(0xEF, 0xC3, 0x9D, 0x60, ("rel", "IN0"))          # CNT - P; equal: P stays
    a.emit(0x40, ("rel", "PDEC"))                           # track P by +-1, but not if it is more than P_WINDOW off
    a.emit(0x24, 0x100 - (P_WINDOW + 1), 0x40, ("rel", "IN0"), 0x0D, 0x80, ("rel", "PST"))
    a.label("PDEC")
    a.emit(0x24, P_WINDOW, 0x50, ("rel", "IN0"), 0x1D)
    a.label("PST")
    a.emit(0xED, 0xF0)
    a.label("IN0")
    a.emit(0x7F, 0x00)                                      # r7 = CNT = 0
    a.label("NOIN")
    mov_dptr(a, 0xF620)
    a.emit(0xE0, 0x30, 0xE0, ("rel", "OUT"))                # flag cleared: an output frame has started
    a.emit(("ajmp", "DONE"))
    a.label("OUT")
    mov_dptr(a, S_FRAME)
    a.emit(0xE0, 0x04, 0xF0, 0x70, ("rel", "FC1"), 0xA3, 0xE0, 0x04, 0xF0)
    a.label("FC1")
    mov_dptr(a, S_P)
    a.emit(0xE0, 0xFD)                                      # r5 = P
    a.emit(0xEF, 0xB4, 0xFF, ("rel", "PV"))                 # no input frame for 255 passes: log, nominal length
    a.emit(0x74, 3, ("acall", "LOG"), 0x80, ("rel", "NOMR"))
    a.label("PV")
    a.emit(0xC3)
    a.label("MODL")
    a.emit(0x9D, 0x50, ("rel", "MODL"), 0x2D, 0xFF)         # r7 = d = CNT mod P
    a.emit(0xA3, 0xE0, 0x8D, 0xF0, 0xA4)                    # S_TGT: b = t = target * P / 256
    a.emit(0xEF, 0xC3, 0x95, 0xF0, 0x50, 0x01, 0x2D, 0xFC)  # r4 = (d - t) mod P
    a.emit(0xED, 0xC3, 0x13, 0xC3, 0x9C, 0x50, ("rel", "WOK"))   # late by more than P/2:
    a.emit(0xEC, 0xC3, 0x9D, 0xFC)                          #   early by P - error instead
    a.label("WOK")                                          # r4 = error in passes, positive = output late
    a.emit(0xA3, 0xE0, 0x60, ("rel", "NS"), 0x14, 0xF0, 0x80, ("rel", "NOMR"))   # S_SETTLE: waiting after a big correction
    a.label("NS")
    a.emit(0xEC, 0x30, 0xE7, 0x02, 0xF4, 0x04, 0xFA, 0xA3)  # r2 = |error|; S_FLAG
    a.emit(0x24, 0x100 - BIG, 0x40, ("rel", "BIGE"))
    a.emit(0xE4, 0xF0, 0x75, 0xF0, GAIN_SMALL, 0x80, ("rel", "CORR"))   # small: about half the error
    a.label("BIGE")
    a.emit(0xEC, 0x30, 0xE7, ("rel", "ACT"))                # late: real (the host fetched the picture late), fix it now
    a.emit(0xE0, 0x70, ("rel", "ACT"))                      # early, but the last reading was not:
    a.emit(0x04, 0xF0, 0x74, 1, ("acall", "LOG"))           #   only note it (a stalled main loop gives one such reading)
    a.label("NOMR")
    a.emit(0x80, ("rel", "NOM"))
    a.label("ACT")                                          # fix it in one step, then wait
    a.emit(0xE4, 0xF0, 0x15, 0x82, 0x74, SETTLE, 0xF0, ("acall", "LOG"))   # S_SETTLE: a = SETTLE = 2 is also the log code
    mov_dptr(a, S_GAIN)
    a.emit(0xE0, 0xF5, 0xF0)                                # b = big gain, picked at setup
    a.label("CORR")
    a.emit(0xEA, 0xA4, 0xFA, 0xAB, 0xF0)                    # r3:r2 = |error| * gain, in lines
    a.emit(0xEC, 0x20, 0xE7, ("rel", "LONG"))
    a.emit(0x24, 0x100 - (LATE_MAX + 1), 0x74, VT & 0xFF, 0x7D, VT >> 8, 0x50, 0x04)   # late: VT - lines, or if that is
    a.emit(0x74, LATE_VT & 0xFF, 0x7D, LATE_VT >> 8)        #   too short for the picture, one input frame more
    a.emit(0xC3, 0x9A, 0xFA, 0xED, 0x9B, 0xFB, 0x80, ("rel", "WR"))
    a.label("NOM")
    a.emit(0xE4, 0xFA, 0xFB)                                # nominal: VT + 0
    a.label("LONG")
    a.emit(0x74, VT & 0xFF, 0x2A, 0xFA, 0x74, VT >> 8, 0x3B, 0xFB)   # early: VT + lines
    a.label("WR")
    mov_dptr(a, 0xF624)
    a.emit(0xEA, 0xF0, 0xA3, 0xEB, 0xF0)                    # lines per frame
    mov_dptr(a, 0xF620)
    a.emit(0x74, 0x01, 0xF0)                                # apply, and set the flag for the next frame start
    a.emit(("ajmp", "DONE"))
    a.label("LOG")                                          # a = code: 1 big error ignored once (early ones only), 2 corrected, 3 no input;
    a.emit(0xFE, 0x24, (S_LOGI & 0xFF), 0xF5, 0x82)         # dptr points into G..G+0xff at every call
    a.emit(0xE0, 0x04, 0x60, 0x01, 0xF0)                    # count it at G+10+code, at most 255
    mov_dptr(a, S_FRAME)
    a.emit(0xE0, 0xF8, 0xA3, 0xE0, 0xF9)                    # r1:r0 = output frame
    a.emit(0xA3, 0xE0, 0xF5, 0x82)                               # dptr = next entry
    a.emit(0xE8, 0xF0, 0xA3, 0xE9, 0xF0, 0xA3, 0xEC, 0xF0, 0xA3, 0xEE, 0xF0, 0xA3)
    a.emit(0xE5, 0x82, 0x70, 0x02, 0x74, LOG & 0xFF)        # after the last entry: back to the first
    mov_dptr(a, S_LOGI)
    a.emit(0xF0, 0x22)


def emit_hold(a):
    """When may the factory job run? It is due every 4 ticks of timer 0 (20.14 ms), stops the main loop for about 8
    passes and clears all packet flags, the AVI one too. If that happens around an input frame or an output frame
    start, the genlock misses the input frame or measures a wrong phase. At 50 Hz the job moves by only a pass a
    frame, so it did that for several frames in a row, every 3 seconds. While the single frame buffer is active, the
    job therefore waits until JOB_FROM..JOB_TO passes after an input frame, but never longer than 8 ticks in all.
    Called in place of the factory's comparison, with r7 = 4; leaves C for its high byte: set = not yet."""
    a.label("HOLD")
    mov_dptr(a, 0xF586)
    a.emit(0xE0, 0xB4, 0x1F, ("rel", "HDUE"))
    mov_dptr(a, S_CNT)
    a.emit(0xE0, 0x04, 0x60, ("rel", "HDUE"))               # no input frames: as the factory code
    a.emit(0x24, 0xFF - JOB_FROM, 0x24, 0x100 - (JOB_TO - JOB_FROM), 0x50, ("rel", "HDUE"))
    a.emit(0x7F, 8)
    a.label("HDUE")
    a.emit(0xC3, 0xE5, JOB_TICKS + 1, 0x9F, 0x22)


def emit_watchdog(a):
    """Output watchdog: skipped while the single frame buffer is active (f586 == 1f), unchanged otherwise."""
    a.label("WD")
    mov_dptr(a, 0xF586)
    a.emit(0xE0, 0xB4, 0x1F, ("rel", "WDO"))
    a.emit(0x02, WD_SKIP >> 8, WD_SKIP & 0xFF)
    a.label("WDO")
    mov_dptr(a, 0xF620)                                     # the instruction replaced at WD_SITE
    a.emit(0x02, WD_CONT >> 8, WD_CONT & 0xFF)


# v7 additions live in the room shrink() frees inside the start-up table (ROM 0x2caa-0x2e89 in this build). The routine
# calls them once per main-loop pass.
EXTRA_ORG = 0x2CAA
S_TICK = G + 14               # pass counter for the steps that run every 32 passes
AVI_HB, AVI_PB = 0xE3A0, 0xE3A4   # AVI InfoFrame header and PB1..PB4 (32-bit words), as open-ms2130 reads them
CSC = 0xF039                  # input colour converter: bits 1:0 = 0 for RGB input, bit 4 = RGB is full range (0..255)


def emit_range(a, other="REND"):
    """RGB quantization range, every 32 passes. The factory firmware never sets 0xf039 bit 4, so full-range RGB (what
    PCs send) came out with crushed blacks and clipped whites. Rule from CTA-861, as open-ms2130 does it: AVI Q = 1
    limited, 2 full; Q = 0 or 3: VIC 0/1 (PC timings) full, other VICs limited; no AVI InfoFrame (DVI) full. Only
    touches 0xf039 while it is in RGB mode. Uses a, r4, r5, r6, dptr."""
    a.label("RANGE")
    mov_dptr(a, S_TICK)
    a.emit(0xE0, 0x04, 0xF0, 0x54, 0x1F, 0x70, ("rel", other))    # every 32 passes
    mov_dptr(a, AVI_HB)
    a.emit(0xE0, 0xFE, 0xA3, 0xE0, 0x54, 0x1F, 0x70, ("rel", "AVI"))   # header bits 12:0, latched by the first byte
    a.emit(0xEE, 0x70, ("rel", "AVI"))
    a.emit(0x7D, 0x10, 0x80, ("rel", "RSET"))               # no AVI InfoFrame: DVI, full range
    a.label("AVI")
    mov_dptr(a, AVI_PB)
    a.emit(0xE0, 0x54, 0x60, 0x70, ("rel", "REND"))         # PB1 bits 6:5, colour space: YCbCr, leave it
    a.emit(0xA3, 0xA3, 0xE0, 0x54, 0x0C)                    # PB3 bits 3:2: Q
    a.emit(0x7D, 0x00, 0xB4, 0x04, ("rel", "Q2"), 0x80, ("rel", "RSET"))    # 1: limited
    a.label("Q2")
    a.emit(0x7D, 0x10, 0xB4, 0x08, ("rel", "Q0"), 0x80, ("rel", "RSET"))    # 2: full
    a.label("Q0")
    a.emit(0xA3, 0xE0, 0x54, 0x7F, 0xC3, 0x94, 0x02, 0x40, ("rel", "RSET"))   # PB4: VIC 0/1 full
    a.emit(0x7D, 0x00)                                      # CE timing: limited
    a.label("RSET")
    mov_dptr(a, CSC)
    a.emit(0xE0, 0xFC, 0x54, 0x03, 0x70, ("rel", "REND"))   # the converter is in a YCbCr mode: leave it
    a.emit(0xEC, 0x54, 0xEF, 0x2D, 0x6C, 0x60, ("rel", "REND"))   # new = old & ~10h + r5; unchanged: done
    a.emit(0x6C, 0xF0)
    a.label("REND")
    a.emit(0x22)


# HDR (--hdr). The factory firmware leaves the monitor's HDR block out of the EDID it shows the source and never sends
# a DRM InfoFrame on HDMI OUT.
EDID_BUF = 0x1AF6             # the monitor's EDID as read over DDC; the factory code rebuilds it here for the source
CTA = EDID_BUF + 128          # its CTA-861 extension block
EDID_CALL, EDID_BUILD = 0x701A, 0x1D84    # in the HDMI OUT hot-plug handler: lcall to the build
H_LAST, H_COPY = G + 15, G + 0x24          # tick of the last DRM InfoFrame; its 27 bytes (PB0..PB26)
H_ELEN, H_EBLK = G + 0x18, G + 0x19       # the monitor's HDR static metadata block: length, bytes (up to 8)
TICK = 0x27                   # IRAM: low byte of a counter timer 0 raises every 5 ms (24 MHz * 5000 us / 1024 = 117;
                              # 199 per second measured on a card)
DRM_TIMEOUT = 40              # ticks (200 ms) without a DRM InfoFrame: the source stopped sending HDR
DRM_HB, DRM_PB = 0xE4C0, 0xE4C4           # received DRM InfoFrame: version, length; PB0 (checksum), PB1..PB26
PKT_STS, PKT_CLR = 0xEF80, 0xEF88         # packet flags (bit 30 = DRM InfoFrame), write 1 to clear
TX_EN, TX_PKT, TX_DATA, TX_DVI = 0xFB0E, 0xFB09, 0xFB0D, 0xFB03   # HDMI OUT InfoFrames: enable bits (2 = DRM),
                                          # version / type / length, checksum and payload; bit 0 = DVI output


def emit_drm(a):
    """HDR metadata, every 32 passes (16 after the range step): while the source sends DRM InfoFrames, send the last
    one on HDMI OUT, and stop 200 ms after the last one. As open-ms2130 does it. It is written again when any byte of
    it changes, or when the factory code wrote another InfoFrame since (it sets the output up again after a mode change,
    which loses ours). Uses a, r4-r7, dptr."""
    a.label("DRM")
    mov_dptr(a, PKT_STS)
    a.emit(0xE0)                                            # the first byte latches the word
    mov_dptr(a, PKT_STS + 3)
    a.emit(0xE0, 0x20, 0xE6, ("rel", "DPKT"))               # bit 30: a DRM InfoFrame came in
    mov_dptr(a, TX_EN)
    a.emit(0xE0, 0x30, 0xE2, ("rel", "DEND"))               # not sending one: done
    mov_dptr(a, H_LAST)
    a.emit(0xE0, 0xFE, 0xE5, TICK, 0xC3, 0x9E, 0xC3, 0x94, DRM_TIMEOUT, 0x40, ("rel", "DEND"))   # younger: keep it
    a.label("DOFF")
    mov_dptr(a, TX_EN)
    a.emit(0xE0, 0x54, 0xFB, 0xF0)
    a.label("DEND")
    a.emit(0x22)
    a.label("DPKT")
    mov_dptr(a, PKT_CLR)
    a.emit(0xE4, 0xF0, 0xA3, 0xF0, 0xA3, 0xF0, 0xA3, 0x74, 0x40, 0xF0)     # clear bit 30 only (the last byte writes)
    mov_dptr(a, H_LAST)
    a.emit(0xE5, TICK, 0xF0)
    mov_dptr(a, TX_DVI)
    a.emit(0xE0, 0x20, 0xE0, ("rel", "DOFF"))               # DVI output: no InfoFrames
    mov_dptr(a, DRM_HB)
    a.emit(0xE0, 0xB4, 0x01, ("rel", "DEND"), 0xA3, 0xE0, 0xB4, 26, ("rel", "DEND"))   # version 1, 26 bytes
    a.emit(0x7C, 0x00, 0x7F, 0x00)
    a.label("DCMP")                                         # compare it with the copy and update that; r4 = bytes changed
    a.emit(0xEF, ("acall", "PBP"), 0xE0, 0xFD, 0x63, 0x82, (DRM_PB ^ H_COPY) & 0xFF, 0x75, 0x83, H_COPY >> 8)
    a.emit(0xE0, 0x6D, 0x60, 0x03, 0x0C, 0xED, 0xF0, 0x0F, 0xBF, 27, ("rel", "DCMP"))
    mov_dptr(a, TX_EN)
    a.emit(0xE0, 0x30, 0xE2, ("rel", "DSEND"))              # not sending one yet
    mov_dptr(a, TX_PKT + 1)
    a.emit(0xE0, 0xB4, 0x87, ("rel", "DSEND"))              # another InfoFrame was written after it: the factory code
                                                            # set the output up again (about 2 s after a mode change)
    a.emit(0xEC, 0x60, ("rel", "DEND"))                     # the same one: done
    a.label("DSEND")
    a.emit(("acall", "DOFF"))
    mov_dptr(a, TX_PKT)
    a.emit(0x74, 0x01, 0xF0, 0xA3, 0x74, 0x87, 0xF0, 0xA3, 0x74, 26, 0xF0, 0x7C, (0x87 + 1 + 26) & 0xFF, 0x7F, 0x00)
    a.label("DCPY")
    a.emit(0xEF, ("acall", "PBP"), 0xE0, 0xFD, 0x2C, 0xFC, 0xED)   # PB[r7], in order for the latch; r4 adds them up
    mov_dptr(a, TX_DATA)
    a.emit(0xF0, 0x0F, 0xBF, 27, ("rel", "DCPY"))
    a.emit(0xEC, 0x70, ("rel", "DRET"))                     # bad checksum: leave it off, so the next one is sent
    mov_dptr(a, TX_EN)
    a.emit(0xE0, 0x44, 0x04, 0xF0)
    a.label("DRET")
    a.emit(0x22)


def emit_edid(a):
    """Called instead of the factory EDID build. Before it, keeps the monitor's HDR static metadata block (CTA-861
    extended tag 6, up to 8 bytes); after it, puts the block back in front of the detailed timings if the last bytes
    of the padding are free, and fixes the checksum. Leaves r1-r3 (the build's argument) alone; uses a, b, r0, r4-r7."""
    a.label("EDID")
    mov_dptr(a, H_ELEN)
    a.emit(0xE4, 0xF0, ("acall", "CHK"), 0x40, ("rel", "BUILD"), 0x7F, 0x04)    # r6 = d (timings), r7 = first block
    a.label("SCAN")
    a.emit(0xEF, 0xC3, 0x9E, 0x50, ("rel", "BUILD"))        # past the data blocks: none
    a.emit(0xEF, ("acall", "CTAP"), 0xE0, 0xFD, 0x54, 0x1F, 0xFC)   # r5 = block header, r4 = its length
    a.emit(0xED, 0x54, 0xE0, 0xB4, 0xE0, ("rel", "NEXTB"))  # tag 7: extended
    a.emit(0xA3, 0xE0, 0xB4, 0x06, ("rel", "NEXTB"))        # extended tag 6: HDR static metadata
    a.emit(0xEC, 0xC3, 0x94, 0x08, 0x50, ("rel", "NEXTB"))  # more than 8 bytes in all: leave it
    a.emit(0x0C, 0xEC)
    mov_dptr(a, H_ELEN)
    a.emit(0xF0, 0x78, 0x00)                                # n = length + 1; r0 = j
    a.label("SAVE")
    a.emit(0xEF, 0x28, ("acall", "CTAP"), 0xE0, 0xF5, 0xF0, 0xE8, ("acall", "BLKP"), 0xE5, 0xF0, 0xF0)
    a.emit(0x08, 0xE8, 0x6C, 0x70, ("rel", "SAVE"), 0x80, ("rel", "BUILD"))
    a.label("NEXTB")
    a.emit(0xEF, 0x2C, 0x04, 0xFF, 0x80, ("rel", "SCAN"))   # r7 += length + 1
    a.label("BUILD")
    a.emit(0x12, EDID_BUILD >> 8, EDID_BUILD & 0xFF)
    mov_dptr(a, H_ELEN)
    a.emit(0xE0, 0xFC, 0x60, ("rel", "EOUT"), ("acall", "CHK"), 0x40, ("rel", "EOUT"))   # r4 = n
    a.emit(0x74, 127, 0xC3, 0x9C, 0xF8, 0xC3, 0x9E, 0x40, ("rel", "EOUT"), 0xE8, 0xFF)   # r0 = r7 = 127 - n, >= d
    a.label("ZERO")
    a.emit(0xEF, ("acall", "CTAP"), 0xE0, 0x70, ("rel", "EOUT"), 0x0F, 0xBF, 127, ("rel", "ZERO"))   # last n are free
    a.label("SHIFT")
    a.emit(0xE8, 0x6E, 0x60, ("rel", "COPY"), 0x18, 0xE8, ("acall", "CTAP"), 0xE0, 0xF5, 0xF0)   # move d .. 126 - n
    a.emit(0xE8, 0x2C, ("acall", "CTAP"), 0xE5, 0xF0, 0xF0, 0x80, ("rel", "SHIFT"))             # up by n
    a.label("COPY")
    a.emit(0x7D, 0x00, 0x78, 0x00)                          # r5 = sum of the block, r0 = j
    a.label("PUT")
    a.emit(0xE8, ("acall", "BLKP"), 0xE0, 0xF5, 0xF0, 0x2D, 0xFD, 0xE8, 0x2E, ("acall", "CTAP"), 0xE5, 0xF0, 0xF0)
    a.emit(0x08, 0xE8, 0x6C, 0x70, ("rel", "PUT"))
    mov_dptr(a, CTA + 2)
    a.emit(0xE0, 0x2C, 0xF0, 0xED, 0x2C, 0xF5, 0xF0)        # d += n; b = what was added
    mov_dptr(a, CTA + 127)
    a.emit(0xE0, 0xC3, 0x95, 0xF0, 0xF0)                    # checksum -= b
    a.label("EOUT")
    a.emit(0x22)
    a.label("CHK")                                          # C = 0 and r6 = d (4..127) if the block is CTA-861
    mov_dptr(a, CTA)
    a.emit(0xE0, 0xB4, 0x02, ("rel", "BAD"), 0xA3, 0xA3, 0xE0, 0xFE, 0x20, 0xE7, ("rel", "BAD"), 0xC3, 0x94, 0x04, 0x22)
    a.label("BAD")
    a.emit(0xD3, 0x22)


def emit_pointers(a):
    """Subroutines for the two above: dptr = byte a of the received DRM InfoFrame, of the CTA-861 block or of the saved
    HDR block. None of them crosses a 256-byte page."""
    a.label("PBP")
    mov_dptr(a, DRM_PB)
    a.emit(0x80, ("rel", "ADDP"))
    a.label("CTAP")
    mov_dptr(a, CTA)
    a.emit(0x80, ("rel", "ADDP"))
    a.label("BLKP")
    mov_dptr(a, H_EBLK)
    a.label("ADDP")
    a.emit(0x25, 0x82, 0xF5, 0x82, 0x22)


def emit_dly(a):
    """About 10 ms: 50 x 200 us. Uses r2, r7. Called by the routine's mode setup (moved here for room)."""
    a.label("DLY")
    a.emit(0x7A, 50)
    a.label("DL1")
    a.emit(0x7F, 200, 0x12, DELAY >> 8, DELAY & 0xFF, 0xDA, ("rel", "DL1"))
    a.emit(0x22)


def extras(org, hdr=False):
    a = Asm(org)
    emit_range(a, "OTHER" if hdr else "REND")
    emit_dly(a)
    if hdr:
        a.label("OTHER")
        a.emit(0xB4, 0x10, ("rel", "DEND"))                 # 16 passes after the range step
        emit_drm(a)
        emit_edid(a)
        emit_pointers(a)
    return a.assemble()


def job_test(hold):
    """The 9 bytes at JOB_SITE: mov r7,#4; lcall HOLD; then the high byte as before."""
    return bytes([0x7F, 4, 0x12, hold >> 8, hold & 0xFF, 0xE5, JOB_TICKS, 0x94, 0])


def routine(org, extra=EXTRA_ORG):
    a = Asm(org)
    a.emit(0x12, extra >> 8, extra & 0xFF)                  # v7 steps first, in every mode
    emit_mode(a, extras(extra)[1]["DLY"])
    emit_genlock(a)
    emit_hold(a)
    emit_watchdog(a)
    return a.assemble()


# The factory start-up code clears IRAM and then runs a table of start values for the RAM: entries of
# [type << 6 | count (bit 5: count has a second byte)] [address] [values], and a 0 at the end. More than half of the
# entries only hold zeros. shrink() drops those and clears the same XDATA addresses with a short loop instead.
INIT, INIT_END, STARTUP, LOADER = 0x291A, 0x2E8A, 0xA781, 0xA7C8
STARTUP_CODE = bytes.fromhex("787fe4f6d8fd75814b02a7c8")   # clear IRAM 7f-01, set SP, ljmp LOADER
LOADER_CODE = bytes.fromhex("90291ae47e019360bc")


def init_entries(table):
    """Splits a start-up table (without its closing 0) into (raw bytes, type, address, values)."""
    out, i = [], 0
    while i < len(table):
        start, b = i, table[i]
        kind, count, addr = b >> 6, b & 0x3F, None
        i += 1
        if kind != 3:                                       # 3: bits, one byte each, bit 7 is the value
            if b & 0x20:
                count = (b & 0x1F) << 8 | table[i]
                i += 1
            size = 2 if kind == 1 else 1                    # 1: XDATA, 0: IRAM
            addr = int.from_bytes(table[i:i + size], "big")
            i += size
        if not count or kind == 2 or i + count > len(table):
            sys.exit("Unexpected entry in the start-up table")
        out.append((bytes(table[start:i + count]), kind, addr, bytes(table[i:i + count])))
        i += count
    return out


def shrink_table(table):
    """Returns the table without the entries that only hold zeros, and the XDATA ranges (start, length) to clear."""
    keep, cover, zero, iram = bytearray(), set(), set(), set()
    for raw, kind, addr, values in init_entries(table):
        if kind == 1:
            span = set(range(addr, addr + len(values)))
            if cover & span:
                sys.exit("The start-up table sets an address twice")
            cover |= span
            if not any(values):
                zero |= span
                continue
        else:                                               # IRAM bits as byte * 8 + bit; 1-7f are already cleared
            bits = ({0x100 | v & 0x7F for v in values} if kind == 3
                    else {(addr + i) * 8 + b for i in range(len(values)) for b in range(8)})
            clear = not any(v & 0x80 for v in values) if kind == 3 else not any(values)
            if clear and not bits & iram and 8 <= min(bits) and max(bits) < 0x400:
                continue
            iram |= bits
        keep += raw
    ranges = []
    for addr in sorted(zero):                               # addresses set by a kept entry may be cleared before it
        if ranges and len(ranges[-1]) < 255 and all(x in cover for x in range(ranges[-1][-1], addr)):
            new = range(ranges[-1][0], addr + 1)
            if len(new) <= 255:
                ranges[-1] = new
                continue
        ranges.append(range(addr, addr + 1))
    return bytes(keep), [(r[0], len(r)) for r in ranges]


def clear_loop(org, ranges):
    a = Asm(org)
    a.emit(0x90, ("hi", "TAB"), ("lo", "TAB"))              # mov dptr,#TAB
    a.label("NEXT")
    a.emit(0xE4, 0x93, 0x60, ("rel", "END"), 0xFF, 0xA3)    # r7 = length, 0: done
    a.emit(0xE4, 0x93, 0xFA, 0xA3, 0xE4, 0x93, 0xF8, 0xA3)  # r2:r0 = address
    a.emit(0xC0, 0x82, 0xC0, 0x83, 0x88, 0x82, 0x8A, 0x83, 0xE4)   # push dptr; mov dpl,r0; mov dph,r2; clr a
    a.label("CLR")
    a.emit(0xF0, 0xA3, 0xDF, ("rel", "CLR"))                # movx @dptr,a; inc dptr; djnz r7,CLR
    a.emit(0xD0, 0x83, 0xD0, 0x82, 0x80, ("rel", "NEXT"))
    a.label("END")
    a.emit(0x02, LOADER >> 8, LOADER & 0xFF)
    a.label("TAB")
    for start, length in ranges:
        a.emit(length, start >> 8, start & 0xFF)
    a.emit(0)
    return a.assemble()[0]


def shrink(fw):
    """Makes room inside the code. Returns the free range (ROM addresses), filled with ff."""
    rom = memoryview(fw)[HDR:]
    if (rom[0:3] != b"\x02" + STARTUP.to_bytes(2, "big") or rom[STARTUP:STARTUP + len(STARTUP_CODE)] != STARTUP_CODE
            or rom[LOADER:LOADER + len(LOADER_CODE)] != LOADER_CODE or rom[INIT_END - 1] != 0):
        sys.exit("The start-up code is not the expected one")
    table, ranges = shrink_table(bytes(rom[INIT:INIT_END - 1]))
    loop = INIT + len(table) + 1
    new = table + b"\0" + clear_loop(loop, ranges)
    rom[INIT:INIT_END] = new.ljust(INIT_END - INIT, b"\xff")
    rom[STARTUP + 10:STARTUP + 12] = loop.to_bytes(2, "big")
    return INIT + len(new), INIT_END


def build(image, hdr=False):
    ok, text = check(image)
    if not ok:
        sys.exit(f"Input image is not valid: {text}")
    fw = bytearray(image)
    expected = {CALL_SITE: bytes([0x12, NEXT >> 8, NEXT & 0xFF, 0x80]), WD_SITE: bytes.fromhex("90f620e030e0"),
                WD_SKIP: bytes.fromhex("907f02"), TIMING: OLD_TIMING, JOB_SITE: JOB_TEST}
    if hdr:
        expected[EDID_CALL] = bytes([0x12, EDID_BUILD >> 8, EDID_BUILD & 0xFF])
    if int.from_bytes(fw[2:4], "big") != CODE_LEN or any(fw[HDR + a:HDR + a + len(v)] != v for a, v in expected.items()):
        sys.exit("This is not the firmware build the patch was made for (or it is already patched)")
    code, labels = routine(CODE_LEN, EXTRA_ORG)
    length = CODE_LEN + len(code)
    if length > MAX_LEN or any(b != 0xFF for b in fw[HDR + CODE_LEN + 4:HDR + length + 4]):
        sys.exit("No room for the routine")
    fw[HDR + CODE_LEN:HDR + length] = code
    fw[HDR + CALL_SITE + 1:HDR + CALL_SITE + 3] = CODE_LEN.to_bytes(2, "big")
    fw[HDR + WD_SITE:HDR + WD_SITE + 3] = b"\x02" + labels["WD"].to_bytes(2, "big")
    fw[HDR + JOB_SITE:HDR + JOB_SITE + 9] = job_test(labels["HOLD"])
    fw[HDR + TIMING:HDR + TIMING + 21] = NEW_TIMING
    free = shrink(fw)                                       # moves the timing record, so after it
    extra, xlabels = extras(EXTRA_ORG, hdr)
    if not free[0] <= EXTRA_ORG <= free[1] - len(extra):
        sys.exit("No room for the v7 additions")
    fw[HDR + EXTRA_ORG:HDR + EXTRA_ORG + len(extra)] = extra
    if hdr:
        fw[HDR + EDID_CALL + 1:HDR + EDID_CALL + 3] = xlabels["EDID"].to_bytes(2, "big")
    free = (EXTRA_ORG + len(extra), free[1])
    print(f"Free for more code: {free[1] - free[0]} bytes at ROM {free[0]:#06x}")
    fw[2:4] = length.to_bytes(2, "big")
    header = sum(b for i, b in enumerate(fw[:HDR]) if i >= 2 and not 0x0C <= i <= 0x0F) & 0xFFFF
    end = HDR + length
    fw[end:end + 4] = header.to_bytes(2, "big") + (sum(fw[HDR:end]) & 0xFFFF).to_bytes(2, "big")
    return bytes(fw)


CODES = {1: "big error, ignored once", 2: "big error, corrected", 3: "no input frame"}


def card_regs():
    from ms2131 import Card, find_cards, hidraw_devices, open_firmware
    if any(open_firmware(name, path) for name, path in find_cards(hidraw_devices(), allow_2130=True)):
        sys.exit("This card runs open-ms2130, which has its own 1440p code (open-ms2130-ctl status shows it).\n"
                 "log and target only work with the factory firmware patched by this script.")
    card = Card()

    def rd(addr):
        card.send(0xB5, addr >> 8, addr & 0xFF)
        return card.recv()[3]

    def wr(addr, value):
        card.send(0xB6, addr >> 8, addr & 0xFF, value)
    return rd, wr


def show_log():
    rd, _ = card_regs()
    st = [rd(G + i) for i in range(16)]
    if st[0] not in (STATE_MARK, 0xA7):                     # a7: up to v6, the frame count was at G+6
        sys.exit("No genlock state: real 1440p has not run since the card was plugged in")
    counts = st[11:14]
    at = 8 if st[0] == STATE_MARK else 6
    fps = 120e6 / ((HT50 if st[0] == STATE_MARK and rd(S_GAIN) == GAIN_BIG50 else HT) * VT)   # 24.985 or 29.989
    lines_per_pass = VT / (2 * st[4]) if st[4] else None
    print(f"Output frames: {st[at] | st[at + 1] << 8}. Passes per input frame: {st[4]}. Target: {st[5]}/256. {fps:.0f} fps.")
    print(", ".join(f"{CODES[c]}: {n if n < 255 else '255 or more'}" for c, n in zip((1, 2, 3), counts)))
    n = min(sum(counts), 48)
    first = (st[10] - (LOG & 0xFF)) // 4 if sum(counts) > 48 else 0
    for k in range(n):
        e = LOG + 4 * ((first + k) % 48)
        frame, err, code = rd(e) | rd(e + 1) << 8, rd(e + 2), rd(e + 3)
        err = err - 256 if err > 127 else err
        late = f"{err:+4} passes" if code != 3 else ""
        if late and lines_per_pass is not None:
            late += f" ({'late' if err > 0 else 'early'} ~{abs(err) * lines_per_pass:.0f} lines)"
        print(f"  frame {frame:6} ({frame / fps:7.1f} s)  {CODES.get(code, code):24} {late}")


def set_target(value):
    rd, wr = card_regs()
    if rd(G) not in (STATE_MARK, 0xA7) or rd(0xF586) != 0x1F:
        sys.exit("Start a 1440p capture first")
    wr(S_TGT, value)
    print(f"Target {rd(S_TGT)}/256 until the next capture starts")


def main():
    if sys.argv[1:] == ["log"]:
        return show_log()
    if sys.argv[1:2] == ["target"] and len(sys.argv) == 3 and sys.argv[2].isdigit() and int(sys.argv[2]) < 256:
        return set_target(int(sys.argv[2]))
    args = [x for x in sys.argv[1:] if x != "--hdr"]
    if len(args) != 2 or len(sys.argv) > 4:
        sys.exit(__doc__)
    with open(args[0], "rb") as f:
        fw = build(f.read(), "--hdr" in sys.argv[1:])
    with open(args[1], "xb") as f:
        f.write(fw)
    print(f"Wrote {args[1]}: {check(fw)[1]}")


if __name__ == "__main__":
    main()
