import io
import wave

import numpy as np
import pytest

from aether.live import audio
from aether.live.vad import Endpointer, VadEvent


def tone(ms, amp=0.3, rate=24000):
    n = int(rate * ms / 1000)
    return (np.sin(np.arange(n) * 0.2) * amp * 32767).astype("<i2").tobytes()


def quiet(ms, rate=24000):
    return b"\x00\x00" * int(rate * ms / 1000)


def feed_chunks(ep, pcm, chunk_ms=20):
    step = int(24000 * chunk_ms / 1000) * 2
    out = []
    for i in range(0, len(pcm), step):
        out += ep.feed(pcm[i:i + step])
    return out


def ms_of(pcm):
    return len(pcm) / 2 / 24000 * 1000


def test_utterance_start_and_end():
    ep = Endpointer()
    ev = feed_chunks(ep, quiet(400) + tone(600) + quiet(900))
    assert [e.kind for e in ev] == ["speech_start", "speech_end"]
    dur_ms = ms_of(ev[1].audio)
    assert 800 <= dur_ms <= 1700          # preroll + speech + trailing quiet


def test_utterance_holds_preroll_speech_and_quiet_gap():
    ev = feed_chunks(Endpointer(), quiet(1000) + tone(600) + quiet(900))
    assert ev[1].audio == quiet(300) + tone(600) + quiet(700)
    assert ev[0] == VadEvent("speech_start")


def test_speech_start_waits_for_min_speech():
    ep = Endpointer()
    assert ep.feed(tone(180)) == []
    assert [e.kind for e in ep.feed(tone(20))] == ["speech_start"]


def test_short_blip_is_ignored():
    assert feed_chunks(Endpointer(), quiet(300) + tone(80) + quiet(900)) == []


def test_spaced_blips_do_not_add_up_to_speech():
    assert feed_chunks(Endpointer(), (tone(40) + quiet(400)) * 10) == []


def test_silence_never_starts_speech():
    assert feed_chunks(Endpointer(), quiet(5000)) == []


def test_below_threshold_is_not_speech():
    assert feed_chunks(Endpointer(), tone(1000, amp=0.01)) == []


def test_gap_shorter_than_end_of_speech_keeps_one_utterance():
    ev = feed_chunks(Endpointer(), tone(400) + quiet(300) + tone(400) + quiet(900))
    assert [e.kind for e in ev] == ["speech_start", "speech_end"]


def test_two_utterances():
    ev = feed_chunks(Endpointer(), (tone(400) + quiet(900)) * 2)
    assert [e.kind for e in ev] == ["speech_start", "speech_end"] * 2


def test_max_utterance_forces_end():
    ev = feed_chunks(Endpointer(max_utterance_ms=1000), tone(3000))
    assert ev[1].kind == "speech_end"
    assert ms_of(ev[1].audio) == 1000


def test_chunk_size_does_not_change_the_result():
    pcm = quiet(400) + tone(600) + quiet(900)
    whole = Endpointer().feed(pcm)
    ep = Endpointer()
    odd = []
    for i in range(0, len(pcm), 333):       # splits frames and samples
        odd += ep.feed(pcm[i:i + 333])
    assert whole == odd
    assert [e.kind for e in odd] == ["speech_start", "speech_end"]


def test_reset_drops_the_utterance_in_progress():
    ep = Endpointer()
    feed_chunks(ep, tone(400))
    ep.reset()
    assert feed_chunks(ep, quiet(900)) == []
    ev = feed_chunks(ep, tone(400) + quiet(900))
    assert ms_of(ev[1].audio) == 300 + 400 + 700     # preroll is only post-reset audio


def test_rms():
    assert audio.rms(b"") == 0.0
    assert audio.rms(quiet(20)) == 0.0
    full = np.full(480, -32768, dtype="<i2").tobytes()
    assert audio.rms(full) == pytest.approx(1.0)
    assert audio.rms(tone(200)) == pytest.approx(0.3 / 2 ** 0.5, rel=0.01)


def test_wav_roundtrip_and_resample():
    wav = audio.pcm_to_wav(tone(500, rate=16000), 16000)
    pcm = audio.wav_to_pcm24k(wav)
    assert abs(len(pcm) / 2 - 12000) <= 4


def test_wav_at_24k_is_unchanged():
    assert audio.wav_to_pcm24k(audio.pcm_to_wav(tone(100), 24000)) == tone(100)


def test_stereo_wav_is_mixed_to_mono():
    frames = np.tile(np.array([1000, 3000], dtype="<i2"), 240).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(frames)
    pcm = np.frombuffer(audio.wav_to_pcm24k(buf.getvalue()), dtype="<i2")
    assert pcm.tolist() == [2000] * 240


def test_non_16_bit_wav_is_rejected():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(1)
        wf.setframerate(24000)
        wf.writeframes(b"\x80" * 100)
    with pytest.raises(ValueError):
        audio.wav_to_pcm24k(buf.getvalue())


def test_clause_splitter():
    s = audio.ClauseSplitter()
    assert s.feed("Hello there. How are") == ["Hello there."]
    assert s.feed(" you? Fine") == ["How are you?"]
    assert s.flush() == "Fine"
    assert s.flush() is None


def test_clause_splitter_commas_only_split_long_clauses():
    s = audio.ClauseSplitter()
    assert s.feed("Sure, it costs 3.5 dollars") == []
    assert s.flush() == "Sure, it costs 3.5 dollars"
    long = "I looked through every message in your inbox from the past week,"
    assert len(long) > 60
    assert s.feed(long + " and found two") == [long]
    assert s.flush() == "and found two"
