"""Runs the real-1440p routine in a small 8051 emulator (no hardware and no vendor firmware needed)."""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import patch_1440p as p  # noqa: E402

ORG = p.CODE_LEN
CODE, LABELS = p.routine(ORG)
EXTRA, XLABELS = p.extras(p.EXTRA_ORG)
HEXTRA, HLABELS = p.extras(p.EXTRA_ORG, hdr=True)
MODE = {p.IN_SIZE: (0x0A, 0, 0x05, 0xA0), p.OUT_SIZE: (0x0A, 0, 0x05, 0xA0), 0xF007: (3,), 0xD121: (3, 1, 0x4A, 0xF4),
        0xF586: (0x0F,), 0xF594: (0, 0, 0x10, 0xC0, 3, 0xC0, 3), 0xF601: (0x4B,), 0xF606: (0x80, 7), 0xF660: (0x80, 7, 0x38, 4)}


class Cpu:
    def __init__(self, fmt=2, hdr=False):
        self.code = bytearray(0x10000)
        self.code[ORG:ORG + len(CODE)] = CODE
        self.code[p.JOB_SITE:p.JOB_SITE + 9] = p.job_test(LABELS["HOLD"])
        self.extra = HEXTRA if hdr else EXTRA
        self.code[p.EXTRA_ORG:p.EXTRA_ORG + len(self.extra)] = self.extra
        self.stubs = {}                # firmware functions the routine calls: address -> python function
        self.x, self.writes, self.cleared = {0xEF80: 0, 0xEF81: 0, 0xEF82: 0x0B, 0xEF83: 0}, [], set()
        for base, vals in MODE.items():
            for i, v in enumerate(vals):
                self.x[base + i] = v
        self.ram = bytearray(256)      # IRAM incl. r0-r7 at 0-7; SFRs: 0x81 SP, 0x82 DPL, 0x83 DPH, 0xE0 A, 0xF0 B
        self.sfr = {0x81: 0x50, 0x82: 0, 0x83: 0, 0xE0: 0, 0xF0: 0}
        self.ram[0x30] = fmt
        self.c, self.delays = 0, 0

    # --- helpers
    a = property(lambda s: s.sfr[0xE0], lambda s, v: s.sfr.__setitem__(0xE0, v & 255))

    def movx_read(self, addr):
        """0xE000-0xEFFF are 32-bit words: reading the first byte latches the other three (as the factory HID read
        does). Bytes 1-3 read without it return the value from the last latch."""
        if 0xE000 <= addr < 0xF000:
            if addr & 3 == 0:
                self.latch = {addr + i: self.x.get(addr + i, 0) for i in (1, 2, 3)}
                return self.x.get(addr, 0)
            return getattr(self, "latch", {}).get(addr, 0)
        return self.x.get(addr, 0)

    def movx_write(self, addr, v):
        self.x[addr] = v
        if addr != p.S_TICK:                                 # the v7 pass counter changes every pass
            self.writes.append((addr, v))
        if addr == 0xEF8B:                                  # a 32-bit word: clears the flags with its last byte
            mask = [self.x.get(0xEF88 + i, 0) for i in range(4)]
            self.cleared.add(bytes(mask))
            for i, m in enumerate(mask):
                self.x[0xEF80 + i] &= ~m & 255

    def input_frame(self):
        """What the card does once per input frame: the packet flags, and a counter that stops at ffff."""
        n = min((self.x.get(0xE346, 0) | self.x.get(0xE347, 0) << 8) + 1, 0xFFFF)
        self.x[0xE346], self.x[0xE347] = n & 255, n >> 8
        self.x[0xEF82] |= 0x0F

    def get(self, d):
        return self.ram[d] if d < 0x80 else self.sfr[d]

    def put(self, d, v):
        if d < 0x80:
            if d > 7:
                raise AssertionError(f"write to IRAM {d:#x}")
            self.ram[d] = v & 255
        else:
            self.sfr[d] = v & 255

    def dptr(self):
        return self.sfr[0x83] << 8 | self.sfr[0x82]

    def bit(self, b):
        if 0xE0 <= b <= 0xE7:
            return self.a >> (b - 0xE0) & 1
        raise AssertionError(f"bit {b:#x}")

    def add(self, v, carry=0):
        t = self.a + v + carry
        self.c, self.a = int(t > 255), t

    def subb(self, v):
        t = self.a - v - self.c
        self.c, self.a = int(t < 0), t

    def call(self, pc):
        """Run a subroutine of the routine: a small stub calls it and then leaves."""
        stub = ORG + len(CODE)
        self.code[stub:stub + 6] = bytes([0x12, pc >> 8, pc & 255, 0x02, p.NEXT >> 8, p.NEXT & 255])
        return self.run(stub, extra=6)

    def run(self, pc=ORG, limit=20000, extra=0):
        """Run until the routine leaves to firmware code; returns that address."""
        sp0, stack = self.sfr[0x81], []
        for _ in range(limit):
            if (not ORG <= pc < ORG + len(CODE) + extra and not p.EXTRA_ORG <= pc < p.EXTRA_ORG + len(self.extra)
                    and not p.JOB_SITE <= pc < p.JOB_SITE + 9):
                if pc in self.stubs:
                    self.stubs[pc](self)
                    pc = stack.pop()
                    continue
                if pc == p.DELAY:
                    self.delays += 1
                    pc = stack.pop()
                    continue
                assert not stack and self.sfr[0x81] == sp0, "unbalanced stack"
                return pc
            op, b1, b2 = self.code[pc], self.code[pc + 1], self.code[pc + 2]
            rel = lambda b: b - 256 if b > 127 else b   # noqa: E731
            r, n = op & 7, pc + 1
            if op & 0x1F == 0x11: stack.append(pc + 2); n = (pc + 2) & 0xF800 | (op >> 5) << 8 | b1
            elif op & 0x1F == 0x01: n = (pc + 2) & 0xF800 | (op >> 5) << 8 | b1
            elif op == 0x02: n = b1 << 8 | b2
            elif op == 0x12: stack.append(pc + 3); n = b1 << 8 | b2
            elif op == 0x22: n = stack.pop()
            elif op == 0x90: self.sfr[0x83], self.sfr[0x82] = b1, b2; n = pc + 3
            elif op == 0xE0: self.a = self.movx_read(self.dptr())
            elif op == 0xF0: self.movx_write(self.dptr(), self.a)
            elif op == 0x93: self.a = self.code[(self.a + self.dptr()) & 0xFFFF]
            elif op == 0xA3: d = self.dptr() + 1; self.sfr[0x83], self.sfr[0x82] = d >> 8 & 255, d & 255
            elif op == 0x74: self.a = b1; n = pc + 2
            elif op == 0x54: self.a &= b1; n = pc + 2
            elif op == 0x44: self.a |= b1; n = pc + 2
            elif op == 0x64: self.a ^= b1; n = pc + 2
            elif op == 0x24: self.add(b1); n = pc + 2
            elif op == 0x25: self.add(self.get(b1)); n = pc + 2
            elif op == 0x63: self.put(b1, self.get(b1) ^ b2); n = pc + 3
            elif op == 0x34: self.add(b1, self.c); n = pc + 2
            elif op == 0x94: self.subb(b1); n = pc + 2
            elif op == 0xE4: self.a = 0
            elif op == 0xF4: self.a = ~self.a
            elif op == 0x04: self.a += 1
            elif op == 0x14: self.a -= 1
            elif op == 0x15: self.put(b1, self.get(b1) - 1 & 255); n = pc + 2
            elif op == 0xC3: self.c = 0
            elif op == 0xD3: self.c = 1
            elif op == 0x13: self.c, self.a = self.a & 1, self.a >> 1 | self.c << 7
            elif op == 0x23: self.a = self.a << 1 | self.a >> 7
            elif op == 0x03: self.a = self.a >> 1 | (self.a & 1) << 7
            elif op == 0xA4: t = self.a * self.sfr[0xF0]; self.a, self.sfr[0xF0], self.c = t, t >> 8, 0
            elif op == 0xE5: self.a = self.get(b1); n = pc + 2
            elif op == 0xF5: self.put(b1, self.a); n = pc + 2
            elif op == 0x75: self.put(b1, b2); n = pc + 3
            elif op == 0xC0: self.sfr[0x81] += 1; self.ram[self.sfr[0x81]] = self.get(b1); n = pc + 2
            elif op == 0xD0: self.put(b1, self.ram[self.sfr[0x81]]); self.sfr[0x81] -= 1; n = pc + 2
            elif op == 0x60: n = pc + 2 + (rel(b1) if self.a == 0 else 0)
            elif op == 0x70: n = pc + 2 + (rel(b1) if self.a else 0)
            elif op == 0x40: n = pc + 2 + (rel(b1) if self.c else 0)
            elif op == 0x50: n = pc + 2 + (0 if self.c else rel(b1))
            elif op == 0x80: n = pc + 2 + rel(b1)
            elif op == 0x20: n = pc + 3 + (rel(b2) if self.bit(b1) else 0)
            elif op == 0x30: n = pc + 3 + (0 if self.bit(b1) else rel(b2))
            elif op == 0xB4: n = pc + 3 + (rel(b2) if self.a != b1 else 0); self.c = int(self.a < b1)
            elif op & 0xF8 == 0xB8: n = pc + 3 + (rel(b2) if self.ram[r] != b1 else 0); self.c = int(self.ram[r] < b1)
            elif op & 0xF8 == 0xD8: self.ram[r] = self.ram[r] - 1 & 255; n = pc + 2 + (rel(b1) if self.ram[r] else 0)
            elif op & 0xF8 == 0x08: self.ram[r] = self.ram[r] + 1 & 255
            elif op & 0xF8 == 0x18: self.ram[r] = self.ram[r] - 1 & 255
            elif op & 0xF8 == 0x28: self.add(self.ram[r])
            elif op & 0xF8 == 0x38: self.add(self.ram[r], self.c)
            elif op == 0x95: self.subb(self.get(b1)); n = pc + 2
            elif op & 0xF8 == 0x98: self.subb(self.ram[r])
            elif op & 0xF8 == 0x68: self.a ^= self.ram[r]
            elif op & 0xF8 == 0x78: self.ram[r] = b1; n = pc + 2
            elif op & 0xF8 == 0x88: self.put(b1, self.ram[r]); n = pc + 2
            elif op & 0xF8 == 0xA8: self.ram[r] = self.get(b1); n = pc + 2
            elif op & 0xF8 == 0xE8: self.a = self.ram[r]
            elif op & 0xF8 == 0xF8: self.ram[r] = self.a
            else: raise AssertionError(f"opcode {op:#04x} at {pc:#x}")
            pc = n
        raise AssertionError("routine does not finish")


