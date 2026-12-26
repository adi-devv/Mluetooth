"""Regression tests for problems found in review - simulated, no hardware.

    python -m pytest tests/test_review_fixes.py -q
"""
import os, sys
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mluetooth as m
from test_sync import Sim, FakePA, dev, make_engine, clicks, first_sound, AMP


class Pair:
    """Two earbuds fed by one capture device, sharing a cushion like the app."""

    def __init__(self, delay_a=0.0, delay_b=200.0):
        cushion = m.Cushion()
        self.a = m.SyncBuffer(48000, 48000, 2, cushion)
        self.b = m.SyncBuffer(48000, 48000, 2, cushion)
        self.a.set_delay_ms(delay_a)
        self.b.set_delay_ms(delay_b)
        self.t = 0.0
        self.n = 0
        self.outs = {"a": [], "b": []}

    def run(self, seconds, playing=True):
        end = self.t + seconds
        while self.t < end:
            if playing:
                x = np.full((480, 2), 0.25, np.float32)
                x[:, 0] = np.arange(self.n, self.n + 480)      # sample counter = timeline
                self.n += 480
                self.a.push(x, self.t); self.b.push(x, self.t)
            for name, sb in (("a", self.a), ("b", self.b)):
                self.outs[name].append(sb.render(480, self.t + 0.004)[:, 0])
            self.t += 0.010

    def offset_ms(self):
        """How far B currently plays behind A, measured on the audio itself."""
        a, b = self.outs["a"][-1], self.outs["b"][-1]
        ia, ib = a[np.nonzero(a)[0][-1]], b[np.nonzero(b)[0][-1]]
        return (ia - ib) / 48.0


# ── shared cushion ───────────────────────────────────────────────────────────
def test_cushion_growth_does_not_shift_one_earbud_against_the_other():
    p = Pair(0, 200)
    p.run(3)
    before = p.offset_ms()
    assert abs(before - 200) < 12
    # the PC is too slow for a while: only the short-delay earbud runs dry
    for _ in range(4):
        p.a.render(480 * 6, p.t)                      # A is asked for more than it has
        p.run(0.3)
    assert p.a.glitches > 0 and p.b.glitches == 0
    assert p.a.cushion_ms == p.b.cushion_ms > m.BASE_CUSHION_MS
    p.run(40)
    assert abs(p.offset_ms() - before) < 12


def test_engine_outputs_share_one_cushion():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2), dev("B", out_ch=2)])
    eng.start(0, [{"index": 1}, {"index": 2}])
    a, b = eng.outputs
    assert a.sync.cushion is b.sync.cushion
    eng.stop()
    eng.start(0, [{"index": 1}])
    assert eng.outputs[0].sync.cushion is not a.sync.cushion   # fresh each session
    eng.stop()


# ── short pauses ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("gap", [0.06, 0.1, 0.15])
def test_short_pause_keeps_the_sync_delay(gap):
    p = Pair(0, 200)
    p.run(3)
    p.t += 0                                           # (pause starts)
    p.run(gap, playing=False)
    p.run(4)
    assert abs(p.offset_ms() - 200) < 12
    assert p.b.resyncs <= 1                            # no jump (mute) after resuming


def test_short_pause_is_not_counted_as_a_slow_pc():
    p = Pair(0, 200)
    p.run(3)
    for _ in range(10):
        p.run(0.08, playing=False)
        p.run(0.5)
    assert p.a.glitches == 0 and p.b.glitches == 0
    assert p.a.cushion_ms == m.BASE_CUSHION_MS


def test_long_pause_then_resume_restores_the_delay():
    p = Pair(0, 300)
    p.run(3)
    p.run(2.0, playing=False)
    p.run(4)
    assert abs(p.offset_ms() - 300) < 12


# ── delay changes are soft ───────────────────────────────────────────────────
@pytest.mark.parametrize("first,second", [(0, 50), (200, 20), (100, 400)])
def test_delay_change_does_not_click(first, second):
    s = Sim(delay_ms=first).run(3)
    s.out.clear()
    s.sb.set_delay_ms(second)
    s.run(2)
    x = s.audio()
    # a hard cut of this sine could step by up to AMP; a faded one cannot
    assert np.abs(np.diff(x)).max() < AMP * 0.25
    assert s.sb.glitches == 0


def test_level_jump_recovery_does_not_click():
    s = Sim().run(3)
    s.out.clear()
    s.t_out += 0.150                                   # output froze for 150 ms
    s.run(6)
    assert np.abs(np.diff(s.audio())).max() < AMP * 0.25


def test_zero_frames_requested_is_harmless():
    sb = m.SyncBuffer(48000, 48000, 2)
    assert sb.render(0, 0.0).shape == (0, 2)


# ── channels ─────────────────────────────────────────────────────────────────
def test_mono_output_gets_both_channels():
    f = np.zeros((10, 2), np.float32)
    f[:, 1] = 0.8                                      # right channel only
    out = m._map_channels(f, 1)
    assert out.shape == (10, 1) and np.allclose(out, 0.4)


# ── engine start ─────────────────────────────────────────────────────────────
class BadStartPA(FakePA):
    """Opens fine, but the capture stream refuses to start."""
    def open(self, **kw):
        s = super().open(**kw)
        if kw.get("input"):
            def boom(): raise OSError("device busy")
            s.start_stream = boom
        return s


def test_failure_while_starting_streams_leaves_nothing_running():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2)])
    eng.p = BadStartPA(eng.p.devices)
    with pytest.raises(OSError):
        eng.start(0, [{"index": 1}])
    assert not eng.running and eng.outputs == [] and eng.capture is None
    assert all(s.closed for s in eng.p.opened)


def test_tolerant_start_skips_an_output_that_will_not_open():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2),
                       dev("B", out_ch=2, formats=())])
    eng.start(0, [{"index": 1, "name": "A"}, {"index": 2, "name": "B"}], tolerant=True)
    assert eng.running and [o.name for o in eng.outputs] == ["A"]
    assert eng.failed == ["B"]
    eng.stop()


def test_tolerant_start_still_fails_when_nothing_opens():
    eng = make_engine([dev("Loop", in_ch=2), dev("B", out_ch=2, formats=())])
    with pytest.raises(RuntimeError):
        eng.start(0, [{"index": 1, "name": "B"}], tolerant=True)
    assert not eng.running


def test_strict_start_reports_the_bad_output():
    eng = make_engine([dev("Loop", in_ch=2), dev("A", out_ch=2),
                       dev("B", out_ch=2, formats=())])
    with pytest.raises(RuntimeError, match="B"):
        eng.start(0, [{"index": 1, "name": "A"}, {"index": 2, "name": "B"}])
    assert not eng.running and eng.outputs == []
