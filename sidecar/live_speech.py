"""Speech to text and back for Live's pipeline brain, with the engines from ``voice:``."""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import wave
from pathlib import Path

from aether.core.config import Config
from aether.live.audio import SAMPLE_RATE, wav_to_pcm24k
from aether.voice.stt import STT
from aether.voice.stt_local import LocalSTT
from aether.voice.tts import TTS
from aether.voice.tts_local import LocalTTS

SAY_SECONDS = 60.0     # for one clause


class Speech:
    """Both directions block, and are called from several threads."""

    def __init__(self, cfg: Config) -> None:
        self._stt = STT(engine=cfg.stt, model=cfg.stt_model, openai_api_key=cfg.openai_api_key,
                        groq_api_key=cfg.groq_api_key)
        self._tts = TTS(engine=cfg.tts, voice=cfg.tts_voice, model=cfg.tts_model,
                        groq_api_key=cfg.groq_api_key)
        # Models that run in this process take one call at a time.
        self._hearing = threading.Lock()
        self._speaking = threading.Lock()

    @staticmethod
    def check(cfg: Config) -> None:
        """Say what is missing now, rather than fail at every sentence."""
        keys = {"groq": ("GROQ_API_KEY", cfg.groq_api_key),
                "openai": ("OPENAI_API_KEY", cfg.openai_api_key)}
        for role, engine in (("stt", cfg.stt), ("tts", cfg.tts)):
            env, key = keys.get(engine, ("", "none needed"))
            if not key:
                raise ValueError(f"voice.{role} is {engine}, which needs {env} in .env.")
        if cfg.stt == "local" and not LocalSTT().available():
            raise ValueError("Local speech to text is not installed "
                             "(pip install mlx-whisper or pywhispercpp).")
        if cfg.tts == "kokoro" and not LocalTTS().available():
            raise ValueError("Kokoro speech is not installed (pip install kokoro; needs espeak-ng).")

    def transcribe(self, wav: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="aether-live-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav)
            if self._stt.engine != "local":
                return self._stt.transcribe_file(path)
            with self._hearing:
                return self._stt.transcribe_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def synthesize(self, text: str) -> bytes:
        """PCM16 at 24 kHz."""
        engine = self._tts.engine
        if engine == "none" or not text.strip():
            return b""
        if engine == "macos":
            wav = _say(text)
        elif engine == "kokoro":
            with self._speaking:
                wav = self._tts.synthesize_bytes(text)
        else:
            wav = self._tts.synthesize_bytes(text)
        if not wav:
            return b""
        try:
            return wav_to_pcm24k(wav)
        except (ValueError, EOFError, wave.Error) as exc:
            raise RuntimeError(f"The audio from voice.tts {engine} is not 16-bit WAV: {exc}") from exc


def _say(text: str) -> bytes:
    """A WAV by the Mac's own voice."""
    # Text that starts with a dash would be taken for an option.
    text = f" {text}" if text.startswith("-") else text
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="aether-live-")
    os.close(fd)
    try:
        subprocess.run(["say", "-o", path, f"--data-format=LEI16@{SAMPLE_RATE}", text],  # noqa: S603, S607
                       check=True, capture_output=True, timeout=SAY_SECONDS)
        return Path(path).read_bytes()
    except FileNotFoundError as exc:
        raise RuntimeError("voice.tts macos needs the `say` command, which only macOS has.") from exc
    except subprocess.CalledProcessError as exc:
        said = exc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"The `say` command failed: {said or exc.returncode}") from exc
    finally:
        Path(path).unlink(missing_ok=True)