class RoutineTest(unittest.TestCase):
    def step(self, cpu):
        cpu.writes.clear()
        self.assertEqual(cpu.run(), p.NEXT)
        return cpu.writes

    def test_nothing_happens_outside_the_mode(self):
        cases = {"boot": Cpu(), "mjpeg": Cpu(fmt=1), "1080p input": Cpu(), "1080p output": Cpu(), "stopped": Cpu()}
        cases["boot"].x.clear()
        for name, base in (("1080p input", p.IN_SIZE), ("1080p output", p.OUT_SIZE)):
            for i, v in enumerate((7, 0x80, 4, 0x38)):
                cases[name].x[base + i] = v
        cases["stopped"].x[0xF007] = 0
        for name, cpu in cases.items():
            with self.subTest(name):
                self.assertEqual(self.step(cpu), [])

    def test_enter_and_leave(self):
        cpu = Cpu()
        writes = self.step(cpu)
        self.assertEqual(writes[:3], [(0xD122, 1), (0xD123, 0x45), (0xD124, 0xF3)])
        self.assertEqual(writes[3:6], [(0xF622, p.HT & 0xFF), (0xF623, p.HT >> 8), (p.S_GAIN, p.GAIN_BIG)])
        self.assertEqual(writes[6:], [(reg + i, v) for reg, vals in p.TABLE for i, v in enumerate(vals)])
        self.assertEqual(cpu.delays, 100)
        self.assertTrue(all(a in range(p.G, p.G + 16) for a, _ in self.step(cpu)), "configured: only genlock state changes")
        cpu.x[0xF607] = 0x07                                  # the firmware set the stream up again
        writes = self.step(cpu)
        self.assertEqual(writes[0], (0xF622, p.HT & 0xFF), "applied again without touching the memory clock")
        cpu.ram[0x30] = 1                                     # now MJPEG: factory values once, then nothing
        self.assertEqual(self.step(cpu), [(reg + i, v) for reg, vals in p.RESTORE for i, v in enumerate(vals)])
        for reg in (0xF586, 0xF596, 0xF597, 0xF598, 0xF599, 0xF59A, 0xF601):
            self.assertEqual(cpu.x[reg], Cpu().x[reg], hex(reg))
        self.assertEqual(self.step(cpu), [])

    def test_unexpected_clock_divider_changes_nothing(self):
        cpu = Cpu()
        cpu.x[0xD121] = 5
        self.assertEqual(self.step(cpu), [])

    def test_watchdog(self):
        cpu = Cpu()
        self.assertEqual((cpu.run(LABELS["WD"]), cpu.dptr()), (p.WD_CONT, 0xF620))
        cpu.x[0xF586] = 0x1F
        self.assertEqual(cpu.run(LABELS["WD"]), p.WD_SKIP)

    def loop(self, period, rate, start, frames, latched=False, stall=(), stall_before=1, slip={}, no_input_from=None,
             target=None, count=0, lost=lambda n: False, job=0, job_start=0):
        """Closed loop with a simulated card. Time is counted in main-loop passes.

        period: passes per input frame. latched: a new frame length takes effect at the next frame start (otherwise at
        once, as long as the line counter has not passed it). stall: output frames in which the main loop stops for 45
        passes (6.5 ms, one HID command), starting stall_before passes before the frame ends. The passes are the clock,
        so it stops too: a reading goes wrong only if the stall falls between an input frame and an output frame start.
        count: start value of the input frame counter. lost: input frames (by number) whose flag the routine never sees.
        job: length in passes of the factory job that runs every 4 timer ticks (20.14 ms), stops the loop and then clears
        all packet flags; about 8 on a card. job_start: ticks already counted at the start.
        slip: {output frame: passes by which the next one starts late, because the host fetched the picture late}.
        Returns the distance from the target (in input frames) at every output frame start."""
        cpu = Cpu()
        ticks = round(24e6 / rate)                            # input frame period, 24 MHz ticks
        for i in range(4):
            cpu.x[0xE160 + i] = ticks >> 8 * i & 255
        self.step(cpu)
        ht = p.HT50 if 45.8 < rate < 52.3 else p.HT
        self.assertEqual(cpu.x[0xF622] | cpu.x[0xF623] << 8, ht, "line length")
        if target is not None:
            cpu.x[p.S_TGT] = target
        cpu.x[0xE346], cpu.x[0xE347] = count & 255, count >> 8
        line = ht / 120e6 * rate * period                     # passes per output line
        target = cpu.x[p.S_TGT] / 256
        t, next_in, last_in, frame_start, off, frozen = 0, period, None, period * (1 + start), [], 0
        self.starts, late_ok, n_in, in_job = 0, False, 0, False
        vt_now = vt_next = p.VT
        cpu.x[0xF620] = 1
        tick = 5.035e-3 * rate * period                       # passes per timer tick
        next_tick, self.jobs = tick * (1 - job_start % 1), []
        cpu.ram[0x2D] = int(job_start)
        while len(off) < frames:
            t += 1
            while job and t >= next_tick:
                next_tick += tick
                cpu.ram[0x2D] += 1
            if t >= next_in:
                n_in += 1
                if (no_input_from is None or len(off) < no_input_from) and not lost(n_in):
                    cpu.input_frame()
                last_in, next_in = next_in, next_in + period
            if t >= frame_start + vt_now * line:              # frame start
                frame_start += vt_now * line
                self.starts += 1
                if latched:
                    vt_now = vt_next
                cpu.x[0xF620] = 0
                if last_in is not None:
                    off.append(((frame_start - last_in) / period - target + 0.5) % 1 - 0.5)
                frame_start += slip.get(len(off), 0)
            if frozen:
                frozen -= 1
                if not frozen and in_job:                     # the job ends: flags gone, ticks counted again
                    in_job = False
                    for i in range(4):
                        cpu.x[0xEF80 + i] = 0
                    cpu.ram[0x2C] = cpu.ram[0x2D] = 0
                continue
            if job and self.job_due(cpu):
                self.jobs.append((t, len(off), next_in - t))
                frozen, in_job = job, True
                continue
            for reg, v in self.step(cpu):
                self.assertNotIn(reg, (0xF622, 0xF623), "the line length is set at setup only")
                if reg == 0xF625:
                    vt = cpu.x[0xF624] | v << 8
                    since = (t - frame_start) / line
                    # before it has locked, the factory job may fall on a frame start
                    limit = 300 if late_ok else 100 if job and len(off) < 20 else 40
                    self.assertLess(since, limit, "frame length written late in the frame")
                    late_ok = False
                    self.assertTrue(1470 <= vt <= p.LATE_VT, vt)
                    if latched:
                        vt_next = vt
                    else:
                        self.assertGreater(vt, since + 1, "line counter already past the new length")
                        vt_now = vt
            if len(off) in stall and frozen == 0 and 0 < frame_start + vt_now * line - t <= stall_before:
                frozen, stall, late_ok = 45, tuple(x for x in stall if x != len(off)), True
        self.cpu = cpu
        return [abs(x) for x in off]

    def job_due(self, cpu):
        """Runs the changed test at JOB_SITE, as the main loop does before it calls the factory job."""
        self.assertEqual(cpu.run(p.JOB_SITE), p.JOB_SITE + 9)
        return not cpu.c

    def log(self, cpu):
        n = sum(cpu.x.get(p.G + 10 + c, 0) for c in (1, 2, 3))
        return [(cpu.x[p.LOG + 4 * i] | cpu.x[p.LOG + 4 * i + 1] << 8, cpu.x[p.LOG + 4 * i + 3]) for i in range(min(n, 48))]

    def test_genlock(self):
        """From any phase it is in place within half a second and stays there."""
        for period, rate in ((117.2, 59.94), (117.2, 60.0), (100.0, 59.95), (125.0, 60.0)):
            for start in (0.05, 0.5, 0.8):
                for latched in (False, True):
                    with self.subTest(period=period, rate=rate, start=start, latched=latched):
                        off = self.loop(period, rate, start, 60, latched)
                        self.assertLess(max(off[15:]), 0.035, "not locked after half a second")

    def test_genlock_50_hz(self):
        """A 50 Hz source: longer lines, same frame length. Passes per input frame start at the 60 Hz value and move by
        one per frame, so a card with fast passes takes longer to lock."""
        for period, rate, lock in ((140.7, 50.0, 13), (140.7, 49.96, 13), (120.0, 50.0, 13), (150.0, 49.96, 20)):
            for start in (0.05, 0.5, 0.8):
                for latched in (False, True):
                    with self.subTest(period=period, rate=rate, start=start, latched=latched):
                        off = self.loop(period, rate, start, 60, latched)
                        self.assertLess(max(off[lock:]), 0.035, f"not locked after {lock} frames")

    def test_line_length_follows_the_input_rate(self):
        for hz, ht in ((60.0, p.HT), (59.94, p.HT), (52.4, p.HT), (52.2, p.HT50), (50.0, p.HT50), (46.0, p.HT50),
                       (45.7, p.HT), (30.0, p.HT)):
            with self.subTest(hz=hz):
                off = self.loop(117.2 * 60 / hz, hz, 0.5, 3)
                self.assertEqual(self.cpu.x[0xF622] | self.cpu.x[0xF623] << 8, ht)
                self.assertEqual(self.cpu.x[p.S_GAIN], p.GAIN_BIG50 if ht == p.HT50 else p.GAIN_BIG)

    def test_one_stalled_reading_is_ignored(self):
        """A stall between an input frame and the output frame start spoils one reading: logged, no correction."""
        for latched in (False, True):
            with self.subTest(latched=latched):
                off = self.loop(117.2, 59.94, 0.5, 80, latched, stall=(40, 55), stall_before=50, target=128)
                self.assertLess(max(off[20:]), 0.035)
                late = [c for f, c in self.log(self.cpu) if f > 20]
                self.assertEqual(late, [1, 1], "each stall: one reading noted, no correction")

    def test_stalls_do_not_disturb(self):
        """Stalls anywhere in the frame, with the real target: no correction and no tear."""
        for period, rate in ((117.2, 59.94), (140.7, 49.96)):
            for before in (1, 3, 20, 60, 115, 140, 200):
                with self.subTest(rate=rate, before=before):
                    off = self.loop(period, rate, 0.5, 70, stall=(30, 40, 50), stall_before=before)
                    self.assertLess(max(off[20:]), 0.035)
                    self.assertEqual([c for f, c in self.log(self.cpu) if f > 20 and c == 2], [])

    def test_slip_recovers(self):
        """After a 3.7 ms slip it is back in place within 10 output frames."""
        for rate, start in ((59.94, 0.45), (60.0, 0.7), (59.95, 0.2), (50.0, 0.45), (49.96, 0.7)):
            for latched in (False, True):
                with self.subTest(rate=rate, start=start, latched=latched):
                    off = self.loop(117.2 * 60 / round(rate), rate, start, 70, latched, slip={40: 26})
                    self.assertLess(max(off[20:40]), 0.035)
                    self.assertGreater(max(off[40:43]), 0.1, "the slip did not happen")
                    self.assertLess(max(off[50:]), 0.035, "not back within 10 frames")

    def test_late_slip_costs_one_frame(self):
        """Fixed at the first late reading, by a shorter (7) or a longer frame, and exactly enough: no second correction."""
        for period, rate, slip in ((117.2, 59.95, 7), (117.2, 59.95, 12), (117.2, 59.95, 34), (140.7, 50.0, 12)):
            for latched in (False, True):
                with self.subTest(rate=rate, slip=slip, latched=latched):
                    off = self.loop(period, rate, 0.5, 55, latched, slip={40: slip})
                    self.assertGreater(off[40], 0.035, "the slip did not happen")
                    self.assertLess(max(off[20:40] + off[41 + latched:]), 0.035)
                    self.assertEqual([c for f, c in self.log(self.cpu) if f > 20], [2])

    def test_full_frame_counter(self):
        """The counter stops after 18 minutes at 60 Hz. The genlock must not depend on it."""
        for count, when in ((0xFFFF - 60, "stops while locked"), (0xFFFF, "stopped before the capture")):
            with self.subTest(when):
                off = self.loop(117.2, 59.94, 0.6, 70, count=count)
                self.assertLess(max(off[15:]), 0.035)
                self.assertEqual([c for f, c in self.log(self.cpu) if f > 15], [])

    def test_factory_job_does_not_disturb(self):
        """The factory job stops the loop for about 8 passes every 20.14 ms and clears the packet flags. At 50 Hz it
        moves through the frame by one pass a frame, which made the genlock correct errors that were not there. Now it
        waits for the quiet part of the frame, so once locked nothing is logged at all."""
        for period, rate, job, job_start in ((126, 60.0, 8, 0), (126, 59.94, 12, 2.5), (108, 60.0, 8, 1.2),
                                             (151.2, 49.964, 8, 0), (151.2, 50.0, 12, 2.5)):
            with self.subTest(rate=rate, period=period, job=job):
                off = self.loop(period, rate, 0.5, 190 if rate < 55 else 100, job=job, job_start=job_start)
                self.assertLess(max(off[20:]), 0.035)
                self.assertEqual([e for e in self.log(self.cpu) if e[0] > 20], [])
                self.assertGreater(min(j[2] for j in self.jobs if j[1] > 20), job, "the job runs into an input frame")
                ms = [(b[0] - a[0]) / period / rate * 1000 for a, b in zip(self.jobs, self.jobs[1:])]
                self.assertLess(max(ms), 41, "the job waits too long")
                self.assertLess(sum(ms) / len(ms), 26, "the job runs too rarely")

    def test_when_the_job_is_due(self):
        """Outside 1440p, and without input frames, exactly the factory rule: 4 ticks or more."""
        def due(cpu, ticks, cnt):
            cpu.x[p.S_CNT], cpu.ram[0x2C], cpu.ram[0x2D] = cnt, ticks >> 8, ticks & 255
            return self.job_due(cpu)

        ticks = (*range(10), 255, 256, 258, 300)
        other, cpu = Cpu(), Cpu()
        self.step(cpu)
        self.assertEqual((other.x[0xF586], cpu.x[0xF586]), (0x0F, 0x1F))
        for cnt in (0, 12, 50, 117, 255):
            self.assertEqual([t for t in ticks if due(other, t, cnt)], [t for t in ticks if t >= 4], "not in 1440p mode")
        for cnt in range(256):
            first = 4 if p.JOB_FROM <= cnt < p.JOB_TO or cnt == 255 else 8
            self.assertEqual([t for t in ticks if due(cpu, t, cnt)], [t for t in ticks if t >= first], cnt)

    def test_lost_flags(self):
        """Input frames whose flag never shows up: a source may send only every second one."""
        for name, lost in (("every 30th", lambda n: n % 30 == 0), ("every 7th", lambda n: n % 7 == 0),
                           ("every second", lambda n: n % 2 == 0)):
            for start in (0.1, 0.6):
                with self.subTest(name, start=start):
                    off = self.loop(117.2, 59.94, start, 120, lost=lost)
                    self.assertLess(max(off[15:]), 0.035)
                    self.assertEqual([c for f, c in self.log(self.cpu) if f > 15], [])

    def test_only_its_own_flag_is_cleared(self):
        self.loop(117.2, 59.94, 0.6, 20)
        self.assertEqual(self.cpu.cleared, {bytes([0, 0, 4, 0])})
        self.assertEqual(self.cpu.x[0xEF82] & 0x0B, 0x0B)

    def test_log_counters_stop_at_255(self):
        cpu = Cpu()
        self.step(cpu)
        cpu.x[p.G + 11] = 254
        for _ in range(3):
            cpu.sfr[0xE0], cpu.ram[4] = 1, 5
            cpu.call(LABELS["LOG"])
        self.assertEqual(cpu.x[p.G + 11], 255)

    def test_lost_input(self):
        """Without input frames it falls back to the nominal length and logs it."""
        self.loop(117.2, 60.0, 0.3, 60, no_input_from=40)
        cpu = self.cpu
        self.assertEqual(cpu.x[0xF624] | cpu.x[0xF625] << 8, p.VT)
        self.assertIn(3, [c for _, c in self.log(cpu)])

    def test_log(self):
        """Entries carry increasing output frame numbers, and the counters match."""
        self.loop(117.2, 59.94, 0.5, 80, stall=(40, 50, 60))
        entries = self.log(self.cpu)
        frames = [f for f, _ in entries]
        self.assertEqual(frames, sorted(frames))
        self.assertEqual(self.cpu.x[p.S_FRAME] | self.cpu.x[p.S_FRAME + 1] << 8, self.starts)


