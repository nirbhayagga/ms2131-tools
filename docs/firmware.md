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

Registers in `0xe000`-`0xefff` are 32-bit words: reading the first byte of a word latches the other three. The `b5`
command does that for you. Firmware code has to read the first byte itself, or it gets whatever was latched last.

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
| "Is the 20 ms job due?" in the main loop, now asks the new routine | `0x53f3` (the job: `0x2e8a`) |
| New routine | `0xf915`, 650 bytes |
| v7 steps, called first by the routine | `0x2caa`, in the room the shortened table leaves |
| Table of start values for the RAM, shortened by the patch | `0x291a`-`0x2e89`; free from `0x2caa` (480 bytes) |
| Start-up code; its last jump now goes to a loop that clears RAM | `0xa781` |

| XDATA | Content |
|---|---|
| `0x1bfb`, `0x1c21` | size of the HDMI input and of the USB output: width, height, big-endian |
| `0x5c00`-`0x5c0e`, `0x5c40`-`0x5cff` | genlock state and log (unused by the factory firmware); `0x5c0e` counts passes for the v7 steps |
| `0x5c10` | lines per pass for a big correction: 6, or 5 for a 50 Hz source |
| `0x5c0f`, `0x5c18`-`0x5c20`, `0x5c24`-`0x5c3e` | `--hdr`: tick of the last DRM InfoFrame; the monitor's HDR block (length, then up to 8 bytes); the last DRM InfoFrame (PB0 to PB26) |
| `0x1af6`-`0x1bf5` | the monitor's EDID as read over DDC; the factory code rebuilds it here, in place, for the source (call at `0x701a` to `0x1d84`) |
| `0x1f78` | the factory firmware's copy of `0xf039`, written to it when the input format changes |
| `0xe3a0`, `0xe3a4` | AVI InfoFrame: header (bits 12:0 are 0 without one, for example from DVI), and PB1-PB4: colour space PB1 bits 6:5, RGB range Q PB3 bits 3:2, VIC PB4 (as open-ms2130 reads them) |
| `0xf039` | input colour converter: bits 1:0 = 0 RGB, 1-3 YCbCr; bit 4 = RGB input is full range, scale it to 16-235 (found by open-ms2130; the factory firmware never sets it) |
| `0xe160`-`0xe163` | input frame period in 24 MHz ticks, little-endian (found by open-ms2130) |
| `0xe346`-`0xe347` | input frame counter, little-endian; stops at `0xffff` (about 18 minutes at 60 Hz) |
| `0xef80`-`0xef83` | packet flags, a 32-bit word; bit 18 = AVI InfoFrame received, bit 30 = DRM (HDR) InfoFrame. Write 1s to `0xef88`-`0xef8b` to clear |
| `0xe4c0`, `0xe4c4`-`0xe4de` | received DRM InfoFrame: version, length; PB0 (checksum) to PB26 (found by open-ms2130) |
| `0xfb09`-`0xfb0b`, `0xfb0d`, `0xfb0e` | HDMI OUT InfoFrames: version, type, length of the last one written (reads back); checksum and payload, one byte after the other; enable bits (6 AVI, 5 audio, 2 DRM) |
| IRAM `0x26`-`0x27` | counter raised by timer 0 every 5 ms (24 MHz * 5000 us / 1024 = 117 counts, `0xf052`); 199 per second measured |
| IRAM `0x2c`-`0x2d` | the same 5 ms ticks since the last run of the 20 ms job, big-endian |
| `0xeff4` | bit 2: packet decoder on; switching it off and on clears the input frame counter, but mutes the audio for 0.35 s |
| `0xd121`-`0xd124` | memory PLL: 180 MHz from the factory, 210 MHz with the patch |
| `0xf601` | `4b` = columns pass a half-pixel filter, `48` = filter off |
| `0xf609` | `03` = rows 1:1, otherwise neighbouring rows are mixed |
| `0xf622`, `0xf624` | output line length and lines per frame, little-endian; `0xf620` = 1 applies them |
| `0xf620` | bit 0, once set, clears at the next output frame start (found by open-ms2130) |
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

**Genlock.** The output runs from its own clock at about half the input rate, so it drifts and has to be pulled back.
The routine counts main-loop passes (about 117 per input frame at 60 Hz, tracked) and uses two events:

- Input frame: bit 18 of `0xef80` (AVI InfoFrame received) is set. The routine then clears it through `0xef88`. Like all
  words at `0xe000`-`0xefff`, it has to be read from its first byte on, which latches the other three. With an Xbox the
  flag came once per input frame, within 1/256 of a frame of the step of the frame counter at `0xe346`. Development
  versions between v0.1.1 and v0.2.0 used that counter (no release did), but it does not wrap: it stops at `0xffff`,
  after about 18 minutes at 60 Hz. The factory
  firmware never tests this flag, but clears all of them in its 20 ms job (below). The routine copes with a lost flag:
  the position is taken modulo one frame. A DVI source sends no InfoFrame, so the genlock does not work with it.
- Output frame start: `0xf620` bit 0 clears. The routine writes the length of the next frame right then, while the line
  counter is near 0, and sets the bit again. A smaller line count written after the counter has passed it makes the
  counter run on to 65536, which freezes the stream for 1.46 s. Earlier versions took the frame end from `0xf1ac`,
  which changes at the end of the picture, and had to wait before writing.

At each output frame start it compares the passes since the last input frame (modulo one input frame) with the target,
26/256 of an input frame. A sweep with moving video had no torn frames from 16 to 36, some at 12 and all at 40
(open-ms2130 found 252 to 20 on the MS2130, with an input event from `0xe160`). Errors below 5
passes (about 32 lines) change the next frame by 3 lines per pass. A bigger error is fixed in one frame, and the next 2
frames keep the normal length while that takes effect:

