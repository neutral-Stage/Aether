"""Live mode's choice of brain, where the user's data goes with it, and consent to that."""
from __future__ import annotations

import json
import struct
import subprocess
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from aether.core import config as config_mod
from aether.core.config import Config, validate_config
from aether.live.approval import voice_ok
from aether.live.audio import pcm_to_wav
from aether.live.brain import Destination
from sidecar import live_api, live_frames, live_speech, talk_api

KEYS = ("OPENAI_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "ZAI_API_KEY")


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path) -> None:
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))


def config(*, brain: str = "auto", stt: str = "local", tts: str = "macos", **keys: str) -> Config:
    return Config(raw={"live": {"brain": brain}, "voice": {"stt": stt, "tts": tts},
                       "router": {"config_path": "configs/router.yaml"}},
                  openai_api_key=keys.get("OPENAI_API_KEY"), api_keys=dict(keys))


def went(dests: list[Destination]) -> dict[str, tuple]:
    return {d.name: d.gets for d in dests}


# ---- the brain -----------------------------------------------------------------------------

@pytest.mark.parametrize("brain, env, expected", [
    ("auto", {"OPENAI_API_KEY": "k"}, "realtime"), ("auto", {}, "pipeline"),
    ("auto", {"OPENAI_API_KEY": "  "}, "pipeline"),
    ("pipeline", {"OPENAI_API_KEY": "k"}, "pipeline"),
    ("realtime", {"OPENAI_API_KEY": "k"}, "realtime")])
def test_select_brain(brain, env, expected) -> None:
    assert live_api.select_brain(config(brain=brain), env) == expected


@pytest.mark.parametrize("cfg, env, says", [
    (config(brain="realtime"), {}, "OPENAI_API_KEY"),
    (config(brain="hal"), {"OPENAI_API_KEY": "k"}, "hal"),
    (config(stt="none"), {}, "voice.stt is none")])
def test_select_brain_says_why_it_cannot(cfg, env, says) -> None:
    with pytest.raises(ValueError, match=says):
        live_api.select_brain(cfg, env)


def test_stt_none_is_fine_for_realtime() -> None:
    assert live_api.select_brain(config(stt="none"), {"OPENAI_API_KEY": "k"}) == "realtime"


# ---- destinations ----------------------------------------------------------------------------

@pytest.mark.parametrize("tts", ["macos", "kokoro", "none"])
def test_all_local_config_stays_on_this_mac(monkeypatch, tts) -> None:
    # Even with a cloud key, which the router would fail over to.
    monkeypatch.setenv("AETHER_CLOUD_FRONTIER_PROVIDER", "ollama_local")
    cfg = config(tts=tts, ANTHROPIC_API_KEY="k", GROQ_API_KEY="k")
    dests = live_api.destinations(cfg, "pipeline")
    assert dests == [Destination("this Mac", ("voice", "screen", "text"), True)]
    assert live_api.summary(dests) == "Stays on this Mac"
    client, backends = live_api._model_client(cfg)
    assert backends == [client] and live_api._is_local(client)


def test_pipeline_lists_every_service_that_may_get_something() -> None:
    cfg = config(stt="groq", tts="groq", ZAI_API_KEY="k", ANTHROPIC_API_KEY="k", GROQ_API_KEY="k")
    dests = live_api.destinations(cfg, "pipeline")
    # The model's failovers count too, and Groq's model cannot see images.
    assert went(dests) == {"Groq": ("voice", "text"), "Z.ai": ("screen", "text"),
                           "Anthropic": ("screen", "text")}
    assert not any(d.local for d in dests)
    assert live_api.summary(dests) == "Mic and screen → Groq, Z.ai, Anthropic"


def test_mixed_config_names_only_what_leaves() -> None:
    dests = live_api.destinations(config(ZAI_API_KEY="k"), "pipeline")
    assert went(dests) == {"this Mac": ("voice", "text"), "Z.ai": ("screen", "text")}
    assert [d.local for d in dests] == [True, False]
    assert live_api.summary(dests) == "Mic and screen → Z.ai"


def test_local_provider_moved_to_another_machine_is_not_this_mac(monkeypatch) -> None:
    class Elsewhere:
        model = "qwen"
        _base_url = "http://192.168.1.5:11434/v1"
    monkeypatch.setattr(talk_api, "_client", lambda _cfg: Elsewhere())
    assert went(live_api.destinations(config(), "pipeline"))["192.168.1.5"] == ("screen", "text")


def test_realtime_sends_everything_to_openai() -> None:
    assert live_api.destinations(config(), "realtime") == [
        Destination("OpenAI", ("voice", "screen", "text"), False)]


def test_no_model_is_said() -> None:
    with pytest.raises(RuntimeError, match="not configured"):
        live_api.destinations(config(), "pipeline")