def entry(rng, kind, addr, values):
    n = len(values)
    if kind == 3:
        return bytes([0xC0 | n]) + values
    head = bytes([kind << 6 | 0x20 | n >> 8, n & 255]) if n > 31 or rng.random() < 0.2 else bytes([kind << 6 | n])
    return head + addr.to_bytes(2 if kind == 1 else 1, "big") + values


def load(table, x, ram):
    """What the factory start-up code does with its table."""
    for _, kind, addr, values in p.init_entries(table):
        for i, v in enumerate(values):
            if kind == 3:
                byte, mask = 0x20 | (v & 0x7F) >> 3, 1 << (v & 7)
                ram[byte] = ram[byte] | mask if v & 0x80 else ram[byte] & ~mask & 255
            elif kind == 1:
                x[addr + i] = v
            else:
                ram[addr + i] = v


class RangeTest(unittest.TestCase):
    """v7: the RGB quantization range sets 0xf039 bit 4, every 32 passes, in any mode."""

    def run_passes(self, avi=None, csc=0x04, mode=True, passes=32):
        cpu = Cpu() if mode else Cpu(fmt=1)
        cpu.x[p.CSC] = csc
        if avi is not None:                                 # header ver/len, then PB1..PB4
            cpu.x.update({p.AVI_HB: 0x82, p.AVI_HB + 1: 0x02, p.AVI_HB + 2: 0x0D})
            cpu.x.update({p.AVI_PB + i: v for i, v in enumerate(avi)})
        for _ in range(passes):
            self.assertEqual(cpu.run(), p.NEXT)
        return cpu.x[p.CSC]

    def test_range_rules(self):
        cases = [("DVI, no AVI", None, 0x14), ("Q full", (0x00, 0x08, 0x08, 0x10), 0x14),
                 ("Q limited", (0x00, 0x08, 0x04, 0x00), 0x04), ("Q default, CE timing (1080p60)", (0, 0x08, 0, 16), 0x04),
                 ("Q default, PC timing", (0, 0x08, 0, 0), 0x14), ("Q default, VIC 1 (640x480)", (0, 0x08, 0, 1), 0x14),
                 ("Q reserved, CE timing", (0, 0x08, 0x0C, 16), 0x04)]
        for name, avi, want in cases:
            with self.subTest(name):
                self.assertEqual(self.run_passes(avi), want)
                self.assertEqual(self.run_passes(avi, csc=0x14), want)       # and back
                self.assertEqual(self.run_passes(avi, mode=False), want)     # in any mode, MJPEG too

    def test_ycbcr_is_left_alone(self):
        for pb1 in (0x20, 0x40, 0x60):                       # AVI says YCbCr 4:2:2 / 4:4:4 / 4:2:0
            self.assertEqual(self.run_passes((pb1, 0x08, 0x08, 0)), 0x04)
        for csc in (0x05, 0x06, 0x07, 0x25):                 # the converter is in a YCbCr mode (or other bits set)
            self.assertEqual(self.run_passes((0, 0x08, 0x08, 0), csc=csc), csc | (0x10 if csc & 3 == 0 else 0))

    def test_every_32_passes_and_only_on_change(self):
        cpu = Cpu(fmt=1)
        cpu.x[p.CSC] = 0x04
        cpu.x.update({p.AVI_PB: 0, p.AVI_PB + 2: 0x08, p.AVI_HB: 0x82, p.AVI_HB + 1: 0x02})
        cpu.x[p.S_TICK] = 0
        changed = []
        for n in range(64):
            cpu.writes.clear()
            cpu.run()
            changed += [n for addr, _ in cpu.writes if addr == p.CSC]
        self.assertEqual(changed, [31], "written once, at the 32nd pass, then left alone")


