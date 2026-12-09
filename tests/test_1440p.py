"""Runs the real-1440p routine in a small 8051 emulator (no hardware and no vendor firmware needed)."""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import patch_1440p as p  # noqa: E402

ORG = p.CODE_LEN
CODE, LABELS = p.routine(ORG)
MODE = {p.IN_SIZE: (0x0A, 0, 0x05, 0xA0), p.OUT_SIZE: (0x0A, 0, 0x05, 0xA0), 0xF007: (3,), 0xD121: (3, 1, 0x4A, 0xF4),
        0xF586: (0x0F,), 0xF594: (0, 0, 0x10, 0xC0, 3, 0xC0, 3), 0xF601: (0x4B,), 0xF606: (0x80, 7), 0xF660: (0x80, 7, 0x38, 4)}


class Cpu:
    def __init__(self, fmt=2):
        self.code = bytearray(0x10000)
        self.code[ORG:ORG + len(CODE)] = CODE
        self.x, self.writes = {}, []
        for base, vals in MODE.items():
            for i, v in enumerate(vals):
                self.x[base + i] = v
        self.ram = bytearray(256)      # IRAM incl. r0-r7 at 0-7; SFRs: 0x81 SP, 0x82 DPL, 0x83 DPH, 0xE0 A, 0xF0 B
        self.sfr = {0x81: 0x50, 0x82: 0, 0x83: 0, 0xE0: 0, 0xF0: 0}
        self.ram[0x30] = fmt
        self.c, self.delays = 0, 0

    # --- helpers
    a = property(lambda s: s.sfr[0xE0], lambda s, v: s.sfr.__setitem__(0xE0, v & 255))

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

    def run(self, pc=ORG, limit=20000):
        """Run until the routine leaves to firmware code; returns that address."""
        sp0, stack = self.sfr[0x81], []
        for _ in range(limit):
            if not ORG <= pc < ORG + len(CODE):
                if pc == p.DELAY:
                    self.delays += 1
                    pc = stack.pop()
                    continue
                assert not stack and self.sfr[0x81] == sp0, "unbalanced stack"
                return pc
            op, b1, b2 = self.code[pc], self.code[pc + 1], self.code[pc + 2]
            rel = lambda b: b - 256 if b > 127 else b   # noqa: E731
            r, n = op & 7, pc + 1
            if op == 0x02: n = b1 << 8 | b2
            elif op == 0x12: stack.append(pc + 3); n = b1 << 8 | b2
            elif op == 0x22: n = stack.pop()
            elif op == 0x90: self.sfr[0x83], self.sfr[0x82] = b1, b2; n = pc + 3
            elif op == 0xE0: self.a = self.x.get(self.dptr(), 0)
            elif op == 0xF0: self.x[self.dptr()] = self.a; self.writes.append((self.dptr(), self.a))
            elif op == 0x93: self.a = self.code[(self.a + self.dptr()) & 0xFFFF]
            elif op == 0xA3: d = self.dptr() + 1; self.sfr[0x83], self.sfr[0x82] = d >> 8 & 255, d & 255
            elif op == 0x74: self.a = b1; n = pc + 2
            elif op == 0x54: self.a &= b1; n = pc + 2
            elif op == 0x44: self.a |= b1; n = pc + 2
            elif op == 0x64: self.a ^= b1; n = pc + 2
            elif op == 0x24: self.add(b1); n = pc + 2
            elif op == 0x94: self.subb(b1); n = pc + 2
            elif op == 0xE4: self.a = 0
            elif op == 0xF4: self.a = ~self.a
            elif op == 0x04: self.a += 1
            elif op == 0x14: self.a -= 1
            elif op == 0xC3: self.c = 0
            elif op == 0xD3: self.c = 1
            elif op == 0x13: self.c, self.a = self.a & 1, self.a >> 1 | self.c << 7
            elif op == 0x23: self.a = self.a << 1 | self.a >> 7
            elif op == 0x03: self.a = self.a >> 1 | (self.a & 1) << 7
            elif op == 0xA4: t = self.a * self.sfr[0xF0]; self.a, self.sfr[0xF0], self.c = t, t >> 8, 0
            elif op == 0xE5: self.a = self.get(b1); n = pc + 2
            elif op == 0xF5: self.put(b1, self.a); n = pc + 2
            elif op == 0x75: self.put(b1, b2); n = pc + 3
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
        self.assertEqual(writes[3:], [(reg + i, v) for reg, vals in p.TABLE for i, v in enumerate(vals)])
        self.assertEqual(cpu.delays, 100)
        self.assertTrue(all(a in range(p.G, p.G + 16) for a, _ in self.step(cpu)), "configured: only genlock state changes")
        cpu.x[0xF607] = 0x07                                  # the firmware set the stream up again
        writes = self.step(cpu)
        self.assertEqual(writes[0], (0xF584, 0xFF), "applied again without touching the memory clock")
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

    def loop(self, period, rate, start, frames, sparse=False, jump=0):
        """Closed loop with a simulated card; returns the distance from the target (input frames) at every output frame.

        sparse: away from the target, e160 misses most input frames. jump: at this output frame the output slips 3.7 ms
        (measured on the card after a HID command)."""
        cpu, rnd = Cpu(), random.Random(1)
        self.step(cpu)
        line = p.HT / 120e6 * rate * period                   # main-loop passes per output line
        t, next_in, next_out, edge, off = 0, period, period * (1 + start), 0, []
        while len(off) < frames:
            t += 1
            if t >= next_in:
                next_in += period
                if not (sparse and off and abs(off[-1]) > 0.1 and rnd.random() < 0.7):
                    cpu.x[0xE160] = cpu.x.get(0xE160, 0) ^ 1
            if t >= next_out:                                 # end of a picture: f1ac changes
                d = (next_out - (next_in - period)) / period - p.GL_DEFAULTS[1] / 256
                off.append((d + 0.5) % 1 - 0.5)
                edge = next_out
                next_out += (0x500 | cpu.x[0xF624]) * line
                cpu.x[0xF1AC] = cpu.x.get(0xF1AC, 0) + 0x68 & 255
                if len(off) == jump:
                    next_out += 0.222 * period
            vtotal = 0x500 | cpu.x[0xF624]
            if any(reg == 0xF620 for reg, _ in self.step(cpu)):
                since = (t - edge) / line                     # lines since the end of the picture; the frame ends at VT - 1450
                self.assertGreater(since, (vtotal - 1450) * 1.5)
                self.assertLess(since, 1400)
            self.assertLessEqual(abs((0x500 | cpu.x[0xF624]) - p.VT), 16)
        return [abs(x) for x in off]

    def test_genlock(self):
        """The output settles at the target phase, and vtotal is never written in a frame's last lines."""
        for period, rate, start in ((117.2, 59.94, 0.45), (117.2, 60.0, 0.8), (90.0, 59.95, 0.3), (123.0, 60.0, 0.55)):
            with self.subTest(period=period, rate=rate, start=start):
                self.assertLess(max(self.loop(period, rate, start, 250)[120:]), 0.035, "not locked after 4 s")

    def test_genlock_recovers(self):
        """After a slip, with most input frames missed on the way, it is back in place within two seconds."""
        for rate, start in ((59.94, 0.45), (60.0, 0.7), (59.95, 0.2)):
            with self.subTest(rate=rate, start=start):
                off = self.loop(117.2, rate, start, 270, sparse=True, jump=150)
                self.assertLess(max(off[120:150]), 0.035, "not locked after 4 s")
                self.assertGreater(max(off[150:160]), 0.1, "the slip did not happen")
                self.assertLess(max(off[210:]), 0.035, "not locked again 2 s after a slip")


if __name__ == "__main__":
    unittest.main()
