# ms2131-tools

[![tests](https://github.com/nirbhayagga/ms2131-tools/actions/workflows/tests.yml/badge.svg)](https://github.com/nirbhayagga/ms2131-tools/actions/workflows/tests.yml)

Back up, rename and tune cheap USB 3 HDMI capture cards built on the **MacroSilicon MS2131** (`345f:2131`).
Linux, Python 3, no packages to install (only `audiocheck.py` needs numpy).

- Change the USB video, audio and manufacturer names, and the monitor name the HDMI source sees
- Turn off the sharpening filter the chip applies to YUYV video
- Offer the source only 48 kHz 16-bit stereo, which is what the card delivers over USB
- Stop offering 4K modes
- Capture real 2560x1440 at 30 fps instead of an enlarged 1920x1080 picture (experimental, one firmware build)
- `capture-view`: a low-latency window with picture and sound, without OBS
- `audiocheck.py`: test tones that show swapped channels, gaps, clicks and clock errors in the card's sound

![Crop of a 2560x1440 test pattern captured as YUYV, without and with the 1440p patch](docs/before-after.png)

*Part of a 2560x1440 test pattern captured as YUYV, shown at 2x. Left: the same firmware without `patch_1440p.py`,
where 1-pixel lines blur to grey. Right: with it, every pixel of the capture matches the source.*

**Flashing can brick the card.** This was developed on one card with one firmware build (`Mar 05 2025`). The patcher
looks for known code and data and refuses an image where it does not find exactly one match, but other builds are
untested.

## Setup

```
sudo install -m 644 70-ms2131.rules /etc/udev/rules.d/
sudo udevadm control --reload
```

Re-plug the card. The rule lets the logged-in user reach the card's control interface and adds `/dev/capture`.

## Use

Plug the card **straight into the computer**, not into a hub, and close everything that uses it.

```
./ms2131.py doctor                     # card found, permission, USB 3, hub, video and sound devices
./ms2131.py backup original.bin        # keep a copy somewhere else too
./ms2131.py patch original.bin new.bin --video "MS2131 Capture" --audio "MS2131 Audio" --hdmi "HDMI Monitor" \
    --no-sharpen --audio-48k --no-4k
./ms2131.py write new.bin --yes        # about 5 minutes, do not unplug
```

Re-plug the card to start the new firmware. To go back, write `original.bin` the same way. The card's own serial
number sits after the code; `write` copies it into an image that has none there (for example one built elsewhere).

`doctor` only looks at `/sys` and `/proc`, and prints OK, WARN or FAIL for each check with a hint. `doctor --flash`
also reads the flash twice and shows what is on it, which takes a while.

| Option | Effect | Limit |
|---|---|---|
| `--video`, `--audio` | USB names the computer shows | 15 characters |
| `--maker` | USB manufacturer name | 12 characters |
| `--hdmi` | monitor name the HDMI source shows | 13 characters |
| `--no-sharpen` | sharpening off for YUYV (MJPEG has none) | |
| `--audio-48k` | source may only send 48 kHz 16-bit stereo; does not fix missing sound | |
| `--no-4k` | source is no longer offered 4K | |

Cards with an HDMI output pass the identity of the connected monitor on to the source. On the test card the source saw
the monitor's own name and modes, so `--hdmi`, `--audio-48k` and `--no-4k` had no effect while a monitor was connected.
Sharpening only concerns the video sent over USB.

`write` reads the flash twice first, verifies every byte afterwards, retries, and puts the old firmware back if it
cannot finish. If the USB connection drops, it waits for the card and checks the flash before erasing anything.

If there is no sound, none of these options will bring it back. Check this first:

- On the source, the card has to be the selected sound output. Its name is the monitor name above.
- Try it with nothing on the HDMI output. With a monitor connected, the source sees that monitor, and may send no sound if
  the monitor has no speakers.
- On the computer, `alsamixer` (F6 picks the card, F4 shows capture) must not show the capture level muted or at 0.
- Write `original.bin` back. If there is still no sound, the patch is not the cause.

`./capture-view` plays the card's sound through the default output; add `--mute` for picture only. `--help` lists the
other options. It needs `ffplay`, and PipeWire for sound.

## Checking sound

`audiocheck.py` plays nothing itself. It makes a test file and checks a recording of it for swapped or mixed channels,
gaps, clicks and the clock difference between the source and the recording. `check` needs numpy, and video files need
ffmpeg.

```
./audiocheck.py make tones.mp4                  # 5 minutes: 997 Hz left, 1499 Hz right, -20 dBFS, black picture
./audiocheck.py make tones.wav --seconds 60     # sound only
```

Play `tones.mp4` on the source (for example from a USB stick on a console) with its volume at 100%. Record the card's
sound for the whole time with OBS, or with ffmpeg, using the `hw:N` that `./ms2131.py doctor` shows:

```
ffmpeg -f alsa -channels 2 -sample_rate 48000 -i hw:2 -t 310 recording.wav
./audiocheck.py check recording.wav             # OBS recordings (.mkv, .mp4) work too
```

Or both in one step: `./audiocheck.py check recording.wav --record hw:2` records for 310 s (`--seconds` changes that,
Ctrl-C stops early) and then checks the file.

`check` skips silence before and after the tones, and their first and last 0.5 s. For each channel it shows the
frequency, the clock error in ppm (+ means the source runs fast against the recording), the level, how much of the other
tone leaks in, and the time of every gap (10 ms or longer) and click. It ends with OK, or FAIL and the problems.

## Real 1440p at 30 fps

The factory firmware offers 2560x1440, but stores every picture as 1920x1080 and enlarges it. `patch_1440p.py` changes
that for uncompressed (YUYV) video:

```
./patch_1440p.py new.bin new-1440p.bin
./ms2131.py write new-1440p.bin --yes
./capture-view --size 2560x1440 --fps 30
```

It only accepts firmware build `Mar 05 2025` (`./ms2131.py info original.bin` shows yours). Set the source to
2560x1440 at 60 Hz and turn variable refresh rate off. A 50 Hz source is captured at 25 fps. All other modes, and MJPEG, use the factory settings.
On a console, also turn off the options that let video apps change the output mode (on an Xbox: Allow 24Hz and
Allow 50Hz): when a film starts, the console switches to 1080p and the capture becomes the factory's upscaled picture.

Results on one card (board `MS2131_V1.2_20230416`), with a laptop on Linux as the recorder:

- A still test pattern from a laptop: the same picture in 30 of 30 starts. Every brightness value was within 2 of the
  first start's, nothing was shifted, and a smooth grey ramp was within 2 of the pattern. That image was built
  without `--no-sharpen`, so the chip's sharpening filter changed fine detail, the same way at every start.
- Xbox Series S at 2560x1440 60 Hz (it sends 8-bit RGB), 25 minutes of a game: 44,957 frames, none lost after the first
  two, no gap over 50 ms.
- **Known limit: a torn frame now and then.** In that recording the output slipped 21 times, by 0.7 to 5 ms. Each slip
  tears one frame: its bottom 60 to 90 lines still show the frame before. The output falls behind when the recording
  PC fetches a picture late, and a busy PC makes it much worse: with a chat app redrawing its window on the recorder,
  there were about 160 corrections in 13 minutes, and 3 in the 12 minutes after it was closed. So close what you
  don't need while recording. About two thirds of the remaining slips came every 61.4 seconds; the cause is not known
  yet.
- The genlock keeps working however long the source has been on: the Xbox recordings ran past 18 minutes, where the
  frame counter that development versions between v0.1.1 and this one used stops. No release has that bug.
- Moving test pattern from a laptop at 50 Hz, captured at 25 fps: no torn frame in 500, and no genlock correction in 50
  seconds once it had locked.
- Drawing big pictures on the recording PC causes slips too: with a 1440p preview the card corrected about once a
  second (OBS) or five times a second (`capture-view`). Record with the preview off or small.
- Reading or writing the card with `ms2131.py` during a 1440p capture makes it tear briefly while it locks again.

After a capture, `./patch_1440p.py log` shows what the genlock did; please add it to a bug report.

**HDR monitors on HDMI OUT.** The factory firmware hides the monitor's HDR support from the source and doesn't pass HDR
metadata on, so the monitor stays in SDR. Build with `--hdr` to change that:

```
./patch_1440p.py new.bin new-1440p.bin --hdr
```

The source then offers HDR when the monitor supports it, and the monitor switches to HDR with it. Off by default: with
HDR on, the capture gets the HDR picture as it is, which looks washed out. Tested on one card with a laptop and a
DisplayHDR 400 monitor; at 2560x1440 60 Hz the card's 300 MHz limit keeps it to 8-bit colour.

**Extra risks:** this adds code that runs all the time, and it runs the card's memory at 210 instead of 180 MHz once
1440p has been used. Captures of many hours have not been tested. Two more limits were measured by
[open-ms2130](https://github.com/columna1/open-ms2130) on the related MS2130 and are not yet checked on the MS2131:

- The memory read timing is picked at start-up for 180 MHz and kept at 210. On their sticks fewer timings worked at
  210 MHz, and a wrong one gives noisy, fuzzy video. The tested card is exact; if yours looks noisy in 1440p, write
  your original firmware back.
- Storing all 2560 columns uses most of the memory bandwidth: a 1440p60 source needs about 344 Mpx/s, and they found
  about 355 fine and 390 broken. Keep the source at 60 Hz.

## Open firmware

[open-ms2130](https://github.com/columna1/open-ms2130) is a replacement firmware written from scratch (MIT), and it
also builds for the MS2131 (`make BOARD=ms2131`, experimental, tested on one card so far). Among other things it
captures 2560x1440 1:1 at 30, 25, 20 and 15 fps, converts full-range RGB correctly, passes the monitor's EDID on
through HDMI OUT, and changes its settings live with `open-ms2130-ctl`. Its README lists what is tested.

These tools work with it:

- Back up first with `./ms2131.py backup original.bin`: it keeps the card's serial number, which `ms213x_flash -r`
  misses.
- `./ms2131.py write open_ms2130.bin --yes` installs it, and `./ms2131.py write original.bin --yes` goes back.
- `doctor` says when the card runs open-ms2130. `patch`, `patch_1440p.py` and its `log` are for the factory firmware
  only.

Don't flash the MS2130 build onto an MS2131: HDMI OUT stays dead with it, and the card then shows up as `345f:2130`,
which `backup` and `write` only accept with `--allow-2130`.

## How it works

[docs/firmware.md](docs/firmware.md) has the firmware layout and the HID commands.

```
python3 tests/test_write.py            # simulated card, no hardware needed
python3 tests/test_patch.py
python3 tests/test_doctor.py           # fake /sys and /proc
python3 tests/test_capture_view.py     # fake /sys, ffplay and pw-dump mocked
python3 tests/test_audiocheck.py       # generated tones; skipped without numpy
python3 tests/test_log.py              # the genlock log, with made-up register values
python3 tests/test_1440p.py            # the 1440p code in a small 8051 emulator, about four minutes
```

## Roadmap

The 1440p firmware in v0.2.0 (called v7 in the notes), for cards that stay on the factory firmware, has: 480 bytes
freed by clearing RAM with a loop at start-up instead of storing the zeros, correct colours for full-range (PC) RGB,
HDR monitors on HDMI OUT (`--hdr`), and 1440p from 50 Hz sources at 25 fps. Each was tested on a card.

Not done yet:

1. Sound: fewer clicks in the USB sound, by tuning the card's 48 kHz clock to the computer's.
2. Sound: less hiss on the 3.5 mm output, by lowering the output gain instead of the level before it.

The freed bytes are used up (3 left with `--hdr`, none in the main routine), so both need room found elsewhere first.
[open-ms2130](#open-firmware) has a level setting for the 3.5 mm output in the works.

Later, if there is room:

- Lower delay at 1080p60, with a single frame buffer as in [lowlat-capture](https://github.com/eumarcodev/lowlat-capture)
- Detect copy protection (HDCP), recover from a weak HDMI signal, and show 1080i at full height

Also open:

- Real 1440p for other firmware builds. This needs someone with a card on that build to help test; open an issue if
  that is you
- Find out why the output slips every 61.44 seconds in an Xbox recording (about two thirds of the torn frames that
  are left). Not Bluetooth and not the genlock: it stayed with Bluetooth off and with the genlock inactive
- Follow up on the reports upstream: [ms213x_flash#4](https://github.com/steve-m/ms213x_flash/issues/4) (serial
  number lost on write, failed erase reported as success; the verify part is fixed upstream) and
  [ms2131-1440p-firmware#1](https://github.com/danilobreda/ms2131-1440p-firmware/issues/1) (column filter, shorter
  lines, when to write corrections)

## Credits

The flash protocol comes from [steve-m/ms213x_flash](https://github.com/steve-m/ms213x_flash) (MIT). The sharpening
switch was first described by [steve-m/ms2130_patcher](https://github.com/steve-m/ms2130_patcher) and
[danilobreda/ms2131-1440p-firmware](https://github.com/danilobreda/ms2131-1440p-firmware), which also found the way to
real 1440p: `patch_1440p.py` is based on its method, genlock and assembler (MIT).
The HDMI OUT slot for the HDR InfoFrame, which `--hdr` uses, comes from the notes of
[libre213x](https://github.com/libre213x/libre213x); none of its code is used.

No vendor firmware is included. Use your own backup.