def cta_blocks(blk):
    """Data blocks of a CTA-861 extension block, as byte strings."""
    out, i = [], 4
    while i < blk[2]:
        out.append(bytes(blk[i:i + (blk[i] & 31) + 1]))
        i += (blk[i] & 31) + 1
    return out


def make_edid(blocks, dtds=2, tag=2):
    """A 256-byte EDID: a dummy base block and a CTA-861 block with these data blocks and some 18-byte timings."""
    base = bytearray(128)
    base[0:8] = bytes.fromhex("00ffffffffffff00")
    base[126] = 1
    base[127] = -sum(base[:127]) & 255
    cta = bytearray(128)
    cta[0:4] = bytes([tag, 3, 4 + sum(len(b) for b in blocks), 0xF1])
    pos = 4
    for b in blocks:
        cta[pos:pos + len(b)] = b
        pos += len(b)
    for k in range(dtds):
        cta[pos:pos + 18] = bytes([0x02 + k, 0x3A] + [0x80 + k] * 15 + [0x1E])
        pos += 18
    cta[127] = -sum(cta[:127]) & 255
    return bytes(base + cta)


def factory_build(cpu):
    """Stands in for the factory build at 0x1d84: drops the HDR block and moves the timings up. cpu.fill (if set)
    fills the padding up to that offset, as more timings would."""
    assert (cpu.ram[3], cpu.ram[2], cpu.ram[1]) == (0x01, 0x1A, 0xF6), "the build's argument was changed"
    cpu.builds += 1
    blk = bytearray(cpu.x.get(p.CTA + i, 0) for i in range(128))
    if blk[0] != 2:
        return
    kept = [b for b in cta_blocks(blk) if not (b[0] >> 5 == 7 and b[1] == 6)]
    body = b"".join(kept) + bytes(blk[blk[2]:127]).rstrip(b"\0")
    new = bytearray(128)
    new[0:4] = blk[0:4]
    new[2] = 4 + sum(len(b) for b in kept)
    new[4:4 + len(body)] = body
    if getattr(cpu, "fill", None):
        new[4 + len(body):cpu.fill] = b"\x55" * (cpu.fill - 4 - len(body))
    new[127] = -sum(new[:127]) & 255
    for i, v in enumerate(new):
        cpu.x[p.CTA + i] = v