# ---- consent -----------------------------------------------------------------------------------

def test_consent_key_is_order_independent() -> None:
    a, b = Destination("Groq", ("voice", "text"), False), Destination("Z.ai", ("text",), False)
    swapped = Destination("Groq", ("text", "voice"), False)
    assert live_api.consent_key([a, b]) == live_api.consent_key([b, swapped])
    assert live_api.consent_key([a]) != live_api.consent_key([a, b])
    assert live_api.consent_key([b]) != live_api.consent_key(
        [Destination("Z.ai", ("screen", "text"), False)])


def test_consent_is_kept_per_destination_set(tmp_path) -> None:
    a, b = [Destination("Groq", ("voice",), False)], [Destination("Z.ai", ("text",), False)]
    assert not live_api.consented(a)
    live_api._set_consent(a, True)
    assert live_api.consented(a) and not live_api.consented(b)
    live_api._set_consent(b, True)
    live_api._set_consent(a, False)
    assert not live_api.consented(a) and live_api.consented(b)
    assert json.loads((tmp_path / "live_consent.json").read_text())["accepted"] == ["Z.ai:text"]


@pytest.mark.parametrize("content", ["", "{", "[]", "3", '{"accepted": 5}', '{"accepted": [[1]]}'])
def test_broken_consent_file_means_no_consent(tmp_path, content) -> None:
    dests = [Destination("Groq", ("voice",), False)]
    (tmp_path / "live_consent.json").write_text(content)
    assert not live_api.consented(dests)
    live_api._set_consent(dests, True)
    assert live_api.consented(dests)


# ---- config --------------------------------------------------------------------------------------

def test_default_config_is_valid_and_has_the_live_block() -> None:
    import yaml

    raw = yaml.safe_load((config_mod.ROOT / "config.yaml").read_text())
    assert validate_config(raw, strict=True) == []
    assert raw["live"] == {
        "enabled": True, "brain": "auto", "idle_end_seconds": 120, "end_of_speech_ms": 700,
        "wake_starts_live": True, "screen": "on_turn", "voice_approval": "most",
        "voice_answer_seconds": 30}
    # What a config without the block means, too.
    assert live_api.live_settings(Config(raw={})) == raw["live"]
    assert voice_ok({"impact": "destructive"}, raw["live"]["voice_approval"])


@pytest.mark.parametrize("key, value", [
    ("brain", "hal"), ("screen", "always"), ("voice_approval", "all"),
    ("idle_end_seconds", -1), ("end_of_speech_ms", 0),
    ("voice_answer_seconds", 4)])
def test_schema_refuses_bad_live_values(key, value) -> None:
    with pytest.raises(ValueError, match=key):
        validate_config({"live": {key: value}}, strict=True)


# ---- the pipeline brain's speech -------------------------------------------------------------------

@pytest.mark.parametrize("cfg, says", [
    (config(stt="groq"), "voice.stt is groq.*GROQ_API_KEY"),
    (config(stt="openai"), "voice.stt is openai.*OPENAI_API_KEY"),
    (config(stt="openai", tts="groq", OPENAI_API_KEY="k"), "voice.tts is groq"),
    (config(stt="local"), "Local speech to text is not installed"),
    (config(stt="groq", tts="kokoro", GROQ_API_KEY="k"), "Kokoro")])
def test_missing_speech_parts_are_said_up_front(monkeypatch, cfg, says) -> None:
    for engine in (live_speech.LocalSTT, live_speech.LocalTTS):
        monkeypatch.setattr(engine, "available", lambda self: False)
    with pytest.raises(ValueError, match=says):
        live_api._make_brain(cfg, "pipeline", [])


def test_pipeline_brain_is_built_from_the_config(monkeypatch) -> None:
    cfg = config(stt="groq", tts="none", GROQ_API_KEY="k", ZAI_API_KEY="k")
    cfg.raw["live"]["end_of_speech_ms"] = 900
    cfg.raw["voice"]["vad_energy_threshold"] = 0.05
    dests = live_api.destinations(cfg, "pipeline")
    brain = live_api._make_brain(cfg, "pipeline", dests)
    assert (brain.name, brain.model, brain.destinations) == ("pipeline", "glm-5.3-flash", dests)
    assert (brain._endpointer.end_of_speech_ms, brain._endpointer.threshold) == (900, 0.05)
    assert brain._synthesize("hello") == b""


