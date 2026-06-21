# DualTooth

Play your Windows PC's audio to **two Bluetooth earbuds at the same time**, so two
people can watch a movie or listen to music together — each with their own earbuds.

Built for the case of a **Realme Buds T300** + **OnePlus Buds 3 Pro** on one laptop,
but it works with any two output devices.

Windows only. Uses **WASAPI loopback** to capture whatever your PC is playing and
re-render it to two output devices at once, with an independent **volume** and
**sync delay** per earbud (the two earbuds have different Bluetooth latency, so you
nudge one until they line up).

---

## Quick start

1. **Pair both earbuds** to the laptop in Windows *Settings → Bluetooth & devices*.
   (See "Can Windows even connect two at once?" below.)
2. Double-click **`run.bat`** (it installs dependencies the first time, then launches the app).
   - Or from a terminal: `python dualtooth.py`
3. In the app:
   - **Capture source** = what to mirror (see recommended setup below).
   - **Earbud 1 / Earbud 2** = pick each earbud's output device.
   - Click **Start**.
4. If one person hears the audio slightly ahead of the other, drag that earbud's
   **Sync delay** slider right until they match.

> Just connected an earbud and don't see it in the lists? Click **Refresh**.
> (Bluetooth device numbers change as devices connect/disconnect.)

---

## Recommended setup (best sync control)

For the sync sliders to work for *both* people, the app needs to drive *both*
earbuds. So don't make an earbud the Windows default — use your laptop speakers (or
a virtual cable) as the capture source:

1. Windows *Sound settings* → set **default playback device = your laptop Speakers**.
2. In DualTooth, set **Capture source = "Speaker (... ) [Loopback]"**.
3. **Earbud 1 = Realme**, **Earbud 2 = OnePlus** (or whichever you like). Click **Start**.
4. Mute or turn the laptop speakers down so the room stays quiet.
   - On most laptops the loopback keeps working even when the speakers are muted —
     just try it. If muting the speakers also silences the earbuds, use the
     **VB-CABLE** option below instead.

### Most reliable: VB-CABLE (one small free install, nothing plays out loud)

If the muted-speaker trick doesn't work on your machine:

1. Install the free **VB-CABLE** virtual audio device: https://vb-audio.com/Cable/
2. Windows *Sound settings* → default playback = **CABLE Input**.
3. In DualTooth, **Capture source = "CABLE Input ... [Loopback]"**, then pick your two earbuds.

Now your media plays into the virtual cable (silent), and DualTooth sends it to both
earbuds — clean, with full sync control and no sound leaking from the laptop.

---

## Syncing the two earbuds

Different earbuds = different Bluetooth delay, so one person may hear the audio a bit
earlier than the other. To fix:

- Play something with a clear beat.
- Increase the **Sync delay** on the earbud you hear **FIRST**, until both are aligned.
- Delay only *adds* latency, so always delay the *earlier* (leading) earbud, never the lagging one.

Volume and sync sliders update **live** while playing — no need to stop.

---

## Watching a movie (lip-sync note)

Bluetooth itself adds ~150–250 ms of delay, so with **any** Bluetooth solution the
audio lags the video on screen a little. This is a Bluetooth limitation, not specific
to this app. Two ways to handle it:

- **VLC / MPV / most players:** nudge the player's own *audio delay* earlier
  (in VLC, the **J / K** keys) — the app forwards whatever the player outputs, so this
  shifts both earbuds together back into lip-sync.
- **Netflix / browser:** no audio-delay control, so expect a small constant lag.
  Fine for music; noticeable but usually watchable for movies.

The **Sync delay** sliders are for aligning the *two earbuds with each other*; the
player's audio-delay is for aligning *audio with the video*.

---

## Three (or more) people

The app starts with **2 earbuds**; use **+ Add** to add a 3rd or more (up to 6) and
**✕** to remove one. The catch is Bluetooth, not the app: **three simultaneous
Bluetooth streams** is heavy for a typical laptop radio — two is already the practical
edge, and three often stutters.

The reliable way to do three is **2 Bluetooth earbuds + 1 wired output** (USB / 3.5mm
headphones, or the laptop speakers), because the wired one uses **zero Bluetooth
bandwidth**. Just add it as another output. To allow more than 6, raise `MAX_OUTPUTS`
near the top of `run_gui()` in `dualtooth.py`.

## Standalone app (.exe)

A prebuilt **`dist\DualTooth.exe`** is included - a real double-click app that runs
**without Python installed**. Copy it anywhere and run it.

To rebuild after code changes: double-click **`build_exe.bat`** (installs PyInstaller,
then builds via `DualTooth.spec`, which bundles the conda Tcl/Tk + libffi DLLs).
Output: `dist\DualTooth.exe`.

Notes:
- Self-contained, ~32 MB (bundles Python, numpy, CustomTkinter and Tcl/Tk).
- First launch may show a Windows SmartScreen warning ("unknown publisher") because
  the .exe isn't code-signed - click *More info -> Run anyway*. Removing that warning
  requires a paid code-signing certificate.
- It still needs both earbuds paired in Windows; packaging doesn't change setup.

## Command line

```
python dualtooth.py            # launch the GUI
python dualtooth.py --list     # list all capture/output devices
python dualtooth.py --selftest # quick internal check (no earbuds needed)
```

---

## Troubleshooting

- **Earbud not in the list** → click **Refresh** (reconnect it first if needed).
- **Audio is mono / sounds bad** → pick the device named like *"Headphones (Stereo)"* or
  just the earbud name, **not** *"Headset (Hands-Free)"*. Hands-Free is the low-quality
  call mode. If the earbud is stuck in Hands-Free, close apps using the mic (Zoom/Teams/etc.).
- **Stuttering / crackling on one or both earbuds** → this is almost always Bluetooth
  bandwidth. Try: move closer to the laptop, keep both earbuds on the same side as the
  laptop's BT antenna, disconnect other BT devices, and avoid 2.4 GHz Wi-Fi congestion.
  Some laptop Bluetooth radios simply can't sustain two high-quality streams at once —
  see below.
- **One earbud won't play** → make sure it's actually connected for *media* (A2DP), not
  only for calls.

---

## Honest limitations

- **Two streams is demanding on the Bluetooth radio.** Many adapters handle it; some
  budget/older ones will stutter with two simultaneous high-quality (A2DP) streams.
  That's a hardware limit no software can fully remove.
- **Long-session drift.** The two earbuds and the capture device run on slightly
  different clocks, so over many minutes the sync can drift a touch and you may need to
  nudge a slider again. (The app self-bounds this to avoid runaway lag.)
- **Latency is constant, not zero.** A fixed ~60 ms cushion is added for stability, on
  top of Bluetooth's own delay. Great for shared listening; for the lip-sync angle see above.

### See also
If you'd rather not run a script, **VoiceMeeter** (free) can also route one source to
two hardware outputs — but it has no easy per-earbud delay, which is the main reason
this app exists.

---

## How it works

`dualtooth.py` is a single file:

- **`AudioEngine`** opens a WASAPI **loopback** capture stream (callback mode) and one
  **output** stream per earbud.
- The capture callback copies each audio block into every earbud's buffer.
- Each **`OutputChannel`** has its own ring buffer; a per-output delay is realized by
  inserting silence (to add latency) or dropping samples (to remove it), which is what
  the **Sync delay** slider drives. Volume is a simple gain on the block.
- Sample-rate mismatches between the capture device and an earbud are resampled per output.

No audio ever leaves your machine; everything is local.
