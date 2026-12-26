"""Names, first-run choice, settings and log helpers - no audio hardware needed.

    python -m pytest tests/test_app.py -q
"""
import ctypes, json, os, re, sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mluetooth as m

DEFAULTS = {"theme": "dark", "source": "", "devices": {}}
DEVICE = {"on": False, "vol": 100.0, "delay": 0.0}
HUGE_INT = 10 ** 400                     # valid JSON, but too big for a float


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    """Safety net: nothing in this file can reach the real %APPDATA%."""
    d = tmp_path / "cfg"
    monkeypatch.setenv("MLUETOOTH_CONFIG_DIR", str(d))
    return d


@pytest.fixture
def load(tmp_path):
    """Load a settings file with the given content (text, bytes or an object)."""
    def _load(content):
        p = tmp_path / "in.json"
        if not isinstance(content, (str, bytes)):
            content = json.dumps(content)
        p.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return m.load_settings(str(p))
    return _load


# ── pretty_name ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw, label", [
    ("Speaker (Realtek(R) Audio) [Loopback]", "Laptop Speakers"),
    ("Speakers (Realtek(R) Audio)", "Laptop Speakers"),
    ("Speakers (Realtek(R) Audio) (#2) [Loopback]", "Laptop Speakers"),
    ("Headphones (Realtek(R) Audio)", "Realtek Audio"),
    ("Headphones (OnePlus Buds 3 Pro)", "OnePlus Buds 3 Pro"),
    ("Headphones (OnePlus Buds 3 Pro) [Loopback]", "OnePlus Buds 3 Pro"),
    ("Headphones (OnePlus Buds 3 Pro) (#2)", "OnePlus Buds 3 Pro"),
    ("Headphones (Buds (Left))", "Buds (Left)"),
    ("Headphones (Aadit का Buds 🎧)", "Aadit का Buds 🎧"),
    ("Headset (Buds 3 Hands-Free AG Audio)", "Buds 3 Hands-Free AG Audio (call)"),
    ("HEADSET (Buds)", "Buds"),                  # a wired headset is not call mode
    ("Headphones (2- OnePlus Buds 3 Pro)", "OnePlus Buds 3 Pro"),
    ("Speakers (Acme(TM) Sound(R) Box)", "Acme Sound Box"),
    ("  Headphones   (  My    Buds  )  ", "My Buds"),
    ("My Buds", "My Buds"),
    ("  My    Buds  [Loopback]", "My Buds"),
    ("My Buds (#12)", "My Buds"),
    ("Headphones (unclosed", "Headphones (unclosed"),
    ("", ""),
])
def test_pretty_name(raw, label):
    assert m.pretty_name(raw) == label


# ── is_hands_free ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("name, expected", [
    ("Headset (Buds Hands-Free AG Audio)", True),
    ("Headset (Buds HANDS-FREE)", True),
    ("Headphones (Buds)", False),
    ("", False),
])
def test_is_hands_free(name, expected):
    assert m.is_hands_free(name) is expected


# ── auto_pick ───────────────────────────────────────────────────────────────
def test_auto_pick_skips_the_source():
    assert m.auto_pick(["A", "B"], "A") == ["B"]


@pytest.mark.parametrize("label", [
    "Steam Streaming Speakers",
    "CABLE Input",
    "VB-Audio Virtual Cable",
    "VoiceMeeter Input",
    "NVIDIA High Definition Audio",
    "HDMI Output",
    "Intel Display Audio",
    "Laptop Speakers",
    "Buds Hands-Free AG Audio (call)",
])
def test_auto_pick_skips_non_earbuds(label):
    assert m.auto_pick([label, "Buds"], "") == ["Buds"]


def test_auto_pick_skips_amd_hdmi_output():
    label = m.pretty_name("LG TV (AMD High Definition Audio Device)")
    assert m.auto_pick([label, "Buds"], "") == ["Buds"]


def test_auto_pick_defaults_to_two_in_order():
    assert m.auto_pick(["C", "A", "B"], "") == ["C", "A"]


@pytest.mark.parametrize("limit, picks", [
    (0, []), (1, ["C"]), (3, ["C", "A", "B"]), (99, ["C", "A", "B"])])
def test_auto_pick_respects_limit(limit, picks):
    assert m.auto_pick(["C", "A", "B"], "", limit=limit) == picks


def test_auto_pick_keeps_headphones_with_monitor_in_the_name():
    assert m.auto_pick(["Marshall Monitor II", "Buds"], "") == ["Marshall Monitor II", "Buds"]


@pytest.mark.parametrize("name", [
    "Speakers (Conexant SmartAudio HD)", "Headphones (Realtek(R) Audio)",
    "Lautsprecher (Realtek(R) Audio)", "LG TV (AMD High Definition Audio Device)"])
