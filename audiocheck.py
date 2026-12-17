#!/usr/bin/env python3
"""Check the capture card's sound with test tones: 997 Hz on the left, 1499 Hz on the right, both at -20 dBFS.

    audiocheck.py make <out.wav> [--seconds 300]
                                  write the tones as 48 kHz 16-bit stereo
    audiocheck.py make <out.mp4> [--seconds 300]
                                  the same tones with a black 1280x720 picture (needs ffmpeg), to play on a console
    audiocheck.py check <recording>
                                  per channel: frequency, level, crosstalk, gaps and clicks; swapped or mixed
                                  channels; clock error in ppm. Reads WAV, and with ffmpeg anything else (mp4, mkv...)
    audiocheck.py check <new.wav> --record hw:N [--seconds 310]
                                  first record the card's sound into new.wav with ffmpeg (Ctrl-C stops early),
                                  then check it

Play the tone file on the HDMI source, record the card's sound with OBS or ffmpeg, then check the recording. Silence
before and after the tone is ignored, and so are the first and last 0.5 s of the tone. check needs numpy.
"""
import argparse
import math
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from array import array

RATE, LEFT, RIGHT = 48000, 997, 1499
LEVEL = 10 ** (-20 / 20)  # peak of each tone, full scale = 1
MS = RATE // 1000         # samples per millisecond
WINDOW = 10               # ms: level windows for gaps, and blocks for following the tone
SKIP = 500                # ms of tone skipped at both ends
GAP_DB = -20              # a window this far below the median level is part of a gap
MIXED_DB = -40            # more of the other tone than this means the channels are mixed
SHOW = 10                 # gaps or clicks listed per channel


def numpy():
    try:
        import numpy
    except ImportError:
        sys.exit("check needs numpy: pip install numpy, or install your distribution's python3-numpy")
    return numpy


def one_second():
    """One second of the tones as 16-bit little-endian stereo. Both fit a whole number of times, so it repeats
    without a seam."""
    samples = array("h", (round(32767 * LEVEL * math.sin(2 * math.pi * f * n / RATE))
                          for n in range(RATE) for f in (LEFT, RIGHT)))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def write_wav(path, seconds):
    second, frames = one_second(), round(seconds * RATE)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        for _ in range(frames // RATE):
            w.writeframes(second)
        w.writeframes(second[:frames % RATE * 4])


def make(path, seconds):
    if seconds <= 0:
        sys.exit("--seconds must be more than 0")
    if os.path.exists(path):
        sys.exit(f"{path} already exists, not overwriting it")
    if path.lower().endswith(".wav"):
        write_wav(path, seconds)
    else:
        if not shutil.which("ffmpeg"):
            sys.exit("ffmpeg is needed for a video file; a .wav works without it")
        with tempfile.TemporaryDirectory() as tmp:
            wav = os.path.join(tmp, "tones.wav")
            write_wav(wav, seconds)
            cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "lavfi", "-i",
                   f"color=c=black:s=1280x720:r=30:d={seconds}", "-i", wav, "-map", "0:v", "-map", "1:a",
                   "-c:v", "h264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "256k", path]
            if subprocess.run(cmd).returncode:
                sys.exit(f"ffmpeg could not make {path}")
    print(f"Wrote {path}: {seconds:g} s, {LEFT} Hz on the left, {RIGHT} Hz on the right, at -20 dBFS")


def load(path):
    """The recording as an (n, 2) array at 48 kHz, full scale 1."""
    np = numpy()
    if not os.path.isfile(path):
        sys.exit(f"{path} not found")
    try:
        with wave.open(path, "rb") as w:
            if (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, RATE):
                data = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, 2)
                return data.astype(np.float32) / np.float32(32768)
    except (wave.Error, EOFError):
        pass  # not a WAV, or one for ffmpeg (float or 24-bit samples)
    if not shutil.which("ffmpeg"):
        sys.exit(f"ffmpeg is needed to read {path}; 16-bit 48 kHz stereo WAV files work without it")
    run = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn", "-ac", "2", "-ar", str(RATE),
                          "-f", "f32le", "-"], capture_output=True)
    if run.returncode:
        sys.exit(f"ffmpeg could not read {path}: {run.stderr.decode(errors='replace').strip()}")
    return np.frombuffer(run.stdout, "<f4").reshape(-1, 2)


