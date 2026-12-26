"""End-to-end test of the real window on real (silent, virtual) audio devices.

Starts the actual app twice. The first run drives it like a user - pick a
source, switch an earbud on, move the sliders, Start, lose a device, get it
back, lose the source, Stop - and the second run checks everything was
remembered. Settings go to a throwaway folder, not the user's own.

    python tests/e2e_gui.py [--shots DIR]

Needs two silent virtual output devices (Steam Streaming Speakers /
Microphone, or VB-CABLE). Nothing is played out loud.
"""
import json, os, subprocess, sys, tempfile, traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VIRTUAL = ("steam streaming", "cable")


def drive(steps_fn, api, result):
    """Run a generator of steps on the Tk loop; each `yield ms` is a pause."""
    gen = steps_fn(api, result)

    def step():
        try:
            wait = next(gen)
        except StopIteration:
            finish()
            return
        except Exception:
            result["failures"].append(traceback.format_exc())
            finish()
            return
        api["root"].after(wait, step)

    def finish():
        result["errors_shown"] = list(api["errors"])
        try:
            api["close"]()
        except Exception:
            result["failures"].append(traceback.format_exc())

    step()


def check(result, cond, what):
    result["checks"] += 1
    if not cond:
        result["failures"].append(what)


def card(api, label):
    return next(c for c in api["cards"] if c["label"] == label)


def switch(cd, on):
    cd["sw"].select() if on else cd["sw"].deselect()
    cd["sync"]()


def shot(api, result, name):
    d = result.get("shots")
    if not d:
        return
    try:
        from PIL import ImageGrab
        r = api["root"]
        r.update()
        x, y = r.winfo_rootx(), r.winfo_rooty()
        ImageGrab.grab(bbox=(x, y, x + r.winfo_width(), y + r.winfo_height())).save(
            os.path.join(d, name + ".png"))
    except Exception as e:
        result["notes"].append(f"screenshot {name} failed: {e!r}")


