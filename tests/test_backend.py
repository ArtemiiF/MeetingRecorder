"""Tests for backend.py pure logic + mocked I/O boundaries."""
import io
import json
import os
import re
import signal
import sys
import threading
import types
from pathlib import Path

import pytest

# import backend.py from the app dir
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import backend  # noqa: E402


# ── emit / log / stage produce one valid json line each ────────────────────
def capture(fn, *a, **k):
    buf = io.StringIO()
    old = sys.stdout
    sys.stdout = buf
    try:
        fn(*a, **k)
    finally:
        sys.stdout = old
    lines = [l for l in buf.getvalue().splitlines() if l.strip()]
    return [json.loads(l) for l in lines]


def test_emit_is_one_json_line():
    out = capture(backend.emit, "stage", stage="llm", msg="hi")
    assert out == [{"event": "stage", "stage": "llm", "msg": "hi"}]


def test_emit_preserves_unicode():
    out = capture(backend.emit, "log", msg="Привет 🎙")
    assert out[0]["msg"] == "Привет 🎙"


def test_log_carries_current_stage():
    backend._CURRENT_STAGE = "general"
    assert capture(backend.log, "x")[0] == {"event": "log", "msg": "x", "stage": "general"}


def test_stage_sets_current_and_emits():
    out = capture(backend.stage, "save", "done")[0]
    assert out == {"event": "stage", "stage": "save", "msg": "done"}
    assert backend._CURRENT_STAGE == "save"
    # subsequent logs now tag the new stage
    assert capture(backend.log, "y")[0]["stage"] == "save"
    backend._CURRENT_STAGE = "general"  # reset for other tests


def test_stage_end_emits_status():
    assert capture(backend.stage_end, "llm", "fail", "no summary")[0] == {
        "event": "stage_end", "stage": "llm", "status": "fail", "msg": "no summary"}


# ── event-name contract (M4 arch-audit) ─────────────────────────────────────
# events.json (repo root) is the single source of truth shared with main.js's
# lib/events.js — backend.EVENT_NAMES (loaded at import time) is the SAME file,
# and emit() asserts every event it ever sends is a member of it. This section
# locks the OTHER direction: every EVENTS.* constant main.js's dispatch actually
# references must resolve to a name present in the SAME contract — main.js
# can't require() from here (this is Python), so the mapping ("classified-terms"
# -> "CLASSIFIED_TERMS") is reproduced from events.json directly, mirroring
# lib/events.js's own transform, rather than requiring a JS runtime.
APP_DIR = Path(__file__).resolve().parent.parent
EVENTS_JSON_PATH = APP_DIR / "events.json"
MAIN_JS_PATH = APP_DIR / "main.js"


def _event_name_to_const(name):
    """Mirrors lib/events.js's own transform exactly: uppercase, "-" -> "_"."""
    return name.upper().replace("-", "_")


def test_backend_event_names_loaded_from_the_shared_contract_file():
    assert backend.EVENT_NAMES is not None, "events.json must be present and valid for the contract to be enforced"
    data = json.loads(EVENTS_JSON_PATH.read_text(encoding="utf-8"))
    assert backend.EVENT_NAMES == frozenset(data["events"])


def test_emit_rejects_an_event_name_outside_the_contract():
    with pytest.raises(AssertionError):
        capture(backend.emit, "totally-not-a-real-event", msg="x")


def test_emit_accepts_every_name_actually_in_the_contract():
    # Belt-and-suspenders: every cataloged name must be a valid emit() call, not
    # just the ones backend.py happens to call today — keeps the contract file
    # itself honest as a superset, not just a lucky match of current usage.
    for name in backend.EVENT_NAMES:
        capture(backend.emit, name)  # must not raise


def test_cross_lock_every_EVENTS_constant_main_js_dispatches_on_resolves_to_a_cataloged_event_name():
    """The actual cross-lock (M4 arch-audit): scans main.js's source for every
    `EVENTS.SOME_NAME` token, maps each back to the event-name string it must
    resolve to (lib/events.js's transform), and asserts that string is present in
    events.json. A stale/renamed main.js reference (e.g. a typo like
    EVENTS.CLASIFIED, which lib/events.js would silently resolve to `undefined`
    and NEVER match any real ev.event string) fails HERE instead of silently
    dropping every occurrence of that event at runtime."""
    contract = frozenset(json.loads(EVENTS_JSON_PATH.read_text(encoding="utf-8"))["events"])
    const_to_name = {_event_name_to_const(name): name for name in contract}
    assert len(const_to_name) == len(contract), "two contract names collided onto the same constant — pick a less ambiguous event name"

    main_js_src = MAIN_JS_PATH.read_text(encoding="utf-8")
    referenced_consts = set(re.findall(r"EVENTS\.([A-Z_0-9]+)", main_js_src))
    assert referenced_consts, "sanity check: main.js should reference at least one EVENTS.* constant"

    unknown = referenced_consts - set(const_to_name.keys())
    assert not unknown, (
        f"main.js references EVENTS.{{{', '.join(sorted(unknown))}}} — no such constant exists in "
        f"events.json's contract (lib/events.js would silently resolve it to undefined, and "
        f"ev.event === undefined never matches a real string)"
    )


# ── model-cache path mirror lock (M5 arch-audit) ────────────────────────────
# lib/mainutil.js's hfCacheDir/whisperModelDir/vadJitPath/PYANNOTE_REPO_IDS must
# stay byte-identical to backend.py's own _WHISPER_MODEL_DIR/_VAD_JIT_PATH/
# _PYANNOTE_REPO_IDS (both sides' own comments already say so — see
# lib/mainutil.js:546-547) — the JS side pins these via hand-typed literal tests
# (tests/mainutil.test.js), but nothing previously locked backend.py's side to
# the SAME literals.
#
# Chose a regex-extraction test over a shared models-spec.json contract file
# (unlike M4's events.json): mainutil.js's functions take `homedir` as an
# explicit parameter (pure, computed per-call) while backend.py's are
# module-level absolute-path constants computed once via Path.home() —
# unifying the two behind a shared spec would mean restructuring backend.py's
# constant computation (a real, model-loading-critical code path) purely to
# serve a drift-lock. A zero-runtime-cost text-extraction test (no node
# subprocess, no CI dependency on a working `node` binary) buys the same
# protection against accidental drift without touching that code at all —
# reading backend.py's side via its LIVE imported attributes (not a second
# layer of source-text regex) keeps this test itself honest.
MAINUTIL_JS_PATH = APP_DIR / "lib" / "mainutil.js"


def _mainutil_js_source():
    return MAINUTIL_JS_PATH.read_text(encoding="utf-8")


def test_mirror_lock_whisper_repo_id_matches_backend_WHISPER_MODEL_DIR():
    src = _mainutil_js_source()
    m = re.search(r'function whisperModelDir\(homedir\) \{\s*\n\s*return hfCacheDir\(homedir, "([^"]+)"\);', src)
    assert m, "whisperModelDir's body shape changed in lib/mainutil.js — update this test's regex alongside it"
    js_repo_id = m.group(1)
    expected_dirname = "models--" + js_repo_id.replace("/", "--")
    assert backend._WHISPER_MODEL_DIR.name == expected_dirname, (
        f"lib/mainutil.js's whisperModelDir repo id ({js_repo_id!r}) no longer matches "
        f"backend.py's _WHISPER_MODEL_DIR ({backend._WHISPER_MODEL_DIR.name!r})"
    )


def test_mirror_lock_vad_jit_path_matches_backend_VAD_JIT_PATH():
    src = _mainutil_js_source()
    m = re.search(
        r"function vadJitPath\(homedir\) \{\s*\n\s*return path\.join\(\s*\n\s*homedir, (.+?)\s*\n\s*\);\s*\n\}",
        src,
    )
    assert m, "vadJitPath's body shape changed in lib/mainutil.js — update this test's regex alongside it"
    segments = re.findall(r'"([^"]+)"', m.group(1))
    js_relative = "/".join(segments)
    backend_relative = str(backend._VAD_JIT_PATH.relative_to(Path.home())).replace(os.sep, "/")
    assert js_relative == backend_relative, (
        f"lib/mainutil.js's vadJitPath ({js_relative!r}) no longer matches "
        f"backend.py's _VAD_JIT_PATH ({backend_relative!r})"
    )


def test_mirror_lock_pyannote_repo_ids_match_backend_PYANNOTE_REPO_IDS():
    src = _mainutil_js_source()
    m = re.search(r"const PYANNOTE_REPO_IDS = \[(.*?)\];", src, re.S)
    assert m, "PYANNOTE_REPO_IDS's literal shape changed in lib/mainutil.js — update this test's regex alongside it"
    js_ids = re.findall(r'"([^"]+)"', m.group(1))
    assert js_ids == list(backend._PYANNOTE_REPO_IDS), (
        f"lib/mainutil.js's PYANNOTE_REPO_IDS ({js_ids!r}) no longer matches "
        f"backend.py's _PYANNOTE_REPO_IDS ({list(backend._PYANNOTE_REPO_IDS)!r})"
    )


# ── filter_hallucinations ───────────────────────────────────────────────────
def seg(text, start=0.0, end=5.0):
    return {"text": text, "start": start, "end": end}


@pytest.fixture
def pipe():
    return backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False)


@pytest.fixture(autouse=True)
def _no_real_lmstudio_by_default(monkeypatch):
    """"Всё замокано" (HANDOFF.md) is an invariant of this suite — no test may
    depend on a real LM Studio being reachable. Unlike `correct`/`meta`, the
    `suggest` pipeline stage calls LM Studio UNCONDITIONALLY whenever there is a
    transcript, so any full `.process()` test that doesn't otherwise stub it
    would now reach a real `requests.post` — and LM Studio may actually be
    running on :1234 on a dev machine, which would make tests slow/non-deterministic.
    Default every test to a safe non-200 stub; a test that wants a specific
    canned LLM response calls install_fake_requests(monkeypatch, ...) itself,
    which simply overwrites this default for that one test.

    Stubs both `.post` and `.get` — `_rag_discover_embed_model` calls
    `requests.get`, which this fake module previously lacked entirely, so any
    RAG test relying on the *default* stub (rather than installing its own
    fake) saw an AttributeError swallowed by that function's `except Exception`
    into a silent None instead of an explicit non-200 response."""
    fake = types.ModuleType("requests")

    class _DefaultResp:
        status_code = 503
        def json(self):
            return {}

    fake.post = lambda *a, **k: _DefaultResp()
    fake.get = lambda *a, **k: _DefaultResp()
    # see install_fake_requests below for why .exceptions must exist even
    # though this default stub never raises. Module-level names resolve at
    # call time, so referencing the classes defined further down the file is
    # safe here.
    fake.exceptions = types.SimpleNamespace(
        Timeout=FakeRequestsTimeout, ConnectionError=FakeRequestsConnectionError,
        ConnectTimeout=FakeRequestsConnectTimeout)
    monkeypatch.setitem(sys.modules, "requests", fake)


def test_filter_keeps_normal_speech(pipe):
    segs = [seg("Давай обсудим релиз на следующей неделе")]
    assert len(pipe.filter_hallucinations(segs)) == 1


def test_filter_drops_empty_and_tiny(pipe):
    assert pipe.filter_hallucinations([seg(""), seg(" "), seg("a")]) == []


def test_filter_drops_repeated_syllables(pipe):
    assert pipe.filter_hallucinations([seg("па па па па па")]) == []


def test_filter_drops_long_letter_runs(pipe):
    assert pipe.filter_hallucinations([seg("ааааааааа")]) == []


def test_filter_drops_low_diversity(pipe):
    assert pipe.filter_hallucinations([seg("да да да да да да да нет")]) == []


def test_filter_drops_known_hallucinations(pipe):
    for bad in ["Субтитры сделал кто-то", "Спасибо что смотрите видео",
                "продолжение следует скоро"]:
        assert pipe.filter_hallucinations([seg(bad)]) == [], bad


def test_filter_drops_too_fast(pipe):
    # 200 chars over 1s = 200 chars/sec >> 30 threshold
    assert pipe.filter_hallucinations([seg("я" * 200, 0.0, 1.0)]) == []


def test_filter_drops_short_suspicious(pipe):
    # duration < 0.8 and len < 4
    assert pipe.filter_hallucinations([seg("эээ", 0.0, 0.5)]) == []


# ── note assembly ───────────────────────────────────────────────────────────
def test_add_audio_link_inserts_after_frontmatter(pipe):
    note = "---\ntype: meeting\n---\n\n# Встреча\n\ntext"
    out = pipe.add_audio_link(note, "meeting-x.wav")
    assert "![[meeting-x.wav]]" in out
    # link section sits after the closing frontmatter, before the heading body
    fm_end = out.index("---", out.index("---") + 3)
    assert out.index("![[meeting-x.wav]]") > fm_end


def test_add_audio_link_no_frontmatter_prepends(pipe):
    out = pipe.add_audio_link("# Встреча\n\ntext", "a.wav")
    assert out.startswith("\n## 🎵 Аудио запись")
    assert "![[a.wav]]" in out


def test_add_transcript_appends_details(pipe):
    out = pipe.add_transcript("# note", "полный текст тут")
    assert "<details>" in out and "полный текст тут" in out
    assert "## 📄 Полный транскрипт" in out


def test_basic_note_has_frontmatter_and_heading(pipe):
    n = pipe.basic_note("транскрипт")
    assert n.startswith("---\ntype: meeting")
    assert "# Встреча" in n


# ── summarize (mock LM Studio over requests) ────────────────────────────────
class FakeRequestsTimeout(Exception):
    """Stand-in for requests.exceptions.Timeout. Real requests's exception
    hierarchy is unrelated to the builtin TimeoutError (verified against the
    installed requests package), so a test that wants to exercise
    correct_glossary_llm's Timeout-specific branch must raise THIS class —
    install_fake_requests registers it as the fake module's
    `.exceptions.Timeout` so `except requests.exceptions.Timeout` matches it
    exactly like it would the real thing."""


class FakeRequestsConnectionError(Exception):
    """Stand-in for requests.exceptions.ConnectionError — see FakeRequestsTimeout."""


class FakeRequestsConnectTimeout(FakeRequestsConnectionError, FakeRequestsTimeout):
    """Stand-in for requests.exceptions.ConnectTimeout — the real class
    inherits from BOTH ConnectionError and Timeout (a connect attempt that
    timed out is legitimately either). Which except clause actually catches
    it is a question of clause ORDER in correct_glossary_llm (Timeout is
    checked before ConnectionError there), not of class identity — this class
    exists so a test can pin that ordering against a silent regression."""


def install_fake_requests(monkeypatch, *, status=200, payload=None, raise_exc=None):
    fake = types.ModuleType("requests")
    calls = {}

    class Resp:
        status_code = status
        def json(self):
            return payload

    def post(url, json=None, timeout=None):
        calls["url"] = url
        calls["json"] = json
        calls["timeout"] = timeout
        if raise_exc:
            raise raise_exc
        return Resp()

    fake.post = post
    # correct_glossary_llm's except clauses match requests.exceptions.Timeout /
    # .ConnectionError by name — Python evaluates that attribute lookup to
    # check for a match on EVERY exception raised in the try block, so the
    # fake module needs this shape even for tests that raise some other
    # exception entirely (e.g. a plain builtin ConnectionError), or the
    # lookup itself blows up with AttributeError before the real except
    # clause is ever reached. ConnectTimeout is included for parity with the
    # real requests.exceptions module, which exposes it too.
    fake.exceptions = types.SimpleNamespace(
        Timeout=FakeRequestsTimeout, ConnectionError=FakeRequestsConnectionError,
        ConnectTimeout=FakeRequestsConnectTimeout)
    monkeypatch.setitem(sys.modules, "requests", fake)
    return calls


def test_summarize_success_returns_content(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "СВОДКА"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    out = pipe.summarize("транскрипт", "сделай сводку")
    assert out == "СВОДКА"
    # user prompt forwarded verbatim into the request body
    user_msg = calls["json"]["messages"][1]["content"]
    assert "сделай сводку" in user_msg
    assert "транскрипт" in user_msg


def test_lmstudio_post_adds_idle_ttl_and_keeps_caller_payload(monkeypatch):
    calls = install_fake_requests(monkeypatch, payload={})
    body = {"model": "m", "messages": []}
    backend.lmstudio_post("http://localhost:1234/v1/chat/completions", json=body, timeout=7)
    assert calls["json"] == {"model": "m", "messages": [], "ttl": 300}
    assert calls["timeout"] == 7
    assert body == {"model": "m", "messages": []}


def test_every_lmstudio_post_goes_through_ttl_helper():
    src = Path(backend.__file__).read_text(encoding="utf-8")
    assert src.count("requests.post(") == 1


def test_summary_and_embedding_requests_carry_idle_ttl(monkeypatch, pipe):
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "S"}}]})
    assert pipe.summarize("t", "p") == "S"
    assert calls["json"]["ttl"] == 300
    calls = install_fake_requests(monkeypatch, payload={"data": [{"embedding": [0.5]}]})
    assert backend._rag_embed(["a"], "http://localhost:1234", "e") is not None
    assert calls["url"].endswith("/v1/embeddings")
    assert calls["json"]["ttl"] == 300


def test_summarize_empty_content_returns_none_not_reasoning(monkeypatch, pipe):
    # reasoning_content is NEVER used as the summary body (per backend.py:507-508 comment).
    # When only reasoning_content is present (content absent/empty), summarize must return None.
    payload = {"choices": [{"message": {"reasoning_content": "РАЗМЫШЛЕНИЕ"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    assert pipe.summarize("t", "p") is None


def test_summarize_non_200_returns_none(monkeypatch, pipe):
    install_fake_requests(monkeypatch, status=500, payload={})
    assert pipe.summarize("t", "p") is None


def test_summarize_no_choices_returns_none(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": []})
    assert pipe.summarize("t", "p") is None


def test_summarize_swallows_exception(monkeypatch, pipe):
    install_fake_requests(monkeypatch, raise_exc=ConnectionError("LM Studio down"))
    assert pipe.summarize("t", "p") is None


# ── regression lock: fast_model must NEVER leak into summarize's request body —
# the summary deliberately stays on the default loaded model even when a fast
# model is configured for the mechanical calls (correct/title/suggest).
def test_summarize_never_gains_model_field_even_when_fast_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, fast_model="google/gemma-3-4b")
    payload = {"choices": [{"message": {"content": "СВОДКА"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    pipe.summarize("транскрипт", "сделай сводку")
    assert "model" not in calls["json"]


# ── summarize / main-model override (substantive LLM call) ─────────────────
def test_summarize_includes_model_field_when_main_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, main_model="qwen/qwen3.5-9b")
    payload = {"choices": [{"message": {"content": "СВОДКА"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    pipe.summarize("транскрипт", "сделай сводку")
    assert calls["json"]["model"] == "qwen/qwen3.5-9b"


# Regression lock: empty main_model must preserve today's behaviour byte-identical —
# no "model" key at all, so the reasoning model with thinking stays the default loaded one.
def test_summarize_omits_model_field_when_main_model_empty(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "СВОДКА"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    pipe.summarize("транскрипт", "сделай сводку")
    assert "model" not in calls["json"]


# ── summarize / language pinning ────────────────────────────────────────────
# Mirrors generate_title's own ru/en pin (owner report there: Russian titles on
# English-language meetings) — the summary must match the pipeline's transcription
# language, not whatever language the LLM happens to answer in by default.
def test_summarize_pins_russian_for_ru_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="ru")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "СВОДКА"}}]})
    pipe.summarize("транскрипт", "сделай сводку")
    assert "на русском языке" in calls["json"]["messages"][0]["content"]


def test_summarize_pins_english_for_en_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="en")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Summary"}}]})
    pipe.summarize("транскрипт", "сделай сводку")
    assert "Answer in English" in calls["json"]["messages"][0]["content"]


def test_summarize_no_language_pin_for_auto_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="auto")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Summary"}}]})
    pipe.summarize("транскрипт", "сделай сводку")
    system_content = calls["json"]["messages"][0]["content"]
    assert "на русском языке" not in system_content
    assert "Answer in English" not in system_content


# ── list_devices / find_device_index (mock pyaudio) ─────────────────────────
class FakePyAudio:
    def __init__(self, devices, default_index=0):
        self._devs = devices
        self._default = default_index
    def get_device_count(self):
        return len(self._devs)
    def get_device_info_by_index(self, i):
        return self._devs[i]
    def get_default_input_device_info(self):
        return {"index": self._default}
    def terminate(self):
        pass


def install_fake_pyaudio(monkeypatch, devices, default_index=0):
    fake = types.ModuleType("pyaudio")
    fake.PyAudio = lambda: FakePyAudio(devices, default_index)
    fake.paInt16 = 8
    monkeypatch.setitem(sys.modules, "pyaudio", fake)


def test_list_devices_filters_inputs_and_flags(monkeypatch):
    devs = [
        {"name": "MacBook Mic", "maxInputChannels": 1},
        {"name": "Speakers", "maxInputChannels": 0},          # output only -> excluded
        {"name": "Meeting Recorder Input", "maxInputChannels": 3},
    ]
    install_fake_pyaudio(monkeypatch, devs, default_index=0)
    out = backend.list_devices()
    names = [d["name"] for d in out]
    assert "Speakers" not in names
    assert len(out) == 2
    mri = next(d for d in out if d["name"] == "Meeting Recorder Input")
    assert mri["preferred"] is True and mri["index"] == 2
    assert next(d for d in out if d["name"] == "MacBook Mic")["default"] is True


def make_wav(path, seconds=0.2, rate=16000):
    import wave as wavemod
    with wavemod.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))


def make_wav_from_samples(path, samples, rate, channels=1):
    """Write int16 PCM `samples` (already interleaved if multi-channel) to a WAV file."""
    import wave as wavemod
    with wavemod.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype("<i2").tobytes())


def make_offset_pair(tmp_path, shift_ms, late, mic_rate=44100, sys_rate=16000,
                      mic_channels=1, seed=42, dur_s=2.5):
    """Build a (mic.wav, system.wav) pair that share the same underlying noise content
    but were resampled from a common source to their own native rates/channel counts,
    with one track missing its first `shift_ms` of real-world audio (the "started
    late" model — see design doc §3). Used to exercise estimate_start_offset_ms with
    a known, verifiable ground-truth offset."""
    import numpy as np
    from scipy.signal import resample_poly
    rng = np.random.default_rng(seed)
    base_rate = 48000
    base = rng.standard_normal(int(base_rate * (dur_s + shift_ms / 1000 + 0.5)))
    mic_full = resample_poly(base, mic_rate, base_rate)
    sys_full = resample_poly(base, sys_rate, base_rate)
    mic_shift = int(round(shift_ms / 1000 * mic_rate)) if late == "mic" else 0
    sys_shift = int(round(shift_ms / 1000 * sys_rate)) if late == "system" else 0
    mic_track = mic_full[mic_shift:mic_shift + int(mic_rate * dur_s)]
    sys_track = sys_full[sys_shift:sys_shift + int(sys_rate * dur_s)]

    def to_int16(x):
        peak = np.max(np.abs(x)) + 1e-9
        return (x / peak * 30000).astype("<i2")

    mic16, sys16 = to_int16(mic_track), to_int16(sys_track)
    if mic_channels == 2:
        stereo = np.empty(mic16.size * 2, dtype="<i2")
        stereo[0::2] = mic16
        stereo[1::2] = mic16
        mic16 = stereo

    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, mic16, mic_rate, mic_channels)
    make_wav_from_samples(sys_path, sys16, sys_rate, 1)
    return mic_path, sys_path


def test_parse_frontmatter():
    fm = backend._parse_frontmatter('---\ntitle: "Тема"\ntemplate: "X"\nlanguage: "ru"\n---\nbody')
    assert fm["title"] == "Тема" and fm["template"] == "X" and fm["language"] == "ru"
    assert backend._parse_frontmatter("no frontmatter") == {}


def test_find_audio_strips_lang_suffix():
    files = ["meeting-s-en.md", "meeting-s.wav"]
    assert backend._find_audio("meeting-s-en.md", files) == "meeting-s.wav"
    assert backend._find_audio("meeting-s.md", ["meeting-s.md"]) is None


def test_set_frontmatter_multi_and_skip_empty(pipe):
    n = pipe.set_frontmatter("# x", {"title": "T", "template": "Tmpl", "language": "ru"})
    assert 'title: "T"' in n and 'template: "Tmpl"' in n and 'language: "ru"' in n
    assert pipe.set_frontmatter("# x", {"title": "", "template": ""}) == "# x"


