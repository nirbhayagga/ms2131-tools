# ms2131-tools

Back up, rename and tune cheap USB 3 HDMI capture cards built on the **MacroSilicon MS2131** (`345f:2131`).
Linux, Python 3, no packages to install.

- Change the USB video, audio and manufacturer names, and the monitor name the HDMI source sees
- Turn off the sharpening filter the chip applies to YUYV video
- Offer the source only 48 kHz 16-bit stereo, which is what the card delivers over USB
- Stop offering 4K modes
- `capture-view`: a low-latency window with picture and sound, without OBS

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
./ms2131.py backup original.bin        # keep a copy somewhere else too
./ms2131.py patch original.bin new.bin --video "MS2131 Capture" --audio "MS2131 Audio" --hdmi "HDMI Monitor" \
    --no-sharpen --audio-48k --no-4k
./ms2131.py write new.bin --yes        # about 5 minutes, do not unplug
```

Re-plug the card to start the new firmware. To go back, write `original.bin` the same way.

| Option | Effect | Limit |
|---|---|---|
| `--video`, `--audio` | USB names the computer shows | 15 characters |
| `--maker` | USB manufacturer name | 12 characters |
| `--hdmi` | monitor name the HDMI source shows | 13 characters |
| `--no-sharpen` | sharpening off for YUYV (MJPEG has none) | |
| `--audio-48k` | source may only send 48 kHz 16-bit stereo | |
| `--no-4k` | source is no longer offered 4K | |

Cards with an HDMI output pass the identity of the connected monitor on to the source. On the test card the source saw
the monitor's own name and modes, so `--hdmi`, `--audio-48k` and `--no-4k` had no effect while a monitor was connected.
Sharpening only concerns the video sent over USB.

`write` reads the flash twice first, verifies every byte afterwards, retries, and puts the old firmware back if it
cannot finish. If the USB connection drops, it waits for the card and checks the flash before erasing anything.

`./capture-view` plays the card's sound through the default output; add `--mute` for picture only. `--help` lists the
other options. It needs `ffplay`, and PipeWire for sound.

## How it works

[docs/firmware.md](docs/firmware.md) has the firmware layout and the HID commands.

```
python3 tests/test_write.py            # simulated card, no hardware needed
python3 tests/test_patch.py
```

## Roadmap

- Report the problems found in `ms213x_flash` upstream: it can erase the flash without having saved a backup, carries
  on after a failed erase, and reports success after a failed verify

## Credits

The flash protocol comes from [steve-m/ms213x_flash](https://github.com/steve-m/ms213x_flash) (MIT). The sharpening
switch was first described by [steve-m/ms2130_patcher](https://github.com/steve-m/ms2130_patcher) and
[danilobreda/ms2131-1440p-firmware](https://github.com/danilobreda/ms2131-1440p-firmware).

No vendor firmware is included. Use your own backup.
