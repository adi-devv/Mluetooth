"""Mluetooth - play your PC's audio to multiple Bluetooth earbuds at once.

Clean dark/light UI: horizontal earbud cards, dropdown source selector.
Windows-only. Uses WASAPI loopback via PyAudioWPatch.
"""

import os, re, sys, json, time, threading
import numpy as np

try:
    import pyaudiowpatch as pa
except ImportError:
    print("pip install PyAudioWPatch numpy"); sys.exit(1)

if getattr(sys, "frozen", False):
    _mp = getattr(sys, "_MEIPASS", "")
    for _v, _s in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
        _p = os.path.join(_mp, _s)
        if os.path.isdir(_p): os.environ[_v] = _p

FORMAT = pa.paFloat32
# Windows moves audio in 10 ms periods. Capturing in its native packets and
# feeding each output one period at a time is what keeps playback click-free;
# smaller blocks (this used to be 256 frames) starve the device now and then.
CAP_CHUNK = 0          # 0 = whatever packet size Windows delivers
OUT_BLOCK_MS = 10

# Sync delay the user can add per earbud.
MAX_DELAY_MS = 500
# Safety buffer per earbud. Starts small for low latency and grows by itself
# (never past MAX_CUSHION_MS) on a PC that cannot keep up, instead of crackling.
BASE_CUSHION_MS = 40
MAX_CUSHION_MS = 150
CUSHION_STEP_MS = 10
# Clock-drift correction. Every device runs on its own clock, so each buffer is
# steered back to its target by playing a hair faster or slower (inaudible).
DEADBAND_MS = 4        # leave the audio untouched while this close to target
FAST_BAND_MS = 15      # further out than this, correct at RATE_FAST
JUMP_MS = 60           # further out than this, jump straight to target
RATE_SLOW = 0.001      # 0.1 % speed change
RATE_FAST = 0.004
SMOOTH_S = 1.5         # averaging time of the buffer-level measurement
GLITCH_GAP_S = 0.06    # ran dry although packets came at least this often = PC too slow
PAUSE_GAP_S = 0.05     # no captured audio for this long = playback paused for a moment
FADE_FRAMES = 96       # fade-in after a gap, so resuming does not click
STALL_S = 2.0          # an output that has not asked for audio this long is gone


def _map_channels(frames, out_ch):
    """Fit captured frames (n, in_ch) to an output with out_ch channels."""
    in_ch = frames.shape[1]
    if in_ch == out_ch:
        return frames
    if in_ch > out_ch:
        if out_ch == 1:
            return frames[:, :2].mean(axis=1, keepdims=True)
        out = frames[:, :out_ch].copy()
        if out_ch == 2 and in_ch >= 6:
            # 5.1 / 7.1 source into stereo earbuds: keep the centre (dialogue).
            out += 0.7071 * frames[:, 2:3]
        return out
    out = np.zeros((frames.shape[0], out_ch), dtype=np.float32)
    if in_ch == 1:
        out[:, :min(2, out_ch)] = frames
    else:
        out[:, :in_ch] = frames
    return out


class Cushion:
    """Size of the safety buffer, shared by every output of one session: when a
    slow PC needs more, all earbuds get the same extra, so they stay in step."""

    def __init__(self):
        self.ms = float(BASE_CUSHION_MS)

    def grow(self):
        self.ms = min(self.ms + CUSHION_STEP_MS, MAX_CUSHION_MS)