def test_index_reconcile_add_then_drop(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-1000.md").write_text(
        '---\ntitle: "A"\ntemplate: "Митинг"\nlanguage: "ru"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-01-01-1000.wav").write_bytes(b"x" * 50)
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out))
    items = backend._db_list(conn)
    assert len(items) == 1
    assert items[0]["title"] == "A" and items[0]["template"] == "Митинг"
    assert items[0]["stamp"] == "2026-01-01-1000"
    assert items[0]["audio"].endswith("meeting-2026-01-01-1000.wav")
    # delete the note → reconcile drops the stale row (md is source of truth)
    (out / "meeting-2026-01-01-1000.md").unlink()
    backend._reconcile(conn, str(out))
    assert backend._db_list(conn) == []
    conn.close()


# ── _reconcile with vault_root — История survives PARA filing (moving the note out of
# out_dir) instead of dropping it once _reconcile no longer finds it there ────────────
def test_reconcile_vault_root_tracks_note_moved_out_of_out_dir(tmp_path):
    vault = tmp_path / "vault"
    out = vault / "Meetings"; out.mkdir(parents=True)
    note = out / "meeting-2026-07-08-184655.md"
    note.write_text('---\ntitle: "A"\ntemplate: "Митинг"\n---\n# x', encoding="utf-8")
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out), str(vault))
    items = backend._db_list(conn)
    assert len(items) == 1 and items[0]["note"] == str(note)
    # PARA filing: move the note into a vault subdir outside out_dir
    archive = vault / "Archives" / "Исходные встречи"; archive.mkdir(parents=True)
    new_path = archive / note.name
    note.rename(new_path)
    backend._reconcile(conn, str(out), str(vault))
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1  # ONE row survives the move, not a duplicate + a dangling old row
    assert items[0]["note"] == str(new_path)
    assert items[0]["title"] == "A"


def test_reconcile_vault_root_does_not_duplicate_note_still_in_out_dir(tmp_path):
    # out_dir nested inside vault_root — the recursive vault walk would re-find the same
    # physical file the plain out_dir scan already found; stamp-identity dedup (plus the
    # skip_dir prune) must collapse that to a single row, not two.
    vault = tmp_path / "vault"
    out = vault / "Meetings"; out.mkdir(parents=True)
    (out / "meeting-2026-07-08-184655.md").write_text('---\ntitle: "A"\n---\n# x', encoding="utf-8")
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out), str(vault))
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1


def test_reconcile_vault_root_still_drops_note_deleted_from_disk(tmp_path):
    vault = tmp_path / "vault"
    out = vault / "Meetings"; out.mkdir(parents=True)
    archive = vault / "Archives"; archive.mkdir()
    note = archive / "meeting-2026-07-08-184655.md"
    note.write_text('---\ntitle: "A"\n---\n# x', encoding="utf-8")
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out), str(vault))
    assert len(backend._db_list(conn)) == 1
    note.unlink()  # deleted straight from disk, not moved — md is source of truth, must drop
    backend._reconcile(conn, str(out), str(vault))
    items = backend._db_list(conn)
    conn.close()
    assert items == []


def test_reconcile_vault_root_skips_hidden_dirs(tmp_path):
    vault = tmp_path / "vault"
    out = vault / "Meetings"; out.mkdir(parents=True)
    hidden = vault / ".obsidian"; hidden.mkdir()
    (hidden / "meeting-2026-07-08-184655.md").write_text('---\ntitle: "Hidden"\n---\n# x', encoding="utf-8")
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out), str(vault))
    items = backend._db_list(conn)
    conn.close()
    assert items == []  # a note inside a hidden dir (.obsidian/.trash/...) must never surface


def test_cmd_history_passes_vault_root_through_to_reconcile(tmp_path):
    vault = tmp_path / "vault"
    out = vault / "Meetings"; out.mkdir(parents=True)
    archive = vault / "Archives"; archive.mkdir()
    (archive / "meeting-2026-07-08-184655.md").write_text('---\ntitle: "Filed"\n---\n# x', encoding="utf-8")
    db = str(tmp_path / "i.db")
    events = capture(backend.cmd_history, str(out), db, str(vault))
    items = [e for e in events if e["event"] == "history"][0]["items"]
    assert len(items) == 1 and items[0]["title"] == "Filed"


def test_db_list_orders_by_stamp_not_mtime(tmp_path):
    # Owner complaint: rail order silently reshuffles after a post-hoc edit (e.g. speaker
    # rename) bumps a note's mtime. Order must follow the recording-time `stamp`, not mtime.
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text(
        '---\ntitle: "Old"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-06-01-100000.md").write_text(
        '---\ntitle: "New"\n---\n# x', encoding="utf-8")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out))
    # bump the OLD note's mtime to "now" (newer than the new note's mtime) — simulates a
    # post-hoc edit like rename-speakers rewriting the file — then re-reconcile.
    now = Path(out / "meeting-2026-01-01-100000.md").stat().st_mtime
    os.utime(out / "meeting-2026-01-01-100000.md", (now + 1000, now + 1000))
    backend._reconcile(conn, str(out))
    items = backend._db_list(conn)
    conn.close()
    # despite the old note now having the newest mtime, stamp-DESC keeps it second.
    assert [it["title"] for it in items] == ["New", "Old"]


def test_db_list_has_no_cap(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    n = 210  # more than the old hardcoded limit=200
    for i in range(n):
        (out / f"meeting-2026-01-01-{i:06d}.md").write_text(
            f'---\ntitle: "N{i}"\n---\n# x', encoding="utf-8")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out))
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == n


def test_db_connect_sets_busy_timeout(tmp_path):
    # A manual reindex and a background auto-index can still overlap briefly (the
    # in-flight guard lives in main.js, not here) — busy_timeout makes a concurrent
    # writer wait for the lock instead of failing with SQLITE_BUSY.
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    timeout_ms = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.close()
    assert timeout_ms == 10000


def test_process_records_template_in_index_and_frontmatter(monkeypatch, tmp_path):
    out = tmp_path / "v"
    db = str(tmp_path / "i.db")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(out), diarize=False, template="Митинг", db_path=db, language="ru")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    capture(p.process, str(src), "prompt")
    conn = backend._db_connect(db)
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1 and items[0]["template"] == "Митинг"
    note = list(out.glob("*.md"))[0].read_text(encoding="utf-8")
    assert 'template: "Митинг"' in note  # frontmatter is the rebuildable source of truth


# ── note date = when the meeting was recorded, not when it was processed ──────
# 2026-12-08: a recording made on 2026-12-07 was processed the next morning and saved
# as "Встреча 08.12.2026", meeting-2026-12-08-….md, under 08.12 in История.
def _process_recording(monkeypatch, tmp_path, recorded_at, summary=None, cache_dir=None, prompts=None,
                       do_summary=True):
    out = tmp_path / "v"
    db = str(tmp_path / "i.db")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(out), diarize=False, template="Митинг", db_path=db,
                         language="ru", cache_dir=cache_dir, do_summary=do_summary)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})

    def fake_summarize(t, pr):
        if prompts is not None:
            prompts.append(p.meeting_date_line())
        return summary
    monkeypatch.setattr(p, "summarize", fake_summarize)
    capture(p.process, str(src), "prompt", recorded_at=recorded_at)
    conn = backend._db_connect(db)
    items = backend._db_list(conn)
    conn.close()
    return out, items


def test_process_names_and_dates_the_note_by_the_recording_time(monkeypatch, tmp_path):
    out, items = _process_recording(monkeypatch, tmp_path, "2026-12-07-120004")
    notes = list(out.glob("*.md"))
    assert [n.name for n in notes] == ["meeting-2026-12-07-120004.md"]
    note = notes[0].read_text(encoding="utf-8")
    assert "date: 2026-12-07" in note
    assert "# Встреча 07.12.2026" in note
    assert (out / "meeting-2026-12-07-120004.wav").exists(), "the vault audio copy carries the same stamp"
    assert items[0]["date"] == "2026-12-07" and items[0]["stamp"] == "2026-12-07-120004"


def test_summary_prompt_gives_the_meeting_date_for_a_recording(monkeypatch, tmp_path):
    prompts = []
    _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", prompts=prompts)
    assert prompts == ["Дата встречи: 2026-12-07"]


def test_summary_prompt_keeps_todays_date_without_a_recording_time(monkeypatch, tmp_path):
    prompts = []
    _process_recording(monkeypatch, tmp_path, None, prompts=prompts)
    assert prompts == [f"Сегодняшняя дата: {backend.datetime.now().strftime('%Y-%m-%d')}"]


def test_summarize_sends_the_meeting_date_to_the_model(monkeypatch):
    # With a summary the model writes the note's date and heading — from this line.
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="ru")
    pipe._meeting_day = "2026-12-07"
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "СВОДКА"}}]})
    pipe.summarize("транскрипт", "сделай сводку")
    user = calls["json"]["messages"][1]["content"]
    assert "Дата встречи: 2026-12-07" in user
    assert "Сегодняшняя дата" not in user


def test_note_without_summary_is_dated_by_the_recording_time(monkeypatch, tmp_path):
    out, items = _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", do_summary=False)
    note = (out / "meeting-2026-12-07-120004.md").read_text(encoding="utf-8")
    assert "date: 2026-12-07" in note and "# Встреча 07.12.2026" in note


def test_retry_of_a_recording_keeps_the_stamp_its_first_attempt_took(monkeypatch, tmp_path):
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp-recorded.txt").write_text("2026-12-07-120005", encoding="utf-8")
    out, items = _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", cache_dir=str(cache))
    assert [n.name for n in out.glob("*.md")] == ["meeting-2026-12-07-120005.md"]


def test_recording_time_wins_over_a_stamp_cached_by_an_older_version(monkeypatch, tmp_path):
    # Attempts before v1.4.22 cached their processing time; a retry must not keep it.
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-12-08-093000", encoding="utf-8")
    out, items = _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", cache_dir=str(cache))
    assert [n.name for n in out.glob("*.md")] == ["meeting-2026-12-07-120004.md"]
    assert "date: 2026-12-07" in (out / "meeting-2026-12-07-120004.md").read_text(encoding="utf-8")
    assert (cache / "stamp-recorded.txt").read_text(encoding="utf-8") == "2026-12-07-120004"


def test_an_older_attempts_unused_vault_audio_is_renamed_not_copied_again(monkeypatch, tmp_path):
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-12-08-093000", encoding="utf-8")
    out = tmp_path / "v"; out.mkdir()
    (out / "meeting-2026-12-08-093000.wav").write_bytes(b"old copy")
    _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", cache_dir=str(cache))
    assert not (out / "meeting-2026-12-08-093000.wav").exists()
    assert (out / "meeting-2026-12-07-120004.wav").read_bytes() == b"old copy"


def test_an_older_attempts_vault_audio_used_by_a_note_stays(monkeypatch, tmp_path):
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-12-08-093000", encoding="utf-8")
    out = tmp_path / "v"; out.mkdir()
    (out / "meeting-2026-12-08-093000.wav").write_bytes(b"old copy")
    (out / "meeting-2026-12-08-093000.md").write_text("---\ntitle: x\n---\n", encoding="utf-8")
    _process_recording(monkeypatch, tmp_path, "2026-12-07-120004", cache_dir=str(cache))
    assert (out / "meeting-2026-12-08-093000.wav").read_bytes() == b"old copy"
    assert (out / "meeting-2026-12-07-120004.wav").read_bytes() == b"x", "a fresh copy of this recording"


def test_two_recordings_started_in_one_second_get_different_stamps(monkeypatch, tmp_path):
    # The second would overwrite the first one's note, skip its own audio copy, and
    # main.js would then delete its only recording folder.
    out = tmp_path / "v"; out.mkdir()
    (out / "meeting-2026-12-07-120004.md").write_text("first", encoding="utf-8")
    (out / "meeting-2026-12-07-120004.wav").write_bytes(b"first audio")
    _process_recording(monkeypatch, tmp_path, "2026-12-07-120004")
    assert (out / "meeting-2026-12-07-120004.md").read_text(encoding="utf-8") == "first"
    assert (out / "meeting-2026-12-07-120004.wav").read_bytes() == b"first audio"
    assert (out / "meeting-2026-12-07-120005.md").exists()
    assert (out / "meeting-2026-12-07-120005.wav").read_bytes() == b"x"


def test_import_retry_keeps_its_cached_stamp(monkeypatch, tmp_path):
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-12-08-093000", encoding="utf-8")
    out, items = _process_recording(monkeypatch, tmp_path, None, cache_dir=str(cache))
    assert [n.name for n in out.glob("*.md")] == ["meeting-2026-12-08-093000.md"]


def test_process_ignores_a_malformed_recording_time(monkeypatch, tmp_path):
    out, items = _process_recording(monkeypatch, tmp_path, "../../etc")
    names = [n.name for n in out.glob("*.md")]
    assert len(names) == 1 and re.match(r"^meeting-\d{4}-\d{2}-\d{2}-\d{6}\.md$", names[0])


def test_cli_process_passes_recorded_at(monkeypatch, tmp_path):
    seen = {}

    def fake_process(self, audio_file, user_prompt, **kw):
        seen.update(kw)
    monkeypatch.setattr(backend.Pipeline, "process", fake_process)
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    prompt = tmp_path / "p.txt"; prompt.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["backend.py", "process", "--in", str(src), "--prompt-file", str(prompt),
                                      "--out-dir", str(tmp_path / "v"), "--recorded-at", "2026-12-07-120004"])
    capture(backend.main)
    assert seen.get("recorded_at") == "2026-12-07-120004"


