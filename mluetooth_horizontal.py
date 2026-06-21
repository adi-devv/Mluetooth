"""Mluetooth - play your PC's audio to multiple Bluetooth earbuds at once.

Horizontal card layout: each output device is a column card side-by-side.
Windows-only. Uses WASAPI loopback capture via PyAudioWPatch.

Usage:
    python mluetooth_horizontal.py
    python mluetooth_horizontal.py --list
    python mluetooth_horizontal.py --selftest
"""

import os
import re
import sys
import time
import threading

import numpy as np

try:
    import pyaudiowpatch as pa
except ImportError:
    print("Missing dependency. Run:  pip install PyAudioWPatch numpy")
    sys.exit(1)

if getattr(sys, "frozen", False):
    _meipass = getattr(sys, "_MEIPASS", "")
    for _var, _sub in (("TCL_LIBRARY", "tcl8.6"), ("TK_LIBRARY", "tk8.6")):
        _p = os.path.join(_meipass, _sub)
        if os.path.isdir(_p):
            os.environ[_var] = _p

FORMAT = pa.paFloat32
CHUNK = 256
BASE_CUSHION_MS = 0
MAX_DELAY_MS = 500


def _resample(frames, in_rate, out_rate):
    if in_rate == out_rate or frames.shape[0] == 0:
        return frames
    n_in = frames.shape[0]
    n_out = max(1, int(round(n_in * out_rate / in_rate)))
    x_in = np.linspace(0.0, 1.0, n_in, endpoint=False)
    x_out = np.linspace(0.0, 1.0, n_out, endpoint=False)
    out = np.empty((n_out, frames.shape[1]), dtype=np.float32)
    for c in range(frames.shape[1]):
        out[:, c] = np.interp(x_out, x_in, frames[:, c])
    return out


def pretty_name(name):
    s = name.replace("[Loopback]", "").strip()
    s = re.sub(r"\s*\(#\d+\)\s*$", "", s)
    m = re.match(r"^([A-Za-z ]+?)\s*\((.+)\)\s*$", s)
    if m:
        role, dev = m.group(1).strip(), m.group(2).strip()
        dev = dev.replace("(R)", "").replace("(TM)", "")
        dev = re.sub(r"\s+", " ", dev).strip()
        rl = role.lower()
        if "realtek" in dev.lower() and rl.startswith("speak"):
            return "Laptop speakers"
        if rl == "headset":
            return f"{dev} (call)"
        return dev
    return re.sub(r"\s+", " ", s).strip()


def _draw_headphones(size, color):
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    S = size * 4
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    lw = max(2, int(S * 0.075))
    d.arc([S * 0.17, S * 0.16, S * 0.83, S * 0.86], start=180, end=360, fill=color, width=lw)
    cw, ch = S * 0.205, S * 0.34
    ly = S * 0.45
    d.rounded_rectangle([S * 0.12, ly, S * 0.12 + cw, ly + ch], radius=cw * 0.45, fill=color)
    d.rounded_rectangle([S * 0.88 - cw, ly, S * 0.88, ly + ch], radius=cw * 0.45, fill=color)
    return img.resize((size, size), Image.LANCZOS)


