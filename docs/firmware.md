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