def test_cmd_classify_valid_category(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("проект лендинг к марту", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"Лендинг"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["category"] == "projects" and ev["project"] == "Лендинг"


def test_cmd_classify_rejects_bad_category(monkeypatch, tmp_path):
    # Design decision: invalid LLM category must emit "error", NOT be normalized to a default.
    # backend.py:1004-1014: invalid cc → continue (skip) → cat stays empty → emit("error", ...)
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"WEIRD","project":"P"}'}}]})
    events = capture(backend.cmd_classify, str(note))
    assert any(e["event"] == "error" for e in events), f"expected error event, got: {events}"


# ── cmd_classify kind/person/mission sub-classification (T4-T6, ux-para-batch —
# PARA folder-hierarchy filing needs to distinguish one-to-ones and mission dailies
# from ordinary projects) ───────────────────────────────────────────────────────
def test_cmd_classify_projects_kind_one_to_one_carries_person(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("синк с Ильшатом", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"projects","project":"Ильшат","kind":"one_to_one","person":"Ильшат"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "one_to_one" and ev["person"] == "Ильшат" and ev["mission"] == ""


def test_cmd_classify_projects_kind_mission_daily_carries_mission(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("дейли по миссии X", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"projects","project":"X","kind":"mission_daily","mission":"X"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "mission_daily" and ev["mission"] == "X" and ev["person"] == ""


def test_cmd_classify_kind_defaults_to_other_when_llm_omits_it(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("проект лендинг", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"Лендинг"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "other" and ev["person"] == "" and ev["mission"] == ""


def test_cmd_classify_one_to_one_without_person_downgrades_to_other(monkeypatch, tmp_path):
    # Hard code gate (mirrors the category gate / PR #13 pattern): a claimed one_to_one
    # with no person name is not trustworthy enough to build a "один-на-один с <person>"
    # folder from — downgrade rather than file under a blank name.
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"projects","project":"P","kind":"one_to_one","person":""}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "other" and ev["person"] == ""


def test_cmd_classify_mission_daily_without_mission_downgrades_to_other(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"projects","project":"P","kind":"mission_daily","mission":""}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "other" and ev["mission"] == ""


def test_cmd_classify_kind_ignored_for_non_projects_category(monkeypatch, tmp_path):
    # kind/person/mission only ever mean something for category=="projects" — a
    # non-projects category must never carry them through, even if the LLM's JSON
    # (invalidly) includes them.
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"areas","project":"P","kind":"one_to_one","person":"Ильшат"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["category"] == "areas" and ev["kind"] == "" and ev["person"] == "" and ev["mission"] == ""


def test_cmd_classify_invalid_kind_value_coerced_to_other(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content":
        '{"category":"projects","project":"P","kind":"weird"}'}}]})
    ev = [e for e in capture(backend.cmd_classify, str(note)) if e["event"] == "classified"][0]
    assert ev["kind"] == "other"


# ── cmd_classify language pin (T7, ux-para-batch — mirrors generate_title's own
# ru/en pin so project/person/mission come back in the meeting's own language) ──
def test_cmd_classify_language_ru_pins_system_message(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"P"}'}}]})
    capture(backend.cmd_classify, str(note), "", "", "ru")
    assert "русском" in calls["json"]["messages"][0]["content"]


def test_cmd_classify_language_en_pins_system_message(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"P"}'}}]})
    capture(backend.cmd_classify, str(note), "", "", "en")
    assert "English" in calls["json"]["messages"][0]["content"]


def test_cmd_classify_no_language_arg_leaves_system_message_unpinned(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("x", encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"P"}'}}]})
    capture(backend.cmd_classify, str(note))
    msg = calls["json"]["messages"][0]["content"]
    assert "русском" not in msg and "English" not in msg


# ── cmd_classify_terms (Словарь tab's «Разложить по категориям» — glossary
# «Мои» auto-classification into the fixed GLOSSARY_TERM_CATEGORIES buckets) ──
def test_cmd_classify_terms_happy_path(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Иван Петров", "Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Иван Петров": "Люди", "Mindbox": "Продукты и инструменты"}'}}]})
    ev = [e for e in capture(backend.cmd_classify_terms, str(terms_file)) if e["event"] == "classified-terms"][0]
    assert ev["categories"] == {"иван петров": "Люди", "mindbox": "Продукты и инструменты"}


def test_cmd_classify_terms_drops_invented_terms_not_in_input(monkeypatch, tmp_path):
    # Hard gate (mirrors suggest_glossary_terms's own invention-guard): a key the LLM
    # returns that wasn't in the input batch is dropped outright, never merged in.
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Mindbox": "Продукты и инструменты", "ChatGPT": "Люди"}'}}]})
    ev = [e for e in capture(backend.cmd_classify_terms, str(terms_file)) if e["event"] == "classified-terms"][0]
    assert ev["categories"] == {"mindbox": "Продукты и инструменты"}


def test_cmd_classify_terms_invalid_category_coerced_to_other(monkeypatch, tmp_path):
    # Unlike cmd_classify (invalid category → "error"), classify-terms is a BATCH call —
    # one wobbly category must not blow up the whole batch, so it's coerced to «Другое».
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Плов"]), encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Плов": "Кулинария"}'}}]})
    ev = [e for e in capture(backend.cmd_classify_terms, str(terms_file)) if e["event"] == "classified-terms"][0]
    assert ev["categories"] == {"плов": "Другое"}


def test_cmd_classify_terms_lm_unreachable_degrades_to_error_event(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, raise_exc=ConnectionError("LM Studio down"))
    ev = capture(backend.cmd_classify_terms, str(terms_file))
    assert any(e["event"] == "error" for e in ev), f"expected error event, got: {ev}"
    assert not any(e["event"] == "classified-terms" for e in ev)


def test_cmd_classify_terms_non_200_degrades_to_error_event(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, status=503, payload={})
    ev = capture(backend.cmd_classify_terms, str(terms_file))
    assert any(e["event"] == "error" for e in ev)


def test_cmd_classify_terms_empty_llm_content_degrades_to_error_event(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": ""}}]})
    ev = capture(backend.cmd_classify_terms, str(terms_file))
    assert any(e["event"] == "error" for e in ev)


def test_cmd_classify_terms_salvages_from_reasoning_content_when_content_empty(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": "", "reasoning_content": '{"Mindbox": "Продукты и инструменты"}'}}]})
    ev = [e for e in capture(backend.cmd_classify_terms, str(terms_file)) if e["event"] == "classified-terms"][0]
    assert ev["categories"] == {"mindbox": "Продукты и инструменты"}


def test_cmd_classify_terms_empty_terms_list_emits_empty_categories_without_calling_llm(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps([]), encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "{}"}}]})
    ev = [e for e in capture(backend.cmd_classify_terms, str(terms_file)) if e["event"] == "classified-terms"][0]
    assert ev["categories"] == {}
    assert calls == {}, "requests.post must never be invoked for an empty batch"


def test_cmd_classify_terms_unreadable_terms_file_emits_error(monkeypatch, tmp_path):
    ev = capture(backend.cmd_classify_terms, str(tmp_path / "missing.json"))
    assert any(e["event"] == "error" for e in ev)


def test_cmd_classify_terms_malformed_terms_file_emits_error(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text('{"not": "a list"}', encoding="utf-8")
    ev = capture(backend.cmd_classify_terms, str(terms_file))
    assert any(e["event"] == "error" for e in ev)


def test_cmd_classify_terms_includes_fast_model_field_when_set(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": '{"Mindbox":"Термины"}'}}]})
    backend.cmd_classify_terms(str(terms_file), fast_model="google/gemma-3-4b")
    assert calls["json"]["model"] == "google/gemma-3-4b"


def test_cmd_classify_terms_omits_fast_model_field_when_empty(monkeypatch, tmp_path):
    terms_file = tmp_path / "terms.json"
    terms_file.write_text(json.dumps(["Mindbox"]), encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": '{"Mindbox":"Термины"}'}}]})
    backend.cmd_classify_terms(str(terms_file))
    assert "model" not in calls["json"]


# ── cmd_classify / main-model override (substantive LLM call) ──────────────
def test_cmd_classify_includes_model_field_when_main_model_set(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("проект лендинг к марту", encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"Лендинг"}'}}]})
    capture(backend.cmd_classify, str(note), "", "qwen/qwen3.5-9b")
    assert calls["json"]["model"] == "qwen/qwen3.5-9b"


def test_cmd_classify_omits_model_field_when_main_model_empty(monkeypatch, tmp_path):
    note = tmp_path / "n.md"; note.write_text("проект лендинг к марту", encoding="utf-8")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"category":"projects","project":"Лендинг"}'}}]})
    capture(backend.cmd_classify, str(note))
    assert "model" not in calls["json"]


def test_cmd_preflight_emits_checks():
    ev = capture(backend.cmd_preflight)[0]
    assert ev["event"] == "preflight"
    assert ev["ffmpeg"] is True                       # ffmpeg present in this env
    assert "whisper_cached" in ev and "hf_token" in ev


# ── model inventory: cmd_models_status (settings "Модели" — cache-inspection ONLY, no network) ──
def _set_model_paths(monkeypatch, tmp_path, *, whisper=False, vad=False, pyannote_ids=()):
    """Point backend's model-cache constants at tmp_path so tests never touch the real
    ~/.cache. whisper/vad: create the cached artifact iff True. pyannote_ids: which of
    the 3 sub-repo dirs to pre-create (all three are required for diarization "cached").
    Returns (whisper_dir, vad_jit, vad_repo_dir)."""
    whisper_dir = tmp_path / "whisper_dir"
    vad_repo = tmp_path / "vad_repo"
    vad_jit = vad_repo / "silero_vad.jit"
    monkeypatch.setattr(backend, "_WHISPER_MODEL_DIR", whisper_dir)
    monkeypatch.setattr(backend, "_VAD_JIT_PATH", vad_jit)
    monkeypatch.setattr(backend, "_VAD_REPO_DIR", vad_repo)
    monkeypatch.setattr(backend, "_hf_cache_dir",
                         lambda repo_id: tmp_path / "hf" / repo_id.replace("/", "--"))
    if whisper:
        whisper_dir.mkdir(parents=True, exist_ok=True)
    if vad:
        vad_jit.parent.mkdir(parents=True, exist_ok=True)
        vad_jit.write_bytes(b"x")
    for repo_id in pyannote_ids:
        (tmp_path / "hf" / repo_id.replace("/", "--")).mkdir(parents=True, exist_ok=True)
    return whisper_dir, vad_jit, vad_repo


def test_cmd_models_status_all_cached_never_locked(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path, whisper=True, vad=True,
                      pyannote_ids=backend._PYANNOTE_REPO_IDS)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    ev = capture(backend.cmd_models_status)[0]
    assert ev["event"] == "models"
    by_id = {it["id"]: it for it in ev["items"]}
    assert by_id["whisper"]["cached"] is True
    assert by_id["vad"]["cached"] is True
    assert by_id["diarization"]["cached"] is True
    assert by_id["diarization"]["locked"] is False  # cached ⇒ never locked, token irrelevant now


def test_cmd_models_status_none_cached_no_token_locks_diarization_only(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)  # nothing created
    monkeypatch.delenv("HF_TOKEN", raising=False)
    ev = capture(backend.cmd_models_status)[0]
    by_id = {it["id"]: it for it in ev["items"]}
    assert by_id["whisper"] == {"id": "whisper", "label": "MLX Whisper (large-v3-turbo)",
                                 "size_mb": 1500, "needs_token": False, "cached": False, "locked": False}
    assert by_id["vad"]["cached"] is False and by_id["vad"]["locked"] is False
    assert by_id["diarization"]["cached"] is False and by_id["diarization"]["locked"] is True


def test_cmd_models_status_none_cached_with_token_unlocks_diarization(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    ev = capture(backend.cmd_models_status)[0]
    by_id = {it["id"]: it for it in ev["items"]}
    assert by_id["diarization"]["cached"] is False
    assert by_id["diarization"]["locked"] is False  # token present ⇒ not locked, just needed


def test_cmd_models_status_diarization_needs_all_three_subrepos(monkeypatch, tmp_path):
    # only the top pipeline repo present, segmentation/wespeaker missing → still "needed",
    # not "cached" — a partial-set check would wrongly report this as fully cached.
    _set_model_paths(monkeypatch, tmp_path, pyannote_ids=["pyannote/speaker-diarization-3.1"])
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    ev = capture(backend.cmd_models_status)[0]
    by_id = {it["id"]: it for it in ev["items"]}
    assert by_id["diarization"]["cached"] is False


# ── model inventory: cmd_download_models (mocked huggingface_hub/torch — never real network) ──
def install_fake_hf_hub(monkeypatch, *, raise_for=None, raise_exc=None):
    """raise_for: a repo_id (or iterable of repo_ids) whose snapshot_download call
    raises raise_exc (default: a fake GatedRepoError). Everything else succeeds.
    Returns (calls, FakeGatedRepoError) — calls['snapshot'] records every call."""
    calls = {"snapshot": []}
    fake = types.ModuleType("huggingface_hub")
    fake_errors = types.ModuleType("huggingface_hub.errors")

    class FakeGatedRepoError(Exception):
        pass
    fake_errors.GatedRepoError = FakeGatedRepoError

    raise_set = {raise_for} if isinstance(raise_for, str) else set(raise_for or [])

    def snapshot_download(repo_id, token=None, **kwargs):
        calls["snapshot"].append({"repo_id": repo_id, "token": token, "tqdm_class": kwargs.get("tqdm_class")})
        if repo_id in raise_set:
            raise raise_exc or FakeGatedRepoError(f"gated: {repo_id}")
        return f"/fake/cache/{repo_id}"

    fake.snapshot_download = snapshot_download
    fake.errors = fake_errors
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", fake_errors)
    return calls, FakeGatedRepoError


def install_fake_torch_hub(monkeypatch, *, raise_exc=None):
    calls = {"load": []}
    fake = types.ModuleType("torch")
    fake_hub = types.ModuleType("torch.hub")

    def load(repo_or_dir, model, **kwargs):
        calls["load"].append({"repo_or_dir": repo_or_dir, "model": model})
        if raise_exc:
            raise raise_exc
        return ("fake_model", ("get_speech_timestamps", "save_audio", "read_audio", None, "collect_chunks"))

    fake_hub.load = load
    fake.hub = fake_hub
    monkeypatch.setitem(sys.modules, "torch", fake)
    return calls


def test_cmd_download_models_success_downloads_everything_missing(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)  # nothing cached
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    hf_calls, _ = install_fake_hf_hub(monkeypatch)
    torch_calls = install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:whisper"]["status"] == "ok"
    assert ends["model:vad"]["status"] == "ok"
    assert ends["model:diarization"]["status"] == "ok"
    assert [c["repo_id"] for c in hf_calls["snapshot"]] == [
        backend._WHISPER_REPO_ID, *backend._PYANNOTE_REPO_IDS
    ]
    assert torch_calls["load"][0]["repo_or_dir"] == "snakers4/silero-vad:master"



def test_remove_silence_vad_pins_silero_branch(monkeypatch, pipe):
    # Without a branch torch.hub asks github.com whether "main" exists on every run,
    # even with the repo cached. The cache dir is already snakers4_silero-vad_master.
    torch_calls = install_fake_torch_hub(monkeypatch)
    pipe.remove_silence_vad("x.wav")
    assert torch_calls["load"][0]["repo_or_dir"] == "snakers4/silero-vad:master"
    branch = backend._VAD_HUB_REPO.split(":")[1]
    assert backend._VAD_REPO_DIR.name == f"snakers4_silero-vad_{branch}"


_TELEMETRY_PROBE = ("import os, sys, backend; print(os.environ['PYANNOTE_METRICS_ENABLED'], "
                    "os.environ['OTEL_SDK_DISABLED'], 'huggingface_hub' in sys.modules)")


def _import_backend_env(env):
    import subprocess
    out = subprocess.run([sys.executable, "-c", _TELEMETRY_PROBE],
                         cwd=str(Path(backend.__file__).parent), env=env, capture_output=True, text=True)
    return out.stdout.split(), out.stderr


def test_import_disables_pyannote_telemetry_by_default():
    # Also locks the import order HF_HUB_OFFLINE relies on: huggingface_hub reads
    # it once on import, so backend must not import it at module level.
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYANNOTE_METRICS_ENABLED", "OTEL_SDK_DISABLED")}
    out, err = _import_backend_env(env)
    assert out == ["false", "true", "False"], err


def test_import_keeps_user_choice_for_pyannote_telemetry():
    out, err = _import_backend_env({**os.environ, "PYANNOTE_METRICS_ENABLED": "true", "OTEL_SDK_DISABLED": "false"})
    assert out == ["true", "false", "False"], err

def test_cmd_download_models_skips_already_cached_model(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path, whisper=True)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    hf_calls, _ = install_fake_hf_hub(monkeypatch)
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:whisper"]["status"] == "skip"
    assert all(c["repo_id"] != backend._WHISPER_REPO_ID for c in hf_calls["snapshot"])


def test_cmd_download_models_gated_repo_error_is_actionable_and_batch_continues(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    install_fake_hf_hub(monkeypatch, raise_for=backend._WHISPER_REPO_ID)
    torch_calls = install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:whisper"]["status"] == "fail"
    assert "huggingface.co" in ends["model:whisper"]["msg"]
    # one failing model must not abort the batch — vad still attempted right after it
    assert ends["model:vad"]["status"] == "ok"
    assert torch_calls["load"], "vad download was never attempted after whisper failed"


def test_cmd_download_models_generic_exception_continues_batch(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    install_fake_hf_hub(monkeypatch, raise_for=backend._WHISPER_REPO_ID,
                         raise_exc=ConnectionError("нет сети"))
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:whisper"]["status"] == "fail"
    assert ends["model:whisper"]["msg"] == "нет сети"
    assert ends["model:vad"]["status"] == "ok"
    assert ends["model:diarization"]["status"] == "ok"


def test_cmd_download_models_diarization_without_token_fails_without_touching_network(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    hf_calls, _ = install_fake_hf_hub(monkeypatch)
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:diarization"]["status"] == "fail"
    assert "HF_TOKEN" in ends["model:diarization"]["msg"]
    # never actually attempted a network call for the gated repos without a token
    assert all(c["repo_id"] not in backend._PYANNOTE_REPO_IDS for c in hf_calls["snapshot"])
    assert ends["model:whisper"]["status"] == "ok"
    assert ends["model:vad"]["status"] == "ok"


def test_cmd_download_models_only_filter_restricts_to_named_model(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    install_fake_hf_hub(monkeypatch)
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models, only="vad")
    stages = {e["stage"] for e in events if e["event"] in ("stage", "stage_end")}
    assert stages == {"model:vad"}


def test_cmd_download_models_vad_corrupt_partial_dir_is_wiped_before_retry(monkeypatch, tmp_path):
    # dir present (leftover from a killed prior attempt) but the .jit file missing —
    # torch.hub.load's own cache check is dir-existence-only, so our download flow
    # must wipe the corrupt dir itself before re-fetching (backend.py's _download_model).
    whisper_dir, vad_jit, vad_repo = _set_model_paths(
        monkeypatch, tmp_path, whisper=True, pyannote_ids=backend._PYANNOTE_REPO_IDS)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    vad_repo.mkdir(parents=True, exist_ok=True)
    (vad_repo / "leftover.txt").write_text("partial junk from a killed download")
    assert vad_repo.exists() and not vad_jit.exists()

    install_fake_hf_hub(monkeypatch)
    torch_calls = install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models)
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:vad"]["status"] == "ok"
    assert not vad_repo.exists(), "corrupt partial dir should have been wiped before re-fetching"
    assert torch_calls["load"]


# ── model download: byte progress (_ProgressTqdm / tqdm_class) ─────────────
def test_download_model_wires_progress_tqdm_class_into_snapshot_download(monkeypatch, tmp_path):
    # huggingface_hub 1.10.2's ONLY progress hook is tqdm_class — verify _download_model
    # actually threads it through for whisper AND every pyannote sub-repo (not just the
    # first), since that's the only way byte-level progress ever fires for real downloads.
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    hf_calls, _ = install_fake_hf_hub(monkeypatch)
    install_fake_torch_hub(monkeypatch)

    capture(backend.cmd_download_models)
    by_repo = {c["repo_id"]: c["tqdm_class"] for c in hf_calls["snapshot"]}
    assert by_repo[backend._WHISPER_REPO_ID] is backend._ProgressTqdm
    for repo_id in backend._PYANNOTE_REPO_IDS:
        assert by_repo[repo_id] is backend._ProgressTqdm


def test_progress_tqdm_supports_the_full_tqdm_interface_thread_map_needs(monkeypatch):
    # snapshot_download's own docstring: a custom tqdm_class "must inherit from
    # tqdm.auto.tqdm or at least mimic its behavior" — it's ALSO used (unmodified)
    # as tqdm.contrib.concurrent.thread_map's outer "Fetching N files" bar, which
    # calls tqdm_class.set_lock()/get_lock() directly on the class. This project's
    # first attempt was a minimal duck-typed stub, NOT a real tqdm subclass — it
    # crashed with AttributeError: no set_lock against a real snapshot_download()
    # call. This is a regression guard for that exact failure mode.
    import tqdm.auto
    assert issubclass(backend._ProgressTqdm, tqdm.auto.tqdm)
    assert hasattr(backend._ProgressTqdm, "set_lock")
    assert hasattr(backend._ProgressTqdm, "get_lock")


def test_progress_tqdm_emit_lock_is_named_independently_of_tqdms_own_lock_classvar(monkeypatch):
    # Naming the emit mutex `_lock` would collide with tqdm's own `_lock` classvar
    # (set/read via set_lock()/get_lock()) — thread_map's ensure_lock() reassigns
    # tqdm_class._lock around the outer "Fetching N files" bar (see the previous
    # test), which would silently repurpose our emit-mutex as tqdm's write-lock
    # instead of an independent one. Regression guard for that naming collision.
    assert hasattr(backend._ProgressTqdm, "_emit_lock")
    assert isinstance(backend._ProgressTqdm._emit_lock, type(threading.Lock()))


def test_progress_tqdm_emits_model_progress_on_completion(monkeypatch):
    # Only the aggregate "bytes downloaded" bar (unit="B") should ever emit — that's
    # the one huggingface_hub._snapshot_download creates and relays every per-file
    # update()/`.total +=` into (see the module-level docstring in backend.py).
    backend._ProgressTqdm.model_id = "whisper"
    bar = backend._ProgressTqdm(total=1000, unit="B")
    events = capture(bar.update, 1000)
    assert events == [{"event": "model-progress", "id": "whisper", "downloaded": 1000, "total": 1000}]


def test_progress_tqdm_non_bytes_bar_never_emits(monkeypatch):
    # Mimics snapshot_download's OUTER "Fetching N files" bar (driven by thread_map) —
    # it doesn't pass unit="B" and counts files, not bytes; it must never emit.
    backend._ProgressTqdm.model_id = "whisper"
    bar = backend._ProgressTqdm(total=3)  # no unit="B", like the outer files bar
    events = capture(bar.update, 3)
    assert events == []


def test_progress_tqdm_throttles_updates_below_the_emit_step(monkeypatch):
    backend._ProgressTqdm.model_id = "whisper"
    bar = backend._ProgressTqdm(total=100 * 1024 * 1024, unit="B")  # 100MB — nowhere near done
    events = capture(bar.update, 500)  # well under the 2MB throttle step
    assert events == [], "a sub-threshold update must not flood stdout with an event"


def test_progress_tqdm_emits_once_the_throttle_step_is_crossed(monkeypatch):
    backend._ProgressTqdm.model_id = "whisper"
    bar = backend._ProgressTqdm(total=100 * 1024 * 1024, unit="B")
    events = capture(bar.update, backend._PROGRESS_EMIT_STEP_BYTES)
    assert len(events) == 1
    assert events[0]["downloaded"] == backend._PROGRESS_EMIT_STEP_BYTES


def test_progress_tqdm_total_can_grow_after_construction_like_hf_hub_does(monkeypatch):
    # huggingface_hub's internal _AggregatedTqdm relay adds each file's size into the
    # shared bytes-bar's .total directly (`bytes_progress.total += total`) as each
    # file's OWN download starts — not all upfront. update() must read .total live
    # at call time, not a value captured once at construction.
    backend._ProgressTqdm.model_id = "whisper"
    bar = backend._ProgressTqdm(total=1000, unit="B")
    bar.total += 2000  # a second file just started, adding to the running total
    events = capture(bar.update, 3000)  # both files' bytes now fully accounted for
    assert events == [{"event": "model-progress", "id": "whisper", "downloaded": 3000, "total": 3000}]


def test_progress_tqdm_update_swallows_emit_failures(monkeypatch):
    # A transient emit() failure (e.g. BrokenPipeError if stdout got closed) fires
    # inside one of snapshot_download's worker threads — it must never propagate
    # out of update() and abort the actual file download. Progress reporting is
    # best-effort only; byte counting itself must still happen regardless.
    backend._ProgressTqdm.model_id = "whisper"

    def raise_broken_pipe(*args, **kwargs):
        raise BrokenPipeError("pipe gone")

    monkeypatch.setattr(backend, "emit", raise_broken_pipe)
    bar = backend._ProgressTqdm(total=10, unit="B")
    bar.update(10)  # must not raise despite emit() blowing up
    assert bar.n == 10, "byte counting must still happen even when emit() fails"


def test_progress_tqdm_context_manager_protocol_is_a_no_op(monkeypatch):
    # http_get/_AggregatedTqdm use `with progress_cm as progress:` — must not raise.
    backend._ProgressTqdm.model_id = "whisper"
    with backend._ProgressTqdm(total=10, unit="B") as bar:
        bar.update(10)


# ── model download: partial-cache cleanup on cancel/failure ────────────────
def test_download_model_whisper_partial_dir_cleaned_up_on_failure(monkeypatch, tmp_path):
    # A real snapshot_download creates its target dir before it can fail mid-transfer —
    # that partial dir is exactly what makes _model_cached("whisper") lie on the NEXT
    # run (backend.py's cache check is dir-exists-only). Simulate that by having the
    # fake snapshot_download create the dir as a side effect, then raise.
    whisper_dir, *_ = _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")

    def snapshot_download(repo_id, token=None, **kwargs):
        if repo_id == backend._WHISPER_REPO_ID:
            whisper_dir.mkdir(parents=True, exist_ok=True)
            raise ConnectionError("dropped mid-download")
        return f"/fake/cache/{repo_id}"

    fake = types.ModuleType("huggingface_hub")
    fake.snapshot_download = snapshot_download
    fake_errors = types.ModuleType("huggingface_hub.errors")
    class FakeGatedRepoError(Exception):
        pass
    fake_errors.GatedRepoError = FakeGatedRepoError
    fake.errors = fake_errors
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", fake_errors)
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models, only="whisper")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:whisper"]["status"] == "fail"
    assert not whisper_dir.exists(), "partial whisper dir must be removed so it doesn't read as cached"
    assert backend._model_cached("whisper") is False


def test_download_model_diarization_partial_dirs_cleaned_up_on_failure(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    first_repo, second_repo = backend._PYANNOTE_REPO_IDS[0], backend._PYANNOTE_REPO_IDS[1]

    def snapshot_download(repo_id, token=None, **kwargs):
        backend._hf_cache_dir(repo_id).mkdir(parents=True, exist_ok=True)
        if repo_id == second_repo:
            raise ConnectionError("dropped mid-download")
        return f"/fake/cache/{repo_id}"

    fake = types.ModuleType("huggingface_hub")
    fake.snapshot_download = snapshot_download
    fake_errors = types.ModuleType("huggingface_hub.errors")
    class FakeGatedRepoError(Exception):
        pass
    fake_errors.GatedRepoError = FakeGatedRepoError
    fake.errors = fake_errors
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    monkeypatch.setitem(sys.modules, "huggingface_hub.errors", fake_errors)
    install_fake_torch_hub(monkeypatch)

    events = capture(backend.cmd_download_models, only="diarization")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["model:diarization"]["status"] == "fail"
    # even the repo that finished (first_repo) must be wiped — a partial diarization
    # batch must not read as cached from ANY of its 3 sub-repos.
    assert not backend._hf_cache_dir(first_repo).exists()
    assert not backend._hf_cache_dir(second_repo).exists()
    assert backend._model_cached("diarization") is False


def test_downloading_model_id_reset_after_batch_completes(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_faketoken")
    install_fake_hf_hub(monkeypatch)
    install_fake_torch_hub(monkeypatch)
    capture(backend.cmd_download_models)
    assert backend._DOWNLOADING_MODEL_ID is None


# ── model download: SIGTERM cancel path (main.js's cancel-model-download kill) ──
def test_sigterm_during_download_cleans_up_partial_whisper_dir(monkeypatch, tmp_path):
    # Simulates main.js's cancel path: SIGTERM to the child process mid-download.
    # Without this handler the process just dies with the partial dir intact.
    whisper_dir, *_ = _set_model_paths(monkeypatch, tmp_path)
    whisper_dir.mkdir(parents=True, exist_ok=True)  # partial download in flight
    monkeypatch.setattr(backend, "_DOWNLOADING_MODEL_ID", "whisper")
    with pytest.raises(SystemExit):
        backend._handle_download_sigterm(signal.SIGTERM, None)
    assert not whisper_dir.exists()
    assert backend._model_cached("whisper") is False


def test_sigterm_during_download_cleans_up_partial_diarization_dirs(monkeypatch, tmp_path):
    _set_model_paths(monkeypatch, tmp_path, pyannote_ids=backend._PYANNOTE_REPO_IDS)
    monkeypatch.setattr(backend, "_DOWNLOADING_MODEL_ID", "diarization")
    with pytest.raises(SystemExit):
        backend._handle_download_sigterm(signal.SIGTERM, None)
    assert not any(backend._hf_cache_dir(r).exists() for r in backend._PYANNOTE_REPO_IDS)


def test_sigterm_with_no_download_in_flight_is_a_no_op(monkeypatch):
    # e.g. a stray/duplicate signal after the batch already finished — must not crash.
    monkeypatch.setattr(backend, "_DOWNLOADING_MODEL_ID", None)
    with pytest.raises(SystemExit):
        backend._handle_download_sigterm(signal.SIGTERM, None)


def test_set_title_injects_into_frontmatter(pipe):
    n = pipe.set_title("---\ntype: meeting\n---\n\n# Body", "Релиз v2")
    assert 'title: "Релиз v2"' in n
    assert n.startswith("---\n")


def test_set_title_creates_frontmatter_when_absent(pipe):
    n = pipe.set_title("# No frontmatter", "Тема")
    assert n.startswith('---\ntitle: "Тема"\n---')


def test_set_title_empty_is_noop(pipe):
    assert pipe.set_title("# x", "") == "# x"


def test_generate_title_uses_llm(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": '"Синк по релизу"\n'}}]})
    assert pipe.generate_title("транскрипт") == "Синк по релизу"  # quotes + newline stripped


def test_generate_title_empty_on_failure(monkeypatch, pipe):
    install_fake_requests(monkeypatch, status=500, payload={})
    assert pipe.generate_title("t") == ""


def test_generate_title_cleans_quotes_and_hashes(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": '  "## Релиз v2"  \n'}}]})
    assert pipe.generate_title("t") == "Релиз v2"


def test_generate_title_falls_back_to_reasoning(monkeypatch, pipe):
    # reasoning model: empty content, answer buried as last quoted phrase in reasoning_content
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": "", "reasoning_content": 'думаю...\nFinal choice: "Синк по релизу"'}}]})
    assert pipe.generate_title("t") == "Синк по релизу"


# ── generate_title / language pinning ───────────────────────────────────────
# The note's title must match the pipeline's transcription language, not whatever
# language the LLM happens to answer in by default (owner report: Russian titles
# on English-language meetings).
def test_generate_title_pins_russian_for_ru_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="ru")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Синк"}}]})
    pipe.generate_title("t")
    assert "на русском языке" in calls["json"]["messages"][0]["content"]


def test_generate_title_pins_english_for_en_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="en")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Sync"}}]})
    pipe.generate_title("t")
    assert "Answer in English" in calls["json"]["messages"][0]["content"]


def test_generate_title_no_language_pin_for_auto_pipeline(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, language="auto")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Title"}}]})
    pipe.generate_title("t")
    system_content = calls["json"]["messages"][0]["content"]
    assert "на русском языке" not in system_content
    assert "Answer in English" not in system_content


# ── generate_title / fast-model override (mechanical LLM call) ─────────────
def test_generate_title_includes_model_field_when_fast_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, fast_model="google/gemma-3-4b")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Синк по релизу"}}]})
    pipe.generate_title("t")
    assert calls["json"]["model"] == "google/gemma-3-4b"


def test_generate_title_omits_model_field_when_fast_model_empty(monkeypatch, pipe):
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "Синк по релизу"}}]})
    pipe.generate_title("t")
    assert "model" not in calls["json"]


def test_infer_speaker_names_filters_labels_and_empties(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Спикер 1": "Алексей", "Спикер 2": "", "Спикер 9": "Икс"}'}}]})
    t = "**[Спикер 1]**: привет\n\n**[Спикер 2]**: пока"
    out = pipe.infer_speaker_names(t)
    assert out == {"Спикер 1": "Алексей"}  # empty dropped, label not in transcript dropped


def test_infer_speaker_names_no_labels_no_call(pipe):
    assert pipe.infer_speaker_names("обычный текст без меток") == {}


def test_infer_speaker_names_ignores_reasoning_when_content_empty(monkeypatch, pipe):
    # Seen on a real note (vault meeting of 2026-09-22, gemma-4-26b, LM Studio log):
    # finish=length, content empty, the reasoning quoted the prompt's own example —
    # the note got speakers: "Алексей", a name nobody in the meeting had.
    install_fake_requests(monkeypatch, payload={"choices": [{"finish_reason": "length", "message": {
        "content": "",
        "reasoning_content": 'Формат ответа: {"Спикер 1": "Алексей", "Спикер 2": ""}. '
                             'Смотрю транскрипт, Спикер 1 говорит про деплой...'}}]})
    t = "**[Спикер 1]**: привет\n\n**[Спикер 2]**: пока"
    assert pipe.infer_speaker_names(t) == {}


# ── infer_speaker_names / main-model override (substantive LLM call) ───────
def test_infer_speaker_names_includes_model_field_when_main_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, main_model="qwen/qwen3.5-9b")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Спикер 1": "Алексей"}'}}]})
    pipe.infer_speaker_names("**[Спикер 1]**: привет")
    assert calls["json"]["model"] == "qwen/qwen3.5-9b"


def test_infer_speaker_names_omits_model_field_when_main_model_empty(monkeypatch, pipe):
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"Спикер 1": "Алексей"}'}}]})
    pipe.infer_speaker_names("**[Спикер 1]**: привет")
    assert "model" not in calls["json"]


# ── extract_actions (action items / decisions structured LLM call) ─────────────
def test_extract_actions_happy_path(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content":
        '{"items":[{"what":"отправить отчёт","who":"Алексей","due":"пятница"},'
        '{"what":"без срока и ответственного"}],'
        '"decisions":["перенести релиз на март"]}'}}]}
    install_fake_requests(monkeypatch, payload=payload)
    out = pipe.extract_actions("транскрипт встречи")
    assert out == {
        "items": [
            {"what": "отправить отчёт", "who": "Алексей", "due": "пятница"},
            {"what": "без срока и ответственного", "who": "", "due": ""},
        ],
        "decisions": ["перенести релиз на март"],
    }


def test_extract_actions_wrapped_in_prose_and_fence(monkeypatch, pipe):
    # model wraps the JSON in a markdown fence + surrounding prose — must still parse
    # (regular non-nested regexes used elsewhere in this file can't handle this shape).
    content = (
        "Вот извлечённые пункты:\n```json\n"
        '{"items":[{"what":"созвониться с клиентом","who":"","due":""}],"decisions":[]}'
        "\n```\nНадеюсь, помогло!"
    )
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": content}}]})
    out = pipe.extract_actions("транскрипт")
    assert out == {"items": [{"what": "созвониться с клиентом", "who": "", "due": ""}], "decisions": []}


def test_extract_actions_long_transcript_sends_head_and_tail(monkeypatch, pipe):
    # Agreements usually land at the end of a meeting; a head-only cut never showed
    # the model the last part of anything longer than 8000 chars.
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"items":[],"decisions":[]}'}}]})
    t = "НАЧАЛО " + "а" * 20000 + " ДОГОВОРИЛИСЬ_В_КОНЦЕ"
    pipe.extract_actions(t)
    sent = calls["json"]["messages"][1]["content"]
    assert "НАЧАЛО" in sent
    assert "ДОГОВОРИЛИСЬ_В_КОНЦЕ" in sent
    assert "[…]" in sent
    assert len(sent) < 9000


