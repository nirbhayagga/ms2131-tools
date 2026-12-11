# MS2131 firmware notes

From one card, build `Mar 05 2025`, code length `0xf915`. Nothing here comes from vendor documentation. ROM address =
file offset - `0x30`.

## Image layout

| File offset | Content |
|---|---|
| `0x00` | `3c c3` |
| `0x02` | code length, big-endian |
| `0x04`, `0x06` | USB vendor and product ID override, `ff ff` = built-in value (read from the code, not tried) |
| `0x0c` | build date and hour |
| `0x10` | video name: length + 1, ASCII text, padded with `ff` (16 bytes) |
| `0x20` | audio name, same format |
| `0x30` | 8051 code and data |
| `0x30` + length | header checksum, then code checksum, 16-bit big-endian |

The header checksum is the sum of bytes `0x02`-`0x2f` without `0x0c`-`0x0f`. The code checksum is the sum of the code.

The start-up code copies the names one character at a time up to the length byte, so there is no shorter hidden limit
than the 16-byte field. An `ff` length byte selects the built-in names.

The USB serial number is stored outside the code at `0xfc40`, one digit per byte (`00`-`09`). The tools leave it as it
is. Flashing a backup from another card would copy that card's serial number too.

## Patched places

| What | File offset in this build |
|---|---|
| EDID, 256 bytes | `0x0439` |
| Manufacturer string descriptor | `0x294d` |
| Argument of `set_sharpen(1)` for YUYV | `0x4be9` (`01` -> `00`) |

`set_sharpen` (ROM `0xf2ef`) sets bit 0 of register `0xf6b0`. The register is 1 while YUYV streams and 0 for MJPEG on
the original firmware, and 0 for both after the patch.

4K entries in the EDID are replaced by entries of the same size, so no other byte moves.

## HID commands

Unnumbered 8-byte feature reports on interface 4.

| Command | Bytes |
|---|---|
| Read / write register | `b5 hi lo` (value in reply byte 3) / `b6 hi lo value` |
| Read / write SFR | `c5 addr` (value in reply byte 2) / `c6 addr value` |
| Read flash page | `f7 01 a2 a1 a0 01 00`, then `f7 00 00 00 00 off_hi off_lo` for every 8 bytes |
| Write flash page | `f8 01 a2 a1 a0 01 00`, then `f8 00` + 6 bytes, 43 times |
| Erase the whole flash | `fe` |

The running firmware stays in RAM, so the card keeps working after an erase until it loses power.

One command takes about 6.5 ms. During a 1440p capture with the patch below, a command also makes the output slip by
about 3.7 ms, which shows as a tear line until the genlock has pulled it back.

## Real 1440p (`patch_1440p.py`)

The method is described in
[ms2131-1440p-firmware](https://github.com/danilobreda/ms2131-1440p-firmware/blob/main/docs/details.md). This part lists
what belongs to this build and what was found on top of it.

| What | ROM address |
|---|---|
| Last call of the main loop, now calls the new routine | `0x540f` (target `0xe1a5`) |
| Output watchdog, skipped while the single buffer is active | `0xa12a` |
| 2560x1440 output timing record | `0x2b49` (RAM copy at XDATA `0x2126`) |
| New routine | `0xf915`, 643 bytes |

| XDATA | Content |
|---|---|
| `0x1bfb`, `0x1c21` | size of the HDMI input and of the USB output: width, height, big-endian |
| `0x5c00`-`0x5c0f` | genlock state (unused by the factory firmware) |
| `0xd121`-`0xd124` | memory PLL: 180 MHz from the factory, 210 MHz with the patch |
| `0xf601` | `4b` = columns pass a half-pixel filter, `48` = filter off |
| `0xf609` | `03` = rows 1:1, otherwise neighbouring rows are mixed |
| `0xf622`, `0xf624` | output line length and lines per frame, little-endian; `0xf620` = 1 applies them |
| `0xf62e`, `0xf63a`, `0xf646` | first and last + 1 column of the picture inside the line (three copies) |

**Memory clock.** A still pattern was clean at 210, 204 and 199.5 MHz and corrupt at 198 MHz, so 210 leaves about 5 %
on this card. Two related limits were measured on MS2130 sticks by
[open-ms2130](https://github.com/columna1/open-ms2130) (`docs/registers.md` there) and have not been checked here:

- `0xf5c1` bits 4:0 are the memory read-capture delay tap. On the MS2130 the factory firmware tests all 32 taps at
  start-up with `0xf5c0` bit 0 and loads the middle of the longest working run. This build has the same `0xf5c0` test
  (ROM `0xf3c9`). Their sticks failed more taps at 210 MHz than at 180 (12-21 instead of 13-17 on one, 12-25 instead
  of 12-21 on the other), and a failing tap corrupts about 1.5 % of the stored pixels. The patch keeps the start-up
  tap.
- Bandwidth: a 2560-wide 1:1 store was exact at about 355 Mpx/s and broken at about 390, counting
  2560 x (input lines per second + output lines per second). A 1440p59.95 source with reduced blanking (2720 x 1481
  total, 88.8 k lines/s) with this patch's output (120 MHz / 2636 = 45.5 k lines/s) comes to about 344. Shorter
  output lines raise it.

**Line length.** One buffer is written 60 times and read 30 times per second, so the writer overtakes the reader once
per frame. That is invisible only while it happens between two pictures. Shorter lines leave more time there: 1.3 ms
with 2671 x 1499, 1.75 ms with 2633 x 1520 (clocks per line x lines, 120 MHz). To make the lines that short, the picture
has to start earlier in the line: column 60 instead of 100. Two limits showed up:

- 2593 clocks per line gave wrong pixels.
- With 2633 (odd) the picture was one pixel too far right in about half of the starts. 2634 and 2636 never did that.

The patch uses 2636 x 1518, which is 29.989 fps and lies between half of 59.94 and half of 60 Hz.

**Corrections.** The genlock makes frames 2 to 16 lines longer or shorter, depending on the error. With 2 lines only, it
needed 10 seconds and more to settle at 60.00 Hz; now it takes about one.

**When to write them.** `0xf1ac` changes at the end of the picture, and the frame ends `lines - 1450` lines later. If a
smaller line count is written when the line counter is already past it, the counter runs on to 65536 and the stream
freezes for 1.46 s. The patch waits 30 main-loop passes (about 4.3 ms), which is well inside the next picture.