def test_realtime_brain_is_built_from_the_config(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    cfg = config()
    cfg.raw["voice"] |= {"realtime_model": "a-model", "realtime_speaker": "a-voice"}
    brain = live_api._make_brain(cfg, "realtime", [])
    assert (brain.name, brain.model) == ("realtime", "a-model")
    assert brain._session.config.voice == "a-voice" and brain._session.config.live


def test_transcribe_leaves_no_file_and_runs_a_local_model_one_at_a_time(monkeypatch) -> None:
    speech = live_speech.Speech(config())
    paths, running, most = [], [], []

    def transcribe_file(path) -> str:
        running.append(path)
        most.append(len(running))
        paths.append((path, Path(path).read_bytes()))
        time.sleep(0.02)
        running.remove(path)
        if len(paths) == 3:
            raise RuntimeError("model broke")
        return "hi"
    monkeypatch.setattr(speech._stt, "transcribe_file", transcribe_file)
    threads = [threading.Thread(target=speech.transcribe, args=(b"RIFF",)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with pytest.raises(RuntimeError, match="model broke"):
        speech.transcribe(b"RIFF")
    assert most == [1, 1, 1] and [data for _, data in paths] == [b"RIFF"] * 3
    assert not any(Path(path).exists() for path, _ in paths)


def float_wav() -> bytes:
    data = np.zeros(10, dtype="<f4").tobytes()
    head = struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16,
                       3, 1, 24000, 96000, 4, 32, b"data", len(data))
    return head + data


def test_synthesize_converts_what_the_backend_returns(monkeypatch) -> None:
    speech = live_speech.Speech(config(tts="groq", GROQ_API_KEY="k"))
    tone = np.full(4800, 1000, dtype="<i2").tobytes()
    wav = pcm_to_wav(tone, 48_000)
    # Some services stream a WAV and never fill in its length.
    endless = wav[:4] + b"\xff\xff\xff\xff" + wav[8:40] + b"\xff\xff\xff\xff" + wav[44:]
    for audio, pcm in ((wav, tone[:4800]), (endless, tone[:4800]), (b"", b"")):
        monkeypatch.setattr(speech._tts, "synthesize_bytes", lambda _text, audio=audio: audio)
        assert speech.synthesize("hello") == pcm
    assert speech.synthesize("  ") == b""
    for audio in (float_wav(), b"ID3 an mp3"):
        monkeypatch.setattr(speech._tts, "synthesize_bytes", lambda _text, audio=audio: audio)
        with pytest.raises(RuntimeError, match="voice.tts groq is not 16-bit WAV"):
            speech.synthesize("hello")


def test_macos_voice_uses_say(monkeypatch) -> None:
    speech = live_speech.Speech(config(tts="macos"))
    commands = []

    def say(command, **_kwargs) -> None:
        commands.append(command)
        Path(command[2]).write_bytes(pcm_to_wav(b"\x01\x00" * 100, 24_000))
    monkeypatch.setattr(live_speech.subprocess, "run", say)
    assert speech.synthesize("-5 degrees") == b"\x01\x00" * 100
    [command] = commands
    assert command[:2] == ["say", "-o"] and command[2].endswith(".wav")
    assert command[3:] == ["--data-format=LEI16@24000", " -5 degrees"]     # not an option
    assert not Path(command[2]).exists()


@pytest.mark.parametrize("error, says", [
    (FileNotFoundError("say"), "only macOS has"),
    (subprocess.CalledProcessError(1, "say", stderr=b"no voice"), "no voice")])
def test_macos_voice_says_what_went_wrong(monkeypatch, error, says) -> None:
    def broken(*_args, **_kwargs) -> None:
        raise error
    monkeypatch.setattr(live_speech.subprocess, "run", broken)
    with pytest.raises(RuntimeError, match=says):
        live_speech.Speech(config(tts="macos")).synthesize("hello")


# ---- screenshots ------------------------------------------------------------------------------------

def test_frames_are_bounded_and_do_not_pile_up(monkeypatch, tmp_path) -> None:
    edges, shots = [], []

    def capture() -> str:
        path = tmp_path / f"full-{len(shots)}.png"
        Image.new("L", (8, 8)).save(path)
        shots.append(path)
        return str(path)

    def resized(path, edge) -> str:
        edges.append(edge)
        small = Path(path.replace("full", "small"))
        small.write_bytes(Path(path).read_bytes())
        return str(small)
    monkeypatch.setattr(live_frames.screen, "try_capture_to_file", capture)
    monkeypatch.setattr(live_frames.screen, "resized_copy", resized)
    frames = live_frames.Frames()
    taken = [frames.capture() for _ in range(5)]
    assert edges == [1568] * 5
    assert sorted(str(p) for p in tmp_path.glob("*.png")) == taken[-3:]
    frames.close()
    assert frames.capture() is None and not list(tmp_path.glob("*.png"))
    monkeypatch.setattr(live_frames.screen, "try_capture_to_file", lambda: None)
    assert live_frames.Frames().capture() is None