def test_extract_actions_empty_lists_returns_empty_dict_shape(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"items":[],"decisions":[]}'}}]})
    assert pipe.extract_actions("транскрипт") == {"items": [], "decisions": []}


def test_extract_actions_malformed_output_degrades_to_empty(monkeypatch, pipe):
    # no JSON at all — reasoning model rambled, nothing to salvage
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": "Хм, дайте подумать... кажется тут не было явных задач."}}]})
    assert pipe.extract_actions("транскрипт") == {}


def test_extract_actions_empty_content_returns_empty(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": ""}}]})
    assert pipe.extract_actions("транскрипт") == {}


def test_extract_actions_non_200_returns_empty(monkeypatch, pipe):
    install_fake_requests(monkeypatch, status=500, payload={})
    assert pipe.extract_actions("транскрипт") == {}


def test_extract_actions_swallows_exception(monkeypatch, pipe):
    install_fake_requests(monkeypatch, raise_exc=RuntimeError("boom"))
    assert pipe.extract_actions("транскрипт") == {}


# ── extract_actions / main-model override (substantive LLM call) ───────────
def test_extract_actions_includes_model_field_when_main_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, main_model="qwen/qwen3.5-9b")
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"items":[],"decisions":[]}'}}]})
    pipe.extract_actions("транскрипт")
    assert calls["json"]["model"] == "qwen/qwen3.5-9b"


def test_extract_actions_omits_model_field_when_main_model_empty(monkeypatch, pipe):
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {
        "content": '{"items":[],"decisions":[]}'}}]})
    pipe.extract_actions("транскрипт")
    assert "model" not in calls["json"]


# ── add_actions_section (note body assembly) ────────────────────────────────────
def test_add_actions_section_renders_checklist_and_decisions(pipe):
    actions = {
        "items": [
            {"what": "отправить отчёт", "who": "Алексей", "due": "пятница"},
            {"what": "без деталей", "who": "", "due": ""},
        ],
        "decisions": ["перенести релиз на март"],
    }
    out = pipe.add_actions_section("# note", actions)
    assert "## Действия" in out
    assert "- [ ] отправить отчёт — Алексей (срок: пятница)" in out
    assert "- [ ] без деталей" in out
    assert "— " not in out.split("без деталей")[1].split("\n")[0]  # empty who/due omitted
    assert "**Решения:**" in out
    assert "- перенести релиз на март" in out


def test_add_actions_section_empty_is_noop(pipe):
    assert pipe.add_actions_section("# note", {}) == "# note"
    assert pipe.add_actions_section("# note", {"items": [], "decisions": []}) == "# note"
    assert pipe.add_actions_section("# note", None) == "# note"


def test_build_mix_filter_single_no_filter():
    assert backend.build_mix_filter(1, [0]) == (None, None)


def test_build_mix_filter_two_no_delay():
    fc, m = backend.build_mix_filter(2, [0, 0])
    assert "amix=inputs=2:duration=longest:normalize=0[a]" in fc
    assert "adelay" not in fc and m == "[a]"


def test_build_mix_filter_delays_later_track():
    fc, m = backend.build_mix_filter(2, [0, 500])  # system (input 1) started later
    assert "[1:a]adelay=500|500[d1]" in fc
    assert "[0:a][d1]amix=inputs=2" in fc and m == "[a]"


def test_cmd_mix_two_tracks(tmp_path):
    mic, sysf, out = tmp_path / "mic.wav", tmp_path / "system.wav", tmp_path / "mixed.wav"
    make_wav(mic); make_wav(sysf)
    events = capture(backend.cmd_mix, str(mic), str(sysf), str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 2 for e in events)
    assert out.exists() and out.stat().st_size > 44


def test_cmd_mix_single_track(tmp_path):
    sysf, out = tmp_path / "system.wav", tmp_path / "mixed.wav"
    make_wav(sysf)
    events = capture(backend.cmd_mix, None, str(sysf), str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 1 for e in events)
    assert out.exists()


def test_cmd_mix_no_tracks_errors(tmp_path):
    events = capture(backend.cmd_mix, None, None, str(tmp_path / "mixed.wav"))
    assert any(e["event"] == "error" for e in events)


def test_cmd_mix_ignores_empty_files(tmp_path):
    # a header-only / empty file (≤44 bytes) must not count as a track
    empty = tmp_path / "mic.wav"
    empty.write_bytes(b"RIFF")  # 4 bytes
    sysf, out = tmp_path / "system.wav", tmp_path / "mixed.wav"
    make_wav(sysf)
    events = capture(backend.cmd_mix, str(empty), str(sysf), str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 1 for e in events)


# ── mic track in parts (a WAV file holds at most 4 GiB of data) ──────────────
# 2026-11-17 (18.7 h) and 2026-12-07 (6.7 h): mic.wav was 8 bytes, "RIFFRIFF". The mic
# was buffered in RAM and written at stop; past 4 GiB Python's wave module fails on
# the header's 32-bit size and leaves exactly those bytes.
class _FakeMicStream:
    """Stereo int16 chunks; both channels of chunk k hold the value k."""
    def __init__(self, on_read):
        self.reads = 0
        self._on_read = on_read

    def read(self, n, exception_on_overflow=False):
        import numpy as np
        self.reads += 1
        data = np.full(n * 2, self.reads, dtype="<i2").tobytes()
        self._on_read(self.reads)
        return data

    def stop_stream(self):
        pass

    def close(self):
        pass


class _StdinStopWhen:
    """sys.stdin stand-in for cmd_record's watcher thread: "stop" once `event` is set,
    or plain EOF with eof=True (main.js gone)."""
    def __init__(self, event, eof=False):
        self.event = event
        self.eof = eof

    def __iter__(self):
        self.event.wait(10)
        if not self.eof:
            yield "stop\n"


def _record_with_fake_mic(monkeypatch, tmp_path, on_read, event, eof=False):
    stream = _FakeMicStream(on_read)
    pa = FakePyAudio([{"name": "Headset", "maxInputChannels": 2, "defaultSampleRate": 48000.0}])
    pa.open = lambda **kw: stream
    fake = types.ModuleType("pyaudio")
    fake.PyAudio = lambda: pa
    fake.paInt16 = 8
    monkeypatch.setitem(sys.modules, "pyaudio", fake)
    monkeypatch.setattr(sys, "stdin", _StdinStopWhen(event, eof))
    mic = tmp_path / "mic.wav"
    events = capture(backend.cmd_record, str(mic), None)
    return mic, events


def _read_wav_samples(path):
    import wave as wavemod
    import numpy as np
    with wavemod.open(str(path), "rb") as w:
        return w.getnchannels(), w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def test_record_writes_the_mic_as_mono_wav_parts_under_the_size_limit(monkeypatch, tmp_path):
    import time
    import numpy as np
    chunk_bytes = backend.CHUNK * 2  # one mono int16 chunk
    monkeypatch.setattr(backend, "MIC_PART_BYTES", 10 * chunk_bytes, raising=False)
    event = threading.Event()

    def on_read(k):
        if k == 25:
            event.set()  # the stop lands within a read or two — the count below allows for it
            time.sleep(0.05)

    mic, events = _record_with_fake_mic(monkeypatch, tmp_path, on_read, event)
    parts = backend.wav_parts(mic)
    samples = []
    for p in parts:
        channels, rate, s = _read_wav_samples(p)
        assert (channels, rate) == (1, 48000)
        assert s.nbytes <= 10 * chunk_bytes
        samples.append(s)
    chunks = sum(s.size for s in samples) // backend.CHUNK
    assert chunks >= 25
    assert len(parts) == -(-chunks // 10), "10 chunks per part"
    assert len(parts) >= 3
    expected = np.repeat(np.arange(1, chunks + 1, dtype="<i2"), backend.CHUNK)
    assert np.array_equal(np.concatenate(samples), expected), "every chunk, in order, downmixed to mono"
    assert any(e["event"] == "recorded" and e["file"] == str(mic) for e in events)


def test_mic_part_size_stays_inside_the_wav_header_limit():
    # The header stores data size + 36 in an unsigned 32-bit field.
    assert backend.MIC_PART_BYTES + 36 <= 0xFFFFFFFF


def test_a_mic_part_is_a_valid_wav_before_it_is_closed(tmp_path):
    # A killed recorder never reaches close(): the header must already match the data.
    w = backend.PartedWavWriter(str(tmp_path / "mic.wav"), 48000, 10 ** 9)
    w.write(b"\x01\x00" * 4800)
    w.write(b"\x02\x00" * 4800)
    channels, rate, s = _read_wav_samples(tmp_path / "mic.wav")
    assert (channels, rate, s.size) == (1, 48000, 9600)
    w.close()


def test_record_stops_when_main_js_is_gone(monkeypatch, tmp_path):
    # stdin hits EOF when main.js crashes or is force-quit. Nobody can send "stop" any
    # more: the recorder stops cleanly instead of dying on its next stdout write.
    event = threading.Event()

    def on_read(k):
        if k == 3:
            event.set()
        if k == 400:
            raise RuntimeError("still recording long after stdin closed")

    mic, events = _record_with_fake_mic(monkeypatch, tmp_path, on_read, event, eof=True)
    channels, rate, s = _read_wav_samples(mic)
    assert s.size >= 3 * backend.CHUNK
    assert any(e["event"] == "recorded" for e in events)


def test_cmd_mix_concatenates_the_mic_parts(tmp_path):
    import wave as wavemod
    mic, sysf, out = tmp_path / "mic.wav", tmp_path / "system.wav", tmp_path / "mixed.wav"
    make_wav(mic, seconds=0.3)
    make_wav(tmp_path / "mic-2.wav", seconds=0.3)
    make_wav(sysf, seconds=0.2)
    events = capture(backend.cmd_mix, str(mic), str(sysf), str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 2 for e in events)
    with wavemod.open(str(out), "rb") as w:
        assert abs(w.getnframes() / w.getframerate() - 0.6) < 0.05, "both mic parts are in the mix"
    assert not list(tmp_path.glob("*.txt")), "the ffmpeg part list is removed"


def test_cmd_mix_concatenates_mic_parts_in_a_folder_with_a_space_and_an_apostrophe(tmp_path):
    # The real folder is ~/Library/Application Support/meeting-recorder/recordings/….
    import wave as wavemod
    d = tmp_path / "Application Support" / "it's"
    d.mkdir(parents=True)
    mic, out = d / "mic.wav", d / "mixed.wav"
    make_wav(mic, seconds=0.3)
    make_wav(d / "mic-2.wav", seconds=0.3)
    events = capture(backend.cmd_mix, str(mic), None, str(out))
    assert any(e["event"] == "mixed" for e in events), events
    with wavemod.open(str(out), "rb") as w:
        assert abs(w.getnframes() / w.getframerate() - 0.6) < 0.05


def test_cmd_mix_single_track_concatenates_the_mic_parts(tmp_path):
    import wave as wavemod
    mic, out = tmp_path / "mic.wav", tmp_path / "mixed.wav"
    make_wav(mic, seconds=0.3)
    make_wav(tmp_path / "mic-2.wav", seconds=0.3)
    events = capture(backend.cmd_mix, str(mic), None, str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 1 for e in events)
    with wavemod.open(str(out), "rb") as w:
        assert abs(w.getnframes() / w.getframerate() - 0.6) < 0.05


# ── _read_mono_decimated (WAV bit-depth handling) ───────────────────────────
def test_read_mono_decimated_8bit_wav_is_unsigned_and_centered(tmp_path):
    # PCM-8 is unsigned per the WAV spec (0..255, silence == 128), unlike
    # PCM-16/32 which are signed — reading it as int8 would wrap the top half
    # of the range into large negative numbers instead of centering it. Write
    # raw min/silence/max/silence samples and check they decode to the
    # zero-centered floats downstream math (cross-correlation, RMS) expects.
    import wave as wavemod
    path = tmp_path / "8bit.wav"
    with wavemod.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)
        w.setframerate(8000)
        w.writeframes(bytes([0, 128, 255, 128]))
    samples = backend._read_mono_decimated(path, max_seconds=1.0, target_rate=8000)
    assert list(samples) == [-128.0, 0.0, 127.0, 0.0]


# ── estimate_start_offset_ms (I/O boundary, synthetic WAVs with real ground truth) ──
def test_estimate_start_offset_ms_recovers_system_late(tmp_path):
    # mic stereo@44100 vs system mono@16000 — differing rate AND channel count,
    # per design doc §3 test plan
    mic, sysf = make_offset_pair(tmp_path, shift_ms=200, late="system", mic_channels=2)
    md, sd, conf = backend.estimate_start_offset_ms(str(mic), str(sysf))
    assert (md, sd) == (0, 200)
    assert conf > backend._XCORR_MIN_CONFIDENCE


def test_estimate_start_offset_ms_recovers_mic_late(tmp_path):
    mic, sysf = make_offset_pair(tmp_path, shift_ms=150, late="mic")
    md, sd, conf = backend.estimate_start_offset_ms(str(mic), str(sysf))
    assert (md, sd) == (150, 0)
    assert conf > backend._XCORR_MIN_CONFIDENCE


def test_estimate_start_offset_ms_uncorrelated_falls_back(tmp_path):
    import numpy as np
    rng = np.random.default_rng(9)
    mic16 = (rng.standard_normal(16000 * 2) * 3000).astype("<i2")
    sys16 = (rng.standard_normal(16000 * 2) * 3000).astype("<i2")  # independent noise
    mic, sysf = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic, mic16, 16000, 1)
    make_wav_from_samples(sysf, sys16, 16000, 1)
    md, sd, conf = backend.estimate_start_offset_ms(str(mic), str(sysf))
    assert (md, sd) == (0, 0)
    assert conf < backend._XCORR_MIN_CONFIDENCE


def test_estimate_start_offset_ms_too_short_falls_back(tmp_path):
    mic, sysf = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav(mic, seconds=0.3, rate=16000)  # well under the 1s-post-decimation guard
    make_wav(sysf, seconds=0.3, rate=16000)
    assert backend.estimate_start_offset_ms(str(mic), str(sysf)) == (0, 0, 0.0)


def test_estimate_start_offset_ms_import_error_falls_back(monkeypatch, tmp_path):
    mic, sysf = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav(mic, seconds=0.3)
    make_wav(sysf, seconds=0.3)
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        if name.split(".")[0] in ("numpy", "scipy"):
            raise ImportError(f"simulated missing {name}")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert backend.estimate_start_offset_ms(str(mic), str(sysf)) == (0, 0, 0.0)


# ── cmd_mix auto-alignment integration (mocked ffmpeg subprocess) ──────────────
def test_cmd_mix_silent_inputs_no_adelay(tmp_path, monkeypatch):
    # characterization test: silent tracks → zero-norm confidence → no adelay applied,
    # keeping the 4 pre-existing silent-WAV mix tests' behavior an explicit invariant
    import subprocess
    mic, sysf, out = tmp_path / "mic.wav", tmp_path / "system.wav", tmp_path / "mixed.wav"
    make_wav(mic, seconds=2.0)
    make_wav(sysf, seconds=2.0)
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    events = capture(backend.cmd_mix, str(mic), str(sysf), str(out))
    assert any(e["event"] == "mixed" and e["tracks"] == 2 for e in events)
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "adelay" not in fc


def test_cmd_mix_auto_detects_real_offset(tmp_path, monkeypatch):
    import subprocess
    mic, sysf = make_offset_pair(tmp_path, shift_ms=200, late="system")
    out = tmp_path / "mixed.wav"
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    capture(backend.cmd_mix, str(mic), str(sysf), str(out))
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "[1:a]adelay=200|200[d1]" in fc  # system (input 1) delayed by the detected offset


def test_cmd_mix_explicit_delay_skips_auto_detect(tmp_path, monkeypatch):
    # explicit CLI override (nonzero mic_delay/sys_delay) must bypass auto-detect
    # entirely — even though these tracks share real, correlatable content
    import subprocess
    mic, sysf = make_offset_pair(tmp_path, shift_ms=200, late="system")
    out = tmp_path / "mixed.wav"
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    events = capture(backend.cmd_mix, str(mic), str(sysf), str(out), mic_delay=250, sys_delay=0)
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "[0:a]adelay=250|250[d0]" in fc  # explicit override applied, not the auto-detected 200ms
    assert not any("Автовыравнивание" in e.get("msg", "") for e in events if e["event"] == "log")


# ── auto-«Я» author-speaker detection (Chunk 3, design doc variant b) ──────────

# ── _collect_chunks_np (pure helper — numpy analogue of silero's collect_chunks) ──
def test_collect_chunks_np_concatenates_in_order():
    import numpy as np
    samples = np.arange(20, dtype=np.float64)
    out = backend._collect_chunks_np([{"start": 0, "end": 3}, {"start": 10, "end": 13}], samples)
    assert list(out) == [0, 1, 2, 10, 11, 12]


def test_collect_chunks_np_empty_chunks_returns_empty_array():
    import numpy as np
    out = backend._collect_chunks_np([], np.arange(10, dtype=np.float64))
    assert len(out) == 0


# ── detect_author_speaker (Pipeline orchestration method) ───────────────────
def test_detect_author_speaker_missing_mic_file_returns_none(tmp_path, pipe):
    sysf = tmp_path / "system.wav"
    make_wav(sysf, seconds=2.0)
    timeline = [(0.0, 2.0, "SPEAKER_00"), (2.0, 4.0, "SPEAKER_01")]
    assert pipe.detect_author_speaker(str(tmp_path / "missing-mic.wav"), str(sysf), None, timeline, {}) is None


def test_detect_author_speaker_missing_system_file_returns_none(tmp_path, pipe):
    mic = tmp_path / "mic.wav"
    make_wav(mic, seconds=2.0)
    timeline = [(0.0, 2.0, "SPEAKER_00"), (2.0, 4.0, "SPEAKER_01")]
    assert pipe.detect_author_speaker(str(mic), str(tmp_path / "missing-sys.wav"), None, timeline, {}) is None


def test_detect_author_speaker_single_speaker_silent_mic_returns_none(tmp_path, pipe):
    """Single diarized label used to be skipped outright by a hard `< 2 labels` gate;
    that gate is gone, so this now flows into the real single-speaker path — and is
    still rejected, but because the mic is HARD-ZERO silent (below _AUTHOR_MIN_MIC_RMS),
    not because there was only one label. See the two tests below for the more
    realistic near-floor ambient-noise boundary through the real RMS/resample pipeline,
    not just a hard-zero WAV."""
    mic, sysf = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav(mic, seconds=2.0)   # all-zero samples -> mic never picked up anything
    make_wav(sysf, seconds=2.0)
    timeline = [(0.0, 2.0, "SPEAKER_00")]
    assert pipe.detect_author_speaker(str(mic), str(sysf), None, timeline, {}) is None


def test_detect_author_speaker_single_speaker_ambient_mic_below_floor_returns_none(monkeypatch, tmp_path, pipe):
    """Low-level ambient mic noise (constant-amplitude signal, RMS=40 in the raw int16
    scale _track_rms operates in) just under _AUTHOR_MIN_MIC_RMS=50.0 -> not authored.
    Exercises the real WAV-read/RMS path (not a hand-set mic_level like the
    pick_author_label-level tests), at a native 16000 rate so no resampling drift
    changes the RMS. _AUTHOR_MIN_MIC_RMS is an uncalibrated HYPO floor (see its
    definition) — this pins current behavior at the boundary, not a verified
    real-world guarantee."""
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (0, 0, 1.0))
    import numpy as np
    rate = 16000
    ambient = (np.ones(4 * rate) * 40).astype("<i2")  # constant amplitude -> RMS == 40.0
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, ambient, rate, 1)
    make_wav_from_samples(sys_path, ambient, rate, 1)
    timeline = [(0.0, 4.0, "SPEAKER_00")]
    assert pipe.detect_author_speaker(str(mic_path), str(sys_path), None, timeline, {}) is None


def test_detect_author_speaker_single_speaker_ambient_mic_above_floor_returns_author(monkeypatch, tmp_path, pipe):
    """Same near-floor ambient shape as above but just OVER _AUTHOR_MIN_MIC_RMS=50.0 ->
    author. Makes the known, deferred false-positive risk concrete end-to-end: this is
    indistinguishable, at the metric level, from real ambient room noise picked up by
    an idle mic on a solo "just watching" recording — see _AUTHOR_MIN_MIC_RMS comment
    (uncalibrated, no real silent/ambient sample to tune against yet)."""
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (0, 0, 1.0))
    import numpy as np
    rate = 16000
    ambient = (np.ones(4 * rate) * 60).astype("<i2")  # constant amplitude -> RMS == 60.0
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, ambient, rate, 1)
    make_wav_from_samples(sys_path, ambient, rate, 1)
    timeline = [(0.0, 4.0, "SPEAKER_00")]
    label_map = {"SPEAKER_00": "Спикер 1"}
    winner = pipe.detect_author_speaker(str(mic_path), str(sys_path), None, timeline, label_map)
    assert winner == "Спикер 1"


def test_detect_author_speaker_single_speaker_active_mic_returns_author(monkeypatch, tmp_path, pipe):
    """Regression for removing the old `len(raw_labels) < 2` hard gate: a solo
    recording (one diarized label, e.g. the author dictating alone) with real mic
    activity should now be assigned, not skipped just for having a single label."""
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (0, 0, 1.0))
    import numpy as np
    rate = 16000
    loud = (np.ones(4 * rate) * 5000).astype("<i2")
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, loud, rate, 1)
    make_wav_from_samples(sys_path, loud, rate, 1)  # solo call — system also carries the voice
    timeline = [(0.0, 4.0, "SPEAKER_00")]
    label_map = {"SPEAKER_00": "Спикер 1"}
    winner = pipe.detect_author_speaker(str(mic_path), str(sys_path), None, timeline, label_map)
    assert winner == "Спикер 1"


def test_detect_author_speaker_reads_the_mic_parts_after_the_first(monkeypatch, tmp_path, pipe):
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (0, 0, 1.0))
    import numpy as np
    rate = 16000
    quiet = np.zeros(4 * rate, dtype="<i2")
    loud = (np.ones(4 * rate) * 5000).astype("<i2")
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, quiet, rate, 1)
    make_wav_from_samples(tmp_path / "mic-2.wav", loud, rate, 1)  # the author speaks after part 1
    make_wav_from_samples(sys_path, np.concatenate([loud, loud]), rate, 1)
    timeline = [(0.0, 4.0, "SPEAKER_00"), (4.0, 8.0, "SPEAKER_01")]
    label_map = {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}
    winner = pipe.detect_author_speaker(str(mic_path), str(sys_path), None, timeline, label_map)
    assert winner == "Спикер 2"


def test_read_track_mono_reads_every_part_block_by_block(tmp_path):
    import numpy as np
    rate = 48000
    make_wav_from_samples(tmp_path / "mic.wav", np.full(rate, 1000, dtype="<i2"), rate, 1)
    stereo = np.full(2 * rate, 3000, dtype="<i2")  # 1 s of 2-channel audio
    make_wav_from_samples(tmp_path / "mic-2.wav", stereo, rate, 2)
    x = backend._read_track_mono(str(tmp_path / "mic.wav"), 16000, block_seconds=0.25)
    assert abs(len(x) - 32000) <= 4
    # Levels, not exact samples: each block is resampled on its own, which dents a few
    # samples at every block edge — nothing for the per-segment RMS auto-«Я» computes.
    assert abs(np.mean(x[1000:15000]) - 1000) < 10
    assert abs(np.mean(x[17000:31000]) - 3000) < 30


def test_detect_author_speaker_vad_collapse_picks_mic_dominant_speaker(monkeypatch, tmp_path, pipe):
    # no mix-time delay — isolates the _shift_chunks/_collect_chunks_np collapse logic
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (0, 0, 1.0))
    import numpy as np
    rate = 16000
    loud = (np.ones(4 * rate) * 5000).astype("<i2")
    quiet = np.zeros(4 * rate, dtype="<i2")
    gap = np.zeros(2 * rate, dtype="<i2")
    # raw layout: [0,4s) SPEAKER_00 region, [4,6s) VAD-removed silence gap, [6,10s) SPEAKER_01 region
    mic_samples = np.concatenate([loud, gap, quiet])
    sys_samples = np.concatenate([quiet, gap, loud])
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, mic_samples, rate, 1)
    make_wav_from_samples(sys_path, sys_samples, rate, 1)
    vad_chunks = [{"start": 0, "end": 4 * rate}, {"start": 6 * rate, "end": 10 * rate}]
    timeline = [(0.0, 4.0, "SPEAKER_00"), (4.0, 8.0, "SPEAKER_01")]  # collapsed timebase
    label_map = {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}
    winner = pipe.detect_author_speaker(str(mic_path), str(sys_path), vad_chunks, timeline, label_map)
    assert winner == "Спикер 1"