def first_run(api, result):
    ok = lambda c, w: check(result, c, w)
    eng, status = api["engine"], api["status"]
    yield 600
    labels = [c["label"] for c in api["cards"]]
    result["labels"] = labels
    virt = [l for l in labels if any(v in l.lower() for v in VIRTUAL)]
    if len(virt) < 2:
        result["skipped"] = "need two silent virtual output devices"
        return
    src, bud = virt[0], virt[1]
    other = next((l for l in labels if l not in (src, bud)), None)
    result["plan"] = {"source": src, "earbud": bud, "second": other}

    ok(not any("hands-free" in l.lower() for l in labels), "hands-free device offered")
    ok(not any(c["sw"].get() for c in api["cards"]
               if any(v in c["label"].lower() for v in VIRTUAL)),
       "a virtual device was switched on automatically on first run")
    shot(api, result, "1-first-launch")

    # nothing selected -> friendly message, no crash
    api["set_all"](False)
    ok(api["start"]() is False and not eng.running, "started with nothing selected")
    ok(any("at least one earbud" in e for e in api["errors"]), "no message for empty selection")

    # choose the source; its own card must disappear from the outputs
    ok(src in api["src_map"], f"source {src} not offered")
    api["src_var"].set(src)
    api["source_changed"]()
    yield 200
    ok(card(api, src)["hidden"], "source still offered as an output (feedback risk)")
    fits = lambda: (api["root"].update_idletasks() or
                    (api["root"].winfo_width() >= api["root"].winfo_reqwidth() and
                     api["root"].winfo_height() >= api["root"].winfo_reqheight()))
    ok(fits(), "window does not fit its contents after the source changed")
    # with the other device as source, a different set of cards is shown
    api["src_var"].set(bud); api["source_changed"]()
    yield 300
    ok(card(api, bud)["hidden"] and not card(api, src)["hidden"], "cards did not follow the source")
    ok(fits(), "window does not fit its contents after cards changed")
    api["src_var"].set(src); api["source_changed"]()
    yield 300
    ok(not card(api, bud)["hidden"], "earbud card hidden")

    # set up one earbud
    cd = card(api, bud)
    switch(cd, True)
    cd["vol"].set(80); cd["on_vol"](80)
    cd["delay"].set(120); cd["on_delay"](120)
    ok(api["start"]() is True and eng.running, "did not start")
    ok(len(eng.outputs) == 1, "wrong number of outputs")
    ok(status.cget("text") == "Playing to 1 earbud", f"status: {status.cget('text')}")
    oc = eng.outputs[0]
    ok(abs(oc.gain - 0.8) < 1e-6 and oc.sync.delay_ms == 120, "volume/delay not applied at start")
    yield 300
    shot(api, result, "2-playing")

    # silence for several seconds must not look like a disconnect
    yield 3500
    ok(eng.running and len(eng.outputs) == 1, "stopped by itself during silence")
    ok(eng.capture_alive() and eng.dead_outputs() == [], "false disconnect during silence")
    result["stats_silent"] = eng.stats()

    # sliders work live
    cd["delay"].set(300); cd["on_delay"](300)
    cd["vol"].set(50); cd["on_vol"](50)
    yield 400                                        # the delay applies once the slider rests
    ok(oc.sync.delay_ms == 300 and abs(oc.gain - 0.5) < 1e-6, "live slider change not applied")
    # controls that must be locked while playing
    api["set_all"](False)
    ok(bool(cd["sw"].get()), "earbud could be switched off while playing")

    # the only earbud disconnects -> stop cleanly, say so
    oc.alive = lambda now=None: False
    yield 1600
    ok(not eng.running, "kept running with no earbuds left")
    ok("disconnected" in status.cget("text"), f"status after loss: {status.cget('text')}")

    # two outputs; one disconnects -> the other keeps playing
    if other:
        cd, cd2 = card(api, bud), card(api, other)
        switch(cd, True); switch(cd2, True)
        cd2["vol"].set(0); cd2["on_vol"](0)          # real speakers: keep them silent
        ok(api["start"]() is True and len(eng.outputs) == 2, "did not start with two outputs")
        yield 1500
        ok(eng.running and len(eng.outputs) == 2, "two outputs did not stay up")
        victim = cd["oc"]
        victim.alive = lambda now=None: False
        yield 1600
        ok(eng.running and len(eng.outputs) == 1, "losing one earbud stopped the other")
        ok(card(api, bud)["lost"], "lost earbud not marked")
        ok(status.cget("text").endswith(" disconnected"), f"status: {status.cget('text')}")
        shot(api, result, "3-one-disconnected")
        # it comes back (Windows reports one more device) -> picked up again
        api["lost_count"][0] -= 1
        yield 4500
        ok(eng.running and len(eng.outputs) == 2, "returning earbud was not picked up")
        ok(not card(api, bud)["lost"], "card still marked lost after return")
        ok(status.cget("text") == "Playing to 2 earbuds", f"status: {status.cget('text')}")

        # the source disappears -> stop, say so
        eng.capture_alive = lambda: False
        yield 1600
        del eng.capture_alive
        ok(not eng.running, "kept running without a source")
        ok(status.cget("text").startswith("Source disconnected"), f"status: {status.cget('text')}")
        switch(card(api, other), False)

    # a device that vanished since the list was built -> message, no crash
    cd = card(api, bud)
    switch(cd, True)
    cd["idx"] = 9999
    before = len(api["errors"])
    ok(api["start"]() is False and not eng.running, "started on a missing device")
    ok(len(api["errors"]) == before + 1 and "Could not start" in api["errors"][-1],
       "no message for missing device")
    yield 300
    ok(card(api, bud)["idx"] != 9999, "device list not refreshed after failed start")

    # start/stop repeatedly
    cd = card(api, bud)
    for i in range(5):
        ok(api["start"]() is True, f"restart {i} failed")
        yield 250
        api["stop"]()
        yield 100
    ok(not eng.running and status.cget("text") == "Stopped", "not stopped at the end")

    # leave known values to find again on the next launch
    cd["vol"].set(65); cd["on_vol"](65)
    cd["delay"].set(210); cd["on_delay"](210)
    api["toggle_theme"]()
    yield 300
    shot(api, result, "4-light-theme")
    ok(not any(e.startswith("internal") for e in api["errors"]), f"internal errors: {api['errors']}")