def reference(built, block):
    """What the --hdr step should make of the factory build: the block in front of the timings, if the last bytes
    before the checksum are free."""
    d, n = built[2], len(block)
    if not block or built[0] != 2 or not 4 <= d <= 127 or 127 - n < d or any(built[127 - n:127]):
        return bytes(built)
    out = bytearray(built[:d] + block + built[d:127 - n] + b"\0")
    out[2] = d + n
    out[127] = -sum(out[:127]) & 255
    return bytes(out)


HDR_BLOCK = bytes.fromhex("e6060501636339")         # a 400-nit monitor: SDR, PQ; static metadata type 1
VIDEO, VSDB, COLOR = bytes.fromhex("4410040302"), bytes.fromhex("65030c001000"), bytes.fromhex("e305c000")


class HdrEdidTest(unittest.TestCase):
    """--hdr: the monitor's HDR block goes back into the EDID the factory build makes for the source."""

    def build(self, edid, fill=None, hdr=True):
        cpu = Cpu(hdr=hdr)
        cpu.builds, cpu.fill = 0, fill
        cpu.x.update({p.EDID_BUF + i: v for i, v in enumerate(edid)})
        cpu.ram[1], cpu.ram[2], cpu.ram[3] = 0xF6, 0x1A, 0x01
        if hdr:
            cpu.stubs[p.EDID_BUILD] = factory_build
            self.assertEqual(cpu.call(HLABELS["EDID"]), p.NEXT)
        else:
            factory_build(cpu)
        self.assertEqual(cpu.builds, 1)
        return bytes(cpu.x.get(p.CTA + i, 0) for i in range(128))

    def check(self, edid, block, fill=None):
        built = self.build(edid, fill, hdr=False)
        got = self.build(edid, fill)
        self.assertEqual(got, reference(built, block))
        self.assertEqual(sum(got) & 255, 0, "checksum")
        return got != built

    def test_block_goes_back(self):
        for dtds in range(6):
            with self.subTest(dtds=dtds):
                edid = make_edid([VIDEO, VSDB, HDR_BLOCK, COLOR], dtds)
                self.assertTrue(self.check(edid, HDR_BLOCK))
                self.assertEqual(cta_blocks(self.build(edid)), [VIDEO, VSDB, COLOR, HDR_BLOCK])

    def test_room(self):
        edid = make_edid([VIDEO, VSDB, HDR_BLOCK, COLOR], 2)
        self.assertTrue(self.check(edid, HDR_BLOCK, fill=120), "exactly 7 bytes free")
        self.assertFalse(self.check(edid, HDR_BLOCK, fill=121), "6 bytes free")
        self.assertFalse(self.check(edid, HDR_BLOCK, fill=127), "none")

    def test_left_as_built(self):
        cases = {"no HDR block": make_edid([VIDEO, VSDB, COLOR], 2),
                 "block longer than 8 bytes": make_edid([VIDEO, bytes.fromhex("e8060501636339aa00"), COLOR], 2),
                 "not CTA-861": make_edid([VIDEO, VSDB, HDR_BLOCK], 2, tag=0xF0)}
        for name, edid in cases.items():
            with self.subTest(name):
                self.assertFalse(self.check(edid, b""))

    def test_longest_block(self):
        block = bytes.fromhex("e706050163633901")        # 8 bytes in all
        self.assertTrue(self.check(make_edid([VIDEO, block, COLOR], 3), block))


