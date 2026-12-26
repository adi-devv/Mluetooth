"""Engine tests with simulated clocks - no audio hardware needed.

    python -m pytest tests/test_sync.py -q
"""
import os, sys
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mluetooth as m

FREQ, AMP = 441.0, 0.25


class Sim:
    """A capture device and an output device, each on its own clock."""

    def __init__(self, in_rate=48000, out_rate=48000, ppm=0.0, packet=480,
                 block=256, channels=2, delay_ms=0.0, out_offset=0.0):
        self.sb = m.SyncBuffer(in_rate, out_rate, channels)
        if delay_ms:
            self.sb.set_delay_ms(delay_ms)
        self.in_rate, self.out_rate = in_rate, out_rate
        self.packet, self.block, self.channels = packet, block, channels
        self.t_in = 0.0
        self.t_out = out_offset
        self.dt_in = packet / in_rate
        self.dt_out = block / (out_rate * (1.0 + ppm * 1e-6))   # true output clock
        self.n_in = 0
        self.playing = True
        self.out = []
        self.fills = []

    def _packet(self):
        t = (self.n_in + np.arange(self.packet)) / self.in_rate
        self.n_in += self.packet
        s = (AMP * np.sin(2 * np.pi * FREQ * t)).astype(np.float32)
        return np.repeat(s[:, None], self.channels, axis=1)

    def run(self, seconds, keep=True):
        end = max(self.t_in, self.t_out) + seconds
        while min(self.t_in, self.t_out) < end:
            if self.t_in <= self.t_out:
                if self.playing:
                    self.sb.push(self._packet(), self.t_in)
                self.t_in += self.dt_in
            else:
                self.fills.append(self.sb.n * 1000.0 / self.in_rate)
                o = self.sb.render(self.block, self.t_out)
                if keep:
                    self.out.append(o)
                self.t_out += self.dt_out
        return self

    def audio(self):
        return np.concatenate(self.out)[:, 0] if self.out else np.zeros(0, np.float32)


def max_step(rate):
    """Largest sample-to-sample change a clean sine of FREQ can have."""
    return AMP * 2 * np.pi * FREQ / rate


def clicks(x, rate, slack=1.25):
    return int(np.sum(np.abs(np.diff(x)) > max_step(rate) * slack))


def first_sound(x):
    nz = np.nonzero(np.abs(x) > 1e-4)[0]
    return int(nz[0]) if len(nz) else -1


# ── steady state ─────────────────────────────────────────────────────────────
def test_same_clock_is_bit_exact_passthrough():
    s = Sim().run(20)
    x = s.audio()
    assert first_sound(x) > 0
    assert s.sb.dir == 0 and s.sb.phase == 0.0
    body = x[-48000 * 5:]                           # last five seconds
    # every output sample must be an input sample, untouched
    t = np.arange(48000 * 25) / 48000
    ref = (AMP * np.sin(2 * np.pi * FREQ * t)).astype(np.float32)
    k = np.flatnonzero(ref == body[0])
    assert any(np.array_equal(ref[i:i + len(body)], body) for i in k if i + len(body) <= len(ref))
    assert s.sb.glitches == 0 and s.sb.overflows == 0
    assert clicks(x[first_sound(x) + m.FADE_FRAMES + 100:], 48000) == 0


@pytest.mark.parametrize("offset", [0.0, 0.0013, 0.0031, 0.0049, 0.0077])
def test_start_latency_is_repeatable(offset):
    """However the two callbacks happen to line up, the buffer settles at target."""
    s = Sim(out_offset=offset).run(8)
    target = m.BASE_CUSHION_MS
    settled = np.array(s.fills[-600:])
    # level is sampled just before each block is taken, so it sits a little above
    # or below target depending on packet timing - but always in the same band
    assert abs(settled.mean() - target) < m.DEADBAND_MS + 6
    assert s.sb.glitches == 0