def test_detect_author_speaker_no_vad_uses_full_track_delay_offset(monkeypatch, tmp_path, pipe):
    # vad_chunks=None (VAD skipped/failed) — timeline is wall-clock, mic_delay applied as
    # a plain leading-silence offset instead of a chunk-based collapse.
    monkeypatch.setattr(backend, "estimate_start_offset_ms", lambda m, s: (1000, 0, 1.0))
    import numpy as np
    rate = 16000
    loud = (np.ones(3 * rate) * 5000).astype("<i2")
    mic_samples = np.concatenate([loud, np.zeros(6 * rate, dtype="<i2")])
    sys_samples = np.concatenate([np.zeros(5 * rate, dtype="<i2"), (np.ones(4 * rate) * 5000).astype("<i2")])
    mic_path, sys_path = tmp_path / "mic.wav", tmp_path / "system.wav"
    make_wav_from_samples(mic_path, mic_samples, rate, 1)
    make_wav_from_samples(sys_path, sys_samples, rate, 1)
    timeline = [(0.0, 4.0, "SPEAKER_00"), (5.0, 9.0, "SPEAKER_01")]
    label_map = {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}
    winner = pipe.detect_author_speaker(str(mic_path), str(sys_path), None, timeline, label_map)
    assert winner == "Спикер 1"


# ── process() integration: cache resume + speakers merge ────────────────────
def test_process_existing_cache_without_vad_map_skips_recompute_no_crash(monkeypatch, tmp_path):
    """A cache_dir created before this feature has mono.wav but no vad_map.json —
    resuming from it must not crash and must pass vad_chunks=None (no recompute)."""
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "mono.wav").write_bytes(b"x")
    pipe = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=True, cache_dir=str(cache))
    monkeypatch.setattr(pipe, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "hi"})
    monkeypatch.setattr(pipe, "diarize", lambda f: [(0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01")])
    monkeypatch.setattr(pipe, "combine", lambda segs, tl: (
        "**[Спикер 1]**: hi", {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}))
    monkeypatch.setattr(pipe, "summarize", lambda t, p: None)
    monkeypatch.setattr(pipe, "generate_title", lambda t: "")
    monkeypatch.setattr(pipe, "infer_speaker_names", lambda t: {})
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})
    captured = {}

    def fake_detect(mic_file, system_file, vad_chunks, timeline, label_map):
        captured["vad_chunks"] = vad_chunks
        return None

    monkeypatch.setattr(pipe, "detect_author_speaker", fake_detect)
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    mic = tmp_path / "mic.wav"; mic.write_bytes(b"x" * 100)
    sysf = tmp_path / "system.wav"; sysf.write_bytes(b"x" * 100)
    events = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))
    assert any(e["event"] == "done" for e in events)
    assert "vad_chunks" in captured, "detect_author_speaker should still be invoked"
    assert captured["vad_chunks"] is None


def test_process_vad_map_cache_roundtrip_reuses_vad_chunks(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    pipe = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=True, cache_dir=str(cache))
    calls = {"vad": 0, "detect_vad_chunks": []}
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)

    def fake_vad(f):
        calls["vad"] += 1
        return f, [{"start": 0, "end": 16000}]

    monkeypatch.setattr(pipe, "remove_silence_vad", fake_vad)
    monkeypatch.setattr(pipe, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "hi"})
    monkeypatch.setattr(pipe, "diarize", lambda f: [(0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01")])
    monkeypatch.setattr(pipe, "combine", lambda segs, tl: (
        "**[Спикер 1]**: hi", {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}))
    monkeypatch.setattr(pipe, "summarize", lambda t, p: None)
    monkeypatch.setattr(pipe, "generate_title", lambda t: "")
    monkeypatch.setattr(pipe, "infer_speaker_names", lambda t: {})
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})

    def fake_detect(mic_file, system_file, vad_chunks, timeline, label_map):
        calls["detect_vad_chunks"].append(vad_chunks)
        return "Спикер 1" if vad_chunks else None

    monkeypatch.setattr(pipe, "detect_author_speaker", fake_detect)
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    mic = tmp_path / "mic.wav"; mic.write_bytes(b"x" * 100)
    sysf = tmp_path / "system.wav"; sysf.write_bytes(b"x" * 100)

    events1 = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))
    events2 = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))

    assert calls["vad"] == 1, "second run should hit the mono.wav/vad_map.json cache, not recompute VAD"
    assert calls["detect_vad_chunks"] == [[{"start": 0, "end": 16000}], [{"start": 0, "end": 16000}]]
    done1 = [e for e in events1 if e["event"] == "done"][0]
    done2 = [e for e in events2 if e["event"] == "done"][0]
    assert done1["speakers"]["Спикер 1"] == pipe.AUTHOR_NAME == done2["speakers"]["Спикер 1"]


def _mock_pipe_with_auto_label(monkeypatch, out_dir, inferred_speakers, do_summary=True, auto_label="Спикер 1"):
    pipe = backend.Pipeline(out_dir=out_dir, diarize=True, do_summary=do_summary, author_name="Артемий")
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(pipe, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(pipe, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "hi"})
    monkeypatch.setattr(pipe, "diarize", lambda f: [(0.0, 1.0, "SPEAKER_00"), (1.0, 2.0, "SPEAKER_01")])
    monkeypatch.setattr(pipe, "combine", lambda segs, tl: (
        "**[Спикер 1]**: hi\n\n**[Спикер 2]**: pa",
        {"SPEAKER_00": "Спикер 1", "SPEAKER_01": "Спикер 2"}))
    monkeypatch.setattr(pipe, "detect_author_speaker", lambda *a, **k: auto_label)
    monkeypatch.setattr(pipe, "summarize", lambda t, p: "# Сводка\n\n" + "итог " * 30)
    monkeypatch.setattr(pipe, "generate_title", lambda t: "Тест")
    monkeypatch.setattr(pipe, "infer_speaker_names", lambda t: inferred_speakers)
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})
    return pipe


def test_process_auto_label_setdefault_does_not_clobber_llm_name(monkeypatch, tmp_path):
    pipe = _mock_pipe_with_auto_label(monkeypatch, str(tmp_path / "v"),
                                       inferred_speakers={"Спикер 1": "Алексей"})
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    mic = tmp_path / "mic.wav"; mic.write_bytes(b"x" * 100)
    sysf = tmp_path / "system.wav"; sysf.write_bytes(b"x" * 100)
    events = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))
    done = [e for e in events if e["event"] == "done"][0]
    assert done["speakers"]["Спикер 1"] == "Алексей"  # LLM name wins, not clobbered by the auto label


def test_process_auto_label_fills_missing_llm_name(monkeypatch, tmp_path):
    pipe = _mock_pipe_with_auto_label(monkeypatch, str(tmp_path / "v"), inferred_speakers={})
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    mic = tmp_path / "mic.wav"; mic.write_bytes(b"x" * 100)
    sysf = tmp_path / "system.wav"; sysf.write_bytes(b"x" * 100)
    events = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))
    done = [e for e in events if e["event"] == "done"][0]
    assert done["speakers"]["Спикер 1"] == "Артемий"


def test_process_auto_label_applies_without_llm_summary(monkeypatch, tmp_path):
    pipe = _mock_pipe_with_auto_label(monkeypatch, str(tmp_path / "v"), inferred_speakers={}, do_summary=False)
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    mic = tmp_path / "mic.wav"; mic.write_bytes(b"x" * 100)
    sysf = tmp_path / "system.wav"; sysf.write_bytes(b"x" * 100)
    events = capture(pipe.process, str(src), "prompt", mic_file=str(mic), system_file=str(sysf))
    done = [e for e in events if e["event"] == "done"][0]
    assert done["speakers"]["Спикер 1"] == "Артемий"


def test_find_device_index_matches_substring(monkeypatch):
    devs = [
        {"name": "MacBook Mic", "maxInputChannels": 1},
        {"name": "Meeting Recorder Input", "maxInputChannels": 3},
    ]
    pa = FakePyAudio(devs)
    assert backend.find_device_index(pa, "meeting recorder") == 1
    assert backend.find_device_index(pa, "nonexistent") is None


# ── cmd_process prompt fallback ─────────────────────────────────────────────
def test_cmd_process_uses_default_prompt_when_file_blank(monkeypatch, tmp_path):
    captured = {}

    def fake_process(self, audio, prompt, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None, version=None, recorded_at=None):
        captured["prompt"] = prompt

    monkeypatch.setattr(backend.Pipeline, "process", fake_process)

    blank = tmp_path / "p.txt"
    blank.write_text("   \n")
    args = types.SimpleNamespace(
        prompt_file=str(blank), out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=None, version=None, recorded_at=None)
    backend.cmd_process(args)
    assert "краткую структурированную сводку" in captured["prompt"]


def test_cmd_process_forwards_user_prompt(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None, version=None, recorded_at=None: captured.update(p=p))
    pf = tmp_path / "p.txt"
    pf.write_text("МОЙ КАСТОМНЫЙ ПРОМПТ")
    args = types.SimpleNamespace(
        prompt_file=str(pf), out_dir=str(tmp_path), engine="mlx",
        diarize=True, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=None, version=None, recorded_at=None)
    backend.cmd_process(args)
    assert captured["p"] == "МОЙ КАСТОМНЫЙ ПРОМПТ"



def _make_snapshot(repo_id, files=None):
    """A cached HF snapshot the way huggingface_hub lays it out: refs/main → hash,
    snapshots/<hash>/<files>. files=None → every file a run reads."""
    d = backend._hf_cache_dir(repo_id)
    (d / "refs").mkdir(parents=True, exist_ok=True)
    (d / "refs" / "main").write_text("abc123")
    snap = d / "snapshots" / "abc123"
    snap.mkdir(parents=True, exist_ok=True)
    for f in backend._HF_RUN_FILES[repo_id] if files is None else files:
        (snap / f).write_bytes(b"x")


def _offline_seen(monkeypatch, tmp_path, *, diarize, preset=None, repos=(), partial=None):
    """Run cmd_process with a stub Pipeline.process and return HF_HUB_OFFLINE as the
    pipeline saw it. setenv-then-delenv makes monkeypatch restore the variable even
    though cmd_process itself writes os.environ. repos: complete snapshots;
    partial: {repo_id: files} snapshots missing something."""
    monkeypatch.setenv("HF_HUB_OFFLINE", "placeholder")
    monkeypatch.delenv("HF_HUB_OFFLINE")
    if preset is not None:
        monkeypatch.setenv("HF_HUB_OFFLINE", preset)
    _set_model_paths(monkeypatch, tmp_path)
    for r in repos:
        _make_snapshot(r)
    for r, files in (partial or {}).items():
        _make_snapshot(r, files)
    seen = {}
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, *a, **k: seen.update(offline=os.environ.get("HF_HUB_OFFLINE")))
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=diarize, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=None, version=None, recorded_at=None)
    backend.cmd_process(args)
    return seen["offline"]


W = backend._WHISPER_REPO_ID


def test_cmd_process_offline_when_all_models_cached(monkeypatch, tmp_path):
    assert _offline_seen(monkeypatch, tmp_path, diarize=True,
                         repos=[W, *backend._PYANNOTE_REPO_IDS]) == "1"


def test_cmd_process_offline_without_diarization_needs_only_whisper(monkeypatch, tmp_path):
    assert _offline_seen(monkeypatch, tmp_path, diarize=False, repos=[W]) == "1"


def test_cmd_process_stays_online_when_whisper_missing(monkeypatch, tmp_path):
    assert _offline_seen(monkeypatch, tmp_path, diarize=False) is None


def test_cmd_process_stays_online_when_diarization_missing(monkeypatch, tmp_path):
    assert _offline_seen(monkeypatch, tmp_path, diarize=True, repos=[W]) is None


def test_cmd_process_stays_online_on_interrupted_whisper_download(monkeypatch, tmp_path):
    # repo dir and refs/main exist, the weights never arrived: offline mode would
    # hand mlx_whisper a broken snapshot with no way to finish the download.
    assert _offline_seen(monkeypatch, tmp_path, diarize=False,
                         partial={W: ["config.json"]}) is None


def test_cmd_process_stays_online_on_interrupted_pyannote_download(monkeypatch, tmp_path):
    first, *rest = backend._PYANNOTE_REPO_IDS
    assert _offline_seen(monkeypatch, tmp_path, diarize=True, repos=[W, *rest],
                         partial={first: []}) is None


def test_cmd_process_keeps_user_hf_offline_value(monkeypatch, tmp_path):
    assert _offline_seen(monkeypatch, tmp_path, diarize=False, repos=[W], preset="0") == "0"


def test_hf_run_files_cover_every_repo_a_run_reads():
    assert set(backend._HF_RUN_FILES) == {backend._WHISPER_REPO_ID, *backend._PYANNOTE_REPO_IDS}

# ── diarization HF_TOKEN guard (critic CRITICAL fix) ────────────────────────
def test_diarize_skipped_without_hf_token(pipe):
    pipe.HF_TOKEN = None
    # returns None before importing pyannote/torch — no heavy deps touched
    assert pipe.diarize("whatever.wav") is None


# ── process() wiring, heavy methods mocked (critic HIGH/MEDIUM fixes) ───────
def _mock_pipe(monkeypatch, out_dir, transcribe_ret, summary_ret):
    pipe = backend.Pipeline(out_dir=out_dir, diarize=False)
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(pipe, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(pipe, "transcribe", lambda f: transcribe_ret)
    monkeypatch.setattr(pipe, "summarize", lambda t, p: summary_ret)
    monkeypatch.setattr(pipe, "generate_title", lambda t: "")           # no live LLM in tests
    monkeypatch.setattr(pipe, "infer_speaker_names", lambda t: {})
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})
    return pipe


def test_process_preserves_source_extension(monkeypatch, tmp_path):
    src = tmp_path / "input.m4a"
    src.write_bytes(b"FAKEAUDIO")
    vault = tmp_path / "vault"
    long_summary = "# Сводка\n\n" + ("итог " * 30)
    pipe = _mock_pipe(
        monkeypatch, str(vault),
        {"segments": [seg("привет команда", 0, 3)], "text": "привет команда"},
        long_summary)
    events = capture(pipe.process, str(src), "мой промпт")
    done = [e for e in events if e["event"] == "done"][0]
    assert done["audio"].endswith(".m4a")            # extension preserved, not forced .wav
    assert Path(done["audio"]).exists()              # copied into vault
    assert Path(done["note"]).exists()
    assert "привет команда" in done["transcript"]
    assert done["summary"].startswith("# Сводка")
    # every stage reported ok; diarize skipped (disabled)
    ends = {e["stage"]: e["status"] for e in events if e["event"] == "stage_end"}
    assert ends["transcribe"] == "ok"
    assert ends["llm"] == "ok"
    assert ends["save"] == "ok"
    assert ends["diarize"] == "skip"


def test_process_marks_llm_failed_when_no_summary(monkeypatch, tmp_path):
    # transcript fine, but LM Studio gives nothing → llm stage must be 'fail', still done
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    pipe = _mock_pipe(
        monkeypatch, str(tmp_path / "v"),
        {"segments": [seg("какой-то текст встречи", 0, 4)], "text": "x"}, None)
    events = capture(pipe.process, str(src), "p")
    ends = {e["stage"]: e["status"] for e in events if e["event"] == "stage_end"}
    assert ends["transcribe"] == "ok"
    assert ends["llm"] == "fail"            # the bug the user reported: no longer shows green
    assert "done" in [e["event"] for e in events]


def test_cache_resume_skips_transcribe_on_rerun(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    cache = tmp_path / "cache"
    calls = {"n": 0}

    def fake_transcribe(self, f):
        calls["n"] += 1
        return {"segments": [seg("кэш тест встречи", 0, 3)], "text": "x"}

    monkeypatch.setattr(backend.Pipeline, "transcribe", fake_transcribe)

    def fresh_pipe():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, cache_dir=str(cache))
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    capture(fresh_pipe().process, str(src), "p")          # first run → transcribes + caches
    events = capture(fresh_pipe().process, str(src), "p")  # second run → resumes from cache

    assert calls["n"] == 1  # transcribe ran ONCE; rerun used the cache
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "кеша" in ends["transcribe"]["msg"]
    assert "done" in [e["event"] for e in events]


def test_cache_write_atomic_roundtrip(tmp_path):
    p = tmp_path / "x.json"
    backend.Pipeline._cache_write(p, {"a": 1, "ru": "текст"})
    assert backend.Pipeline._cache_read(p) == {"a": 1, "ru": "текст"}
    assert not (tmp_path / "x.json.tmp").exists()  # no leftover tmp


def test_cache_read_busts_corrupt_file(tmp_path):
    p = tmp_path / "transcribe.json"
    p.write_text("{half-written, not valid", encoding="utf-8")  # simulate kill mid-write
    assert backend.Pipeline._cache_read(p) is None
    assert not p.exists()  # corrupt entry deleted so the stage recomputes


def test_corrupt_cache_triggers_recompute(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    cache = tmp_path / "cache"
    cache.mkdir()
    calls = {"n": 0}
    monkeypatch.setattr(backend.Pipeline, "transcribe",
                        lambda self, f: (calls.__setitem__("n", calls["n"] + 1)
                                         or {"segments": [seg("ок", 0, 2)], "text": "x"}))
    (cache / "transcribe.json").write_text("CORRUPT", encoding="utf-8")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, cache_dir=str(cache))
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    capture(p.process, str(src), "prompt")
    assert calls["n"] == 1  # corrupt cache was busted → transcription actually ran


def test_transcript_only_skips_llm(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    summarize_calls = {"n": 0}
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, do_summary=False)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("текст встречи", 0, 4)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: summarize_calls.__setitem__("n", 1))
    events = capture(p.process, str(src), "prompt")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["llm"]["status"] == "skip"
    assert summarize_calls["n"] == 0   # LLM never called
    done = [e for e in events if e["event"] == "done"][0]
    assert "текст встречи" in done["transcript"]


def test_language_passed_to_cache_filename(tmp_path, monkeypatch):
    # en and ru transcripts cache to separate files (no cross-language reuse)
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                         cache_dir=str(tmp_path / "c"), language="en")
    assert p._cache("transcribe-en.json").name == "transcribe-en.json"


# ── glossary → Whisper initial_prompt + cache key ───────────────────────────
def install_fake_mlx_whisper(monkeypatch):
    fake = types.ModuleType("mlx_whisper")
    calls = {}

    def transcribe(audio, **kwargs):
        calls["audio"] = audio
        calls["kwargs"] = kwargs
        return {"segments": [], "text": ""}

    fake.transcribe = transcribe
    monkeypatch.setitem(sys.modules, "mlx_whisper", fake)
    return calls


def test_empty_glossary_leaves_initial_prompt_unchanged(monkeypatch, tmp_path):
    calls = install_fake_mlx_whisper(monkeypatch)
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru")
    p.transcribe("mono.wav")
    assert calls["kwargs"]["initial_prompt"] == backend.Pipeline.CONTEXT_PROMPT_RU


def test_glossary_appended_to_initial_prompt(monkeypatch, tmp_path):
    calls = install_fake_mlx_whisper(monkeypatch)
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary="Иван Петров, Mindbox\nClickHouse")
    p.transcribe("mono.wav")
    prompt = calls["kwargs"]["initial_prompt"]
    assert backend.Pipeline.CONTEXT_PROMPT_RU in prompt
    assert "Термины: Иван Петров, Mindbox, ClickHouse." in prompt


def test_glossary_alone_used_when_language_auto(monkeypatch, tmp_path):
    # auto → no language-biased context prompt, so glossary is the whole initial_prompt
    calls = install_fake_mlx_whisper(monkeypatch)
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="auto",
                         glossary="Kubernetes")
    p.transcribe("mono.wav")
    assert calls["kwargs"]["initial_prompt"] == "Термины: Kubernetes."


def test_glossary_truncated_when_initial_prompt_over_budget(monkeypatch, tmp_path):
    # 60 long terms comfortably overflow the ~224-token budget once combined with
    # the RU context prompt (~115 tokens on its own) — the tail must be dropped,
    # the context prompt must survive intact.
    terms = [f"ОченьДлинныйТерминНомер{i:03d}" for i in range(60)]
    calls = install_fake_mlx_whisper(monkeypatch)
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary=", ".join(terms))
    p.transcribe("mono.wav")
    prompt = calls["kwargs"]["initial_prompt"]
    assert backend.Pipeline.CONTEXT_PROMPT_RU in prompt   # context never truncated
    assert terms[0] in prompt                              # kept — front of the list
    assert terms[-1] not in prompt                          # dropped — tail of the list
    assert backend.Pipeline._estimate_tokens(prompt) <= backend.Pipeline._INITIAL_PROMPT_TOKEN_BUDGET


def test_glossary_usage_sort_lets_heavily_used_term_survive_truncation(monkeypatch, tmp_path):
    # Same over-budget setup as the test above (60 long terms overflow the ~224-token
    # budget, tail normally dropped) — but the LAST term now has heavy usage. Usage
    # sorting must move it ahead of the cut, proving terms are sorted by fire count
    # BEFORE truncation, not after (see _build_initial_prompt).
    terms = [f"ОченьДлинныйТерминНомер{i:03d}" for i in range(60)]
    calls = install_fake_mlx_whisper(monkeypatch)
    usage = {terms[-1].lower(): 50}
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary=", ".join(terms), glossary_usage=usage)
    p.transcribe("mono.wav")
    prompt = calls["kwargs"]["initial_prompt"]
    assert terms[-1] in prompt   # heavily-used term now survives despite being last in the raw list
    assert terms[0] in prompt    # a tied (0-usage) term near the front still survives too
    assert backend.Pipeline._estimate_tokens(prompt) <= backend.Pipeline._INITIAL_PROMPT_TOKEN_BUDGET


def test_glossary_usage_sort_ties_keep_glossary_order_stable(tmp_path):
    # No term has usage yet (all counts 0, a real "first ever run" scenario) — Python's
    # stable sort must keep every term in its original glossary order, byte-identical
    # to no usage data at all.
    glossary = "Иван Петров, Mindbox, ClickHouse"
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary=glossary, glossary_usage={"someoneelse": 5})
    assert p._build_initial_prompt() == (
        backend.Pipeline.CONTEXT_PROMPT_RU + " Термины: Иван Петров, Mindbox, ClickHouse.")


def test_glossary_no_usage_data_initial_prompt_byte_identical(tmp_path):
    # Regression lock: omitting glossary_usage entirely (today's call sites) must
    # produce EXACTLY the same prompt as passing an empty usage map — the sort
    # branch is skipped outright, not merely a no-op sort over falsy data.
    glossary = "Иван Петров, Mindbox\nClickHouse"
    p_plain = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru", glossary=glossary)
    p_empty_usage = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                                     glossary=glossary, glossary_usage={})
    assert p_plain._build_initial_prompt() == p_empty_usage._build_initial_prompt()
    assert p_plain._build_initial_prompt() == (
        backend.Pipeline.CONTEXT_PROMPT_RU + " Термины: Иван Петров, Mindbox, ClickHouse.")


def test_build_initial_prompt_delegates_to_glossary_prompt_not_a_duplicated_format_string(monkeypatch, tmp_path):
    # DRY fix (TODO 2026-07-06): _build_initial_prompt used to inline its own copy of
    # _glossary_prompt's exact "Термины: …" format string instead of calling it —
    # _glossary_prompt was otherwise orphaned in the prod path (only this test's
    # sibling below ever called it). Spies on the real bound method to prove
    # delegation (with the correctly-truncated `kept` subset), not just
    # byte-identical output by coincidence with a second copy of the format.
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary="Иван Петров, Mindbox")
    calls = []
    real = p._glossary_prompt
    monkeypatch.setattr(p, "_glossary_prompt", lambda terms=None: (calls.append(terms), real(terms))[1])
    result = p._build_initial_prompt()
    assert calls == [["Иван Петров", "Mindbox"]], "_build_initial_prompt must call _glossary_prompt(kept), not re-format the string itself"
    assert result == backend.Pipeline.CONTEXT_PROMPT_RU + " Термины: Иван Петров, Mindbox."


def test_glossary_dropped_entirely_when_context_alone_meets_budget(monkeypatch, tmp_path):
    # If the context prompt alone already meets/exceeds the budget there is no
    # room left for glossary — keep the context untouched (never silently
    # truncate user-authored text) and drop the whole glossary instead.
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                         glossary="Кто-то, Что-то, Ещё-термин")
    monkeypatch.setattr(backend.Pipeline, "_INITIAL_PROMPT_TOKEN_BUDGET",
                         backend.Pipeline._estimate_tokens(backend.Pipeline.CONTEXT_PROMPT_RU))
    assert p._build_initial_prompt() == backend.Pipeline.CONTEXT_PROMPT_RU