def db(ratio):
    return 20 * math.log10(ratio) if ratio > 0 else -math.inf


def signed(x):
    """x with one decimal and a sign, never -0.0."""
    return f"{round(x, 1) + 0:+.1f}"


def runs(np, mask):
    """(first, last) index of each run of True values."""
    edges = np.flatnonzero(np.diff(np.concatenate([[0], mask.astype(np.int8), [0]])))
    return list(zip(edges[::2], edges[1::2] - 1))


def channel(np, y, windows):
    """y: one channel of the part to check; windows: energy of the 10 ms from each ms of it on.
    Times in the result are seconds from the start of y."""
    # Strongest tone above 20 Hz, from a Hann-windowed spectrum of up to 22 s in the middle
    m = min(len(y), 1 << 20)
    hann = np.hanning(m)
    at = (len(y) - m) // 2
    spectrum = np.abs(np.fft.rfft(y[at:at + m] * hann)) ** 2
    scale = m * np.sum(hann ** 2)

    def amplitude(f):  # peak amplitude of the tone at f Hz, from the energy within 2 Hz of it
        return 2 * math.sqrt(spectrum[max(int((f - 2) * m / RATE), 0):int((f + 2) * m / RATE) + 2].sum() / scale)

    k = int(np.argmax(spectrum[20 * m // RATE:-1])) + 20 * m // RATE
    left, mid, right = np.log(spectrum[k - 1:k + 2] + 1e-300)
    curve = left - 2 * mid + right
    rough = (k + (0.5 * (left - right) / curve if curve else 0)) * RATE / m

    # Follow the tone: its phasor for every ms, then for 10 ms blocks
    w = 2 * math.pi * rough / RATE
    step = 10000 * MS
    per_ms = np.empty(len(y) // MS, complex)
    for s in range(0, len(y), step):
        n = np.arange(s, min(s + step, len(y)))
        per_ms[s // MS:n[-1] // MS + 1] = (y[s:n[-1] + 1] * np.exp(-1j * w * n)).reshape(-1, MS).sum(1)
    blocks = per_ms.reshape(-1, WINDOW).sum(1) / (MS * WINDOW)
    level = float(np.median(2 * np.abs(blocks)))

    # Exact frequency from how fast the phase turns, leaving out the gaps
    freq, keep = rough, 2 * np.abs(blocks) > level * 10 ** (GAP_DB / 20)
    if level > 0 and keep.sum() > 1:
        t = (np.flatnonzero(keep) * WINDOW * MS + (WINDOW * MS - 1) / 2) / RATE
        freq += np.polyfit(t, np.unwrap(np.angle(blocks[keep])), 1)[0] / (2 * math.pi)
    nominal = next((f for f in (LEFT, RIGHT) if abs(freq / f - 1) < 0.01), None)
    ppm = (freq / nominal - 1) * 1e6 if nominal else None
    crosstalk = None
    if nominal and amplitude(freq) > 0:
        crosstalk = db(amplitude((LEFT + RIGHT - nominal) * freq / nominal) / amplitude(freq))

    # Gaps: 10 ms windows (1 ms apart) far below the median level
    gaps = runs(np, windows < np.median(windows) * 10 ** (GAP_DB / 10))

    # Clicks: what is left after taking out the tone, through a high-pass (second difference), far above its noise
    total = np.concatenate([[0], np.cumsum(per_ms)])
    slide = (total[WINDOW:] - total[:-WINDOW]) / (MS * WINDOW)  # phasor of the 10 ms from each ms on
    centre = np.arange(len(slide)) * MS + (WINDOW * MS - 1) / 2
    hits = []
    for s in range(0, len(y), step):
        n = np.arange(max(s - 2, 0), min(s + step, len(y)))  # 2 samples back: a click on the border counts too
        tone = 2 * (np.interp(n, centre, slide.real) * np.cos(w * n) - np.interp(n, centre, slide.imag) * np.sin(w * n))
        hp = np.abs(np.diff(y[n[0]:n[-1] + 1] - tone, 2))
        limit = max(10 * 1.4826 * float(np.median(hp)), 0.01 * level, 2 / 32768)
        hits.extend(np.flatnonzero(hp > limit) + n[0] + 1)
    near_gap = [((i - 15) * MS, (j + WINDOW + 15) * MS) for i, j in gaps]  # a gap's own edges are not clicks
    clicks, last = [], -RATE
    for h in hits:
        if not any(a <= h <= b for a, b in near_gap) and h - last > 5 * MS:
            clicks.append(h / RATE)
        last = h
    return {"freq": freq, "nominal": nominal, "ppm": ppm, "level": db(level), "crosstalk": crosstalk,
            "gaps": [(i / 1000, (j - i + WINDOW) / 1000) for i, j in gaps], "clicks": clicks}


def analyse(x):
    """x: (n, 2) samples at 48 kHz, full scale 1. Find the tone, then check each channel. Times are seconds from
    the start of x."""
    np = numpy()
    n = len(x) // MS * MS
    energy = np.square(x[:n], dtype=np.float32).reshape(-1, MS, 2).sum(1, dtype=np.float64)  # per ms and channel
    total = np.concatenate([np.zeros((1, 2)), np.cumsum(energy, 0)])
    windows = total[WINDOW:] - total[:-WINDOW]  # energy of the 10 ms from each ms on
    both = windows.sum(1)
    if not len(both) or both.max() == 0:
        raise ValueError("the recording is silent")
    on = np.flatnonzero(both > np.percentile(both, 99) / 1000)
    tone = (int(on[0]), int(on[-1]) + WINDOW)
    start = tone[0] + SKIP
    end = start + (tone[1] - SKIP - start) // WINDOW * WINDOW
    if end - start < 1000:
        raise ValueError(f"only {(tone[1] - tone[0]) / 1000:.1f} s of tone; at least 2 s are needed")
    out = {"tone": (tone[0] / 1000, tone[1] / 1000), "checked": (start / 1000, end / 1000), "channels": []}
    for ch in range(2):
        c = channel(np, x[start * MS:end * MS, ch], windows[start:end - WINDOW + 1, ch])
        c["gaps"] = [(start / 1000 + t, length) for t, length in c["gaps"]]
        c["clicks"] = [start / 1000 + t for t in c["clicks"]]
        out["channels"].append(c)
    return out


def verdict(result):
    """Return (problems, notes) as lists of short sentences."""
    left, right = result["channels"]
    problems, notes = [], []
    for name, c in (("left", left), ("right", right)):
        if c["level"] < -60:
            problems.append(f"no tone on the {name}")
        elif not c["nominal"]:
            problems.append(f"{c['freq']:.1f} Hz on the {name} is not a test tone")
        elif abs(c["level"] + 20) > 1:
            notes.append(f"the {name} is at {c['level']:.1f} dBFS instead of -20: is a volume not at 100%?")
    if any(c["crosstalk"] is not None and c["crosstalk"] > MIXED_DB for c in (left, right)):
        problems.append("left and right are mixed")
    elif (left["nominal"], right["nominal"]) == (RIGHT, LEFT):
        problems.append("left and right are swapped")
    elif left["nominal"] and left["nominal"] == right["nominal"]:
        problems.append(f"both channels carry the {left['nominal']} Hz tone")
    for name, c in (("left", left), ("right", right)):
        for what in ("gaps", "clicks"):
            if c[what]:
                problems.append(f"{len(c[what])} {what if len(c[what]) > 1 else what[:-1]} on the {name}")
    ppm = [c["ppm"] for c in (left, right) if c["ppm"] is not None]
    if ppm:
        notes.append(f"clock {signed(sum(ppm) / len(ppm))} ppm (+ means the source runs fast against the recording)")
    return problems, notes


def report(result):
    t0, t1 = result["checked"]
    print(f"Tone from {result['tone'][0]:.2f} to {result['tone'][1]:.2f} s, checked from {t0:.2f} to {t1:.2f} s")
    for name, c in zip(("Left: ", "Right:"), result["channels"]):
        if c["level"] < -60:
            print(f"{name} no tone (below -60 dBFS)")
            continue
        parts = [f"{c['freq']:.4f} Hz", "not a test tone" if c["ppm"] is None else f"{signed(c['ppm'])} ppm",
                 f"{c['level']:.1f} dBFS"]
        if c["crosstalk"] is not None:
            leak = c["crosstalk"]
            parts.append(f"crosstalk {round(leak) + 0} dB" if leak > -120 else "crosstalk below -120 dB")
        parts.append(f"{len(c['gaps']) or 'no'} gap{'' if len(c['gaps']) == 1 else 's'}")
        parts.append(f"{len(c['clicks']) or 'no'} click{'' if len(c['clicks']) == 1 else 's'}")
        print(name, ", ".join(parts))
        for start, length in c["gaps"][:SHOW]:
            print(f"    gap at {start:.3f} s, {length * 1000:.0f} ms")
        for t in c["clicks"][:SHOW]:
            print(f"    click at {t:.4f} s")
        more = max(len(c["gaps"]) - SHOW, 0) + max(len(c["clicks"]) - SHOW, 0)
        if more:
            print(f"    and {more} more")
    problems, notes = verdict(result)
    for note in notes:
        print(f"Note: {note}")
    print("Verdict: " + ("FAIL: " + "; ".join(problems) if problems else "OK"))
    return not problems


def record(device, path, seconds):
    """Record 48 kHz 16-bit stereo from an ALSA device (such as hw:2) into a new WAV file. Ctrl-C stops early and
    keeps what was recorded."""
    if seconds <= 0:
        sys.exit("--seconds must be more than 0")
    if not path.lower().endswith(".wav"):
        sys.exit("--record writes a WAV file: give the recording a name ending in .wav")
    if os.path.exists(path):
        sys.exit(f"{path} already exists, not overwriting it")
    if not shutil.which("ffmpeg"):
        sys.exit("--record needs ffmpeg")
    cmd = ["ffmpeg", "-v", "error", "-nostdin", "-n", "-f", "alsa", "-channels", "2", "-sample_rate", str(RATE),
           "-i", device, "-t", f"{seconds:g}", "-c:a", "pcm_s16le", path]
    print(f"Recording {seconds:g} s from {device} into {path}. Start the tones on the source now; Ctrl-C stops early")
    proc = subprocess.Popen(cmd)
    try:
        code = proc.wait()
    except KeyboardInterrupt:
        proc.wait()  # ffmpeg got the Ctrl-C too, and finishes the file
        code = 0
    if code or not os.path.isfile(path):
        sys.exit(f"ffmpeg could not record from {device}. ./ms2131.py doctor shows the card's hw:N")


def check(path):
    try:
        result = analyse(load(path))
    except ValueError as e:
        sys.exit(f"{path}: {e}")
    return 0 if report(result) else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("make")
    p.add_argument("output")
    p.add_argument("--seconds", type=float, default=300)
    p = sub.add_parser("check")
    p.add_argument("input")
    p.add_argument("--record", metavar="DEVICE", help="ALSA device to record into input first, such as hw:2")
    p.add_argument("--seconds", type=float, default=310, help="how long to record (default 310)")
    args = ap.parse_args()
    if args.cmd == "make":
        make(args.output, args.seconds)
    else:
        if args.record:
            record(args.record, args.input, args.seconds)
        sys.exit(check(args.input))


if __name__ == "__main__":
    main()