class SyncBuffer:
    """Audio queue between the capture device and one output device.

    Holds a steady amount of audio (cushion + the user's sync delay), converts
    sample rate, and corrects clock drift. No audio hardware in here, so it can
    be tested with simulated clocks. Frames are stored at the capture rate.
    """

    def __init__(self, in_rate, out_rate, channels, cushion=None):
        self.cushion = cushion or Cushion()
        self.in_rate = int(in_rate)
        self.out_rate = int(out_rate)
        self.channels = channels
        self.base = self.in_rate / self.out_rate
        self.exact = self.in_rate == self.out_rate
        self.cap = int(self.in_rate * (MAX_DELAY_MS + MAX_CUSHION_MS + 1000) / 1000)
        self.ring = np.zeros((self.cap, channels), dtype=np.float32)
        self.r = 0                      # read position in the ring
        self.n = 0                      # frames stored
        self.prev = np.zeros((1, channels), dtype=np.float32)
        self.phase = 0.0                # fractional read position
        self.delay_ms = 0.0
        self.filling = True             # holding silence until the target is reached
        self.force = False              # jump to target on the next render
        self.avg = None                 # smoothed fill level
        self.dir = 0                    # drift correction: +1 faster, -1 slower
        self.fade = 0
        self.last_push = -1e9
        self.packet = 0                 # largest captured packet seen
        self.dry_at = None              # when the buffer last ran empty
        self.glitches = 0               # ran dry while audio was flowing
        self.overflows = 0              # had to drop audio because the output stalled
        self.resyncs = 0                # jumps to target
        self.lock = threading.Lock()

    @property
    def cushion_ms(self):
        return self.cushion.ms

    # -- ring helpers (call with the lock held) -----------------------------
    def _write(self, frames):
        k = len(frames)
        if k >= self.cap:
            frames = frames[-self.cap:]
            k = self.cap
            self.r = self.n = 0
        over = self.n + k - self.cap
        if over > 0:
            self._skip(over)
            self.overflows += 1
        w = (self.r + self.n) % self.cap
        first = min(k, self.cap - w)
        self.ring[w:w + first] = frames[:first]
        if first < k:
            self.ring[:k - first] = frames[first:]
        self.n += k

    def _peek(self, k):
        end = self.r + k
        if end <= self.cap:
            return self.ring[self.r:end]
        return np.concatenate((self.ring[self.r:], self.ring[:end - self.cap]))

    def _skip(self, k):
        self.r = (self.r + k) % self.cap
        self.n -= k

    def _target(self, n=0):
        ms = self.in_rate / 1000.0
        # The level swings by one captured packet plus one output block, so the
        # cushion can never usefully be smaller than that.
        swing = min(self.packet + int(n * self.base) + int(2 * ms), int(MAX_CUSHION_MS * ms))
        return int(self.delay_ms * ms) + max(int(self.cushion_ms * ms), swing)

    # -- public --------------------------------------------------------------
    def set_delay_ms(self, ms):
        with self.lock:
            self.delay_ms = float(min(max(ms, 0.0), MAX_DELAY_MS))
            self.force = True

    def fill_ms(self):
        with self.lock:
            return self.n * 1000.0 / self.in_rate

    def push(self, frames, now=None):
        if now is None:
            now = time.monotonic()
        with self.lock:
            gap = now - self.last_push
            if self.dry_at is not None:
                if gap < GLITCH_GAP_S:
                    # packets kept coming and we still ran out: this PC needs
                    # a bigger cushion (a pause would have left a longer gap)
                    self.glitches += 1
                    self.cushion.grow()
                self.dry_at = None
            elif not self.filling and gap > PAUSE_GAP_S:
                # Playback paused for a moment. An earbud with a long sync delay
                # plays through such a gap from its buffer, which would leave it
                # with less delay than the user set: put the silence back in.
                quiet = int((gap - len(frames) / self.in_rate) * self.in_rate)
                if quiet > 0:
                    self._write(np.zeros((min(quiet, self.cap), self.channels), dtype=np.float32))
            self._write(frames)
            self.last_push = now
            self.packet = max(self.packet, min(len(frames), self.in_rate // 20))

    def render(self, n, now=None):
        """Next n output frames as float32 (n, channels)."""
        if now is None:
            now = time.monotonic()
        with self.lock:
            return self._render(n, now)

    def _render(self, n, now):
        out = np.zeros((n, self.channels), dtype=np.float32)
        if n <= 0:
            return out
        fill = self.n
        target = self._target(n)
        floor = int(n * self.base) + 4          # least needed to play one block
        resync = False

        if self.force:
            # the sync delay was changed: jump there (a refill already aims at it)
            self.force = False
            resync = not self.filling

        if self.filling:
            if fill < max(target, floor):
                return out
            # Audio arrives in packets, so the level saws up and down around its
            # average. We are at a peak right now: keep half a packet extra so
            # the average lands on target.
            keep = max(target + min(self.packet // 2, fill - target), floor)
            self._skip(max(0, fill - keep))
            fill = self.n
            self.filling = False
            self.avg, self.dir, self.phase = None, 0, 0.0
            self.prev = self._peek(1).copy()
            self.fade = FADE_FRAMES

        # smoothed level, and how far it is from where it should be
        if self.avg is None:
            self.avg = float(fill)
        else:
            a = 1.0 - np.exp(-n / (self.out_rate * SMOOTH_S))
            self.avg += a * (fill - self.avg)
        err = self.avg - target
        ms = self.in_rate / 1000.0
        if abs(err) > JUMP_MS * ms:
            resync = True                       # too far off to steer back gently

        if self.dir == 0:
            if abs(err) > DEADBAND_MS * ms:
                self.dir = 1 if err > 0 else -1
        elif err * self.dir <= 0:
            self.dir = 0
        adj = self.dir * (RATE_FAST if abs(err) > FAST_BAND_MS * ms else RATE_SLOW)

        if self.exact and self.dir == 0 and self.phase == 0.0:
            # on target: pass the audio through untouched
            if fill < n:
                return self._ran_dry(out, fill, now)
            x = self._peek(n)
            out[:] = x
            self.prev = x[-1:].copy()
            self._skip(n)
        else:
            if self.exact and self.dir == 0:
                # correction finished: land exactly on a whole frame so the
                # untouched path above takes over again
                c = n if self.phase < 0.5 else n + 1
                ratio = (c - self.phase) / n
                landing = True
            else:
                ratio = self.base * (1.0 + adj)
                c = int(self.phase + ratio * n)
                landing = False
            pos = self.phase + ratio * np.arange(n)
            idx = pos.astype(np.int64)
            need = max(int(idx[-1]) + 3, c)
            if fill < need:
                return self._ran_dry(out, fill, now)
            f = (pos - idx).astype(np.float32)[:, None]
            w = np.concatenate((self.prev, self._peek(need)))
            p0, p1, p2, p3 = w[idx], w[idx + 1], w[idx + 2], w[idx + 3]
            # 4-point (Catmull-Rom) interpolation
            out[:] = p1 + 0.5 * f * (p2 - p0 + f * (2 * p0 - 5 * p1 + 4 * p2 - p3
                                                    + f * (3 * (p1 - p2) + p3 - p0)))
            if c > 0:
                self.prev = w[c:c + 1].copy()
            self._skip(c)
            self.phase = 0.0 if landing else (self.phase + ratio * n) - c

        if self.fade > 0:
            k = min(self.fade, n)
            start = FADE_FRAMES - self.fade
            out[:k] *= (np.arange(start, start + k, dtype=np.float32) / FADE_FRAMES)[:, None]
            self.fade -= k
        if resync:
            self._resync(out, target, floor)
        return out

    def _resync(self, out, target, floor):
        """Jump straight to the target level. This block fades out and the next
        one fades in, so the jump is a soft dip instead of a click."""
        k = min(FADE_FRAMES, len(out))
        out[-k:] *= np.linspace(1.0, 0.0, k, dtype=np.float32)[:, None]
        self.resyncs += 1
        keep = max(target, floor)
        if self.n > keep:
            self._skip(self.n - keep)
            self.prev = self._peek(1).copy()
        elif self.n < target:
            self.filling = True
        self.fade = FADE_FRAMES
        self.avg, self.dir, self.phase = None, 0, 0.0

    def _ran_dry(self, out, fill, now):
        """Not enough audio for a full block: fade out what is left, then refill.

        Whether this was a pause or a hiccup is decided in push(): audio that
        comes back straight away means the cushion was too small."""
        k = min(fill, len(out))
        if k:
            out[:k] = self._peek(k) * np.linspace(1.0, 0.0, k, dtype=np.float32)[:, None]
        self._skip(fill)
        self.dry_at = now
        self.filling = True
        self.avg, self.dir, self.phase = None, 0, 0.0
        return out


class OutputChannel:
    """One output device: a SyncBuffer plus the audio stream that drains it."""

    def __init__(self, p, device_index, in_channels, in_rate, name="", cushion=None):
        self.index = device_index
        self.name = name
        self.gain = 1.0
        self.fmt = FORMAT
        self.error = None
        self.underflows = 0             # times Windows ran out of audio from us
        self.last_cb = time.monotonic()
        self.stream, self.fmt, self.out_rate, self.channels = self._open(
            p, device_index, in_channels, in_rate)
        self.sync = SyncBuffer(in_rate, self.out_rate, self.channels, cushion)

    def _open(self, p, index, in_channels, in_rate):
        info = p.get_device_info_by_index(index)
        dev_rate = int(info["defaultSampleRate"])
        dev_ch = int(info["maxOutputChannels"]) or 2
        ch_opts = list(dict.fromkeys([min(in_channels, dev_ch), dev_ch, 2, 1]))
        rate_opts = list(dict.fromkeys([dev_rate, in_rate]))
        last = None
        for ch in ch_opts:
            for fmt in (pa.paFloat32, pa.paInt16):
                for rate in rate_opts:
                    try:
                        s = p.open(format=fmt, channels=ch, rate=rate,
                                   output=True, output_device_index=index,
                                   frames_per_buffer=rate * OUT_BLOCK_MS // 1000,
                                   start=False,
                                   stream_callback=self._callback)
                        return s, fmt, rate, ch
                    except Exception as e:
                        last = e
        raise RuntimeError(f"Cannot open {self.name or f'device #{index}'}: {last}")

    def start(self):
        self.last_cb = time.monotonic()
        self.stream.start_stream()

    def push(self, frames):
        self.sync.push(_map_channels(frames, self.channels))

    def set_delay_ms(self, ms):
        self.sync.set_delay_ms(ms)

    def _callback(self, in_data, frame_count, time_info, status):
        now = time.monotonic()
        self.last_cb = now
        if status:
            self.underflows += 1
        try:
            out = self.sync.render(frame_count, now)
            g = self.gain
            if g != 1.0:
                out *= g
                if g > 1.0:
                    np.clip(out, -1.0, 1.0, out=out)
        except Exception as e:           # never let the audio thread die
            self.error = e
            out = np.zeros((frame_count, self.channels), dtype=np.float32)
        if self.fmt == pa.paInt16:
            out = (np.clip(out, -1.0, 1.0) * 32767.0).astype(np.int16)
        return (out.tobytes(), pa.paContinue)

    def alive(self, now=None):
        """False once the device is gone (unplugged, out of range, switched off)."""
        if now is None:
            now = time.monotonic()
        try:
            if not self.stream.is_active():
                return False
        except Exception:
            return False
        return now - self.last_cb < STALL_S

    def close(self):
        for fn in (self.stream.stop_stream, self.stream.close):
            try: fn()
            except Exception: pass


class AudioEngine:
    def __init__(self):
        self.p = pa.PyAudio()
        self.capture = None
        self.cap_fmt = FORMAT
        self.outputs = []
        self.failed = []                # names of outputs skipped by a tolerant start
        self.running = False
        self.channels = 2
        self.rate = 48000

    def loopback_devices(self):
        return [(d["index"], d["name"]) for d in self.p.get_loopback_device_info_generator()]

    def default_loopback_index(self):
        try: return self.p.get_default_wasapi_loopback()["index"]
        except Exception: return None

    def output_devices(self):
        try: wasapi = self.p.get_host_api_info_by_type(pa.paWASAPI)["index"]
        except Exception: wasapi = None
        res = []
        for i in range(self.p.get_device_count()):
            d = self.p.get_device_info_by_index(i)
            if d["maxOutputChannels"] > 0 and not d.get("isLoopbackDevice", False):
                if wasapi is None or d["hostApi"] == wasapi:
                    res.append((i, d["name"]))
        return res

    def refresh(self):
        """Re-scan devices (Windows only reports new ones after a restart of the audio layer)."""
        if self.running: return
        try: self.p.terminate()
        except Exception: pass
        self.p = pa.PyAudio()

    def start(self, capture_index, out_specs, tolerant=False):
        """Open everything and start playing. tolerant=True skips outputs that
        cannot be opened (their names go to self.failed) as long as one works."""
        info = self.p.get_device_info_by_index(capture_index)
        self.channels = int(info["maxInputChannels"]) or 2
        self.rate = int(info["defaultSampleRate"])
        self.outputs, self.capture, self.failed = [], None, []
        cushion = Cushion()
        try:
            for spec in out_specs:
                try:
                    oc = OutputChannel(self.p, spec["index"], self.channels, self.rate,
                                       spec.get("name", ""), cushion)
                except Exception:
                    if not tolerant: raise
                    self.failed.append(spec.get("name", ""))
                    continue
                oc.gain = spec.get("gain", 1.0)
                oc.set_delay_ms(spec.get("delay_ms", 0))
                self.outputs.append(oc)
            if not self.outputs:
                raise RuntimeError("No output device could be opened")
            last = None
            for fmt in (pa.paFloat32, pa.paInt16):
                try:
                    self.cap_fmt = fmt
                    self.capture = self.p.open(
                        format=fmt, channels=self.channels, rate=self.rate,
                        input=True, input_device_index=capture_index,
                        frames_per_buffer=CAP_CHUNK, start=False,
                        stream_callback=self._cap_cb)
                    break
                except Exception as e:
                    last = e; self.capture = None
            if not self.capture:
                raise RuntimeError(f"Cannot open source {info['name']}: {last}")
            for oc in self.outputs: oc.start()
            self.capture.start_stream()
        except Exception:
            for oc in self.outputs: oc.close()
            self.outputs = []
            if self.capture:
                try: self.capture.close()
                except Exception: pass
                self.capture = None
            raise
        self.running = True

    def _cap_cb(self, in_data, frame_count, time_info, status):
        try:
            if self.cap_fmt == pa.paInt16:
                frames = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
            else:
                frames = np.frombuffer(in_data, dtype=np.float32)
            if frames.size:
                frames = frames.reshape(-1, self.channels)
                for oc in list(self.outputs): oc.push(frames)
        except Exception:
            pass                         # never let the audio thread die
        return (None, pa.paContinue)

    def capture_alive(self):
        try: return bool(self.capture) and self.capture.is_active()
        except Exception: return False

    def dead_outputs(self):
        now = time.monotonic()
        return [oc for oc in self.outputs if not oc.alive(now)]

    def drop_output(self, oc):
        """Stop sending to one output (it disconnected); the rest keep playing."""
        if oc in self.outputs:
            self.outputs = [o for o in self.outputs if o is not oc]
            oc.close()

    def stats(self):
        return [{"name": oc.name, "fill_ms": round(oc.sync.fill_ms(), 1),
                 "cushion_ms": oc.sync.cushion_ms, "glitches": oc.sync.glitches,
                 "overflows": oc.sync.overflows, "resyncs": oc.sync.resyncs,
                 "underflows": oc.underflows,
                 "rate": oc.out_rate, "channels": oc.channels}
                for oc in self.outputs]

    def stop(self):
        self.running = False
        if self.capture:
            try: self.capture.stop_stream()
            except Exception: pass
            try: self.capture.close()
            except Exception: pass
            self.capture = None
        for oc in self.outputs: oc.close()
        self.outputs = []

    def terminate(self):
        self.stop()
        try: self.p.terminate()
        except Exception: pass


def _draw_headphones(size, color):
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    S = size * 4
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    lw = max(2, int(S * 0.075))
    d.arc([S*0.17, S*0.16, S*0.83, S*0.86], start=180, end=360, fill=color, width=lw)
    cw, ch, ly = S*0.205, S*0.34, S*0.45
    d.rounded_rectangle([S*0.12, ly, S*0.12+cw, ly+ch], radius=cw*0.45, fill=color)
    d.rounded_rectangle([S*0.88-cw, ly, S*0.88, ly+ch], radius=cw*0.45, fill=color)
    return img.resize((size, size), Image.LANCZOS)


def _draw_icon(kind, size, color):
    """Small toolbar icons (sun, moon, refresh), drawn so they look the same on
    every PC instead of depending on which symbol fonts are installed."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    import math
    S = size * 4
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c, lw = S / 2, max(2, int(S * 0.09))
    if kind == "sun":
        r = S * 0.2
        d.ellipse([c - r, c - r, c + r, c + r], fill=color)
        for k in range(8):
            a = math.pi * k / 4
            d.line([c + math.cos(a) * S * 0.32, c + math.sin(a) * S * 0.32,
                    c + math.cos(a) * S * 0.44, c + math.sin(a) * S * 0.44],
                   fill=color, width=lw)
    elif kind == "moon":
        r = S * 0.36
        d.ellipse([c - r, c - r, c + r, c + r], fill=color)
        o = S * 0.2
        d.ellipse([c - r + o, c - r - o * 0.55, c + r + o, c + r - o * 0.55], fill=(0, 0, 0, 0))
    elif kind == "refresh":
        r = S * 0.32
        d.arc([c - r, c - r, c + r, c + r], start=20, end=290, fill=color, width=lw)
        a = math.radians(290)
        px, py = c + r * math.cos(a), c + r * math.sin(a)
        tx, ty = -math.sin(a), math.cos(a)               # direction of travel
        nx, ny = math.cos(a), math.sin(a)
        h = S * 0.17
        d.polygon([(px + tx * h * 1.25, py + ty * h * 1.25),
                   (px + nx * h, py + ny * h), (px - nx * h, py - ny * h)], fill=color)
    return img.resize((size, size), Image.LANCZOS)


def pretty_name(name):
    s = name.replace("[Loopback]", "").strip()
    s = re.sub(r"\s*\(#\d+\)\s*$", "", s)
    m = re.match(r"^([A-Za-z ]+?)\s*\((.+)\)\s*$", s)
    if m:
        role, dev = m.group(1).strip(), m.group(2).strip()
        dev = re.sub(r"\(R\)|\(TM\)", "", dev).strip()
        dev = re.sub(r"\s+", " ", dev)
        dev = re.sub(r"^\d+- ", "", dev)          # Windows' "2- " after re-pairing
        if not dev:
            return role
        if "realtek" in dev.lower() and role.lower().startswith("speak"):
            return "Laptop Speakers"
        if "hands-free" in dev.lower():
            return f"{dev} (call)"
        return dev
    return re.sub(r"\s+", " ", s).strip()


# ── settings, device helpers ────────────────────────────────────────────────
DEFAULT_DEVICE = {"on": False, "vol": 100.0, "delay": 0.0}
# Outputs that are never somebody's earbuds: not switched on automatically.
NOT_EARBUDS = ("steam streaming", "cable", "virtual", "voicemeeter", "(call)",
               # screens and TVs
               "nvidia", "hdmi", "display audio", "high definition audio",
               # the PC's own speakers and headphone jack
               "laptop speakers", "realtek", "conexant", "synaptics", "smartaudio")


def config_dir():
    base = os.environ.get("MLUETOOTH_CONFIG_DIR")
    if not base:
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "Mluetooth")
    return base


def _num(v, lo, hi, default):
    if isinstance(v, bool):
        return default
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return min(max(v, lo), hi)


def clean_device(d):
    d = d if isinstance(d, dict) else {}
    return {"on": d.get("on") is True,
            "vol": _num(d.get("vol"), 0.0, 150.0, 100.0),
            "delay": _num(d.get("delay"), 0.0, float(MAX_DELAY_MS), 0.0)}


def load_settings(path=None):
    """Saved choices. A missing or damaged file just means defaults."""
    out = {"theme": "dark", "source": "", "devices": {}}
    try:
        with open(path or os.path.join(config_dir(), "settings.json"), encoding="utf-8-sig") as f:
            raw = json.load(f)
        if raw.get("theme") in ("dark", "light"):
            out["theme"] = raw["theme"]
        if isinstance(raw.get("source"), str):
            out["source"] = raw["source"]
        if isinstance(raw.get("devices"), dict):
            out["devices"] = {str(k): clean_device(v) for k, v in raw["devices"].items()}
    except Exception:
        pass
    return out


def save_settings(data, path=None):
    """Write settings without ever leaving a half-written file. Returns success."""
    tmp = None
    try:
        path = path or os.path.join(config_dir(), "settings.json")
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            if tmp and os.path.exists(tmp): os.remove(tmp)
        except Exception:
            pass
        return False


def log_error(text):
    try:
        os.makedirs(config_dir(), exist_ok=True)
        with open(os.path.join(config_dir(), "error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text.rstrip() + "\n")
    except Exception:
        pass


def is_hands_free(name):
    """The low-quality call-mode twin of a Bluetooth earbud. Playing to it drags
    the earbud out of stereo, so it is never offered."""
    return "hands-free" in name.lower()


def auto_pick(labels, source_label, limit=2):
    """First run: which outputs to switch on. Only things that look like earbuds."""
    picks = []
    for lbl in labels:
        low = lbl.lower()
        if lbl == source_label or any(h in low for h in NOT_EARBUDS):
            continue
        picks.append(lbl)
    return picks[:limit]


def output_count():
    """How many playback devices Windows has right now (cheap; -1 if unknown).
    A change means something was connected or disconnected."""
    try:
        import ctypes
        return int(ctypes.windll.winmm.waveOutGetNumDevs())
    except Exception:
        return -1


_instance_mutex = None

def single_instance():
    """False if Mluetooth is already running (two copies would double the audio)."""
    global _instance_mutex
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        _instance_mutex = k32.CreateMutexW(None, False, "Mluetooth-single-instance")
        return k32.GetLastError() != 183         # ERROR_ALREADY_EXISTS
    except Exception:
        return True


# ── GUI ──────────────────────────────────────────────────────────────────────
def run_gui(script=None):
    """Build and run the window. `script(api)` is for automated tests: it is
    called once the window is up and gets the app's own controls."""
    try:
        import customtkinter as ctk
    except Exception as e:
        print(f"pip install customtkinter  ({e})"); return
    from tkinter import messagebox

    # Every color is a (light, dark) tuple so a single set_appearance_mode()
    # call swaps the whole UI — CustomTkinter re-renders tuples automatically.
    BG         = ("#EEF1F8", "#080C14")   # window background
    SURFACE    = ("#FFFFFF", "#0E1420")   # raised surfaces (dropdown, pills)
    CARD_OFF   = ("#FFFFFF", "#111827")   # card inactive
    CARD_ON    = ("#EAF1FF", "#0F1E3D")   # card active — blue tint
    B_OFF      = ("#DDE3F0", "#1E2A3A")   # border inactive
    B_ON       = ("#2563EB", "#2563EB")   # border active — electric blue
    ICON_BG    = ("#EAF1FF", "#0F1E3D")   # icon circle bg (off)
    ICON_BG_ON = ("#D6E4FF", "#0A1F4A")   # icon circle bg (on)
    INK        = ("#16213D", "#E2E8FF")   # primary text
    SUB        = ("#5A6A8C", "#7B8DB8")   # secondary text
    MUTED      = ("#9AA5BD", "#3D4E6B")   # tertiary / dim text
    ACCENT     = ("#2563EB", "#2563EB")   # electric blue (brand)
    ACCENT_H   = ("#1D4ED8", "#1D4ED8")
    ACCENT_G   = ("#2563EB", "#3B82F6")   # value text
    GREEN      = ("#10B981", "#10B981")   # live indicator
    RED        = ("#EF4444", "#EF4444")
    RED_H      = ("#DC2626", "#DC2626")
    TROUGH     = ("#E2E7F2", "#1E2A3A")   # slider track
    SEP        = ("#E6EAF3", "#1A2540")   # separators
    ICON_ACCENT = "#2563EB"               # plain string for PIL-drawn glyphs

    settings = load_settings()
    appearance = [settings["theme"]]
    ctk.set_appearance_mode(appearance[0])
    engine = AudioEngine()
    src_map   = {}
    out_state = settings["devices"]       # per-earbud choices, keyed by name
    out_cards = []
    first_build = [True]
    errors = []                           # dialogs shown (collected in test runs)
    save_job = [None]
    last_count = [output_count()]
    lost_count = [None]                   # device count when an earbud dropped out
    lost_labels = set()                   # earbuds that dropped out while playing
    restart_at = [None]                   # when to restart to pick one back up
    retries = [0]
    last_tick = [time.monotonic()]

    def alert(msg):
        errors.append(msg)
        if script is None:
            messagebox.showerror("Mluetooth", msg)

    def save_now():
        save_job[0] = None
        settings["theme"] = appearance[0]
        save_settings(settings)

    def schedule_save():
        if save_job[0] is None:
            save_job[0] = root.after(400, save_now)

    CARD_W, CARD_H, GAP = 214, 324, 12

    root = ctk.CTk()
    root.title("Mluetooth")
    root.resizable(True, False)
    root.configure(fg_color=BG)
    try:
        from PIL import ImageTk
        _wi = _draw_headphones(64, ICON_ACCENT)
        if _wi is not None:
            root._icon_ref = ImageTk.PhotoImage(_wi)
            root.iconphoto(True, root._icon_ref)
    except Exception:
        pass
    root.withdraw()

    def _show():
        import tkinter as tk
        root.update(); root.update_idletasks()
        w = root.winfo_reqwidth()
        h = root.winfo_reqheight()
        x = max(0, (root.winfo_screenwidth()  - w) // 2)
        y = max(0, (root.winfo_screenheight() - 48 - h) // 2)
        # Position only. The size is left to the contents, so the window always
        # fits its cards exactly (on any display scaling) and follows them when
        # earbuds appear or disappear.
        tk.Wm.wm_geometry(root, "")
        tk.Wm.wm_geometry(root, f"+{x}+{y}")
        root.deiconify()
    root.after(90, _show)

    fT     = ctk.CTkFont("Segoe UI", 20, "bold")
    fSub   = ctk.CTkFont("Segoe UI", 11)
    fB     = ctk.CTkFont("Segoe UI", 12)
    fD     = ctk.CTkFont("Segoe UI", 13, "bold")
    fVal   = ctk.CTkFont("Segoe UI", 12, "bold")
    fLbl   = ctk.CTkFont("Segoe UI", 10)
    fBtn   = ctk.CTkFont("Segoe UI", 13, "bold")
    fSec   = ctk.CTkFont("Segoe UI", 9,  "bold")

    def sl(**kw):
        return dict(progress_color=ACCENT, button_color=ACCENT_G,
                    button_hover_color="#60A5FA", fg_color=TROUGH,
                    height=14, button_length=0, **kw)

    def clickable(widget, fn, event="<Button-1>"):
        try: widget.configure(cursor="hand2")
        except Exception: pass
        try: widget.bind(event, fn)
        except Exception: pass

    PX = 20

    # ── top bar ──────────────────────────────────────────────────────────────
    bar = ctk.CTkFrame(root, fg_color="transparent")
    bar.pack(fill="x", padx=PX, pady=(18, 0))

    brand = ctk.CTkFrame(bar, fg_color="transparent")
    brand.pack(side="left")
    _hdr = _draw_headphones(30, ICON_ACCENT)
    if _hdr is not None:
        _hdr_img = ctk.CTkImage(light_image=_hdr, dark_image=_hdr, size=(30, 30))
        ctk.CTkLabel(brand, image=_hdr_img, text="").pack(side="left", padx=(0, 11))
    titbox = ctk.CTkFrame(brand, fg_color="transparent")
    titbox.pack(side="left")
    ctk.CTkLabel(titbox, text="Mluetooth", font=fT, text_color=INK).pack(anchor="w")
    ctk.CTkLabel(titbox, text="Multi-device Bluetooth audio",
                 font=fSub, text_color=MUTED).pack(anchor="w")

    btn_frame = ctk.CTkFrame(bar, fg_color="transparent")
    btn_frame.pack(side="right")

    def icon_img(kind):
        light, dark = _draw_icon(kind, 18, SUB[0]), _draw_icon(kind, 18, SUB[1])
        if light is None or dark is None:
            return None
        return ctk.CTkImage(light_image=light, dark_image=dark, size=(18, 18))

    ICONS = {k: icon_img(k) for k in ("sun", "moon", "refresh")}
    FALLBACK = {"sun": "☀", "moon": "☾", "refresh": "↻"}

    def icon_btn(parent, kind, cmd=None):
        img = ICONS.get(kind)
        return ctk.CTkButton(parent, text="" if img else FALLBACK.get(kind, kind),
                             image=img, width=38, height=34, corner_radius=10,
                             font=fBtn, fg_color=SURFACE, hover_color=CARD_ON,
                             text_color=SUB, border_width=1, border_color=B_OFF,
                             command=cmd)

    def theme_icon():
        # shows the mode a click switches to
        return "sun" if appearance[0] == "dark" else "moon"

    def toggle_theme():
        appearance[0] = "light" if appearance[0] == "dark" else "dark"
        ctk.set_appearance_mode(appearance[0])
        k = theme_icon()
        theme_btn.configure(image=ICONS.get(k), text="" if ICONS.get(k) else FALLBACK[k])
        schedule_save()

    help_btn = icon_btn(btn_frame, "?", lambda: show_help())
    help_btn.pack(side="left", padx=(0, 10))
    theme_btn = icon_btn(btn_frame, theme_icon(), toggle_theme)
    theme_btn.pack(side="left", padx=(0, 10))
    refresh_btn = icon_btn(btn_frame, "refresh")
    refresh_btn.pack(side="left", padx=(0, 10))
    toggle_btn = ctk.CTkButton(btn_frame, text="▶  Start", width=120, height=34,
                               corner_radius=10, font=fBtn,
                               fg_color=ACCENT, hover_color=ACCENT_H, text_color="#fff")
    toggle_btn.pack(side="left")

    # ── source + status row ────────────────────────────────────────────────────
    mid = ctk.CTkFrame(root, fg_color="transparent")
    mid.pack(fill="x", padx=PX, pady=(16, 0))

    ctk.CTkLabel(mid, text="SOURCE", font=fSec, text_color=SUB).pack(
        side="left", padx=(2, 10), pady=(4, 0))
    src_var = ctk.StringVar(value="")
    src_menu = ctk.CTkOptionMenu(mid, variable=src_var, values=[""],
                                 width=240, height=36, corner_radius=10,
                                 fg_color=SURFACE, button_color=SURFACE,
                                 button_hover_color=CARD_ON,
                                 dropdown_fg_color=SURFACE,
                                 dropdown_hover_color=CARD_ON,
                                 text_color=INK, dropdown_text_color=INK,
                                 font=fB, dropdown_font=fB, anchor="w",
                                 command=lambda _: on_source_change())
    src_menu.pack(side="left")

    status_pill = ctk.CTkFrame(mid, fg_color=SURFACE, corner_radius=10, height=36,
                               border_width=1, border_color=B_OFF)
    status_pill.configure(width=270)
    status_pill.pack(side="right", pady=0, padx=(16, 0))
    status_pill.pack_propagate(False)
    dot = ctk.CTkLabel(status_pill, text="●", font=fSub, text_color=MUTED, width=12)
    dot.pack(side="left", padx=(12, 4))
    status_lbl = ctk.CTkLabel(status_pill, text="Ready", font=fB, text_color=SUB, anchor="w")
    status_lbl.pack(side="left", padx=(0, 14))

    def short(label, n=18):
        return label if len(label) <= n else label[:n - 1].rstrip() + "…"

    # divider
    ctk.CTkFrame(root, fg_color=SEP, height=1).pack(fill="x", padx=PX, pady=(16, 0))

    # ── section caption + quick actions ─────────────────────────────────────────
    sec = ctk.CTkFrame(root, fg_color="transparent")
    sec.pack(fill="x", padx=PX, pady=(14, 0))
    ctk.CTkLabel(sec, text="PLAY TO", font=fSec, text_color=SUB).pack(side="left")
    ctk.CTkLabel(sec, text="tap an earbud to stream to it",
                 font=fSub, text_color=MUTED).pack(side="left", padx=(10, 0))

    count_lbl = ctk.CTkLabel(sec, text="", font=fSec, text_color=ACCENT_G)
    count_lbl.pack(side="right")
    none_btn = ctk.CTkButton(sec, text="None", width=52, height=26, corner_radius=8,
                             font=fLbl, fg_color="transparent", hover_color=CARD_ON,
                             text_color=SUB, border_width=1, border_color=B_OFF,
                             command=lambda: set_all(False))
    none_btn.pack(side="right", padx=(8, 14))
    all_btn = ctk.CTkButton(sec, text="All", width=52, height=26, corner_radius=8,
                            font=fLbl, fg_color="transparent", hover_color=CARD_ON,
                            text_color=SUB, border_width=1, border_color=B_OFF,
                            command=lambda: set_all(True))
    all_btn.pack(side="right")

    # ── device cards row ─────────────────────────────────────────────────────
    # Plain frame: the window grows to fit all cards (right pad is PX-GAP so the
    # last card's trailing gap evens the side margins).
    cards_wrap = ctk.CTkFrame(root, fg_color="transparent")
    cards_wrap.pack(fill="x", padx=(PX, PX - GAP), pady=(12, 22))
    # keeps the window at least three cards wide, so it does not jump around
    # when there are only one or two earbuds
    ctk.CTkFrame(root, fg_color="transparent", height=1,
                 width=3 * (CARD_W + GAP)).pack(padx=(PX, PX - GAP))

    placeholder = ctk.CTkLabel(cards_wrap,
                               text="No earbuds found.\nConnect them in Windows, then press  ↻",
                               font=fB, text_color=MUTED, justify="center")

    # ── helpers ─────────────────────────────────────────────────────────────────
    def labelize(pairs):
        counts, res = {}, []
        for name, idx in pairs:
            counts[name] = counts.get(name, 0) + 1
            lbl = name if counts[name] == 1 else f"{name} ({counts[name]})"
            res.append((lbl, idx, name))
        return res

    def rebuild_sources():
        src_map.clear()
        pairs = labelize([(pretty_name(n), i) for i, n in engine.loopback_devices()
                          if not is_hands_free(n)])
        for lbl, idx, pretty in pairs:
            src_map[lbl] = (idx, pretty)
        labels = [l for l, _, _ in pairs]
        src_menu.configure(values=labels or [""])
        if settings["source"] in src_map:
            src_var.set(settings["source"])       # the user's own choice wins
        if src_var.get() not in src_map:
            di = engine.default_loopback_index()
            sp = next((l for l, i, p in pairs if "laptop" in p.lower() or "speaker" in p.lower()), None)
            default = sp or next((l for l, i, p in pairs if i == di), labels[0] if labels else "")
            src_var.set(default)

    def update_count():
        n = sum(1 for cd in out_cards if not cd["hidden"] and cd["sw"].get())
        count_lbl.configure(text=f"{n} selected" if n else "none selected")

    def make_card(idx, label, pretty):
        s = out_state[label]

        card = ctk.CTkFrame(cards_wrap, fg_color=CARD_OFF, corner_radius=16,
                            border_width=2, border_color=B_OFF,
                            width=CARD_W, height=CARD_H)
        card.pack(side="left", padx=(0, GAP), pady=2)
        card.pack_propagate(False)

        # ── icon ────────────────────────────────────────────────────────────
        icon_wrap = ctk.CTkFrame(card, fg_color=ICON_BG, corner_radius=15,
                                 width=56, height=56)
        icon_wrap.pack(anchor="center", pady=(22, 0))
        icon_wrap.pack_propagate(False)
        _ear = _draw_headphones(30, ICON_ACCENT)
        icon_lbl = ctk.CTkLabel(icon_wrap, text="🎧" if _ear is None else "", font=fT)
        if _ear is not None:
            _eimg = ctk.CTkImage(light_image=_ear, dark_image=_ear, size=(30, 30))
            icon_lbl.configure(image=_eimg)
            icon_lbl._ref = _eimg
        icon_lbl.place(relx=0.5, rely=0.5, anchor="center")

        # ── device name (full name, wraps to 2 lines) ───────────────────────
        name_lbl = ctk.CTkLabel(card, text=label, font=fD, text_color=SUB,
                                wraplength=CARD_W - 28, justify="center", height=38)
        name_lbl.pack(pady=(12, 0), padx=14)

        # ── on/off (compact inline switch) ───────────────────────────────────
        sw_row = ctk.CTkFrame(card, fg_color="transparent")
        sw_row.pack(pady=(10, 0))
        sw_off_lbl = ctk.CTkLabel(sw_row, text="Off", font=fLbl, text_color=MUTED,
                                  width=24, anchor="e")
        sw_off_lbl.pack(side="left", padx=(0, 6))
        sw = ctk.CTkSwitch(sw_row, text="", progress_color=ACCENT, button_color="#fff",
                           fg_color=MUTED, switch_width=42, switch_height=22, width=42)
        sw.pack(side="left")
        sw_on_lbl = ctk.CTkLabel(sw_row, text="On", font=fLbl, text_color=MUTED,
                                 width=24, anchor="w")
        sw_on_lbl.pack(side="left", padx=(6, 0))
        sw.select() if s["on"] else sw.deselect()

        # separator
        ctk.CTkFrame(card, fg_color=SEP, height=1).pack(fill="x", padx=16, pady=(14, 0))

        # ── volume ──────────────────────────────────────────────────────────
        vh = ctk.CTkFrame(card, fg_color="transparent")
        vh.pack(fill="x", padx=16, pady=(12, 2))
        ctk.CTkLabel(vh, text="VOLUME", font=fSec, text_color=MUTED, anchor="w").pack(side="left")
        vol_lbl = ctk.CTkLabel(vh, text=f"{int(s['vol'])}%", font=fVal,
                               text_color=ACCENT_G, anchor="e")
        vol_lbl.pack(side="right")
        vol = ctk.CTkSlider(card, from_=0, to=150, number_of_steps=150, **sl())
        vol.set(s["vol"])
        vol.pack(fill="x", padx=16, pady=(0, 4))

        # ── sync ────────────────────────────────────────────────────────────
        dh = ctk.CTkFrame(card, fg_color="transparent")
        dh.pack(fill="x", padx=16, pady=(10, 2))
        ctk.CTkLabel(dh, text="SYNC DELAY", font=fSec, text_color=MUTED, anchor="w").pack(side="left")
        delay_lbl = ctk.CTkLabel(dh, text=f"{int(s['delay'])} ms", font=fVal,
                                 text_color=ACCENT_G, anchor="e")
        delay_lbl.pack(side="right")
        delay = ctk.CTkSlider(card, from_=0, to=MAX_DELAY_MS,
                              number_of_steps=MAX_DELAY_MS, **sl())
        delay.set(s["delay"])
        delay.pack(fill="x", padx=16, pady=(0, 16))

        cd = {"idx": idx, "label": label, "pretty": pretty, "card": card, "sw": sw,
              "vol": vol, "delay": delay, "oc": None, "hidden": False,
              "lost": False, "name_lbl": name_lbl}

        def _style():
            on = bool(sw.get())
            card.configure(border_color=B_ON if on else B_OFF,
                           fg_color=CARD_ON if on else CARD_OFF)
            name_lbl.configure(text_color=INK if on else SUB)
            icon_wrap.configure(fg_color=ICON_BG_ON if on else ICON_BG)
            sw_off_lbl.configure(text_color=MUTED if on else ACCENT_G)
            sw_on_lbl.configure(text_color=ACCENT_G if on else MUTED)

        def sync_state(*_):
            s["on"] = bool(sw.get()); _style(); update_count(); schedule_save()

        def toggle(_=None):
            if engine.running: return
            sw.deselect() if sw.get() else sw.select()
            sync_state()

        def on_vol(v):
            s["vol"] = float(v)
            vol_lbl.configure(text=f"{int(float(v))}%")
            if cd["oc"]: cd["oc"].gain = float(v) / 100.0
            schedule_save()

        def apply_delay():
            cd["delay_job"] = None
            if cd["oc"]: cd["oc"].set_delay_ms(s["delay"])

        def on_delay(v):
            s["delay"] = float(v)
            delay_lbl.configure(text=f"{int(float(v))} ms")
            schedule_save()
            # applied once the slider rests, so dragging does not chop the audio
            if cd.get("delay_job") is not None:
                root.after_cancel(cd["delay_job"])
            cd["delay_job"] = root.after(120, apply_delay)

        sw.configure(command=sync_state)
        vol.configure(command=on_vol)
        delay.configure(command=on_delay)
        # the icon + name double as a big tap target for the on/off toggle
        for w in (icon_wrap, icon_lbl, name_lbl, sw_off_lbl, sw_on_lbl):
            clickable(w, toggle)
        # double-click a value to reset it
        clickable(vol_lbl, lambda _=None: (vol.set(100), on_vol(100)), "<Double-Button-1>")
        clickable(delay_lbl, lambda _=None: (delay.set(0), on_delay(0)), "<Double-Button-1>")
        cd["sync"] = sync_state
        cd["style"] = _style
        cd["on_vol"], cd["on_delay"] = on_vol, on_delay
        _style()
        return cd

    def apply_source_filter(*_):
        cur_pretty = src_map.get(src_var.get(), (None, ""))[1]
        for cd in out_cards:
            cd["card"].pack_forget()
        visible = 0
        for cd in out_cards:
            if cd["pretty"] == cur_pretty:
                cd["hidden"] = True
            else:
                cd["card"].pack(side="left", padx=(0, GAP), pady=2)
                cd["hidden"] = False
                visible += 1
        if out_cards and visible == 0:
            placeholder.configure(
                text="The selected Source is your only earbud.\nPick a different Source above.")
            placeholder.pack(pady=40, padx=40)
        else:
            placeholder.pack_forget()
        update_count()

    def on_source_change():
        settings["source"] = src_var.get()
        schedule_save()
        apply_source_filter()

    def rebuild_outputs():
        for cd in out_cards: cd["card"].destroy()
        out_cards.clear()
        pairs = labelize([(pretty_name(n), i) for i, n in engine.output_devices()
                          if not is_hands_free(n)])
        labels = [l for l, _, _ in pairs]
        seen_before = any(l in out_state for l in labels)
        for lbl in labels:
            out_state.setdefault(lbl, dict(DEFAULT_DEVICE))
        if first_build[0] and pairs:
            # nothing remembered for these devices yet: switch on the earbuds
            if not seen_before:
                for lbl in auto_pick(labels, src_var.get()):
                    out_state[lbl]["on"] = True
            first_build[0] = False
        if not pairs:
            placeholder.configure(
                text="No earbuds found.\nConnect them in Windows, then press  ↻")
            placeholder.pack(pady=40, padx=40)
            update_count(); return
        placeholder.pack_forget()
        for lbl, idx, pretty in pairs:
            out_cards.append(make_card(idx, lbl, pretty))
        apply_source_filter()

    def refresh_devices(note="Refreshed"):
        if engine.running: return
        n = output_count()            # read first: a device arriving during the
        engine.refresh()              # scan then still triggers the next refresh
        rebuild_sources()
        rebuild_outputs()
        last_count[0] = n
        lost_count[0] = None
        status_lbl.configure(text=note)

    def set_all(on):
        if engine.running: return
        for cd in out_cards:
            if cd["hidden"]: continue
            cd["sw"].select() if on else cd["sw"].deselect()
            cd["sync"]()
        update_count()

    def set_ui(running):
        toggle_btn.configure(text="■  Stop" if running else "▶  Start",
                             fg_color=RED if running else ACCENT,
                             hover_color=RED_H if running else ACCENT_H)
        src_menu.configure(state="disabled" if running else "normal")
        for cd in out_cards:
            cd["sw"].configure(state="disabled" if running else "normal")
        for b in (refresh_btn, theme_btn, all_btn, none_btn):
            b.configure(state="disabled" if running else "normal")
        dot.configure(text_color=GREEN if running else MUTED)

    def playing_text():
        n = len(engine.outputs)
        return f"Playing to {n} earbud{'s' if n != 1 else ''}"

    def mark_lost(cd):
        cd["oc"], cd["lost"] = None, True
        cd["name_lbl"].configure(text=f"{cd['label']}\nDisconnected", text_color=RED)
        lost_labels.add(cd["label"])
        status_lbl.configure(text=f"{short(cd['label'])} disconnected")
        dot.configure(text_color=RED)

    def on_start(quiet=False):
        """Start playing. quiet=True (automatic restarts) reports in the status
        line instead of a dialog, and carries on without an earbud that will
        not open. Returns True if audio is running."""
        if engine.running: return True
        say = (lambda m: status_lbl.configure(text=m.splitlines()[0])) if quiet else alert
        entry = src_map.get(src_var.get())
        if not entry:
            say("Pick an audio source."); return False
        cap_idx = entry[0]
        specs, slots = [], []
        for cd in out_cards:
            if not cd["hidden"] and cd["sw"].get():
                specs.append({"index": cd["idx"], "name": cd["label"],
                              "gain": cd["vol"].get() / 100.0,
                              "delay_ms": cd["delay"].get()})
                slots.append(cd)
        if not specs:
            say("Turn on at least one earbud to play to."); return False
        try:
            engine.start(cap_idx, specs, tolerant=quiet)
        except Exception as e:
            log_error(f"start failed: {e}")
            # most often a device that went away since the list was built
            refresh_devices("Device list updated")
            say("Could not start - check your earbuds.\n"
                "A device may have been disconnected. The device list has been "
                "updated; press Start again.")
            return False
        by_index = {oc.index: oc for oc in engine.outputs}
        set_ui(True)
        status_lbl.configure(text=playing_text())
        for cd in slots:
            cd["oc"] = by_index.get(cd["idx"])
            if cd["oc"] is None:
                mark_lost(cd)                    # listed by Windows but would not open
        return True

    def on_stop():
        engine.stop()
        for cd in out_cards:
            cd["oc"] = None
            if cd["lost"]:
                cd["lost"] = False
                cd["name_lbl"].configure(text=cd["label"])
                cd["style"]()
        lost_labels.clear()
        restart_at[0], lost_count[0] = None, None
        set_ui(False)
        status_lbl.configure(text="Stopped")

    def auto_restart():
        """An earbud dropped out and something has connected since: start again
        so it is picked back up without the user doing anything."""
        wanted = set(lost_labels)
        on_stop()
        refresh_devices()
        if not on_start(quiet=True):
            return
        present = {cd["label"] for cd in out_cards}
        wont_open = {l for l in wanted if l in lost_labels}
        absent = wanted - present
        if wont_open and retries[0] < 2:
            # Windows lists it but it is not ready yet: try again shortly
            retries[0] += 1
            restart_at[0] = time.monotonic() + 3.0
        else:
            retries[0] = 0
        if absent or wont_open:
            lost_labels.update(absent)
            lost_count[0] = output_count()       # keep waiting for it

    def monitor():
        """Runs a few times a second: notices devices coming and going."""
        try:
            now = time.monotonic()
            froze = now - last_tick[0] > 3.0     # PC slept, or the app was held up
            last_tick[0] = now
            n = output_count()
            if not engine.running:
                if n != last_count[0]:
                    refresh_devices("Devices updated")
            elif froze:
                # give the streams one tick to show they are still alive
                for oc in engine.outputs: oc.last_cb = now
            elif not engine.capture_alive():
                on_stop()
                refresh_devices("Source disconnected - stopped")
            else:
                for oc in engine.dead_outputs():
                    engine.drop_output(oc)
                    for cd in out_cards:
                        if cd["oc"] is oc:
                            mark_lost(cd)
                            lost_count[0] = n
                if not engine.outputs:
                    on_stop()
                    refresh_devices("Earbuds disconnected - stopped")
                elif restart_at[0] is not None:
                    if now >= restart_at[0]:
                        restart_at[0] = None
                        auto_restart()
                elif lost_labels and lost_count[0] is not None:
                    if n < lost_count[0]:
                        lost_count[0] = n
                    elif n > lost_count[0]:
                        # something connected; give Windows a moment to finish
                        # setting it up, then restart to pick it up
                        restart_at[0] = now + 1.5
        except Exception as e:
            log_error(f"monitor: {e!r}")
        root.after(700, monitor)

    def on_close():
        if save_job[0] is not None:
            try: root.after_cancel(save_job[0])
            except Exception: pass
        save_now()
        engine.terminate()
        root.destroy()

    def on_tk_error(exc, val, tb):
        import traceback
        log_error("".join(traceback.format_exception(exc, val, tb)))
        errors.append(f"internal: {val!r}")
        try: status_lbl.configure(text="Error - details in error.log")
        except Exception: pass

    root.report_callback_exception = on_tk_error
    toggle_btn.configure(command=lambda: on_stop() if engine.running else on_start())
    refresh_btn.configure(command=refresh_devices)
    root.protocol("WM_DELETE_WINDOW", on_close)

    rebuild_sources()
    rebuild_outputs()
    root.after(700, monitor)
    if script is not None:
        api = dict(root=root, engine=engine, cards=out_cards, settings=settings,
                   src_var=src_var, src_map=src_map, status=status_lbl, errors=errors,
                   start=on_start, stop=on_stop, refresh=refresh_devices,
                   source_changed=on_source_change, toggle_theme=toggle_theme,
                   set_all=set_all, save=save_now, close=on_close, monitor=monitor,
                   last_count=last_count, lost_count=lost_count)
        root.after(400, lambda: script(api))
    root.mainloop()


def main():
    if "--list" in sys.argv:
        eng = AudioEngine()
        for i, n in eng.loopback_devices(): print(f"[{i}] {pretty_name(n)}")
        eng.terminate()
    elif "--selftest" in sys.argv:
        eng = AudioEngine()
        cap = eng.default_loopback_index()
        outs = eng.output_devices()
        if cap is not None and outs:
            eng.start(cap, [{"index": outs[0][0], "gain": 0.0}])
            time.sleep(1.5); eng.stop(); print("OK")
        else:
            print("FAILED: no audio source or output device found")
        eng.terminate()
    else:
        if not single_instance():
            try:
                from tkinter import messagebox, Tk
                r = Tk(); r.withdraw()
                messagebox.showinfo("Mluetooth", "Mluetooth is already running.")
                r.destroy()
            except Exception:
                pass
            return
        try:
            run_gui()
        except Exception:
            import traceback
            log_error(traceback.format_exc())
            raise


if __name__ == "__main__":
    main()