class OutputChannel:
    def __init__(self, p, device_index, channels, in_rate):
        self.channels = channels
        self.in_rate = in_rate
        self.buf = np.zeros((0, channels), dtype=np.float32)
        self.lock = threading.Lock()
        self.gain = 1.0
        self.applied_delay = 0
        self.fmt = FORMAT
        self.stream, self.fmt, self.out_rate = self._open(p, device_index)
        self.target_delay = int(BASE_CUSHION_MS / 1000 * self.out_rate)
        self.max_frames = int(self.out_rate * 1.5)

    def _open(self, p, index):
        dev_rate = int(p.get_device_info_by_index(index)["defaultSampleRate"])
        last = None
        for fmt in (pa.paFloat32, pa.paInt16):
            for rate in (self.in_rate, dev_rate):
                try:
                    self.fmt = fmt
                    s = p.open(format=fmt, channels=self.channels, rate=rate,
                               output=True, output_device_index=index,
                               frames_per_buffer=CHUNK, start=False,
                               stream_callback=self._callback)
                    return s, fmt, rate
                except Exception as e:
                    last = e
        raise RuntimeError(f"Could not open output device #{index}: {last}")

    def start(self):
        self.stream.start_stream()

    def push(self, frames):
        frames = _resample(frames, self.in_rate, self.out_rate)
        with self.lock:
            self.buf = np.concatenate((self.buf, frames)) if len(self.buf) else frames.copy()
            if len(self.buf) > self.max_frames:
                self.buf = self.buf[-self.max_frames:]

    def set_delay_ms(self, ms):
        with self.lock:
            self.target_delay = int((BASE_CUSHION_MS + ms) / 1000 * self.out_rate)

    def _callback(self, in_data, frame_count, time_info, status):
        ch = self.channels
        out = np.zeros((frame_count, ch), dtype=np.float32)
        with self.lock:
            diff = self.target_delay - self.applied_delay
            filled = 0
            if diff > 0:
                filled = min(diff, frame_count)
                self.applied_delay += filled
            elif diff < 0:
                drop = min(-diff, len(self.buf))
                if drop:
                    self.buf = self.buf[drop:]
                    self.applied_delay -= drop
            need = frame_count - filled
            take = min(need, len(self.buf))
            if take:
                out[filled:filled + take] = self.buf[:take]
                self.buf = self.buf[take:]
            g = self.gain
        if g != 1.0:
            out *= g
        if self.fmt == pa.paInt16:
            payload = (np.clip(out, -1.0, 1.0) * 32767.0).astype(np.int16)
        else:
            payload = out
        return (np.ascontiguousarray(payload).tobytes(), pa.paContinue)

    def close(self):
        try:
            self.stream.stop_stream()
        except Exception:
            pass
        try:
            self.stream.close()
        except Exception:
            pass


class AudioEngine:
    def __init__(self):
        self.p = pa.PyAudio()
        self.capture = None
        self.cap_fmt = FORMAT
        self.outputs = []
        self.running = False
        self.channels = 2
        self.rate = 48000

    def loopback_devices(self):
        return [(d["index"], d["name"]) for d in self.p.get_loopback_device_info_generator()]

    def default_loopback_index(self):
        try:
            return self.p.get_default_wasapi_loopback()["index"]
        except Exception:
            return None

    def output_devices(self):
        try:
            wasapi = self.p.get_host_api_info_by_type(pa.paWASAPI)["index"]
        except Exception:
            wasapi = None
        res = []
        for i in range(self.p.get_device_count()):
            d = self.p.get_device_info_by_index(i)
            if d["maxOutputChannels"] > 0 and not d.get("isLoopbackDevice", False):
                if wasapi is None or d["hostApi"] == wasapi:
                    res.append((i, d["name"]))
        return res

    def refresh(self):
        if self.running:
            return
        try:
            self.p.terminate()
        except Exception:
            pass
        self.p = pa.PyAudio()

    def start(self, capture_index, out_specs):
        info = self.p.get_device_info_by_index(capture_index)
        self.channels = int(info["maxInputChannels"]) or 2
        self.rate = int(info["defaultSampleRate"])
        self.outputs = []
        self.capture = None
        try:
            for spec in out_specs:
                oc = OutputChannel(self.p, spec["index"], self.channels, self.rate)
                oc.gain = spec.get("gain", 1.0)
                oc.set_delay_ms(spec.get("delay_ms", 0))
                self.outputs.append(oc)
            last = None
            for fmt in (pa.paFloat32, pa.paInt16):
                try:
                    self.cap_fmt = fmt
                    self.capture = self.p.open(format=fmt, channels=self.channels,
                                               rate=self.rate, input=True,
                                               input_device_index=capture_index,
                                               frames_per_buffer=CHUNK, start=False,
                                               stream_callback=self._capture_callback)
                    break
                except Exception as e:
                    last = e
                    self.capture = None
            if self.capture is None:
                raise RuntimeError(f"Could not open capture device {info['name']}: {last}")
        except Exception:
            for oc in self.outputs:
                oc.close()
            self.outputs = []
            if self.capture:
                self.capture.close()
                self.capture = None
            raise
        self.running = True
        for oc in self.outputs:
            oc.start()
        self.capture.start_stream()

    def _capture_callback(self, in_data, frame_count, time_info, status):
        if self.cap_fmt == pa.paInt16:
            frames = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
        else:
            frames = np.frombuffer(in_data, dtype=np.float32)
        if frames.size:
            frames = frames.reshape(-1, self.channels)
            for oc in self.outputs:
                oc.push(frames)
        return (None, pa.paContinue)

    def stop(self):
        self.running = False
        if self.capture:
            try:
                self.capture.stop_stream()
            except Exception:
                pass
            try:
                self.capture.close()
            except Exception:
                pass
            self.capture = None
        for oc in self.outputs:
            oc.close()
        self.outputs = []

    def terminate(self):
        self.stop()
        try:
            self.p.terminate()
        except Exception:
            pass


