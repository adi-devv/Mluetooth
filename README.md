# Mluetooth

Play your Windows PC's audio to several Bluetooth earbuds at the same time, so two
people can watch a movie or listen to music together, each with their own earbuds.

Windows only. It captures whatever a chosen device is playing (WASAPI loopback) and
sends it to every output you switch on, each with its own volume and sync delay. Wired
and USB outputs work too. Audio is processed locally and never leaves your PC.

## Quick start

1. Pair and connect the earbuds in Windows *Settings → Bluetooth & devices*.
2. With Python installed, open a terminal in this folder and run:

   ```
   pip install -r requirements.txt
   python mluetooth.py
   ```

   Optional: `pip install pillow` for the drawn headphone icons.
3. Choose a **Source**: the device whose audio gets shared (see the recommended setup).
4. Switch on each earbud you want to play to, using its switch, icon or name.
5. Press **Start**. If one earbud is ahead of the other, adjust **Sync delay**.

## Recommended setup

The app can only adjust earbuds it plays to itself. If an earbud is the Windows default
output, Windows plays to it directly and the app cannot delay it. So use something else
as the default:

1. In Windows *Sound settings*, make your **laptop speakers** the default output.
2. In Mluetooth, choose the laptop speakers as **Source**.
3. Switch on both earbuds and press **Start**.
4. Mute the laptop speakers. On most laptops the earbuds keep playing. If they go silent
   too, use VB-CABLE instead.

**With VB-CABLE** (free virtual audio device, nothing plays out loud): install it from
https://vb-audio.com/Cable/, make **CABLE Input** the Windows default output, and choose
that cable as the Source.

## Using the app

- **Cards.** Each output has a card with an on/off switch, **Volume** (0-150%) and
  **Sync delay** (0-500 ms). The sliders work while playing. Double-click a value to
  reset it.
- **All / None** switch every listed output on or off. "All" includes outputs that are
  not earbuds, such as HDMI.
- **While playing**, the Source, the switches and the theme button are locked. Press
  **Stop** to change them.
- **The Source has no card.** Playing a device back into itself would cause feedback.
- **?** shows tips. The sun/moon button switches between dark and light.
- **Settings are remembered**: on/off, volume and delay for each earbud, plus the source
  and theme.

### Connecting and disconnecting

When nothing is playing, the list updates by itself as devices come and go. Use **↻**
only if one doesn't show up.

If an earbud disconnects during playback, the others keep playing and its card is marked
"Disconnected". When it reconnects, playback restarts briefly to pick it up. If the
source or all the earbuds disappear, the app stops and says so.

## Lining up two earbuds

Different earbuds have different Bluetooth delay, so one person may hear the audio first.

1. Play something with a clear beat.
2. Raise **Sync delay** on the earbud you hear **first** until both match.

Delay only adds time, so always adjust the earlier earbud. Once set, the app keeps the
earbuds from drifting apart, including over a long movie.

## Watching movies

Bluetooth adds its own delay, often 150-250 ms, so the sound can lag behind the picture.
The Sync delay sliders align the earbuds with each other, not with the video.

- **VLC, mpv and similar players:** make the audio earlier with the player's own audio
  delay setting (**J** / **K** in VLC). This shifts all the earbuds together.
- **Players without that setting**, such as most streaming sites: expect a small, constant
  lag.

## Three or more people

The app sets no limit on the number of outputs, but Bluetooth does in practice. Two
streams is already demanding for many laptop radios, and three often stutters. Two
Bluetooth earbuds plus one wired output is more reliable, because the wired one uses no
Bluetooth bandwidth.

## Troubleshooting

- **Earbud not listed:** check that it is connected in Windows, then press **↻**. If it
  is selected as the Source, choose a different Source.
- **Poor, phone-like sound:** the earbud is in call mode. Close apps using its microphone
  (Zoom, Teams) and avoid any entry marked "(call)". Entries Windows names "Hands-Free"
  are hidden.
- **Stuttering or crackling:** usually Bluetooth bandwidth. Move closer to the PC,
  disconnect other Bluetooth devices, and avoid busy 2.4 GHz Wi-Fi. Some radios cannot
  sustain two streams; no software setting fixes that.
- **"Mluetooth is already running":** only one copy can run at a time. Look for the
  existing window.
- **Something else went wrong:** see `error.log` in `%APPDATA%\Mluetooth`. Your settings
  are in `settings.json` in the same folder.

**Alternative:** VoiceMeeter (free) can also send one source to several outputs. It is a
full audio mixer and takes more setup; Mluetooth does just this one job.

## For developers

```
python mluetooth.py --list       # list the available sources
python mluetooth.py --selftest   # quick engine check, prints OK
```

### How it works

Everything is in `mluetooth.py`. `AudioEngine` captures the source and copies the audio
to one `OutputChannel` per device. Each has a `SyncBuffer` that handles timing:

- **Buffer level.** Each buffer is held at a target: a safety cushion plus the user's sync
  delay. The cushion starts at 40 ms and grows up to 150 ms if the PC can't keep up. All
  outputs share it, so growing it never shifts one earbud against another. This is on top
  of Bluetooth's own delay.
- **Clock drift.** Every device runs on its own clock. The buffer is steered back to its
  target by playing 0.1-0.4% faster or slower. Large errors are corrected with a jump.
- **Sample rates.** Differences, such as a 48 kHz source and a 44.1 kHz earbud, are
  resampled continuously.
- **Surround sources.** For stereo outputs, 5.1/7.1 is reduced to front left and right
  with the centre channel mixed in, so dialogue is kept.

### Tests

```
python -m pytest tests                # simulated clocks and helpers, no audio hardware (needs pytest)
python tests/e2e_virtual.py           # engine on real devices, silent
python tests/e2e_gui.py               # the real window on real devices, silent
```

The two `e2e` tests need two virtual output devices, such as Steam Streaming Speakers
and Steam Streaming Microphone, or VB-CABLE.

### Building an .exe

```
pip install pyinstaller
pyinstaller Mluetooth.spec
```

This creates `dist\Mluetooth.exe`, which runs without Python installed. `*.spec` and
`dist/` are ignored by git, so a fresh clone has neither. A new spec must build a windowed
app from `mluetooth.py` and collect all of `customtkinter` and `pyaudiowpatch`.

The .exe is not code-signed, so Windows SmartScreen may warn on first launch. Choose
*More info → Run anyway*.