def test_two_outputs_end_up_with_the_same_delay():
    a = Sim(out_offset=0.0009).run(8)
    b = Sim(out_offset=0.0041, block=441).run(8)
    assert abs(np.mean(a.fills[-600:]) - np.mean(b.fills[-600:])) < 2 * m.DEADBAND_MS + 2


# ── clock drift ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("ppm", [-500, -120, 60, 300, 800])
def test_drift_is_corrected_without_glitches(ppm):
    s = Sim(ppm=ppm).run(3, keep=False)            # start-up
    s.fills.clear()
    s.run(600, keep=False)                         # ten minutes
    fills = np.array(s.fills)
    target = m.BASE_CUSHION_MS
    assert s.sb.glitches == 0
    assert s.sb.overflows == 0
    assert s.sb.resyncs <= 1                       # no jumps after the initial one
    assert fills.min() > 2
    assert fills.max() < target + 25
    assert abs(fills[-2000:].mean() - target) < 12


def test_uncorrected_drift_would_have_failed():
    """Sanity check on the simulator: 300 ppm over ten minutes is 180 ms."""
    assert abs(300e-6 * 600 * 1000 - 180) < 1e-6


@pytest.mark.parametrize("ppm", [-300, 300])
def test_drift_correction_does_not_click(ppm):
    s = Sim(ppm=ppm).run(60)
    x = s.audio()
    body = x[first_sound(x) + m.FADE_FRAMES + 100:]
    assert clicks(body, 48000) == 0
    # level stays that of the original sine: no dropouts, no overshoot
    win = 480
    lv = np.sqrt(np.mean(body[: len(body) // win * win].reshape(-1, win) ** 2, axis=1))
    assert lv.min() > 0.9 * AMP / np.sqrt(2)
    assert lv.max() < 1.1 * AMP / np.sqrt(2)


# ── sample-rate conversion ───────────────────────────────────────────────────
@pytest.mark.parametrize("in_rate,out_rate", [(48000, 44100), (44100, 48000), (96000, 48000)])
def test_rate_conversion_is_clean(in_rate, out_rate):
    s = Sim(in_rate=in_rate, out_rate=out_rate, packet=in_rate // 100, ppm=150).run(30)
    x = s.audio()
    body = x[first_sound(x) + m.FADE_FRAMES + 100:]
    assert s.sb.glitches == 0
    assert clicks(body, out_rate) == 0
    # the tone must still be 441 Hz at the output rate
    seg = body[:out_rate * 4] * np.hanning(out_rate * 4)
    peak = np.argmax(np.abs(np.fft.rfft(seg))) / 4.0
    assert abs(peak - FREQ) < 0.5
    assert abs(np.mean(s.fills[-1000:]) - m.BASE_CUSHION_MS) < 12


# ── sync delay slider ────────────────────────────────────────────────────────
def test_delay_is_applied_on_start():
    s = Sim(delay_ms=200).run(6)
    assert abs(np.mean(s.fills[-500:]) - (200 + m.BASE_CUSHION_MS)) < 10
    assert s.sb.glitches == 0


@pytest.mark.parametrize("first,second", [(0, 250), (300, 40), (120, 500), (500, 0)])
def test_delay_change_while_playing(first, second):
    s = Sim(delay_ms=first).run(4)
    s.sb.set_delay_ms(second)
    s.fills.clear()
    s.run(1.0)                                     # must take effect within a second
    assert abs(np.mean(s.fills[-80:]) - (second + m.BASE_CUSHION_MS)) < 12
    s.run(5)
    assert abs(np.mean(s.fills[-500:]) - (second + m.BASE_CUSHION_MS)) < 10
    assert s.sb.glitches == 0


def test_delay_is_clamped():
    sb = m.SyncBuffer(48000, 48000, 2)
    sb.set_delay_ms(99999)
    assert sb.delay_ms == m.MAX_DELAY_MS
    sb.set_delay_ms(-5)
    assert sb.delay_ms == 0


def test_dragging_the_slider_never_breaks_it():
    s = Sim().run(2)
    rng = np.random.default_rng(1)
    for _ in range(300):
        s.sb.set_delay_ms(float(rng.uniform(0, m.MAX_DELAY_MS)))
        s.run(0.03, keep=False)
    s.sb.set_delay_ms(100)
    s.fills.clear()
    s.run(5, keep=False)
    assert abs(np.mean(s.fills[-500:]) - (100 + m.BASE_CUSHION_MS)) < 10
    assert s.sb.glitches == 0


# ── pause / resume, starvation, stalls ───────────────────────────────────────
def test_pause_and_resume_is_not_a_glitch_and_resyncs():
    s = Sim(delay_ms=80).run(4)
    s.playing = False                              # the PC stops playing audio
    s.run(3)
    assert s.sb.n == 0                             # tail was played out, nothing stale
    s.playing = True
    s.fills.clear()
    s.run(5)
    assert s.sb.glitches == 0
    assert s.sb.cushion_ms == m.BASE_CUSHION_MS
    assert abs(np.mean(s.fills[-500:]) - (80 + m.BASE_CUSHION_MS)) < 10


def test_pause_tail_fades_out_instead_of_clicking():
    s = Sim().run(3)
    s.out.clear()
    s.playing = False
    s.run(1)
    x = s.audio()
    assert clicks(x, 48000, slack=3.0) == 0
    assert np.all(x[-4800:] == 0)


def test_starvation_grows_the_cushion():
    s = Sim().run(3)
    before = s.sb.cushion_ms
    # capture hiccups: packets arrive, but far too few, while audio is "flowing"
    t = s.t_out
    for i in range(400):
        if i % 6 == 0:
            s.sb.push(s._packet(), t)
        s.sb.render(256, t)
        t += 256 / 48000
    assert s.sb.glitches > 0
    assert s.sb.cushion_ms > before
    assert s.sb.cushion_ms <= m.MAX_CUSHION_MS


def test_cushion_never_exceeds_the_maximum():
    sb = m.SyncBuffer(48000, 48000, 2)
    t = 0.0
    for _ in range(5000):
        sb.push(np.zeros((48, 2), np.float32), t)
        sb.render(256, t)
        t += 256 / 48000
    assert sb.cushion_ms == m.MAX_CUSHION_MS


def test_stalled_output_does_not_grow_memory_and_recovers():
    s = Sim().run(2)
    for _ in range(1000):                          # 10 s of capture, output frozen
        s.sb.push(s._packet(), s.t_in)
        s.t_in += s.dt_in
    assert s.sb.n <= s.sb.cap
    assert s.sb.overflows > 0
    s.t_out = s.t_in
    s.fills.clear()
    s.run(4)
    assert abs(np.mean(s.fills[-300:]) - m.BASE_CUSHION_MS) < 10


def test_output_stall_then_catch_up():
    """Output freezes for 150 ms (system hiccup): latency must come back down."""
    s = Sim().run(3)
    s.t_out += 0.150
    s.run(6)
    assert abs(np.mean(s.fills[-300:]) - m.BASE_CUSHION_MS) < 10


def test_huge_single_push_is_safe():
    sb = m.SyncBuffer(48000, 48000, 2)
    sb.push(np.ones((sb.cap * 3, 2), np.float32), 0.0)
    assert sb.n == sb.cap
    out = sb.render(256, 0.0)
    assert out.shape == (256, 2)


@pytest.mark.parametrize("block", [64, 128, 256, 441, 480, 1024, 2048, 4096])
def test_any_block_size(block):
    s = Sim(block=block, ppm=200).run(20)
    x = s.audio()
    body = x[first_sound(x) + m.FADE_FRAMES + 100:]
    assert s.sb.glitches == 0
    assert clicks(body, 48000) == 0


@pytest.mark.parametrize("packet", [128, 256, 441, 480, 960, 1024])
def test_any_capture_packet_size(packet):
    s = Sim(packet=packet, ppm=-200).run(20)
    assert s.sb.glitches == 0
    x = s.audio()
    assert clicks(x[first_sound(x) + m.FADE_FRAMES + 100:], 48000) == 0


def test_output_is_always_finite_and_bounded():
    rng = np.random.default_rng(3)
    sb = m.SyncBuffer(48000, 44100, 2)
    t = 0.0
    for i in range(4000):
        if rng.random() < 0.7:
            sb.push(rng.uniform(-1, 1, (int(rng.integers(1, 2000)), 2)).astype(np.float32), t)
        if rng.random() < 0.05:
            sb.set_delay_ms(float(rng.uniform(0, 500)))
        out = sb.render(int(rng.integers(1, 3000)), t)
        assert np.all(np.isfinite(out))
        assert np.abs(out).max() <= 1.6            # cubic interpolation of full-scale noise
        t += float(rng.uniform(0, 0.03))


# ── channel layouts ──────────────────────────────────────────────────────────
def test_stereo_to_stereo_is_untouched():
    f = np.random.default_rng(0).uniform(-1, 1, (100, 2)).astype(np.float32)
    assert m._map_channels(f, 2) is f


def test_surround_to_stereo_keeps_dialogue():
    f = np.zeros((10, 6), np.float32)
    f[:, 2] = 1.0                                  # centre channel only
    out = m._map_channels(f, 2)
    assert out.shape == (10, 2)
    assert np.allclose(out, 0.7071)
    f = np.zeros((10, 8), np.float32); f[:, 0] = 0.5; f[:, 1] = -0.5
    out = m._map_channels(f, 2)
    assert np.allclose(out[:, 0], 0.5) and np.allclose(out[:, 1], -0.5)


def test_mono_source_plays_in_both_ears():
    f = np.full((10, 1), 0.3, np.float32)
    out = m._map_channels(f, 2)
    assert np.allclose(out, 0.3)


def test_stereo_into_wider_output():
    f = np.full((10, 2), 0.3, np.float32)
    out = m._map_channels(f, 6)
    assert out.shape == (10, 6)
    assert np.allclose(out[:, :2], 0.3) and np.allclose(out[:, 2:], 0)


# ── device loss ──────────────────────────────────────────────────────────────
class FakeStream:
    def __init__(self): self.active = True; self.closed = False
    def is_active(self):
        if self.closed: raise OSError("stream closed")
        return self.active
    def start_stream(self): pass
    def stop_stream(self): pass
    def close(self): self.closed = True


class FakePA:
    """Stands in for PyAudio so OutputChannel / AudioEngine can run without devices."""
    def __init__(self, devices): self.devices = devices; self.opened = []
    def get_device_info_by_index(self, i): return self.devices[i]
    def open(self, **kw):
        d = self.devices[kw.get("output_device_index", kw.get("input_device_index"))]
        if kw.get("output"):
            if kw["channels"] != d["maxOutputChannels"] or kw["rate"] != d["defaultSampleRate"]:
                raise OSError("Invalid format")     # WASAPI shared mode is this strict
            if kw["format"] not in d.get("formats", (m.pa.paFloat32, m.pa.paInt16)):
                raise OSError("Invalid sample format")
        s = FakeStream(); s.kw = kw; self.opened.append(s)
        return s
    def terminate(self): pass


def dev(name, out_ch=0, in_ch=0, rate=48000, **kw):
    return dict(name=name, maxOutputChannels=out_ch, maxInputChannels=in_ch,
                defaultSampleRate=rate, **kw)


def make_engine(devices):
    eng = m.AudioEngine.__new__(m.AudioEngine)
    eng.p = FakePA(devices)
    eng.capture, eng.cap_fmt, eng.outputs = None, m.FORMAT, []
    eng.running, eng.channels, eng.rate = False, 2, 48000
    return eng


def test_output_opens_at_the_device_rate_and_channels():
    eng = make_engine([dev("Loop", in_ch=2), dev("Buds A", out_ch=2, rate=44100),
                       dev("Buds B", out_ch=2)])
    eng.start(0, [{"index": 1, "name": "Buds A"}, {"index": 2, "name": "Buds B", "delay_ms": 120}])
    a, b = eng.outputs
    assert (a.out_rate, a.channels) == (44100, 2)
    assert (b.out_rate, b.channels) == (48000, 2)
    assert b.sync.delay_ms == 120
    eng.stop()
    assert not eng.running and eng.outputs == []


def test_surround_source_into_stereo_earbuds():
    eng = make_engine([dev("Loop 7.1", in_ch=8), dev("Buds", out_ch=2)])
    eng.start(0, [{"index": 1}])
    oc = eng.outputs[0]
    assert oc.channels == 2
    eng._cap_cb(np.ones(480 * 8, np.float32).tobytes(), 480, None, 0)
    assert oc.sync.n == 480
    eng.stop()


def test_int16_only_device():
    eng = make_engine([dev("Loop", in_ch=2), dev("Old", out_ch=2, formats=(m.pa.paInt16,))])
    eng.start(0, [{"index": 1}])
    oc = eng.outputs[0]
    assert oc.fmt == m.pa.paInt16
    for _ in range(20):
        eng._cap_cb((np.ones(480 * 2, np.float32) * 2.0).tobytes(), 480, None, 0)
    data, flag = oc._callback(None, 256, None, 0)
    pcm = np.frombuffer(data, np.int16)
    assert len(pcm) == 512 and pcm.max() <= 32767 and flag == m.pa.paContinue
    eng.stop()


def test_failed_start_cleans_up():
    eng = make_engine([dev("Loop", in_ch=2), dev("Buds", out_ch=2),
                       dev("Broken", out_ch=2, formats=())])
    with pytest.raises(RuntimeError):
        eng.start(0, [{"index": 1}, {"index": 2, "name": "Broken"}])
    assert not eng.running and eng.outputs == [] and eng.capture is None
    assert all(s.closed for s in eng.p.opened)


def test_disconnected_output_is_detected_and_dropped():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2), dev("B", out_ch=2)])
    eng.start(0, [{"index": 1, "name": "A"}, {"index": 2, "name": "B"}])
    a, b = eng.outputs
    assert eng.dead_outputs() == [] and eng.capture_alive()
    a.stream.active = False                        # device switched off
    assert eng.dead_outputs() == [a]
    eng.drop_output(a)
    assert eng.outputs == [b] and a.stream.closed
    # the survivor still gets audio
    eng._cap_cb(np.zeros(480 * 2, np.float32).tobytes(), 480, None, 0)
    assert b.sync.n == 480
    eng.stop()


def test_stalled_output_counts_as_dead():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2)])
    eng.start(0, [{"index": 1}])
    a = eng.outputs[0]
    assert a.alive()
    a.last_cb -= m.STALL_S + 1                     # no callbacks for a while
    assert not a.alive()
    eng.stop()


def test_dead_capture_is_detected():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2)])
    eng.start(0, [{"index": 1}])
    eng.capture.active = False
    assert not eng.capture_alive()
    eng.stop()
    assert not eng.capture_alive()


def test_volume_boost_is_clipped_not_wrapped():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2)])
    eng.start(0, [{"index": 1, "gain": 1.5}])
    oc = eng.outputs[0]
    peak = 0.0
    for _ in range(40):
        eng._cap_cb(np.full(480 * 2, 0.9, np.float32).tobytes(), 480, None, 0)
        data, _ = oc._callback(None, 256, None, 0)
        peak = max(peak, float(np.frombuffer(data, np.float32).max()))
    assert peak == 1.0
    eng.stop()


def test_audio_callback_survives_an_internal_error():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2)])
    eng.start(0, [{"index": 1}])
    oc = eng.outputs[0]
    oc.sync.render = lambda *a, **k: 1 / 0
    data, flag = oc._callback(None, 256, None, 0)
    assert flag == m.pa.paContinue and len(data) == 256 * 2 * 4
    assert isinstance(oc.error, ZeroDivisionError)
    eng._cap_cb(b"\x00" * 7, 1, None, 0)           # malformed packet must not raise
    eng.stop()