def cmd_list():
    eng = AudioEngine()
    print("Default playback loopback ->", eng.default_loopback_index())
    print("\nCAPTURE sources:")
    for idx, name in eng.loopback_devices():
        print(f"  [{idx:>3}] {name}   ->  {pretty_name(name)}")
    print("\nOUTPUT devices:")
    for idx, name in eng.output_devices():
        print(f"  [{idx:>3}] {name}   ->  {pretty_name(name)}")
    eng.terminate()


def cmd_selftest():
    eng = AudioEngine()
    cap = eng.default_loopback_index()
    outs = eng.output_devices()
    if cap is None or not outs:
        print("Self-test SKIPPED.")
        eng.terminate()
        return
    out_idx = outs[0][0]
    print(f"Self-test: capture #{cap} -> output #{out_idx} for 1.5 s ...")
    try:
        eng.start(cap, [{"index": out_idx, "gain": 0.0}])
        time.sleep(1.5)
        eng.stop()
        print("Self-test OK.")
    except Exception as e:
        print(f"Self-test FAILED: {e}")
    finally:
        eng.terminate()


# ---- GUI (horizontal card layout) ------------------------------------------
def run_gui():
    try:
        import customtkinter as ctk
    except Exception as e:
        print(f"Could not load CustomTkinter: {e}\nInstall:  pip install customtkinter")
        return
    from tkinter import messagebox

    # color palette
    BG         = "#0F1117"   # near-black background
    CARD_OFF   = "#1A1D27"   # device card inactive
    CARD_ON    = "#1E2235"   # device card active/selected
    BORDER_OFF = "#2A2D3A"
    BORDER_ON  = "#5B5BD6"
    INK        = "#F0F2FF"
    MUTED      = "#6B7280"
    ACCENT     = "#5B5BD6"
    ACCENT_H   = "#4B4BC4"
    GREEN      = "#22C55E"
    GREEN_H    = "#16A34A"
    RED        = "#EF4444"
    RED_H      = "#DC2626"
    TROUGH     = "#2A2D3A"
    PILL_BG    = "#1A1D27"
    TIP_BG     = "#1E2040"
    TIP_BORDER = "#3730A3"
    TIP_TEXT   = "#A5B4FC"

    ctk.set_appearance_mode("dark")
    engine = AudioEngine()
    src_idx, src_pretty = {}, {}
    out_state = {}
    out_cols = []      # list of column dicts
    src_radios = []
    first_build = [True]

    WIN_W, WIN_H = 860, 560
    root = ctk.CTk()
    root.title("Mluetooth")
    root.minsize(600, 480)
    root.configure(fg_color=BG)
    try:
        from PIL import ImageTk
        _wi = _draw_headphones(64, ACCENT)
        if _wi is not None:
            root._icon_ref = ImageTk.PhotoImage(_wi)
            root.iconphoto(True, root._icon_ref)
    except Exception:
        pass

    root.withdraw()

    def _center_and_show():
        root.update()
        root.update_idletasks()
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        w = max(WIN_W, root.winfo_width())
        h = max(WIN_H, root.winfo_height())
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - 48 - h) // 2)
        root.geometry(f"{w}x{h}+{x}+{y}")
        root.deiconify()

    root.after(80, _center_and_show)

    f_title = ctk.CTkFont(family="Segoe UI", size=22, weight="bold")
    f_sub   = ctk.CTkFont(family="Segoe UI", size=12)
    f_small = ctk.CTkFont(family="Segoe UI", size=11)
    f_sec   = ctk.CTkFont(family="Segoe UI", size=11, weight="bold")
    f_body  = ctk.CTkFont(family="Segoe UI", size=13)
    f_dev   = ctk.CTkFont(family="Segoe UI", size=13, weight="bold")
    f_val   = ctk.CTkFont(family="Segoe UI", size=11)
    f_btn   = ctk.CTkFont(family="Segoe UI", size=15, weight="bold")
    PX = 20

    def slider_kw():
        return dict(progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_H,
                    fg_color=TROUGH, height=14, button_length=0)

    # ── top bar ─────────────────────────────────────────────────────────────
    topbar = ctk.CTkFrame(root, fg_color="transparent")
    topbar.pack(fill="x", padx=PX, pady=(18, 0))

    # logo + title
    brand = ctk.CTkFrame(topbar, fg_color="transparent")
    brand.pack(side="left")
    _hdr = _draw_headphones(36, ACCENT)
    if _hdr is not None:
        _hdr_img = ctk.CTkImage(light_image=_hdr, dark_image=_hdr, size=(36, 36))
        ctk.CTkLabel(brand, image=_hdr_img, text="").pack(side="left", padx=(0, 10))
    tbox = ctk.CTkFrame(brand, fg_color="transparent")
    tbox.pack(side="left")
    ctk.CTkLabel(tbox, text="Mluetooth", font=f_title, text_color=INK).pack(anchor="w")
    ctk.CTkLabel(tbox, text="Multi-device Bluetooth audio router",
                 font=f_sub, text_color=MUTED).pack(anchor="w")

    # action buttons on the right
    btn_row = ctk.CTkFrame(topbar, fg_color="transparent")
    btn_row.pack(side="right")
    refresh_btn = ctk.CTkButton(btn_row, text="↻  Refresh", width=110, height=38, corner_radius=10,
                                font=f_body, fg_color=PILL_BG, hover_color=CARD_ON,
                                text_color=MUTED, border_width=1, border_color=BORDER_OFF)
    refresh_btn.pack(side="left", padx=(0, 10))
    toggle_btn = ctk.CTkButton(btn_row, text="▶  Start", width=130, height=38, corner_radius=10,
                               font=f_btn, fg_color=GREEN, hover_color=GREEN_H, text_color="#FFFFFF")
    toggle_btn.pack(side="left")

    # status pill
    statusrow = ctk.CTkFrame(root, fg_color="transparent")
    statusrow.pack(anchor="w", padx=PX, pady=(6, 0))
    dot = ctk.CTkLabel(statusrow, text="●", font=f_body, text_color=MUTED, width=14)
    dot.pack(side="left")
    status_lbl = ctk.CTkLabel(statusrow, text="Ready", font=f_body, text_color=MUTED)
    status_lbl.pack(side="left", padx=(5, 0))

    # divider
    ctk.CTkFrame(root, fg_color=BORDER_OFF, height=1).pack(fill="x", padx=PX, pady=(10, 0))

    # ── main body: source panel (left) + device grid (right) ────────────────
    body = ctk.CTkFrame(root, fg_color="transparent")
    body.pack(fill="both", expand=True, padx=PX, pady=12)
    body.grid_columnconfigure(1, weight=1)
    body.grid_rowconfigure(0, weight=1)

    # left: source + tip
    left_panel = ctk.CTkFrame(body, fg_color="transparent", width=200)
    left_panel.grid(row=0, column=0, sticky="ns", padx=(0, 16))
    left_panel.grid_propagate(False)

    ctk.CTkLabel(left_panel, text="SOURCE", font=f_sec, text_color=MUTED).pack(anchor="w", pady=(0, 6))
    src_box = ctk.CTkFrame(left_panel, fg_color=CARD_OFF, corner_radius=12,
                           border_width=1, border_color=BORDER_OFF)
    src_box.pack(fill="x")
    src_inner = ctk.CTkFrame(src_box, fg_color="transparent")
    src_inner.pack(fill="x", padx=12, pady=10)
    src_var = ctk.StringVar(value="")

    tip_box = ctk.CTkFrame(left_panel, fg_color=TIP_BG, corner_radius=10,
                           border_width=1, border_color=TIP_BORDER)
    tip_box.pack(fill="x", pady=(10, 0))
    ctk.CTkLabel(tip_box,
                 text="💡 For equal latency:\nSet Windows default\noutput to Laptop\nSpeakers, select it\nas source here.",
                 font=f_small, text_color=TIP_TEXT, justify="left").pack(anchor="w", padx=10, pady=8)

    # right: horizontal device cards
    right_panel = ctk.CTkFrame(body, fg_color="transparent")
    right_panel.grid(row=0, column=1, sticky="nsew")

    ctk.CTkLabel(right_panel, text="PLAY TO", font=f_sec, text_color=MUTED).pack(anchor="w", pady=(0, 8))

    cards_row = ctk.CTkFrame(right_panel, fg_color="transparent")
    cards_row.pack(fill="both", expand=True)

    placeholder = ctk.CTkLabel(cards_row,
                               text="No output devices found.\nConnect earbuds, then press ↻ Refresh.",
                               font=f_body, text_color=MUTED, justify="center")

    # ── helpers ──────────────────────────────────────────────────────────────
    def labelize(pairs):
        counts, res = {}, []
        for name, idx in pairs:
            counts[name] = counts.get(name, 0) + 1
            label = name if counts[name] == 1 else f"{name} ({counts[name]})"
            res.append((label, idx, name))
        return res

    def rebuild_sources():
        for w in src_radios:
            w.destroy()
        src_radios.clear()
        src_idx.clear()
        src_pretty.clear()
        pairs = labelize([(pretty_name(n), i) for i, n in engine.loopback_devices()])
        for label, idx, pretty in pairs:
            src_idx[label] = idx
            src_pretty[label] = pretty
        if src_var.get() not in src_idx:
            di = engine.default_loopback_index()
            speakers = next((l for l, i, p in pairs if "laptop" in p.lower() or "speaker" in p.lower()), None)
            default = speakers or next((l for l, i, p in pairs if i == di), pairs[0][0] if pairs else "")
            src_var.set(default)
        for label, idx, pretty in pairs:
            rb = ctk.CTkRadioButton(src_inner, text=label, variable=src_var, value=label,
                                    command=apply_source_filter, font=f_body, text_color=INK,
                                    fg_color=ACCENT, hover_color=ACCENT_H,
                                    radiobutton_width=18, radiobutton_height=18)
            rb.pack(anchor="w", pady=4)
            src_radios.append(rb)

    def make_device_card(idx, label, pos):
        s = out_state[idx]

        col = ctk.CTkFrame(cards_row, fg_color=CARD_OFF, corner_radius=16,
                           border_width=2, border_color=BORDER_OFF, width=190)
        col.pack(side="left", padx=(0, 12), fill="y")
        col.pack_propagate(False)

        # earbud icon area
        icon_area = ctk.CTkFrame(col, fg_color="transparent")
        icon_area.pack(fill="x", padx=16, pady=(18, 0))
        _earbud = _draw_headphones(32, ACCENT if s["on"] else MUTED)
        icon_lbl = ctk.CTkLabel(icon_area, text="")
        if _earbud is not None:
            _img = ctk.CTkImage(light_image=_earbud, dark_image=_earbud, size=(32, 32))
            icon_lbl.configure(image=_img)
            icon_lbl._img_ref = _img
        icon_lbl.pack(anchor="w")

        # device name (truncated)
        short = label if len(label) <= 16 else label[:15] + "…"
        name_lbl = ctk.CTkLabel(col, text=short, font=f_dev, text_color=INK if s["on"] else MUTED,
                                justify="left", anchor="w")
        name_lbl.pack(anchor="w", padx=16, pady=(8, 0))

        # on/off switch
        sw_row = ctk.CTkFrame(col, fg_color="transparent")
        sw_row.pack(fill="x", padx=16, pady=(10, 0))
        sw_lbl = ctk.CTkLabel(sw_row, text="Off", font=f_val, text_color=MUTED, width=30, anchor="w")
        sw_lbl.pack(side="left")
        sw = ctk.CTkSwitch(sw_row, text="", progress_color=ACCENT,
                           button_color="#FFFFFF", fg_color=BORDER_OFF,
                           switch_width=40, switch_height=20)
        sw.pack(side="right")
        sw.select() if s["on"] else sw.deselect()

        # divider
        ctk.CTkFrame(col, fg_color=BORDER_OFF, height=1).pack(fill="x", padx=16, pady=(12, 8))

        # volume
        ctk.CTkLabel(col, text="Volume", font=f_val, text_color=MUTED, anchor="w").pack(
            anchor="w", padx=16)
        vol_val_lbl = ctk.CTkLabel(col, text=f"{int(s['vol'])}%", font=f_val,
                                   text_color=ACCENT, anchor="w")
        vol_val_lbl.pack(anchor="w", padx=16)
        vol = ctk.CTkSlider(col, from_=0, to=150, number_of_steps=150, **slider_kw())
        vol.set(s["vol"])
        vol.pack(fill="x", padx=16, pady=(4, 12))

        # sync delay
        ctk.CTkLabel(col, text="Sync delay", font=f_val, text_color=MUTED, anchor="w").pack(
            anchor="w", padx=16)
        delay_val_lbl = ctk.CTkLabel(col, text=f"{int(s['delay'])} ms", font=f_val,
                                     text_color=ACCENT, anchor="w")
        delay_val_lbl.pack(anchor="w", padx=16)
        delay = ctk.CTkSlider(col, from_=0, to=MAX_DELAY_MS, number_of_steps=MAX_DELAY_MS, **slider_kw())
        delay.set(s["delay"])
        delay.pack(fill="x", padx=16, pady=(4, 18))

        card_dict = {"idx": idx, "card": col, "sw": sw, "vol": vol, "vol_val": vol_val_lbl,
                     "delay": delay, "delay_val": delay_val_lbl, "oc": None, "hidden": False,
                     "name_lbl": name_lbl, "sw_lbl": sw_lbl, "icon_lbl": icon_lbl}

        def _refresh_card_style():
            on = bool(sw.get())
            col.configure(border_color=BORDER_ON if on else BORDER_OFF,
                          fg_color=CARD_ON if on else CARD_OFF)
            name_lbl.configure(text_color=INK if on else MUTED)
            sw_lbl.configure(text="On" if on else "Off", text_color=ACCENT if on else MUTED)
            new_earbud = _draw_headphones(32, ACCENT if on else MUTED)
            if new_earbud is not None:
                _new_img = ctk.CTkImage(light_image=new_earbud, dark_image=new_earbud, size=(32, 32))
                icon_lbl.configure(image=_new_img)
                icon_lbl._img_ref = _new_img

        def on_switch():
            s["on"] = bool(sw.get())
            _refresh_card_style()

        def on_vol(v):
            s["vol"] = float(v)
            vol_val_lbl.configure(text=f"{int(float(v))}%")
            if card_dict["oc"] is not None:
                card_dict["oc"].gain = float(v) / 100.0

        def on_delay(v):
            s["delay"] = float(v)
            delay_val_lbl.configure(text=f"{int(float(v))} ms")
            if card_dict["oc"] is not None:
                card_dict["oc"].set_delay_ms(float(v))

        sw.configure(command=on_switch)
        vol.configure(command=on_vol)
        delay.configure(command=on_delay)
        _refresh_card_style()
        return card_dict

    def apply_source_filter(*_):
        sp = src_pretty.get(src_var.get())
        visible = 0
        for c in out_cols:
            pretty = pretty_name(engine.output_devices()[0][1]) if False else c.get("pretty", "")
            if c.get("pretty", "") == sp:
                c["card"].pack_forget()
                c["hidden"] = True
            else:
                if c["hidden"]:
                    c["card"].pack(side="left", padx=(0, 12), fill="y")
                c["hidden"] = False
                visible += 1
        if out_cols and visible == 0:
            placeholder.pack(expand=True)
        else:
            placeholder.pack_forget()

    def rebuild_outputs():
        for c in out_cols:
            c["card"].destroy()
        out_cols.clear()
        pairs = labelize([(pretty_name(n), i) for i, n in engine.output_devices()])
        sp = src_pretty.get(src_var.get())
        for label, idx, pretty in pairs:
            out_state.setdefault(idx, {"on": False, "vol": 100.0, "delay": 0.0})
        if first_build[0]:
            for idx in [i for (l, i, p) in pairs if p != sp][:2]:
                out_state[idx]["on"] = True
            first_build[0] = False
        if not pairs:
            placeholder.pack(expand=True)
            return
        placeholder.pack_forget()
        for pos, (label, idx, pretty) in enumerate(pairs):
            cd = make_device_card(idx, label, pos)
            cd["pretty"] = pretty
            out_cols.append(cd)
        apply_source_filter()

    def refresh_devices():
        engine.refresh()
        rebuild_sources()
        rebuild_outputs()
        status_lbl.configure(text="Device list refreshed")

    def set_running_ui(running):
        toggle_btn.configure(text="■  Stop" if running else "▶  Start",
                             fg_color=RED if running else GREEN,
                             hover_color=RED_H if running else GREEN_H)
        for rb in src_radios:
            rb.configure(state="disabled" if running else "normal")
        for c in out_cols:
            c["sw"].configure(state="disabled" if running else "normal")
        refresh_btn.configure(state="disabled" if running else "normal")
        dot.configure(text_color=GREEN if running else MUTED)

    def on_start():
        cap_idx = src_idx.get(src_var.get())
        if cap_idx is None:
            messagebox.showerror("Mluetooth", "Pick an audio source first.")
            return
        specs, slots = [], []
        for c in out_cols:
            if not c["hidden"] and c["sw"].get():
                specs.append({"index": c["idx"], "gain": c["vol"].get() / 100.0,
                              "delay_ms": c["delay"].get()})
                slots.append(c)
        if not specs:
            messagebox.showerror("Mluetooth", "Enable at least one device to play to.")
            return
        try:
            engine.start(cap_idx, specs)
        except Exception as e:
            messagebox.showerror("Mluetooth", f"Could not start:\n{e}")
            return
        for c, oc in zip(slots, engine.outputs):
            c["oc"] = oc
        set_running_ui(True)
        n = len(specs)
        status_lbl.configure(text=f"Streaming to {n} device" + ("s" if n != 1 else ""))

    def on_stop():
        engine.stop()
        for c in out_cols:
            c["oc"] = None
        set_running_ui(False)
        status_lbl.configure(text="Stopped")

    def on_toggle():
        on_stop() if engine.running else on_start()

    refresh_btn.configure(command=refresh_devices)
    toggle_btn.configure(command=on_toggle)

    def on_close():
        try:
            engine.terminate()
        finally:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    rebuild_sources()
    rebuild_outputs()
    root.mainloop()


def main():
    if "--list" in sys.argv:
        cmd_list()
    elif "--selftest" in sys.argv:
        cmd_selftest()
    else:
        run_gui()


if __name__ == "__main__":
    main()
