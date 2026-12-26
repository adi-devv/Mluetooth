"""End-to-end check on real WASAPI devices, silently.

Plays a test signal into one virtual output device, lets the Mluetooth engine
capture that device's loopback and re-render it to a second virtual device,
then records the second device's loopback and measures what arrived:
level, added latency, and dropouts.

Needs two silent virtual output devices (e.g. Steam Streaming Speakers /
Steam Streaming Microphone, or VB-CABLE). Nothing is played out loud.

    python tests/e2e_virtual.py [--seconds 20] [--delay-ms 0]
"""
import argparse, os, sys, time, threading
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyaudiowpatch as pa
import mluetooth as m

VIRTUAL_HINTS = ("steam streaming", "cable input", "vb-audio", "virtual")


def find_virtual_pairs(p):
    """[(output_index, loopback_index, name)] for silent virtual devices."""
    wasapi = p.get_host_api_info_by_type(pa.paWASAPI)["index"]
    outs, loops = {}, {}
    for i in range(p.get_device_count()):
        d = p.get_device_info_by_index(i)
        if d["hostApi"] != wasapi:
            continue
        name = d["name"]
        if not any(h in name.lower() for h in VIRTUAL_HINTS):
            continue
        if d.get("isLoopbackDevice"):
            loops[name.replace(" [Loopback]", "")] = i
        elif d["maxOutputChannels"] > 0:
            outs[name] = i
    return [(outs[n], loops[n], n) for n in outs if n in loops]


def run(seconds=20.0, delay_ms=0.0, freq=441.0, verbose=True):
    p = pa.PyAudio()
    pairs = find_virtual_pairs(p)
    if len(pairs) < 2:
        p.terminate()
        return {"skipped": "need two silent virtual output devices"}
    (src_out, src_loop, src_name), (dst_out, dst_loop, dst_name) = pairs[0], pairs[1]
    rate = int(p.get_device_info_by_index(src_out)["defaultSampleRate"])
    rec_rate = int(p.get_device_info_by_index(dst_loop)["defaultSampleRate"])
    rec_ch = int(p.get_device_info_by_index(dst_loop)["maxInputChannels"]) or 2

    # --- player: continuous sine with a sharp burst marker every second -----
    state = {"n": 0}
    def play_cb(_i, frames, _t, _s):
        n = state["n"]
        t = (n + np.arange(frames)) / rate
        sig = 0.25 * np.sin(2 * np.pi * freq * t)
        state["n"] = n + frames
        out = np.repeat(sig[:, None], 2, axis=1).astype(np.float32)
        return (out.tobytes(), pa.paContinue)
    player = p.open(format=pa.paFloat32, channels=2, rate=rate, output=True,
                    output_device_index=src_out, frames_per_buffer=2048,
                    stream_callback=play_cb)

    # --- recorder on the destination device's loopback ----------------------
    rec, rec_lock = [], threading.Lock()
    def rec_cb(data, _f, _t, _s):
        with rec_lock:
            rec.append(np.frombuffer(data, dtype=np.float32).copy())
        return (None, pa.paContinue)
    recorder = p.open(format=pa.paFloat32, channels=rec_ch, rate=rec_rate, input=True,
                      input_device_index=dst_loop, frames_per_buffer=480,
                      stream_callback=rec_cb)

    eng = m.AudioEngine()
    # the engine owns its own PyAudio instance; indices are the same
    time.sleep(0.5)
    eng.start(src_loop, [{"index": dst_out, "gain": 1.0, "delay_ms": delay_ms}])
    t0 = time.time()
    samples = []
    while time.time() - t0 < seconds:
        time.sleep(0.5)
        oc = eng.outputs[0]
        samples.append(oc.sync.fill_ms())
    stats = eng.stats() if hasattr(eng, "stats") else None
    eng.stop(); eng.terminate()
    time.sleep(0.3)
    recorder.stop_stream(); recorder.close()
    player.stop_stream(); player.close()
    p.terminate()

    with rec_lock:
        x = np.concatenate(rec) if rec else np.zeros(0, dtype=np.float32)
    x = x.reshape(-1, rec_ch)[:, 0]
    # ignore the first second (start-up) and the tail
    body = x[rec_rate: len(x) - rec_rate // 2]
    res = {"src": src_name, "dst": dst_name, "rate": rate, "rec_rate": rec_rate,
           "recorded_s": round(len(x) / rec_rate, 2)}
    if len(body) < rec_rate:
        res["error"] = "nothing recorded"
        return res
    res["rms"] = float(np.sqrt(np.mean(body ** 2)))
    # dropouts: 5 ms windows whose level falls far below the sine's level
    win = rec_rate // 200
    nwin = len(body) // win
    lv = np.sqrt(np.mean(body[: nwin * win].reshape(nwin, win) ** 2, axis=1))
    ref = np.median(lv)
    res["dropout_windows"] = int(np.sum(lv < 0.5 * ref))
    res["dropout_ms"] = res["dropout_windows"] * 5
    # clicks: a pure sine has a bounded sample-to-sample step
    step = np.abs(np.diff(body))
    max_step = 0.25 * 2 * np.pi * freq / rec_rate * 1.6
    res["clicks"] = int(np.sum(step > max_step))
    res["buffer_ms_min"] = round(min(samples), 1)
    res["buffer_ms_max"] = round(max(samples), 1)
    res["buffer_ms_first"] = round(samples[1], 1)
    res["buffer_ms_last"] = round(samples[-1], 1)
    if stats: res["stats"] = stats
    return res


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=20.0)
    ap.add_argument("--delay-ms", type=float, default=0.0)
    a = ap.parse_args()
    r = run(a.seconds, a.delay_ms)
    for k, v in r.items():
        print(f"{k:18} {v}")
    bad = r.get("error") or r.get("dropout_windows", 0) > 2 or r.get("clicks", 0) > 2
    sys.exit(1 if bad else 0)