def test_auto_pick_skips_the_pcs_own_outputs(name):
    assert m.auto_pick([m.pretty_name(name), "Buds"], "") == ["Buds"]


def test_auto_pick_skipped_entries_do_not_use_up_the_limit():
    labels = ["Laptop Speakers", "Src", "CABLE Input", "A", "B"]
    assert m.auto_pick(labels, "Src") == ["A", "B"]


@pytest.mark.parametrize("labels", [[], ["Laptop Speakers", "CABLE Input"]])
def test_auto_pick_can_pick_nothing(labels):
    assert m.auto_pick(labels, "") == []


# ── _num / clean_device ─────────────────────────────────────────────────────
@pytest.mark.parametrize("value, expected", [
    (5, 5.0), ("7.5", 7.5), (0, 0.0), (10, 10.0), (-1, 0.0), (11, 10.0),
    (float("inf"), 3.0), (float("-inf"), 3.0),      # not a real setting: default
    (True, 3.0), (False, 3.0),
    (float("nan"), 3.0), ("nan", 3.0), (None, 3.0), ("loud", 3.0), ("", 3.0),
    ([], 3.0), ({}, 3.0),
])
def test_num(value, expected):
    assert m._num(value, 0.0, 10.0, 3.0) == expected


def test_num_survives_huge_int():
    assert m._num(HUGE_INT, 0.0, 10.0, 3.0) in (3.0, 10.0)


@pytest.mark.parametrize("field, value, expected", [
    ("vol", 0, 0.0), ("vol", 150, 150.0), ("vol", -5, 0.0), ("vol", 151, 150.0),
    ("vol", None, 100.0), ("vol", "loud", 100.0), ("vol", float("nan"), 100.0),
    ("vol", [50], 100.0),
    ("delay", 0, 0.0), ("delay", m.MAX_DELAY_MS, float(m.MAX_DELAY_MS)),
    ("delay", -5, 0.0), ("delay", m.MAX_DELAY_MS + 1, float(m.MAX_DELAY_MS)),
    ("delay", None, 0.0), ("delay", "late", 0.0), ("delay", float("nan"), 0.0),
    ("on", True, True), ("on", False, False), ("on", None, False),
])
def test_clean_device_field(field, value, expected):
    assert m.clean_device({field: value}) == {**DEVICE, field: expected}


@pytest.mark.parametrize("junk", [{}, None, "Buds", 3, [], ["on", "vol"], True])
def test_clean_device_junk_gives_defaults(junk):
    assert m.clean_device(junk) == DEVICE


def test_clean_device_drops_unknown_keys():
    assert m.clean_device({"evil": 1}) == DEVICE


def test_clean_device_does_not_change_its_input():
    d = {"vol": 999}
    m.clean_device(d)
    assert d == {"vol": 999}


def test_clean_device_text_false_is_not_on():
    assert m.clean_device({"on": "false"})["on"] is False


# ── load_settings ───────────────────────────────────────────────────────────
def test_load_missing_file_gives_defaults(tmp_path):
    assert m.load_settings(str(tmp_path / "nope.json")) == DEFAULTS


def test_load_folder_instead_of_file_gives_defaults(tmp_path):
    assert m.load_settings(str(tmp_path)) == DEFAULTS


@pytest.mark.parametrize("content", [
    "", "{", '{"theme": "light",', "not json", b"\xff\xfe\x00\x80", b"\x00" * 64,
    "[" * 100_000,
], ids=["empty", "brace", "cut-off", "text", "not-utf8", "zeros", "deep-nesting"])
def test_load_corrupt_file_gives_defaults(load, content):
    assert load(content) == DEFAULTS


@pytest.mark.parametrize("top", [[], [1, 2], "text", 5, None, True])
def test_load_wrong_top_level_gives_defaults(load, top):
    assert load(top) == DEFAULTS


@pytest.mark.parametrize("key, bad", [
    ("theme", 5), ("theme", "purple"), ("theme", None), ("theme", ["dark"]),
    ("theme", {}),
    ("source", 5), ("source", None), ("source", ["x"]),
    ("devices", []), ("devices", "Buds"), ("devices", None), ("devices", 1),
])
def test_load_bad_value_resets_only_that_key(load, key, bad):
    good = {"theme": "light", "source": "PC", "devices": {"Buds": {**DEVICE, "on": True}}}
    assert load({**good, key: bad}) == {**good, key: DEFAULTS[key]}


@pytest.mark.parametrize("bad", ["loud", 5, None, []])
def test_load_bad_device_entry_does_not_hurt_the_others(load, bad):
    got = load({"devices": {"Bad": bad, "Good": {"on": True, "vol": 80, "delay": 20}}})
    assert got["devices"] == {"Bad": DEVICE,
                              "Good": {"on": True, "vol": 80.0, "delay": 20.0}}