- **Late:** fixed at once. The output really does fall behind when the USB host fetches a picture late (a busy PC is
  enough). By up to 7 passes it is fixed by a shorter frame (6 lines per pass). More than that would cut into the
  picture, so the frame gets longer instead, to one input frame later: 759 lines, which is half an output frame at any
  rate, minus the error. The routine uses 754 - 6 lines per pass; a pass is closer to 6.5 lines, and with 5 lines less
  errors of 8 to 30 passes come out within 2 passes.
- **Early:** fixed, by a longer frame, only if the reading before was early too. A main-loop stall between an input
  frame and the output frame start gives one such reading, and nothing has moved then.

Up to 2026-12-18 late errors needed two readings as well, and the long frame was counted in passes from the other side,
(117 - error) x 6 lines, which is about 8 passes short. In two 25-minute recordings from an Xbox most slips were 5 to 15
passes. Each one was corrected a frame later than possible, and those over 7 passes a second time 4 frames after that.
In the emulator such a slip of 8 passes or more left 6 or 7 output frames in the wrong place, and now 1 or 2.

In the emulator the genlock locks within 8 frames from any start at the measured loop speed (19 if the loop runs a
quarter faster or slower). The one-step correction, the two readings and `0xf620` follow open-ms2130's genlock.

**The factory's 20 ms job.** The main loop runs the job at `0x2e8a` (watching the HDMI input) every 4 ticks of timer 0,
which is 20.14 ms. It stops the loop for about 8 passes, close to 1 ms, and then clears all packet flags. When it falls
between an input frame and the output frame start, the count comes out 8 passes short; when it falls on an input frame,
the flag is gone. At 60 Hz that spoiled one reading in 29 output frames (48 jobs = 58 input frames), which the
two-reading rule for early errors ignored. A 50 Hz frame takes 20.01 ms, so there the job moves through the frame by
only one pass per frame. Every 81 output frames, several readings in a row were wrong or missing, and the genlock corrected errors that
were not there: 56 of 500 captured frames were torn. While the single buffer is active, the job therefore starts only
32 to 80 passes after an input frame. Away from both events it disturbs nothing, and it waits less than 15 ms. On the
card that left no torn frame in 500 at 50 Hz, and the odd reading every 29 frames at 60 Hz is gone. After 8 ticks the
job runs in any case, and without input frames or in other modes the factory rule applies.

**50 Hz sources.** When a 1440p capture starts, the routine reads the input frame period at `0xe160`. From 45.8 to
52.3 Hz it sets 3164 clocks per line instead of 2636, which gives 24.985 fps, between half of 49.96 and half of 50 Hz.
With longer lines instead of more lines, every part of the output frame takes 1.2 times as long, as it does in the
input, so the target phase stays the same. A pass is about 5.4 lines then, so big corrections use 5 lines per pass.

**Log.** `0x5c40`-`0x5cff` holds the last 48 events, 4 bytes each: output frame number (little-endian), error in
passes (signed, + = late) and a code: 1 = big error seen once and ignored (since v0.2.0 only early ones), 2 = big error corrected, 3 = no input frame
for 255 passes. `0x5c0b`-`0x5c0d` count the codes (up to 255), `0x5c0a` points to the next entry and `0x5c08` counts output
frames (`0x5c06` up to v6, which has `a7` instead of `a8` at `0x5c00`).
`./patch_1440p.py log` prints it. Read it after a capture and before the next one, because setting up 1440p clears
it. `./patch_1440p.py target N` changes the target during a capture, until the next setup.

**RGB range (v7).** The factory firmware ignores the AVI InfoFrame's quantization range, so full-range RGB (what PCs
and the Xbox's "PC RGB" setting send) is converted as if it were limited: blacks crush and whites clip. Every 32 main-loop
passes (about 4.5 ms) the v7 step works the range out as CTA-861 and open-ms2130 do (Q = 1 limited, 2 full; otherwise
VIC 0 or 1 full, other VICs limited; no AVI InfoFrame full) and sets `0xf039` bit 4 to match, only while the converter is
in RGB mode and only when the bit has to change. On a card, grey bars from a laptop came out at Y 16-234 with both full-range
(1440p60, bit set) and limited-range (1080p50, bit clear) input; without the step, full range came out at 0-255.

**HDR on HDMI OUT (v7, `--hdr`).** The factory firmware leaves the monitor's HDR static metadata block (CTA-861 extended
tag 6) out of the EDID it builds for the source, and never sends a DRM InfoFrame on HDMI OUT, so an HDR monitor there
stays in SDR. With `--hdr`, the call to the EDID build is redirected: the step keeps the monitor's block (up to 8 bytes)
before the build and puts it back in front of the detailed timings after it, if the last bytes before the checksum are
free, and fixes the checksum. Every 32 passes (16 after the range step) it looks at packet flag bit 30: while DRM
InfoFrames arrive it sends the last good one on HDMI OUT (`0xfb0e` bit 2), and switches it off 200 ms after the last
one. It writes the packet again when any byte of it changes, and when the factory code wrote another InfoFrame since:
about 2 s after every mode change the factory code sets the output up again and writes its audio InfoFrame, which loses
ours while bit 2 stays set. Checked on a card with a laptop (KDE HDR on and off) and a DisplayHDR 400 monitor: the
source offered HDR, the monitor switched to HDR with correct colours, and back to SDR about 0.4 s after HDR was switched
off. The capture gets the HDR picture as it is (washed out), so the option is off by default.