def second_run(api, result):
    ok = lambda c, w: check(result, c, w)
    plan = result["plan"]
    yield 600
    ok(api["settings"]["theme"] == "light", "theme not remembered")
    ok(api["src_var"].get() == plan["source"], f"source not remembered: {api['src_var'].get()}")
    cd = card(api, plan["earbud"])
    ok(bool(cd["sw"].get()), "earbud on/off not remembered")
    ok(round(cd["vol"].get()) == 65, f"volume not remembered: {cd['vol'].get()}")
    ok(round(cd["delay"].get()) == 210, f"delay not remembered: {cd['delay'].get()}")
    ok(card(api, plan["source"])["hidden"], "source card shown as output after relaunch")
    # and it plays with those values straight away
    ok(api["start"]() is True, "did not start after relaunch")
    oc = api["engine"].outputs[0]
    ok(oc.sync.delay_ms == 210 and abs(oc.gain - 0.65) < 1e-6, "remembered values not applied")
    yield 1500
    result["stats_second"] = api["engine"].stats()
    ok(api["engine"].stats()[0]["glitches"] == 0, "glitches after relaunch")
    shot(api, result, "5-relaunch")
    api["stop"]()
    api["toggle_theme"]()                            # back to dark
    yield 200
    ok(not any(e.startswith("internal") for e in api["errors"]), f"internal errors: {api['errors']}")


def child(phase, cfg, out_path):
    os.environ["MLUETOOTH_CONFIG_DIR"] = cfg
    sys.path.insert(0, ROOT)
    import mluetooth as m
    result = json.load(open(out_path)) if os.path.exists(out_path) else {}
    result.setdefault("failures", []); result.setdefault("notes", [])
    result.setdefault("checks", 0)
    steps = first_run if phase == 1 else second_run
    try:
        m.run_gui(script=lambda api: drive(steps, api, result))
    except Exception:
        result["failures"].append(traceback.format_exc())
    json.dump(result, open(out_path, "w"), indent=1)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(int(sys.argv[2]), sys.argv[3], sys.argv[4])
        return 0
    shots = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else ""
    with tempfile.TemporaryDirectory() as tmp:
        cfg, out = os.path.join(tmp, "cfg"), os.path.join(tmp, "result.json")
        json.dump({"shots": shots}, open(out, "w"))
        for phase in (1, 2):
            p = subprocess.run([sys.executable, os.path.abspath(__file__), "--child",
                                str(phase), cfg, out], timeout=180)
            result = json.load(open(out))
            if p.returncode != 0:
                result["failures"].append(f"phase {phase} exited with {p.returncode}")
            if result.get("skipped") or result["failures"]:
                break
        saved = os.path.join(cfg, "settings.json")
        result["settings_file"] = json.load(open(saved)) if os.path.exists(saved) else None
        log = os.path.join(cfg, "error.log")
        result["error_log"] = open(log).read() if os.path.exists(log) else ""
    if result.get("skipped"):
        print("SKIPPED:", result["skipped"]); return 0
    print("plan:", result.get("plan"))
    print("checks run:", result["checks"])
    print("messages shown to the user:", result.get("errors_shown"))
    print("stats (silent source):", result.get("stats_silent"))
    print("stats (relaunch):", result.get("stats_second"))
    print("saved settings:", json.dumps(result["settings_file"]))
    for n in result["notes"]: print("note:", n)
    if result["error_log"]:
        print("error.log:\n" + result["error_log"])
    if result["failures"]:
        print(f"\nFAILED ({len(result['failures'])}):")
        for f in result["failures"]: print(" -", f)
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