def test_glossary_blank_terms_ignored():
    p = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, glossary=" , \n ,")
    assert p._glossary_prompt() is None
    assert p._glossary_cache_suffix() == ""


def test_glossary_empty_cache_suffix_is_blank(tmp_path):
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru")
    assert p._glossary_cache_suffix() == ""
    assert f"transcribe-{p.LANGUAGE}{p._glossary_cache_suffix()}.json" == "transcribe-ru.json"


def test_glossary_cache_suffix_deterministic_and_distinguishing(tmp_path):
    p1 = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                          glossary="Иван, Mindbox")
    p2 = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                          glossary="Иван, Mindbox")
    p3 = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language="ru",
                          glossary="Другие термины")
    assert p1._glossary_cache_suffix() != ""
    assert p1._glossary_cache_suffix() == p2._glossary_cache_suffix()  # same glossary → same key
    assert p1._glossary_cache_suffix() != p3._glossary_cache_suffix()  # different glossary → different key


def test_glossary_change_busts_transcribe_cache(monkeypatch, tmp_path):
    # mirrors test_cache_resume_skips_transcribe_on_rerun, but changes glossary between
    # runs — a stale cached transcript must NOT be served across a glossary change.
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    cache = tmp_path / "cache"
    calls = {"n": 0}

    def fake_transcribe(self, f):
        calls["n"] += 1
        return {"segments": [seg("кэш тест встречи", 0, 3)], "text": "x"}

    monkeypatch.setattr(backend.Pipeline, "transcribe", fake_transcribe)

    def mk(glossary):
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, cache_dir=str(cache),
                             glossary=glossary)
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        # non-empty glossary now flows through the `correct` stage's Stage-2 LLM
        # call; stub it out (real localhost:1234 would hit CI network timeouts) —
        # this test is only about the transcribe cache key, not correction.
        monkeypatch.setattr(p, "correct_glossary_llm", lambda segs, terms: (segs, 0))
        return p

    capture(mk("").process, str(src), "p")         # baseline run, no glossary
    capture(mk("Mindbox").process, str(src), "p")  # glossary changed → must not reuse baseline cache

    assert calls["n"] == 2  # transcribe ran again — the glossary change invalidated the cache key


def test_cmd_process_forwards_glossary_to_pipeline(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["glossary"] = kw.get("glossary")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="Иван Петров, Mindbox", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=None)
    backend.cmd_process(args)
    assert captured["glossary"] == "Иван Петров, Mindbox"


def test_cmd_process_forwards_fast_model_to_pipeline(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["fast_model"] = kw.get("fast_model")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="google/gemma-3-4b",
        main_model="", glossary_usage_file=None)
    backend.cmd_process(args)
    assert captured["fast_model"] == "google/gemma-3-4b"


def test_cmd_process_forwards_main_model_to_pipeline(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["main_model"] = kw.get("main_model")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="",
        main_model="qwen/qwen3.5-9b", glossary_usage_file=None)
    backend.cmd_process(args)
    assert captured["main_model"] == "qwen/qwen3.5-9b"


def test_cmd_process_forwards_glossary_usage_file_contents_to_pipeline(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["glossary_usage"] = kw.get("glossary_usage")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    usage_file = tmp_path / "usage.json"
    usage_file.write_text(json.dumps({"антон": 3, "clickhouse": 1}), encoding="utf-8")
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="Антон, ClickHouse", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=str(usage_file))
    backend.cmd_process(args)
    assert captured["glossary_usage"] == {"антон": 3, "clickhouse": 1}


def test_cmd_process_glossary_usage_file_absent_defaults_to_empty_dict(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["glossary_usage"] = kw.get("glossary_usage")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=None)
    backend.cmd_process(args)
    assert captured["glossary_usage"] == {}


def test_cmd_process_glossary_usage_file_malformed_json_degrades_to_empty(monkeypatch, tmp_path):
    captured = {}
    orig_init = backend.Pipeline.__init__

    def spy_init(self, *a, **kw):
        captured["glossary_usage"] = kw.get("glossary_usage")
        orig_init(self, *a, **kw)

    monkeypatch.setattr(backend.Pipeline, "__init__", spy_init)
    monkeypatch.setattr(backend.Pipeline, "process",
                        lambda self, a, p, keep_audio_in_obsidian=True, mic_file=None, system_file=None, origin=None: None)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    args = types.SimpleNamespace(
        prompt_file=None, out_dir=str(tmp_path), engine="mlx",
        diarize=False, infile="x.wav", keep_audio=False, cache_dir=None,
        language="ru", glossary="", summarize=True, template="", db=None,
        mic=None, system=None, author_name="Автор", origin=None, fast_model="", main_model="",
        glossary_usage_file=str(bad_file))
    backend.cmd_process(args)
    assert captured["glossary_usage"] == {}


def test_copy_atomic_roundtrip_no_tmp_left(tmp_path):
    src = tmp_path / "s.bin"; src.write_bytes(b"meeting-audio" * 50)
    dst = tmp_path / "d.wav"
    backend.Pipeline._copy_atomic(str(src), str(dst))
    assert dst.read_bytes() == b"meeting-audio" * 50
    assert not (tmp_path / "d.wav.tmp").exists()  # atomic: no leftover temp


def test_process_language_suffix_keeps_notes_separate(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")

    def mk(lang):
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, language=lang)
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    en_note = [e for e in capture(mk("en").process, str(src), "p") if e["event"] == "done"][0]["note"]
    ru_note = [e for e in capture(mk("ru").process, str(src), "p") if e["event"] == "done"][0]["note"]
    assert en_note.endswith("-en.md")                  # en note distinct
    assert ru_note.endswith(".md") and "-en" not in ru_note  # ru note not overwritten by en


def test_process_survives_failed_transcription(monkeypatch, tmp_path):
    # transcribe() returns None → must not AttributeError, must still emit done
    src = tmp_path / "in.wav"
    src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"), None, None)
    events = capture(pipe.process, str(src), "p")
    kinds = [e["event"] for e in events]
    assert "done" in kinds
    assert "error" not in kinds
    ends = {e["stage"]: e["status"] for e in events if e["event"] == "stage_end"}
    assert ends["transcribe"] == "fail"     # no segments → red
    assert ends["llm"] == "fail"


# ── note versioning by template on reprocess (История "Переобработать") ──────────
def test_find_audio_strips_revision_suffix():
    files = ["meeting-s-r2.md", "meeting-s.wav"]
    assert backend._find_audio("meeting-s-r2.md", files) == "meeting-s.wav"


def test_find_audio_strips_revision_and_lang_suffix():
    files = ["meeting-s-en-r3.md", "meeting-s.wav"]
    assert backend._find_audio("meeting-s-en-r3.md", files) == "meeting-s.wav"


def test_process_no_version_keeps_plain_filename_and_no_frontmatter_key(monkeypatch, tmp_path):
    """Regression lock: a plain record/import run (no `version` passed) must behave
    byte-identically to before this feature — plain filename, no version frontmatter key."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"), {"segments": [seg("hi", 0, 2)], "text": "x"}, None)
    done = [e for e in capture(pipe.process, str(src), "p") if e["event"] == "done"][0]
    note_path = Path(done["note"])
    assert re.match(r"^meeting-\d{4}-\d{2}-\d{2}-\d{6}\.md$", note_path.name)  # no -r<seq> revision suffix
    assert 'version:' not in note_path.read_text(encoding="utf-8")


def test_process_versioned_reprocess_writes_new_file_not_overwrite(monkeypatch, tmp_path):
    """История reprocess (version=2) must NOT overwrite the original note — a new,
    uniquely-named file appears, the original stays byte-identical, and both share
    the same audio (versions of one recording never duplicate the audio)."""
    out = tmp_path / "v"
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-07-11-120000", encoding="utf-8")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")

    pipe1 = _mock_pipe(monkeypatch, str(out), {"segments": [seg("original", 0, 2)], "text": "x"}, None)
    pipe1.cache_dir = cache
    first = [e for e in capture(pipe1.process, str(src), "p") if e["event"] == "done"][0]
    original_note = Path(first["note"])
    original_text = original_note.read_text(encoding="utf-8")
    assert original_note.name == "meeting-2026-07-11-120000.md"

    pipe2 = _mock_pipe(monkeypatch, str(out), {"segments": [seg("reprocessed", 0, 2)], "text": "x"}, None)
    pipe2.cache_dir = cache
    second = [e for e in capture(pipe2.process, str(src), "p", version=2) if e["event"] == "done"][0]
    versioned_note = Path(second["note"])

    assert versioned_note != original_note
    assert versioned_note.name == "meeting-2026-07-11-120000-r1.md"
    assert original_note.exists() and original_note.read_text(encoding="utf-8") == original_text
    assert 'version: "2"' in versioned_note.read_text(encoding="utf-8")
    assert second["audio"] == first["audio"]  # shared audio, not duplicated


def test_process_versioned_reprocess_with_new_template_still_gets_unique_filename(monkeypatch, tmp_path):
    """Edge case this feature must not regress: reprocessing with a template that has
    NEVER been used for this recording computes a per-template version of 1 (the
    renderer's nextVersionFor) — but the filename must still be revision-suffixed, not
    the plain meeting-<timestamp>.md path, or it would silently clobber whatever OTHER
    template already owns that path (filenames carry no template info)."""
    out = tmp_path / "v"
    cache = tmp_path / "cache"; cache.mkdir()
    (cache / "stamp.txt").write_text("2026-07-11-130000", encoding="utf-8")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")

    pipe1 = _mock_pipe(monkeypatch, str(out), {"segments": [seg("a", 0, 2)], "text": "x"}, None)
    pipe1.cache_dir = cache
    pipe1.TEMPLATE = "Митинг"
    first = [e for e in capture(pipe1.process, str(src), "p") if e["event"] == "done"][0]
    original_note = Path(first["note"])
    original_text = original_note.read_text(encoding="utf-8")

    pipe2 = _mock_pipe(monkeypatch, str(out), {"segments": [seg("b", 0, 2)], "text": "x"}, None)
    pipe2.cache_dir = cache
    pipe2.TEMPLATE = "Новый шаблон"
    # A reprocess ALWAYS passes version explicitly (never None) — even though this
    # template's own per-template count is 1 (never used before for this recording).
    second = [e for e in capture(pipe2.process, str(src), "p", version=1) if e["event"] == "done"][0]
    versioned_note = Path(second["note"])

    assert versioned_note != original_note
    assert original_note.exists() and original_note.read_text(encoding="utf-8") == original_text
    assert 'template: "Митинг"' in original_text
    assert 'template: "Новый шаблон"' in versioned_note.read_text(encoding="utf-8")
    assert 'version: "1"' in versioned_note.read_text(encoding="utf-8")


def test_process_stores_version_in_db_index(monkeypatch, tmp_path):
    out = tmp_path / "v"
    db = str(tmp_path / "i.db")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = backend.Pipeline(out_dir=str(out), diarize=False, template="Митинг", db_path=db)
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(pipe, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(pipe, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})
    monkeypatch.setattr(pipe, "summarize", lambda t, pr: None)
    capture(pipe.process, str(src), "p", version=3)
    conn = backend._db_connect(db)
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1 and items[0]["version"] == 3


def test_process_no_version_defaults_to_1_in_db_index(monkeypatch, tmp_path):
    out = tmp_path / "v"
    db = str(tmp_path / "i.db")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = backend.Pipeline(out_dir=str(out), diarize=False, template="Митинг", db_path=db)
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(pipe, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(pipe, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})
    monkeypatch.setattr(pipe, "summarize", lambda t, pr: None)
    capture(pipe.process, str(src), "p")  # no version — first-ever processing
    conn = backend._db_connect(db)
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1 and items[0]["version"] == 1


def test_reconcile_reads_version_from_frontmatter_defaults_to_1_when_absent(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    (out / "meeting-2026-01-01-1000.md").write_text(
        '---\ntitle: "A"\ntemplate: "Митинг"\nversion: "3"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-01-01-1000-r1.md").write_text(
        '---\ntitle: "B"\ntemplate: "Другой"\n---\n# x', encoding="utf-8")  # no version key (legacy-shaped)
    db = str(tmp_path / "i.db")
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out))
    items = {it["title"]: it["version"] for it in backend._db_list(conn)}
    conn.close()
    assert items["A"] == 3
    assert items["B"] == 1  # missing key → default 1


# ── RAG helpers ─────────────────────────────────────────────────────────────

def install_fake_requests_rag(monkeypatch, *, get_payload=None, post_payload=None,
                               embed_payload=None, post_raise=None, get_raise=None):
    """More capable fake that handles both GET and POST for RAG tests.

    get_payload   : returned for every GET (e.g. /v1/models response)
    embed_payload : returned for POST /v1/embeddings  (takes priority over post_payload)
    post_payload  : returned for all other POST calls (e.g. /v1/chat/completions)
    post_raise    : raise this exception on chat POST
    get_raise     : raise this exception on GET
    """
    import struct
    fake = types.ModuleType("requests")
    calls = {"post_urls": [], "get_urls": [], "post_jsons": []}

    class Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload
        def json(self):
            return self._payload

    def get(url, timeout=None):
        calls["get_urls"].append(url)
        if get_raise:
            raise get_raise
        return Resp(200, get_payload or {})

    def post(url, json=None, timeout=None):
        calls["post_urls"].append(url)
        calls["post_jsons"].append(json)
        if post_raise:
            raise post_raise
        if embed_payload is not None and "embeddings" in url:
            return Resp(200, embed_payload)
        return Resp(200, post_payload or {})

    fake.get = get
    fake.post = post
    monkeypatch.setitem(sys.modules, "requests", fake)
    return calls


def _make_embed_payload(n_vecs=1, dim=4):
    """Build a fake /v1/embeddings response with unit-vector embeddings."""
    import struct, math
    # create a simple unit vector [1,0,0,0]
    data = []
    for i in range(n_vecs):
        vec = [0.0] * dim
        vec[i % dim] = 1.0
        data.append({"embedding": vec, "index": i})
    return {"data": data}


def _make_fake_vault(tmp_path, notes):
    """Write .md files into tmp_path/vault and return the vault path.
    notes: list of (filename, content) tuples."""
    vault = tmp_path / "vault"
    vault.mkdir()
    for name, content in notes:
        (vault / name).write_text(content, encoding="utf-8")
    return vault


def test_rag_chunk_text_basic():
    text = "a" * 5000
    chunks = backend._rag_chunk_text(text, chunk_chars=2000, overlap_chars=200)
    assert len(chunks) >= 2
    for idx, c in chunks:
        assert len(c) <= 2000
    # overlap: second chunk starts before first ends
    assert chunks[1][1][:100] == text[1800:1900]  # overlap of 200 chars


def test_rag_chunk_text_short_note():
    chunks = backend._rag_chunk_text("short note", chunk_chars=2000, overlap_chars=200)
    assert len(chunks) == 1
    assert chunks[0] == (0, "short note")


def test_rag_chunk_text_empty():
    assert backend._rag_chunk_text("") == []
    assert backend._rag_chunk_text("   ") == []


def test_rag_cosine_identical():
    import struct
    v = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)
    assert abs(backend._rag_cosine(v, v) - 1.0) < 1e-6


def test_rag_cosine_orthogonal():
    import struct
    a = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)
    b = struct.pack("4f", 0.0, 1.0, 0.0, 0.0)
    assert abs(backend._rag_cosine(a, b)) < 1e-6


def test_rag_cosine_zero_vector():
    import struct
    z = struct.pack("4f", 0.0, 0.0, 0.0, 0.0)
    v = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)
    assert backend._rag_cosine(z, v) == 0.0


def test_rag_db_ensure_creates_tables(tmp_path):
    import sqlite3
    db = str(tmp_path / "r.db")
    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' OR type='shadow'").fetchall()}
    assert "chunks" in tables
    conn.close()


def test_cmd_index_writes_chunks_and_skips_unchanged(monkeypatch, tmp_path):
    """First index run writes chunks; second run with same mtime skips the note."""
    vault = _make_fake_vault(tmp_path, [
        ("note1.md",
         '---\ntitle: "Встреча"\ndate: "2026-01-01"\n---\n\nОбсудили релиз и дорожную карту.\n'),
    ])
    db = str(tmp_path / "rag.db")

    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    chat_payload = {"choices": [{"message": {"content": "Ответ"}}]}

    calls = install_fake_requests_rag(
        monkeypatch,
        get_payload=models_payload,
        embed_payload=embed_payload,
        post_payload=chat_payload,
    )

    events = capture(backend.cmd_index, str(vault), db)
    indexed_ev = [e for e in events if e["event"] == "indexed"][0]
    assert indexed_ev["indexed"] == 1
    assert indexed_ev["skipped"] == 0

    # Verify chunks were written
    import sqlite3
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT note_path, idx FROM chunks").fetchall()
    conn.close()
    assert len(rows) >= 1
    assert rows[0][0].endswith("note1.md")

    # Second run — mtime unchanged → skipped
    events2 = capture(backend.cmd_index, str(vault), db)
    indexed_ev2 = [e for e in events2 if e["event"] == "indexed"][0]
    assert indexed_ev2["indexed"] == 0
    assert indexed_ev2["skipped"] == 1


def test_cmd_index_removes_deleted_note(monkeypatch, tmp_path):
    """After a note is deleted from disk, re-indexing removes its chunks."""
    vault = _make_fake_vault(tmp_path, [
        ("note_del.md", '---\ntitle: "Удалённая"\ndate: "2026-01-02"\n---\n\nТекст который потом удалим.\n'),
    ])
    db = str(tmp_path / "rag.db")

    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)

    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    # Confirm indexed
    import sqlite3
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] >= 1
    conn.close()

    # Delete the note and re-index
    (vault / "note_del.md").unlink()
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    events = capture(backend.cmd_index, str(vault), db)
    removed_ev = [e for e in events if e["event"] == "indexed"][0]
    assert removed_ev["removed"] == 1

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
    conn.close()


def test_cmd_index_logs_fts_optimize_failure(monkeypatch, tmp_path):
    """FTS5 'optimize' failing must stay non-fatal (indexing still completes) but must
    now be logged instead of silently swallowed by the bare `except Exception: pass`."""
    vault = _make_fake_vault(tmp_path, [
        ("note1.md", '---\ntitle: "Встреча"\ndate: "2026-01-01"\n---\n\nТекст заметки.\n'),
    ])
    db = str(tmp_path / "rag.db")

    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)

    # sqlite3.Connection is an immutable C type — its methods can't be monkeypatched
    # in place, so wrap the real connection instead and patch the connect() factory.
    import sqlite3
    real_connect = sqlite3.connect

    class _FlakyConn:
        def __init__(self, real_conn):
            self._real = real_conn

        def execute(self, sql, *a, **k):
            if "optimize" in sql:
                raise sqlite3.OperationalError("simulated optimize failure")
            return self._real.execute(sql, *a, **k)

        def __getattr__(self, name):
            return getattr(self._real, name)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: _FlakyConn(real_connect(*a, **k)))

    events = capture(backend.cmd_index, str(vault), db)

    # Non-fatal: the run still finishes and reports its summary.
    indexed_events = [e for e in events if e["event"] == "indexed"]
    assert len(indexed_events) == 1

    # But the failure must now surface as a log line, not disappear silently.
    log_msgs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("optimize" in m.lower() for m in log_msgs), \
        f"expected a log line mentioning the optimize failure, got: {log_msgs}"


def test_cmd_search_short_circuit_no_matches(monkeypatch, tmp_path):
    """No FTS hits + best cosine < threshold → found=False, LLM NOT called."""
    vault = _make_fake_vault(tmp_path, [])
    db = str(tmp_path / "rag.db")

    # Index is empty; we still need embed model discovery + query embedding
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    chat_payload = {"choices": [{"message": {"content": "ЭТО НЕ ДОЛЖНО ВЫЗВАТЬСЯ"}}]}

    calls = install_fake_requests_rag(
        monkeypatch,
        get_payload=models_payload,
        embed_payload=embed_payload,
        post_payload=chat_payload,
    )

    # Pre-create the DB so _rag_db_ensure doesn't fail
    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)
    conn.close()

    events = capture(backend.cmd_search, str(vault), db, "нерелевантный запрос xyz")
    result = [e for e in events if e["event"] == "search_result"][0]

    assert result["found"] is False
    assert result["answer"] == backend._RAG_NOT_FOUND
    assert result["citations"] == []

    # LLM (chat completions) must NOT have been called
    chat_calls = [u for u in calls["post_urls"] if "chat" in u]
    assert chat_calls == [], f"LLM was called unexpectedly: {chat_calls}"


def test_cmd_search_happy_path(monkeypatch, tmp_path):
    """Relevant chunk present → LLM called → found=True, citations populated."""
    import struct

    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-06-01.md",
         '---\ntitle: "Планирование спринта"\ndate: "2026-06-01"\n---\n\n'
         'Обсудили задачи на следующий спринт. Решили добавить RAG-поиск.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}

    # Use a 4-dim space. Index note with vec [1,0,0,0], query also [1,0,0,0] → cosine=1.0
    note_emb = _make_embed_payload(n_vecs=1, dim=4)   # [1,0,0,0]
    query_emb = _make_embed_payload(n_vecs=1, dim=4)  # same → cosine=1.0
    answer_text = "RAG-поиск запланирован на следующий спринт [2026-06-01 · Планирование спринта]."

    # Index the note first (uses embed_payload for note chunks)
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=note_emb)
    capture(backend.cmd_index, str(vault), db)

    # Now search — embed_payload returns same unit vec as query → cosine=1.0 > threshold
    install_fake_requests_rag(
        monkeypatch,
        get_payload=models_payload,
        embed_payload=query_emb,
        post_payload={"choices": [{"message": {"content": answer_text}}]},
    )
    events = capture(backend.cmd_search, str(vault), db, "что решили про RAG")
    result = [e for e in events if e["event"] == "search_result"][0]

    assert result["found"] is True
    assert result["answer"] == answer_text
    assert len(result["citations"]) >= 1
    assert result["citations"][0]["date"] == "2026-06-01"
    assert result["citations"][0]["title"] == "Планирование спринта"


def test_cmd_search_via_messages_single_turn(monkeypatch, tmp_path):
    """--messages with a single user turn is identical to --query (no rewrite LLM call)."""
    import struct

    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-06-10.md",
         '---\ntitle: "Синк по релизу"\ndate: "2026-06-10"\n---\n\nРешили выпустить v2 в июле.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    answer_text = "v2 запланирован на июль [2026-06-10 · Синк по релизу]."

    # Index the vault
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    calls = install_fake_requests_rag(
        monkeypatch,
        get_payload=models_payload,
        embed_payload=embed_payload,
        post_payload={"choices": [{"message": {"content": answer_text}}]},
    )
    messages = [{"role": "user", "content": "когда выходит v2"}]
    events = capture(backend.cmd_search, str(vault), db, messages=messages)
    result = [e for e in events if e["event"] == "search_result"][0]

    assert result["found"] is True
    assert result["answer"] == answer_text
    # Single turn → NO rewrite call (only embed GET + query embed POST + answer POST)
    chat_calls = [u for u in calls["post_urls"] if "chat" in u]
    assert len(chat_calls) == 1, f"single-turn must make exactly 1 chat call (answer), got: {chat_calls}"


# ── cmd_search answer call / main-model override (substantive LLM call) ────
# Single-turn conversation (no rewrite call) isolates the answer call as the only
# chat completion — see the "NO rewrite call" assertion in the test just above.
def test_cmd_search_includes_model_field_in_answer_call_when_main_model_set(monkeypatch, tmp_path):
    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-06-10.md",
         '---\ntitle: "Синк по релизу"\ndate: "2026-06-10"\n---\n\nРешили выпустить v2 в июле.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    answer_text = "v2 запланирован на июль [2026-06-10 · Синк по релизу]."

    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    calls = install_fake_requests_rag(
        monkeypatch, get_payload=models_payload, embed_payload=embed_payload,
        post_payload={"choices": [{"message": {"content": answer_text}}]},
    )
    messages = [{"role": "user", "content": "когда выходит v2"}]
    capture(backend.cmd_search, str(vault), db, messages=messages, main_model="qwen/qwen3.5-9b")
    chat_jsons = [j for u, j in zip(calls["post_urls"], calls["post_jsons"]) if "chat" in u]
    assert len(chat_jsons) == 1
    assert chat_jsons[0]["model"] == "qwen/qwen3.5-9b"


def test_cmd_search_omits_model_field_in_answer_call_when_main_model_empty(monkeypatch, tmp_path):
    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-06-10.md",
         '---\ntitle: "Синк по релизу"\ndate: "2026-06-10"\n---\n\nРешили выпустить v2 в июле.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    answer_text = "v2 запланирован на июль [2026-06-10 · Синк по релизу]."

    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    calls = install_fake_requests_rag(
        monkeypatch, get_payload=models_payload, embed_payload=embed_payload,
        post_payload={"choices": [{"message": {"content": answer_text}}]},
    )
    messages = [{"role": "user", "content": "когда выходит v2"}]
    capture(backend.cmd_search, str(vault), db, messages=messages)
    chat_jsons = [j for u, j in zip(calls["post_urls"], calls["post_jsons"]) if "chat" in u]
    assert len(chat_jsons) == 1
    assert "model" not in chat_jsons[0]


def test_cmd_search_multi_turn_fires_rewrite(monkeypatch, tmp_path):
    """Multi-turn conversation triggers the query-rewrite LLM call before retrieval."""
    import struct

    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-07-01.md",
         '---\ntitle: "1-1 с Петей"\ndate: "2026-07-01"\n---\n\nОбсудили задачи на спринт.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    rewrite_text = "задачи спринта с Петей"
    answer_text = "Задачи спринта обсуждались [2026-07-01 · 1-1 с Петей]."

    # Index the vault
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    # For multi-turn: first chat POST = rewrite, second chat POST = answer
    post_responses = iter([
        {"choices": [{"message": {"content": rewrite_text}}]},     # rewrite call
        {"choices": [{"message": {"content": answer_text}}]},       # answer call
    ])

    import types as _types
    fake = _types.ModuleType("requests")
    calls = {"post_urls": [], "get_urls": [], "post_jsons": []}

    class Resp:
        def __init__(self, status, payload):
            self.status_code = status
            self._payload = payload
        def json(self):
            return self._payload

    def _get(url, timeout=None):
        calls["get_urls"].append(url)
        return Resp(200, models_payload)

    def _post(url, json=None, timeout=None):
        calls["post_urls"].append(url)
        calls["post_jsons"].append(json)
        if "embeddings" in url:
            return Resp(200, embed_payload)
        return Resp(200, next(post_responses))

    fake.get = _get
    fake.post = _post
    monkeypatch.setitem(__import__("sys").modules, "requests", fake)

    messages = [
        {"role": "user", "content": "что обсуждали с Петей?"},
        {"role": "assistant", "content": "Обсуждали задачи на спринт."},
        {"role": "user", "content": "а конкретнее"},
    ]
    events = capture(backend.cmd_search, str(vault), db, messages=messages)
    result = [e for e in events if e["event"] == "search_result"][0]

    assert result["found"] is True
    assert result["answer"] == answer_text
    # Must have made exactly 2 chat calls: rewrite + answer
    chat_calls = [u for u in calls["post_urls"] if "chat" in u]
    assert len(chat_calls) == 2, f"multi-turn must make 2 chat calls (rewrite + answer), got: {chat_calls}"
    # Verify the first chat call (rewrite) contained the conversation history
    rewrite_body = calls["post_jsons"][[i for i, u in enumerate(calls["post_urls"]) if "chat" in u][0]]
    rewrite_msgs = rewrite_body.get("messages", [])
    user_content = " ".join(m.get("content", "") for m in rewrite_msgs)
    assert "что обсуждали с Петей" in user_content or "а конкретнее" in user_content


def test_cmd_search_multi_turn_short_circuit_no_answer_call(monkeypatch, tmp_path):
    """Multi-turn: rewrite may fire but empty retrieval short-circuits before answer call."""
    vault = _make_fake_vault(tmp_path, [])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)
    rewrite_text = "какой-то переформулированный запрос"

    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)
    conn.close()

    post_call_count = {"n": 0}

    import types as _types
    fake = _types.ModuleType("requests")

    class Resp:
        def __init__(self, p):
            self.status_code = 200
            self._p = p
        def json(self):
            return self._p

    def _get(url, timeout=None):
        return Resp(models_payload)

    def _post(url, json=None, timeout=None):
        post_call_count["n"] += 1
        if "embeddings" in url:
            return Resp(embed_payload)
        # Only the rewrite call should reach here (answer call must be short-circuited)
        return Resp({"choices": [{"message": {"content": rewrite_text}}]})

    fake.get = _get
    fake.post = _post
    monkeypatch.setitem(__import__("sys").modules, "requests", fake)

    messages = [
        {"role": "user", "content": "первый вопрос"},
        {"role": "assistant", "content": "Первый ответ."},
        {"role": "user", "content": "второй вопрос xyz_notexist"},
    ]
    events = capture(backend.cmd_search, str(vault), db, messages=messages)
    result = [e for e in events if e["event"] == "search_result"][0]

    # Short-circuit after empty retrieval → found=False
    assert result["found"] is False
    assert result["answer"] == backend._RAG_NOT_FOUND
    assert result["citations"] == []
    # Rewrite fires (1 chat POST) but answer does NOT (total chat posts = 1)
    assert post_call_count["n"] <= 2, \
        f"at most 2 POSTs expected (1 rewrite + 1 embed), got {post_call_count['n']}"


def test_cmd_search_embeddings_unavailable_no_crash(monkeypatch, tmp_path):
    """When no embedding model is available, cmd_search must not crash and must return
    a search_result event.  It may short-circuit (found=False) if neither FTS nor vector
    finds anything — that is acceptable degraded behaviour.  The important invariant is:
    (a) no unhandled exception, (b) exactly one search_result event emitted,
    (c) LLM is NOT called when there are no candidates (short-circuit fires).
    """
    vault = _make_fake_vault(tmp_path, [
        ("note_fts.md",
         '---\ntitle: "FTS тест"\ndate: "2026-05-01"\n---\n\nОбсудили дорожную карту.\n'),
    ])
    db = str(tmp_path / "rag.db")

    # Pre-create an empty RAG db so cmd_search doesn't fail on missing tables
    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)
    conn.close()

    # Search with no embedding model and empty db → must short-circuit cleanly
    install_fake_requests_rag(
        monkeypatch,
        get_payload={"data": []},          # no embed model → query_emb=None
        embed_payload={"data": []},
        post_payload={"choices": [{"message": {"content": "SHOULD NOT BE CALLED"}}]},
    )
    calls = install_fake_requests_rag(
        monkeypatch,
        get_payload={"data": []},
        embed_payload={"data": []},
        post_payload={"choices": [{"message": {"content": "SHOULD NOT BE CALLED"}}]},
    )
    events = capture(backend.cmd_search, str(vault), db, "дорожная карта")
    results = [e for e in events if e["event"] == "search_result"]
    assert len(results) == 1, f"expected 1 search_result event, got: {events}"
    result = results[0]
    # Short-circuit: no matches → found=False, no LLM call
    assert result["found"] is False
    assert result["answer"] == backend._RAG_NOT_FOUND
    assert result["citations"] == []
    chat_calls = [u for u in calls["post_urls"] if "chat" in u]
    assert chat_calls == [], f"LLM must not be called on empty result set: {chat_calls}"


def test_fts_query_with_quote_in_token_does_not_break_retrieval(monkeypatch, tmp_path):
    """A query token containing a literal double-quote must not produce a malformed FTS5
    phrase.  Before the fix the f'"{w}"' builder left the inner quote bare → MATCH raised
    → fts_keys silently emptied.  After the fix (w.replace('"', '""')) the quote is
    escaped and FTS still returns the chunk matched by the valid adjacent token."""
    vault = _make_fake_vault(tmp_path, [
        ("meeting-fts-quote.md",
         '---\ntitle: "Тест кавычки"\ndate: "2026-06-01"\n---\n\nОбсудили релиз дорожная.\n'),
    ])
    db = str(tmp_path / "rag.db")

    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)

    # Index the vault (without embedding model — we only care about FTS here)
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    # Search with a query that contains a token with a literal double-quote.
    # "дорожная" is a real word in the note; 'bad"token' contains the hazardous quote.
    # With the fix both tokens are safely escaped; FTS matches "дорожная" and returns
    # the chunk — fts_keys is non-empty, _rag_retrieve does NOT short-circuit.
    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)

    # Disable embeddings so the result depends solely on the FTS path.
    install_fake_requests_rag(
        monkeypatch,
        get_payload={"data": []},   # no embed model → query_emb=None
        embed_payload={"data": []},
    )

    candidates, short_circuit = backend._rag_retrieve(conn, 'bad"token дорожная', None)
    conn.close()

    # FTS matched "дорожная" → at least one candidate, NOT short-circuited
    assert not short_circuit, "FTS retrieval short-circuited unexpectedly (quote escaping broken?)"
    assert len(candidates) >= 1, "expected at least one FTS candidate for 'дорожная'"


# ── speakers frontmatter write + RAG citation ────────────────────────────────

def _mock_pipe_diarized(monkeypatch, out_dir, formatted_transcript, inferred_speakers):
    """Like _mock_pipe but with diarization enabled and controllable speaker data."""
    pipe = backend.Pipeline(out_dir=out_dir, diarize=True)
    monkeypatch.setattr(pipe, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(pipe, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(pipe, "transcribe",
                        lambda f: {"segments": [seg("hi", 0, 2)], "text": "hi"})
    monkeypatch.setattr(pipe, "diarize", lambda f: [{"start": 0, "end": 2, "speaker": "SPEAKER_00"}])
    monkeypatch.setattr(pipe, "combine", lambda segs, tl: (formatted_transcript, {}))
    monkeypatch.setattr(pipe, "summarize", lambda t, p: "# Сводка\n\n" + "итог " * 30)
    monkeypatch.setattr(pipe, "generate_title", lambda t: "Тестовая встреча")
    monkeypatch.setattr(pipe, "infer_speaker_names", lambda t: inferred_speakers)
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})
    return pipe


def test_process_writes_inferred_speaker_names_to_frontmatter(monkeypatch, tmp_path):
    """process() with inferred speaker names writes a non-empty speakers frontmatter key."""
    formatted = "**[Спикер 1]**: привет\n\n**[Спикер 2]**: пока"
    inferred = {"Спикер 1": "Алексей", "Спикер 2": "Мария"}
    pipe = _mock_pipe_diarized(monkeypatch, str(tmp_path / "v"), formatted, inferred)
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    capture(pipe.process, str(src), "prompt")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    # Both inferred names must appear in the speakers frontmatter key
    assert 'speakers: "Алексей, Мария"' in note_text or 'speakers: "Мария, Алексей"' in note_text


def test_process_writes_raw_labels_when_no_names_inferred(monkeypatch, tmp_path):
    """process() with diarization but no inferred names writes raw speaker labels."""
    formatted = "**[Спикер 1]**: привет\n\n**[Спикер 2]**: пока"
    pipe = _mock_pipe_diarized(monkeypatch, str(tmp_path / "v"), formatted, {})
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    capture(pipe.process, str(src), "prompt")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    # Raw labels must be present in the speakers frontmatter key
    assert 'speakers: "' in note_text
    assert "Спикер 1" in note_text or "Спикер 2" in note_text


def test_process_no_diarization_omits_speakers_key(monkeypatch, tmp_path):
    """process() without diarization must not write a speakers frontmatter key."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert "speakers:" not in note_text


def test_process_releases_models_after_transcribe_and_before_llm(monkeypatch, tmp_path):
    # Old code, measured: the backend held ~12 GB through the LLM calls while
    # LM Studio loaded its model. Release once before the correction LLM pass and
    # once before the summary.
    order = []
    pipe = _mock_pipe_diarized(monkeypatch, str(tmp_path / "v"), "**[Спикер 1]**: hi", {})
    pipe.GLOSSARY = "Kubernetes"
    monkeypatch.setattr(pipe, "correct_glossary_llm", lambda segs, terms: (None, 0))
    for name in ("transcribe", "correct_glossary_llm", "diarize", "summarize"):
        fn = getattr(pipe, name)
        monkeypatch.setattr(pipe, name, lambda *a, _fn=fn, _n=name: (order.append(_n), _fn(*a))[1])
    monkeypatch.setattr(pipe, "_release_models", lambda: order.append("release"))
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    capture(pipe.process, str(src), "prompt")
    assert order == ["transcribe", "release", "correct_glossary_llm", "diarize", "release", "summarize"]


def test_release_models_drops_whisper_and_clears_caches(monkeypatch):
    calls = []
    holder = type("ModelHolder", (), {"model": object(), "model_path": "repo"})
    mlx_transcribe = types.ModuleType("mlx_whisper.transcribe")
    mlx_transcribe.ModelHolder = holder
    mx = types.ModuleType("mlx.core")
    mx.clear_cache = lambda: calls.append("mx")
    torch = types.ModuleType("torch")
    torch.backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: True))
    torch.mps = types.SimpleNamespace(empty_cache=lambda: calls.append("mps"))
    monkeypatch.setitem(sys.modules, "mlx_whisper.transcribe", mlx_transcribe)
    monkeypatch.setitem(sys.modules, "mlx.core", mx)
    monkeypatch.setitem(sys.modules, "torch", torch)
    assert capture(backend.Pipeline._release_models) == []
    assert holder.model is None and holder.model_path is None
    assert calls == ["mx", "mps"]