def drm_packet(eotf=2, maxcll=1000):
    """PB0 (checksum) .. PB26 of a DRM InfoFrame."""
    pb = [0, eotf, 0] + [0x11] * 20 + [maxcll & 255, maxcll >> 8, 0x90, 0x01]
    pb[0] = -(0x87 + 1 + 26 + sum(pb)) & 255
    return pb


class HdrDrmTest(unittest.TestCase):
    """--hdr: the source's DRM InfoFrame is sent on HDMI OUT while it keeps coming, every 32 passes."""

    def setUp(self):
        self.cpu = Cpu(fmt=1, hdr=True)
        self.cpu.x.update({p.TX_EN: 0x60, p.TX_DVI: 0, p.DRM_HB: 1, p.DRM_HB + 1: 26})
        self.cpu.ram[p.TICK] = 100

    def receive(self, pb):
        self.cpu.x.update({p.DRM_PB + i: v for i, v in enumerate(pb)})
        self.cpu.x[0xEF83] |= 0x40

    def tick(self, ticks=1):
        """One run of the DRM step (the pass counter is set so that it is due), some 5 ms ticks later."""
        self.cpu.ram[p.TICK] = self.cpu.ram[p.TICK] + ticks & 255
        self.cpu.x[p.S_TICK] = 15
        self.cpu.writes.clear()
        self.assertEqual(self.cpu.run(), p.NEXT)
        return [w for w in self.cpu.writes if w[0] >> 8 == 0xFB]

    def sent(self, pb):
        return [(p.TX_EN, 0x60), (p.TX_PKT, 1), (p.TX_PKT + 1, 0x87), (p.TX_PKT + 2, 26)] + \
               [(p.TX_DATA, v) for v in pb] + [(p.TX_EN, 0x64)]

    def test_sent_once_then_kept(self):
        pb = drm_packet()
        self.receive(pb)
        self.assertEqual(self.tick(), self.sent(pb))
        self.assertEqual(self.cpu.x[0xEF83] & 0x40, 0, "flag cleared")
        for _ in range(20):                                  # the same one again and again: nothing to write
            self.receive(pb)
            self.assertEqual(self.tick(3), [])
        self.receive(drm_packet(maxcll=400))                 # new light levels: sent again
        self.assertEqual(self.tick(), self.sent(drm_packet(maxcll=400)))

    def test_change_with_the_same_checksum(self):
        pb = drm_packet()
        self.receive(pb)
        self.tick()
        for i in range(1, 27):                               # every byte, with another one making up for it
            pb = pb.copy()
            pb[i], pb[i % 26 + 1] = pb[i] + 1 & 255, pb[i % 26 + 1] - 1 & 255
            self.assertEqual(pb[0], drm_packet()[0])
            self.receive(pb)
            self.assertEqual(self.tick(), self.sent(pb), f"PB{i}")
            self.receive(pb)
            self.assertEqual(self.tick(), [], f"PB{i}: the same again")

    def test_copy(self):
        pb = drm_packet()
        self.cpu.x.update({p.H_COPY + i: v for i, v in enumerate(pb)})   # RAM that happens to hold it at power-on
        self.receive(pb)
        self.assertEqual(self.tick(), self.sent(pb), "not sent yet, so it is sent")
        self.receive(drm_packet(eotf=3))
        self.tick()
        self.assertEqual([self.cpu.x[p.H_COPY + i] for i in range(27)], drm_packet(eotf=3))
        used = {a for a, _ in self.cpu.writes if p.G <= a < p.G + 256}
        self.assertEqual(used - {p.H_LAST} - set(range(p.H_COPY, p.H_COPY + 27)), set(), "nothing else is touched")
        self.assertGreater(p.H_COPY, p.H_EBLK + 8 - 1)
        self.assertLessEqual(p.H_COPY + 27, p.LOG)

    def test_stops_200_ms_after_the_last_one(self):
        self.receive(drm_packet())
        self.tick()
        self.assertEqual(self.tick(p.DRM_TIMEOUT - 1), [])
        self.assertEqual(self.tick(1), [(p.TX_EN, 0x60)])
        self.assertEqual(self.tick(200), [], "and stays off, also when the tick counter wraps")
        self.receive(drm_packet())                           # HDR again
        self.assertEqual(self.tick(), self.sent(drm_packet()))

    def test_tick_wraps(self):
        self.cpu.ram[p.TICK] = 250
        self.receive(drm_packet())
        self.tick()
        self.assertEqual(self.tick(30), [], "250 + 30 wraps to 24: still young")
        self.assertEqual(self.tick(20), [(p.TX_EN, 0x60)])

    def test_bad_checksum_is_not_switched_on(self):
        pb = drm_packet()
        bad = pb[:5] + [pb[5] ^ 1] + pb[6:]
        self.receive(bad)
        self.assertEqual(self.tick()[-1], (p.TX_DATA, bad[-1]), "written, but not switched on")
        self.assertEqual(self.cpu.x[p.TX_EN], 0x60)
        self.receive(pb)
        self.assertEqual(self.tick(), self.sent(pb))

    def test_output_dropped_it(self):
        pb = drm_packet()
        self.receive(pb)
        self.tick()
        self.cpu.x[p.TX_EN] = 0x60                           # the factory code set the output up again
        self.receive(pb)
        self.assertEqual(self.tick(), self.sent(pb))

    def test_other_infoframe_written_since(self):
        pb = drm_packet()
        self.receive(pb)
        self.tick()
        self.cpu.x.update({p.TX_PKT: 1, p.TX_PKT + 1: 0x84, p.TX_PKT + 2: 10})   # the factory code sent its audio one
        self.receive(pb)
        self.assertEqual(self.tick(), self.sent(pb))
        self.receive(pb)
        self.assertEqual(self.tick(), [])

    def test_nothing_sent(self):
        cases = {"DVI output": {p.TX_DVI: 1}, "version 2": {p.DRM_HB: 2}, "length 27": {p.DRM_HB + 1: 27}}
        for name, regs in cases.items():
            with self.subTest(name):
                self.setUp()
                self.cpu.x.update(regs)
                self.receive(drm_packet())
                self.assertEqual([w for w in self.tick() if w[0] != p.TX_EN], [])
                self.assertEqual(self.cpu.x[p.TX_EN], 0x60)

    def test_only_its_flag_is_cleared(self):
        self.cpu.x[0xEF82] = 0x04                            # AVI InfoFrame flag (bit 18), the genlock's
        self.receive(drm_packet())
        self.tick()
        self.assertEqual(self.cpu.cleared, {bytes([0, 0, 0, 0x40])})
        self.assertEqual(self.cpu.x[0xEF82], 0x04)

    def test_without_hdr_nothing_is_sent(self):
        cpu = Cpu(fmt=1)
        cpu.x.update({p.TX_EN: 0x60, p.DRM_HB: 1, p.DRM_HB + 1: 26, 0xEF83: 0x40})
        cpu.x.update({p.DRM_PB + i: v for i, v in enumerate(drm_packet())})
        for _ in range(64):
            cpu.run()
        self.assertEqual([w for w in cpu.writes if w[0] >> 8 == 0xFB or w[0] >> 8 == 0xEF], [])