def test_load_clamps_device_values(load):
    got = load({"devices": {"Buds": {"vol": 1e9, "delay": -1e9}}})
    assert got["devices"]["Buds"] == {"on": False, "vol": 150.0, "delay": 0.0}


def test_load_accepts_nan_literal(load):
    got = load('{"devices": {"Buds": {"vol": NaN, "delay": NaN}}}')
    assert got["devices"]["Buds"] == DEVICE


def test_load_huge_int_does_not_lose_other_devices(load):
    got = load({"devices": {"Bad": {"vol": HUGE_INT}, "Good": {"on": True}}})
    assert got["devices"].get("Good") == {**DEVICE, "on": True}


def test_load_ignores_unknown_keys(load):
    assert load({"evil": 1}) == DEFAULTS


def test_load_results_are_independent(tmp_path):
    p = str(tmp_path / "nope.json")
    m.load_settings(p)["devices"]["Buds"] = {}
    assert m.load_settings(p) == DEFAULTS


# ── save_settings ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["Buds", "Aadit का Buds 🎧", 'Quote " \\ slash', ""])
def test_save_then_load_round_trip(tmp_path, name):
    p = str(tmp_path / "s.json")
    data = {"theme": "light", "source": name,
            "devices": {name: {"on": True, "vol": 72.5, "delay": 40.0}}}
    assert m.save_settings(data, p) is True
    assert m.load_settings(p) == data


def test_save_replaces_old_file(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("x" * 10_000)
    assert m.save_settings(DEFAULTS, str(p))
    assert json.loads(p.read_text(encoding="utf-8")) == DEFAULTS


def test_save_creates_missing_folders(tmp_path):
    p = tmp_path / "a" / "b" / "s.json"
    assert m.save_settings(DEFAULTS, str(p))
    assert p.is_file()


def test_save_leaves_no_tmp_file(tmp_path):
    d = tmp_path / "out"
    assert m.save_settings(DEFAULTS, str(d / "s.json"))
    assert os.listdir(d) == ["s.json"]


def test_save_under_a_file_returns_false(tmp_path):
    (tmp_path / "file").write_text("x")
    assert m.save_settings(DEFAULTS, str(tmp_path / "file" / "s.json")) is False


def test_save_onto_a_folder_returns_false(tmp_path):
    (tmp_path / "s.json").mkdir()
    assert m.save_settings(DEFAULTS, str(tmp_path / "s.json")) is False


def test_failed_save_keeps_the_old_file(tmp_path):
    p = str(tmp_path / "s.json")
    good = {**DEFAULTS, "theme": "light"}
    assert m.save_settings(good, p)
    assert m.save_settings({"theme": object()}, p) is False
    assert m.load_settings(p) == good


def test_save_to_bare_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert m.save_settings(DEFAULTS, "s.json") is True


# ── config_dir ──────────────────────────────────────────────────────────────
def test_config_dir_honours_override(cfg):
    assert m.config_dir() == str(cfg)


@pytest.mark.parametrize("override", [None, ""])
def test_config_dir_falls_back_to_appdata(monkeypatch, tmp_path, override):
    if override is None:
        monkeypatch.delenv("MLUETOOTH_CONFIG_DIR")
    else:
        monkeypatch.setenv("MLUETOOTH_CONFIG_DIR", override)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert m.config_dir() == str(tmp_path / "Mluetooth")


def test_config_dir_without_appdata_uses_home(monkeypatch, tmp_path):
    monkeypatch.delenv("MLUETOOTH_CONFIG_DIR")
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert m.config_dir() == str(tmp_path / "Mluetooth")


# ── log_error ───────────────────────────────────────────────────────────────
def test_log_error_appends_timestamped_lines(cfg):
    m.log_error("first\n\n")
    m.log_error("second का")
    lines = (cfg / "error.log").read_text(encoding="utf-8").splitlines()
    stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d "
    assert len(lines) == 2
    assert re.fullmatch(stamp + "first", lines[0])
    assert re.fullmatch(stamp + "second का", lines[1])


def test_log_error_never_raises_when_folder_is_impossible(monkeypatch, tmp_path):
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv("MLUETOOTH_CONFIG_DIR", str(tmp_path / "file" / "cfg"))
    m.log_error("boom")
    assert (tmp_path / "file").read_text() == "x"


@pytest.mark.parametrize("text", [None, 5, "\ud800"], ids=["None", "int", "surrogate"])
def test_log_error_never_raises_on_odd_text(text):
    m.log_error(text)


# ── output_count ────────────────────────────────────────────────────────────
def test_output_count_is_an_int():
    n = m.output_count()
    assert type(n) is int and n >= -1


def test_output_count_is_minus_one_when_windows_call_fails(monkeypatch):
    monkeypatch.delattr(ctypes, "windll")
    assert m.output_count() == -1