def test_release_models_does_not_import_unloaded_libraries(monkeypatch):
    # CI has neither torch nor mlx: an import attempt would fail into the except
    # branch, so both the import spy and the empty log guard it.
    for name in ("mlx_whisper.transcribe", "mlx.core", "torch"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    tried = []
    real_import = __import__

    def spy(name, *a, **k):
        if name.split(".")[0] in ("torch", "mlx", "mlx_whisper"):
            tried.append(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", spy)
    assert capture(backend.Pipeline._release_models) == []
    assert tried == []


# ── process() → `source` frontmatter (note-origin typing, owner decision: three types) ──
def test_process_source_is_recording_when_mic_file_given(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt", mic_file="/rec/mic.wav", system_file=None)
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert 'source: "recording"' in note_text


def test_process_source_recording_wins_over_origin_when_mic_file_given(monkeypatch, tmp_path):
    # A pending recording never sends --origin (main.js), but even if it did, a live
    # mic/system track always means "recording" — origin only disambiguates a plain import.
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt", mic_file="/rec/mic.wav", system_file="/rec/system.wav", origin="batch")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert 'source: "recording"' in note_text


def test_process_source_batch_from_origin_arg(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt", origin="batch")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert 'source: "batch"' in note_text


def test_process_source_file_from_origin_arg(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt", origin="file")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert 'source: "file"' in note_text


def test_process_source_omitted_when_no_mic_and_no_origin(monkeypatch, tmp_path):
    """No mic/system track and no --origin (shouldn't happen via today's callers, but the
    field must degrade to absent rather than writing an empty/garbage value)."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    pipe = _mock_pipe(monkeypatch, str(tmp_path / "v"),
                      {"segments": [seg("hi", 0, 2)], "text": "hi"}, None)
    capture(pipe.process, str(src), "prompt")
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert "source:" not in note_text


def test_process_source_recorded_in_db_index(monkeypatch, tmp_path):
    out = tmp_path / "v"
    db = str(tmp_path / "i.db")
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(out), diarize=False, db_path=db)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("hi", 0, 2)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    capture(p.process, str(src), "prompt", origin="file")
    conn = backend._db_connect(db)
    items = backend._db_list(conn)
    conn.close()
    assert len(items) == 1 and items[0]["source"] == "file"


def test_reconcile_reads_source_from_frontmatter_legacy_note_has_none(tmp_path):
    """_reconcile (used by cmd_history) must read a note's `source` key into the index —
    a legacy note saved before this feature existed has no such key → empty, not invented."""
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text(
        '---\ntitle: "New"\nsource: "batch"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-01-02-100000.md").write_text(
        '---\ntitle: "Legacy"\n---\n# x', encoding="utf-8")  # no `source` key at all
    conn = backend._db_connect(db)
    backend._reconcile(conn, str(out))
    items = {it["title"]: it["source"] for it in backend._db_list(conn)}
    conn.close()
    assert items["New"] == "batch"
    assert items["Legacy"] == ""  # renderer shows this as the "unknown" badge


# ── process() ↔ action items wiring (note section + done payload) ──────────────
def test_process_appends_actions_section_and_done_payload(monkeypatch, tmp_path):
    """extract_actions() result must land in the note's '## Действия' section AND
    the done event's actions payload (backend.py process(): meta stage + add_actions_section)."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    long_summary = "# Сводка\n\n" + ("итог " * 30)
    pipe = _mock_pipe(
        monkeypatch, str(tmp_path / "v"),
        {"segments": [seg("обсудили план", 0, 3)], "text": "обсудили план"},
        long_summary)
    fake_actions = {
        "items": [{"what": "подготовить презентацию", "who": "Мария", "due": "среда"}],
        "decisions": ["перенести встречу на вторник"],
    }
    monkeypatch.setattr(pipe, "extract_actions", lambda t: fake_actions)
    events = capture(pipe.process, str(src), "prompt")
    done = [e for e in events if e["event"] == "done"][0]
    assert done["actions"] == fake_actions
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert "## Действия" in note_text
    assert "- [ ] подготовить презентацию — Мария (срок: среда)" in note_text
    assert "**Решения:**" in note_text
    assert "- перенести встречу на вторник" in note_text
    # actions section sits above the transcript section
    assert note_text.index("## Действия") < note_text.index("## 📄 Полный транскрипт")


def test_process_no_summary_mode_skips_actions_call(monkeypatch, tmp_path):
    """noSummary mode (do_summary=False): no extract_actions call, no section, empty done payload."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    calls = {"n": 0}
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, do_summary=False)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("текст встречи", 0, 4)], "text": "x"})
    monkeypatch.setattr(p, "extract_actions", lambda t: calls.__setitem__("n", calls["n"] + 1))
    events = capture(p.process, str(src), "prompt")
    assert calls["n"] == 0  # actions LLM call never made in transcript-only mode
    done = [e for e in events if e["event"] == "done"][0]
    assert done["actions"] == {}
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert "## Действия" not in note_text


def test_process_malformed_actions_output_degrades_without_crash(monkeypatch, tmp_path):
    """extract_actions() returning {} (malformed LLM JSON) → no section, no crash, done still emitted."""
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    long_summary = "# Сводка\n\n" + ("итог " * 30)
    pipe = _mock_pipe(
        monkeypatch, str(tmp_path / "v"),
        {"segments": [seg("обсудили план", 0, 3)], "text": "обсудили план"},
        long_summary)
    # extract_actions already degrades internally on bad LLM output to {}; simulate that here
    monkeypatch.setattr(pipe, "extract_actions", lambda t: {})
    events = capture(pipe.process, str(src), "prompt")
    assert "error" not in [e["event"] for e in events]
    done = [e for e in events if e["event"] == "done"][0]
    assert done["actions"] == {}
    note_text = list((tmp_path / "v").glob("*.md"))[0].read_text(encoding="utf-8")
    assert "## Действия" not in note_text


def test_cmd_search_citation_includes_speakers(monkeypatch, tmp_path):
    """After indexing a note with speakers frontmatter, _rag_retrieve returns non-empty speakers."""
    vault = _make_fake_vault(tmp_path, [
        ("meeting-2026-06-15.md",
         '---\ntitle: "Синк команды"\ndate: "2026-06-15"\nspeakers: "Алексей, Мария"\n---\n\n'
         'Обсудили дорожную карту продукта на квартал.\n'),
    ])
    db = str(tmp_path / "rag.db")
    models_payload = {"data": [{"id": "text-embedding-all-minilm-v2"}]}
    embed_payload = _make_embed_payload(n_vecs=1, dim=4)

    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    capture(backend.cmd_index, str(vault), db)

    conn = backend._db_connect(db)
    backend._rag_db_ensure(conn)
    # same unit vec for query → cosine=1.0 → top result
    install_fake_requests_rag(monkeypatch, get_payload=models_payload, embed_payload=embed_payload)
    candidates, short_circuit = backend._rag_retrieve(conn, "дорожная карта", None)
    conn.close()

    assert not short_circuit
    assert len(candidates) >= 1
    assert candidates[0]["speakers"] == "Алексей, Мария"


# ── correct_glossary_llm (Stage 2 I/O) + the `correct` pipeline stage ───────
def test_correct_glossary_llm_applies_accepted_correction_to_matching_segment(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "Позвал Антон на встречу"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    segs = [seg("Позвал Онтон на встречу", 0, 3)]
    new_segs, count = pipe.correct_glossary_llm(segs, ["Антон"])
    assert new_segs[0]["text"] == "Позвал Антон на встречу"
    assert count == 1


def test_correct_glossary_llm_redistributes_correction_across_multiple_segments(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "Всем привет тут Антон говорит"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    segs = [seg("Всем привет тут", 0, 2), seg("Онтон говорит", 2, 4)]
    new_segs, count = pipe.correct_glossary_llm(segs, ["Антон"])
    assert new_segs[0]["text"] == "Всем привет тут"
    assert new_segs[1]["text"] == "Антон говорит"
    assert count == 1


def test_correct_glossary_llm_returns_none_and_logs_when_requests_raises(monkeypatch, pipe):
    install_fake_requests(monkeypatch, raise_exc=ConnectionError("LM Studio down"))
    segs = [seg("привет Онтон тут", 0, 3)]
    assert pipe.correct_glossary_llm(segs, ["Антон"]) == (None, 0)
    events = capture(pipe.correct_glossary_llm, segs, ["Антон"])
    logs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("LLM недоступен" in m for m in logs)


def test_correct_glossary_llm_timeout_logs_specific_message_not_generic_down(monkeypatch, pipe):
    # A slow-but-working model (Timeout) must NOT be reported the same way as
    # a genuinely unreachable one (ConnectionError/generic) — that mislabeling
    # is exactly the bug this fix addresses (a 157s real generation reported
    # as "LLM недоступен" under the old fixed 120s timeout).
    install_fake_requests(monkeypatch, raise_exc=FakeRequestsTimeout("Read timed out"))
    segs = [seg("привет Онтон тут", 0, 3)]
    assert pipe.correct_glossary_llm(segs, ["Антон"]) == (None, 0)
    events = capture(pipe.correct_glossary_llm, segs, ["Антон"])
    logs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("LLM не ответил за" in m for m in logs)
    assert not any("недоступен" in m for m in logs)


def test_correct_glossary_llm_connect_timeout_lands_in_timeout_branch(monkeypatch, pipe):
    # requests.exceptions.ConnectTimeout is simultaneously a Timeout AND a
    # ConnectionError (real library: both parents). Which except clause wins
    # is decided by clause ORDER in correct_glossary_llm (Timeout checked
    # before ConnectionError) — this pins that order against a regression
    # that would silently reroute connect-timeouts to the generic
    # "недоступен" message instead of the honest "не ответил за" one.
    install_fake_requests(monkeypatch, raise_exc=FakeRequestsConnectTimeout("Connect timed out"))
    segs = [seg("привет Онтон тут", 0, 3)]
    assert pipe.correct_glossary_llm(segs, ["Антон"]) == (None, 0)
    events = capture(pipe.correct_glossary_llm, segs, ["Антон"])
    logs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("LLM не ответил за" in m for m in logs)
    assert not any("недоступен" in m for m in logs)


# ── correct_glossary_llm / fast-model override (mechanical LLM call) ────────
def test_correct_glossary_llm_includes_model_field_when_fast_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, fast_model="google/gemma-3-4b")
    payload = {"choices": [{"message": {"content": "Позвал Антон на встречу"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    segs = [seg("Позвал Онтон на встречу", 0, 3)]
    pipe.correct_glossary_llm(segs, ["Антон"])
    assert calls["json"]["model"] == "google/gemma-3-4b"


def test_correct_glossary_llm_omits_model_field_when_fast_model_empty(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "Позвал Антон на встречу"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    segs = [seg("Позвал Онтон на встречу", 0, 3)]
    pipe.correct_glossary_llm(segs, ["Антон"])
    assert "model" not in calls["json"]


def test_correct_stage_skipped_when_glossary_empty_byte_identical_no_llm_call(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    calls = {"n": 0}
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, glossary="")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон встреча", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    monkeypatch.setattr(p, "correct_glossary_llm",
                         lambda segs, terms: calls.__setitem__("n", calls["n"] + 1) or (segs, 0))
    events = capture(p.process, str(src), "prompt")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["correct"]["status"] == "skip"
    done = [e for e in events if e["event"] == "done"][0]
    assert "Онтон" in done["transcript"]   # untouched — glossary empty, correction never ran
    assert calls["n"] == 0                 # Stage-2 LLM never invoked


def test_correct_stage_degrades_to_stage1_only_when_llm_down(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, glossary="Антон")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    monkeypatch.setattr(p, "correct_glossary_llm", lambda segs, terms: (None, 0))  # LM Studio down
    events = capture(p.process, str(src), "prompt")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["correct"]["status"] == "fail"
    done = [e for e in events if e["event"] == "done"][0]
    assert "Антон" in done["transcript"]        # Stage-1 fuzzy fix still applied
    assert "Онтон" not in done["transcript"]


def test_correct_stage_cache_honored_on_retry_skips_llm_recompute(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    llm_calls = {"n": 0}

    def fake_correct_llm(self, segs, terms):
        llm_calls["n"] += 1
        return segs, 0

    monkeypatch.setattr(backend.Pipeline, "correct_glossary_llm", fake_correct_llm)

    def fresh_pipe():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                              cache_dir=str(cache), glossary="Антон")
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    p1 = fresh_pipe()
    capture(p1.process, str(src), "p")                      # first run → corrects + caches
    events = capture(fresh_pipe().process, str(src), "p")   # retry, same cache_dir → resumes from cache

    assert llm_calls["n"] == 1  # Stage-2 LLM ran ONCE; the retry reused the cache
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "из кеша" in ends["correct"]["msg"]

    cj = p1._cache(f"correct-ru{p1._glossary_cache_suffix()}.json")
    assert json.loads(cj.read_text(encoding="utf-8"))["llm_ok"] is True


def test_correct_stage_degraded_cache_writes_llm_ok_false(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                          cache_dir=str(cache), glossary="Антон")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    monkeypatch.setattr(p, "correct_glossary_llm", lambda segs, terms: (None, 0))  # LM Studio down

    capture(p.process, str(src), "prompt")

    cj = p._cache(f"correct-ru{p._glossary_cache_suffix()}.json")
    assert json.loads(cj.read_text(encoding="utf-8"))["llm_ok"] is False


def test_correct_stage_degraded_cache_not_reused_on_retry(monkeypatch, tmp_path):
    # A transient LLM outage/timeout must not lock the degraded, dictionary-only
    # result in forever — each retry should try the LLM again until it succeeds.
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    llm_calls = {"n": 0}

    def fake_correct_llm(self, segs, terms):
        llm_calls["n"] += 1
        return None, 0  # LM Studio down every time

    monkeypatch.setattr(backend.Pipeline, "correct_glossary_llm", fake_correct_llm)

    def fresh_pipe():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                              cache_dir=str(cache), glossary="Антон")
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    capture(fresh_pipe().process, str(src), "p")            # first run → degraded, cached w/ llm_ok=False
    events = capture(fresh_pipe().process, str(src), "p")   # retry → must NOT trust the degraded cache

    assert llm_calls["n"] == 2  # both runs actually invoked the LLM stage — no false cache hit
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["correct"]["status"] == "fail"
    assert "из кеша" not in ends["correct"]["msg"]


def test_correct_stage_old_format_cache_without_llm_ok_not_served(monkeypatch, tmp_path):
    # A cache file written before llm_ok existed lacks the key entirely — must
    # be treated as not-ok (recompute once) rather than trusted blindly.
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    llm_calls = {"n": 0}

    def fake_correct_llm(self, segs, terms):
        llm_calls["n"] += 1
        return segs, 0

    monkeypatch.setattr(backend.Pipeline, "correct_glossary_llm", fake_correct_llm)

    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                          cache_dir=str(cache), glossary="Антон")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)

    stub_segments = [seg("привет Онтон тут", 0, 3)]
    input_hash = backend._segments_text_hash(stub_segments)
    cj = p._cache(f"correct-ru{p._glossary_cache_suffix()}.json")
    backend.Pipeline._cache_write(cj, {  # pre-existing cache from before llm_ok existed
        "segments": stub_segments, "transcript": "привет Онтон тут",
        "count": 0, "input_hash": input_hash,
    })

    events = capture(p.process, str(src), "prompt")

    assert llm_calls["n"] == 1  # recomputed — old-format cache without llm_ok is not trusted
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "из кеша" not in ends["correct"]["msg"]


# ── `correct` stage: per-term glossary_usage counts land in the done event ──
def test_correct_stage_glossary_usage_merges_stage1_and_llm_hits(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, glossary="Антон")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {
        # segment 0: "Онтон" is within stage1's fuzzy threshold — fixed by fuzzy_correct
        # alone. segment 1: "жжжжж" bears no resemblance to "Антон" at all — stage1 must
        # leave it untouched; the (mocked) LLM pass fixes it instead.
        "segments": [seg("Позвал Онтон на встречу", 0, 3), seg("Потом заглянул жжжжж снова", 3, 6)],
        "text": "x",
    })
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)

    def fake_llm_correct(segs, terms):
        new_segs = [dict(s) for s in segs]
        new_segs[1]["text"] = new_segs[1]["text"].replace("жжжжж", "Антон")
        return new_segs, 1

    monkeypatch.setattr(p, "correct_glossary_llm", fake_llm_correct)
    events = capture(p.process, str(src), "prompt")
    done = [e for e in events if e["event"] == "done"][0]
    assert done["glossary_usage"] == {"антон": 2}  # 1 stage1 hit + 1 LLM hit, merged case-insensitively


def test_correct_stage_glossary_usage_stage1_only_when_llm_down(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, glossary="Антон")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    monkeypatch.setattr(p, "correct_glossary_llm", lambda segs, terms: (None, 0))  # LM Studio down
    events = capture(p.process, str(src), "prompt")
    done = [e for e in events if e["event"] == "done"][0]
    assert done["glossary_usage"] == {"антон": 1}  # stage1's fix still counted despite LLM outage


def test_correct_stage_glossary_usage_empty_when_glossary_empty(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, glossary="")
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    events = capture(p.process, str(src), "prompt")
    done = [e for e in events if e["event"] == "done"][0]
    assert done["glossary_usage"] == {}


def test_correct_stage_glossary_usage_cache_hit_reuses_cached_counts(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    monkeypatch.setattr(backend.Pipeline, "correct_glossary_llm", lambda self, segs, terms: (segs, 0))

    def fresh_pipe():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                              cache_dir=str(cache), glossary="Антон")
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("привет Онтон тут", 0, 3)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    capture(fresh_pipe().process, str(src), "p")               # first run → corrects + caches term_hits
    events = capture(fresh_pipe().process, str(src), "p")      # retry, same cache_dir → resumes from cache

    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "из кеша" in ends["correct"]["msg"]
    done = [e for e in events if e["event"] == "done"][0]
    assert done["glossary_usage"] == {"антон": 1}


# ── suggest_glossary_terms (glossary auto-enrichment LLM pass) + `suggest` stage ──
def test_suggest_glossary_terms_happy_path_filters_invented_and_caps(monkeypatch, pipe):
    # "Микрософт" doesn't occur in the transcript at all — must be dropped (invention
    # gate); the rest genuinely occur and survive.
    payload = {"choices": [{"message": {"content":
        "Иван Петров, Mindbox, ClickHouse, Микрософт"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    transcript = "Иван Петров сказал, что перевозим метрики в ClickHouse через Mindbox."
    out = pipe.suggest_glossary_terms(transcript, [])
    assert out == ["Иван Петров", "Mindbox", "ClickHouse"]


def test_suggest_glossary_terms_drops_terms_already_in_glossary_or_declined_form(monkeypatch, pipe):
    # "Антона" is a whitelisted declined form of the glossary term "Антон" — dropped
    # even though it occurs verbatim in the transcript; "Mindbox" is an exact
    # glossary hit — dropped too. "Kafka" is new — kept.
    payload = {"choices": [{"message": {"content": "Антона, Mindbox, Kafka"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    transcript = "Встретил Антона в офисе Mindbox, обсудили Kafka."
    out = pipe.suggest_glossary_terms(transcript, ["Антон", "Mindbox"])
    assert out == ["Kafka"]


def test_suggest_glossary_terms_dedupes_case_insensitively_and_drops_short_tokens(monkeypatch, pipe):
    # "S3" (2 chars) and "ы" (1 char) are both dropped by the length gate ("1-2 char
    # tokens"); "api" is a case-insensitive dupe of "API".
    payload = {"choices": [{"message": {"content": "API, api, ClickHouse, S3, ы"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    transcript = "Обсудили API интеграцию с ClickHouse и S3, буква ы тут тоже есть."
    out = pipe.suggest_glossary_terms(transcript, [])
    assert out == ["API", "ClickHouse"]


def test_suggest_glossary_terms_caps_at_twenty(monkeypatch, pipe):
    words = [f"термин{i}" for i in range(30)]
    payload = {"choices": [{"message": {"content": ", ".join(words)}}]}
    install_fake_requests(monkeypatch, payload=payload)
    transcript = " ".join(words)
    out = pipe.suggest_glossary_terms(transcript, [])
    assert len(out) == 20
    assert out == words[:20]


def test_suggest_glossary_terms_empty_transcript_no_call(monkeypatch, pipe):
    calls = install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": "X"}}]})
    assert pipe.suggest_glossary_terms("", []) == []
    assert pipe.suggest_glossary_terms("   ", []) == []
    assert calls == {}  # requests.post never invoked


def test_suggest_glossary_terms_non_200_degrades_to_empty_with_warning(monkeypatch, pipe):
    install_fake_requests(monkeypatch, status=503, payload={})
    events = capture(pipe.suggest_glossary_terms, "какой-то транскрипт текста", [])
    logs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("HTTP 503" in m for m in logs)
    assert pipe.suggest_glossary_terms("какой-то транскрипт текста", []) == []


def test_suggest_glossary_terms_swallows_exception_and_logs(monkeypatch, pipe):
    install_fake_requests(monkeypatch, raise_exc=ConnectionError("LM Studio down"))
    assert pipe.suggest_glossary_terms("какой-то транскрипт текста", []) == []
    events = capture(pipe.suggest_glossary_terms, "какой-то транскрипт текста", [])
    logs = [e["msg"] for e in events if e["event"] == "log"]
    assert any("LLM недоступен" in m for m in logs)


def test_suggest_glossary_terms_empty_content_degrades_to_empty(monkeypatch, pipe):
    install_fake_requests(monkeypatch, payload={"choices": [{"message": {"content": ""}}]})
    assert pipe.suggest_glossary_terms("какой-то транскрипт текста", []) == []


def test_suggest_glossary_terms_salvages_from_reasoning_content_when_content_empty(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "", "reasoning_content": "Kubernetes"}}]}
    install_fake_requests(monkeypatch, payload=payload)
    out = pipe.suggest_glossary_terms("Разговор про Kubernetes и деплой.", [])
    assert out == ["Kubernetes"]


# ── suggest_glossary_terms / fast-model override (mechanical LLM call) ──────
def test_suggest_glossary_terms_includes_model_field_when_fast_model_set(monkeypatch):
    pipe = backend.Pipeline(out_dir="/tmp/mr-test-out", diarize=False, fast_model="google/gemma-3-4b")
    payload = {"choices": [{"message": {"content": "Иван Петров, Mindbox"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    pipe.suggest_glossary_terms("Иван Петров сказал про Mindbox.", [])
    assert calls["json"]["model"] == "google/gemma-3-4b"


def test_suggest_glossary_terms_omits_model_field_when_fast_model_empty(monkeypatch, pipe):
    payload = {"choices": [{"message": {"content": "Иван Петров, Mindbox"}}]}
    calls = install_fake_requests(monkeypatch, payload=payload)
    pipe.suggest_glossary_terms("Иван Петров сказал про Mindbox.", [])
    assert "model" not in calls["json"]


# ── `suggest` pipeline stage: wiring + cache ────────────────────────────────
def test_suggest_stage_emits_ok_and_suggestions_land_in_done_event(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("говорим про ClickHouse", 0, 3)], "text": "x"})
    monkeypatch.setattr(p, "summarize", lambda t, pr: None)
    monkeypatch.setattr(p, "suggest_glossary_terms", lambda t, terms: ["ClickHouse"])
    events = capture(p.process, str(src), "prompt")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["suggest"]["status"] == "ok"
    done = [e for e in events if e["event"] == "done"][0]
    assert done["suggestions"] == ["ClickHouse"]


def test_suggest_stage_runs_even_when_summary_disabled(monkeypatch, tmp_path):
    # contract: suggest is independent of DO_SUMMARY — a transcript-only run still
    # gets suggestions (unlike the `meta` stage, which is gated on DO_SUMMARY).
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, do_summary=False)
    monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
    monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
    monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("говорим про Kafka", 0, 3)], "text": "x"})
    calls = {"n": 0}
    monkeypatch.setattr(p, "suggest_glossary_terms",
                         lambda t, terms: calls.__setitem__("n", calls["n"] + 1) or ["Kafka"])
    events = capture(p.process, str(src), "prompt")
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert ends["llm"]["status"] == "skip"     # summary disabled
    assert ends["suggest"]["status"] == "ok"   # suggest still ran
    assert calls["n"] == 1
    done = [e for e in events if e["event"] == "done"][0]
    assert done["suggestions"] == ["Kafka"]


def test_suggest_stage_cache_honored_on_retry_skips_llm_recompute(monkeypatch, tmp_path):
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    calls = {"n": 0}

    def fake_suggest(self, transcript, terms):
        calls["n"] += 1
        return ["Kafka"]

    monkeypatch.setattr(backend.Pipeline, "suggest_glossary_terms", fake_suggest)

    def fresh_pipe():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, cache_dir=str(cache))
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("говорим про Kafka", 0, 3)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    capture(fresh_pipe().process, str(src), "p")           # first run → suggests + caches
    events = capture(fresh_pipe().process, str(src), "p")  # retry, same cache_dir → resumes from cache

    assert calls["n"] == 1  # suggest LLM call ran ONCE; the retry reused the cache
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "из кеша" in ends["suggest"]["msg"]
    done = [e for e in events if e["event"] == "done"][0]
    assert done["suggestions"] == ["Kafka"]


def test_suggest_stage_cache_busted_by_glossary_change(monkeypatch, tmp_path):
    # mirrors test_glossary_change_busts_transcribe_cache — a glossary change must
    # not serve a stale cached suggestion set (the suggest cache filename embeds
    # _glossary_cache_suffix precisely so this invalidates).
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    cache = tmp_path / "cache"
    calls = {"n": 0}

    def fake_suggest(self, transcript, terms):
        calls["n"] += 1
        return ["Kafka"]

    monkeypatch.setattr(backend.Pipeline, "suggest_glossary_terms", fake_suggest)

    def mk(glossary):
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False, cache_dir=str(cache),
                              glossary=glossary)
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "transcribe", lambda f: {"segments": [seg("говорим про Kafka", 0, 3)], "text": "x"})
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        monkeypatch.setattr(p, "correct_glossary_llm", lambda segs, terms: (segs, 0))
        return p

    capture(mk("").process, str(src), "p")         # baseline run, no glossary
    capture(mk("Mindbox").process, str(src), "p")  # glossary changed → must not reuse baseline suggest cache

    assert calls["n"] == 2  # suggest LLM ran again — the glossary change invalidated the cache key


# MINOR — correct-cache staleness vs a recomputed transcribe cache: if transcribe's
# own cache is busted and reruns with DIFFERENT segments, a surviving (now stale)
# correct-cache entry must be detected and recomputed, not served blindly.
def test_correct_cache_recomputes_when_transcribe_output_changes_underneath_it(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    src = tmp_path / "in.wav"; src.write_bytes(b"x")
    llm_calls = {"n": 0}

    def fake_correct_llm(self, segs, terms):
        llm_calls["n"] += 1
        return segs, 0

    monkeypatch.setattr(backend.Pipeline, "correct_glossary_llm", fake_correct_llm)

    def mk():
        p = backend.Pipeline(out_dir=str(tmp_path / "v"), diarize=False,
                              cache_dir=str(cache), glossary="Антон")
        monkeypatch.setattr(p, "convert_to_mono", lambda f: f)
        monkeypatch.setattr(p, "remove_silence_vad", lambda f: (f, None))
        monkeypatch.setattr(p, "summarize", lambda t, pr: None)
        return p

    p1 = mk()
    monkeypatch.setattr(p1, "transcribe", lambda f: {"segments": [seg("привет Онтон первый", 0, 3)], "text": "x"})
    capture(p1.process, str(src), "p")  # caches transcribe.json AND correct.json for this transcript

    # bust ONLY the transcribe cache (real path via the Pipeline's own _cache(),
    # not hand-reconstructed — avoids a filename mismatch missing the real file)
    tj = p1._cache(f"transcribe-{p1.LANGUAGE}{p1._glossary_cache_suffix()}.json")
    tj.write_text("CORRUPT", encoding="utf-8")

    p2 = mk()
    monkeypatch.setattr(p2, "transcribe",
                         lambda f: {"segments": [seg("привет Онтон совершенно другой текст", 0, 3)], "text": "x"})
    events = capture(p2.process, str(src), "p")  # transcribe reruns with DIFFERENT segments

    assert llm_calls["n"] == 2  # correct recomputed, not served stale
    ends = {e["stage"]: e for e in events if e["event"] == "stage_end"}
    assert "из кеша" not in ends["correct"]["msg"]
    done = [e for e in events if e["event"] == "done"][0]
    assert "совершенно другой текст" in done["transcript"]  # fresh content, not the stale run's


# ── shared _base_stamp() helper — canonical recording identity (audio-inventory feature,
# History audio inventory + base_stamp deliverable) ─────────────────────────────────────

def test_base_stamp_prefix_agnostic_matches_find_audio_stripping():
    # _find_audio feeds _base_stamp a "meeting-"-prefixed stem (matching on-disk filenames);
    # cmd_history/the audios inventory feed it a prefix-free stem. Both must strip identically
    # (the regexes only anchor on the trailing end) — this is the "one shared helper" refactor.
    assert backend._base_stamp("meeting-2026-01-01-100000-en-r3") == "meeting-2026-01-01-100000"
    assert backend._find_audio(
        "meeting-2026-01-01-100000-en-r3.md",
        ["meeting-2026-01-01-100000-en-r3.md", "meeting-2026-01-01-100000.wav"],
    ) == "meeting-2026-01-01-100000.wav"


# ── _wav_duration_s() — stdlib `wave` header parse, no ffprobe, no full-file read ───────
def test_wav_duration_s_valid_wav(tmp_path):
    p = tmp_path / "a.wav"
    make_wav(p, seconds=2.0, rate=16000)
    assert backend._wav_duration_s(str(p)) == pytest.approx(2.0, abs=0.01)


def test_wav_duration_s_none_for_corrupt_file(tmp_path):
    p = tmp_path / "a.wav"
    p.write_bytes(b"not a real wav file")
    assert backend._wav_duration_s(str(p)) is None


# ── _scan_audio_inventory() direct tests ────────────────────────────────────────────────
def test_scan_audio_inventory_missing_out_dir_returns_empty(tmp_path):
    assert backend._scan_audio_inventory(str(tmp_path / "nope")) == []


# ── cmd_history note rows gain base_stamp (audio-inventory feature) ────────────────────
def test_cmd_history_note_row_gains_base_stamp(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text('---\ntitle: "A"\n---\n# x', encoding="utf-8")
    events = capture(backend.cmd_history, str(out), db)
    items = [e for e in events if e["event"] == "history"][0]["items"]
    assert items[0]["base_stamp"] == "2026-01-01-100000"


def test_cmd_history_note_row_base_stamp_collapses_lang_and_revision_variants(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text('---\ntitle: "Ru"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-01-01-100000-en.md").write_text('---\ntitle: "En"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-01-01-100000-r2.md").write_text('---\ntitle: "Reprocessed"\n---\n# x', encoding="utf-8")
    events = capture(backend.cmd_history, str(out), db)
    items = [e for e in events if e["event"] == "history"][0]["items"]
    assert {it["base_stamp"] for it in items} == {"2026-01-01-100000"}



# ── cmd_history audios inventory — surfaces audio invisible to the .md-only _reconcile ─
# scan (histmap4x analyzer report Q5 / constraint (a): deleting a note's last surviving
# version orphans its audio with no rail entry today) ──────────────────────────────────
def test_cmd_history_audios_lists_orphan_audio_with_no_surviving_notes(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    make_wav(out / "meeting-2026-01-01-100000.wav")  # no .md note at all — pure orphan
    events = capture(backend.cmd_history, str(out), db)
    result = [e for e in events if e["event"] == "history"][0]
    assert result["items"] == []  # still invisible to the note-only DB, as before
    audios = result["audios"]
    assert len(audios) == 1
    assert audios[0]["base_stamp"] == "2026-01-01-100000"
    assert audios[0]["path"].endswith("meeting-2026-01-01-100000.wav")


def test_cmd_history_audios_base_stamp_matches_note_base_stamp_for_paired_recording(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text('---\ntitle: "A"\n---\n# x', encoding="utf-8")
    make_wav(out / "meeting-2026-01-01-100000.wav")
    events = capture(backend.cmd_history, str(out), db)
    result = [e for e in events if e["event"] == "history"][0]
    assert result["items"][0]["base_stamp"] == result["audios"][0]["base_stamp"] == "2026-01-01-100000"


def test_cmd_history_audios_skips_non_audio_files(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "notes.txt").write_text("not audio", encoding="utf-8")
    (out / "meeting-2026-01-01-100000.md").write_text('---\ntitle: "A"\n---\n# x', encoding="utf-8")
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert audios == []


def test_cmd_history_audios_skips_hidden_files_and_dirs(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    hidden_dir = out / ".trash"; hidden_dir.mkdir()
    make_wav(hidden_dir / "meeting-2026-01-01-999999.wav")  # nested — single-level scan never sees it
    make_wav(out / ".meeting-2026-01-01-888888.wav")  # hidden FILE, otherwise a valid audio ext
    make_wav(out / "meeting-2026-01-01-100000.wav")
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert len(audios) == 1
    assert audios[0]["base_stamp"] == "2026-01-01-100000"


def test_cmd_history_audios_does_not_recurse_into_non_hidden_subdir(tmp_path):
    # A NON-hidden subdir (e.g. an old export folder, not .trash/.obsidian) must still be
    # excluded — the inventory is a single-level out_dir scan, not a recursive walk. The
    # hidden-dir test above only exercises the dotfile-name skip; this locks the separate
    # is_file() guard (entry.is_file() is False for any directory, hidden or not).
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    subdir = out / "exported"; subdir.mkdir()  # ordinary, non-hidden subdirectory
    make_wav(subdir / "meeting-2026-01-01-999999.wav")
    make_wav(out / "meeting-2026-01-01-100000.wav")
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert len(audios) == 1
    assert audios[0]["base_stamp"] == "2026-01-01-100000"


def test_cmd_history_audios_duration_s_parsed_for_valid_wav(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    make_wav(out / "meeting-2026-01-01-100000.wav", seconds=1.5, rate=16000)
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert audios[0]["duration_s"] == pytest.approx(1.5, abs=0.01)


def test_cmd_history_audios_duration_s_null_for_corrupt_wav_entry_still_present(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.wav").write_bytes(b"not a real wav file")
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert len(audios) == 1  # corrupt file still surfaces — only duration_s degrades
    assert audios[0]["duration_s"] is None


def test_cmd_history_audios_duration_s_null_for_non_wav_extension(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.m4a").write_bytes(b"x" * 50)
    events = capture(backend.cmd_history, str(out), db)
    audios = [e for e in events if e["event"] == "history"][0]["audios"]
    assert len(audios) == 1
    assert audios[0]["duration_s"] is None


def test_cmd_history_audios_present_and_empty_when_out_dir_missing(tmp_path):
    db = str(tmp_path / "i.db")
    out = tmp_path / "does-not-exist"
    events = capture(backend.cmd_history, str(out), db)
    result = [e for e in events if e["event"] == "history"][0]
    assert result["audios"] == []
    assert result["items"] == []


# ── backward compatibility lock: existing history fields/sort untouched ────────────────
def test_cmd_history_existing_note_row_shape_untouched(tmp_path):
    """Additive-only contract: every field main.js's list-history mapping (and the
    renderer) already reads off a note row must still be present and correctly typed —
    base_stamp/audios are new, nothing existing renamed or removed."""
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text(
        '---\ntitle: "A"\ntemplate: "Митинг"\nlanguage: "ru"\nsource: "mic"\n---\n# x', encoding="utf-8")
    make_wav(out / "meeting-2026-01-01-100000.wav")
    events = capture(backend.cmd_history, str(out), db)
    item = [e for e in events if e["event"] == "history"][0]["items"][0]
    for key in ("note", "stamp", "title", "template", "language", "date", "audio",
                "mtime", "source", "version"):
        assert key in item
    assert item["title"] == "A" and item["template"] == "Митинг" and item["language"] == "ru"
    assert item["audio"].endswith("meeting-2026-01-01-100000.wav")


def test_cmd_history_sort_order_unchanged_by_new_fields(tmp_path):
    out = tmp_path / "vault"; out.mkdir()
    db = str(tmp_path / "i.db")
    (out / "meeting-2026-01-01-100000.md").write_text('---\ntitle: "Old"\n---\n# x', encoding="utf-8")
    (out / "meeting-2026-06-01-100000.md").write_text('---\ntitle: "New"\n---\n# x', encoding="utf-8")
    events = capture(backend.cmd_history, str(out), db)
    items = [e for e in events if e["event"] == "history"][0]["items"]
    assert [it["title"] for it in items] == ["New", "Old"]  # stamp DESC, unchanged