class ShrinkTest(unittest.TestCase):
    def test_memory_is_the_same(self):
        """The short table plus the clear loop leave the same memory as the factory table, and touch nothing else."""
        rng = random.Random(1)
        for _ in range(60):
            table, addr = bytearray(), rng.choice((0, 0x1000))
            for _ in range(rng.randrange(1, 50)):
                kind, n = rng.choice((0, 1, 1, 1, 1, 3)), rng.choice((1, 1, 2, 4, 31, 64, 300))
                zero = rng.random() < 0.6
                if kind == 1:
                    addr += rng.choice((0, 0, 0, 1, 40))
                    table += entry(rng, 1, addr, bytes(n) if zero else rng.randbytes(n))
                    addr += n
                elif kind == 0:
                    table += entry(rng, 0, rng.randrange(0x30, 0x7C), bytes(n % 4 + 1) if zero else rng.randbytes(n % 4 + 1))
                else:
                    table += entry(rng, 3, None, bytes([rng.randrange(0x80) | (0 if zero else 0x80)]))
            before = {i: rng.randrange(256) for i in range(0x5000)}
            x1, ram1, ram2 = dict(before), bytearray(256), bytearray(256)
            load(table, x1, ram1)
            keep, ranges = p.shrink_table(bytes(table))
            cpu = Cpu()
            cpu.x = dict(before)
            loop = p.clear_loop(ORG, ranges)
            cpu.code[ORG:ORG + len(loop)] = loop
            self.assertEqual(cpu.run(limit=200000), p.LOADER)
            load(keep, cpu.x, ram2)
            self.assertEqual((cpu.x, ram2), (x1, ram1))

    def test_address_set_twice_is_refused(self):
        with self.assertRaises(SystemExit):
            p.shrink_table(bytes.fromhex("41100005" "41100000"))

    def test_other_start_up_code_is_refused(self):
        with self.assertRaises(SystemExit):
            p.shrink(bytearray(0x10000))


if __name__ == "__main__":
    unittest.main()
