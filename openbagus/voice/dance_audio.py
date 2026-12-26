"""RAM-only upbeat Indonesian dance backsound synthesizer & optional local track mixer.

Strictly zero persistent audio files written to disk (respects PrivacyGuard).
Synthesizes an original 126 BPM funkot/dangdut groove synchronized to the
Blender-baked ``prabowo_okegas`` and ``jokowi_joget`` dance loops, layered cleanly
in memory with Bagusmax's own expressive chanted vocals.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 22050
BPM = 126.0
BEAT_SEC = 60.0 / BPM

TRACK_CONFIGS: dict[str, dict[str, Any]] = {
    "prabowo_okegas": {
        "chant": "Oke gas! Oke gas! Tambah dua, torang gas! Ayo goyang gemoy bareng Bagusmax! Oke bos, oke gas, torang gas!",
        "chords_hz": [
            (261.63, 329.63, 392.00),  # C major
            (196.00, 246.94, 293.66),  # G major
            (220.00, 261.63, 329.63),  # A minor
            (174.61, 220.00, 261.63),  # F major
        ],
        "bass_hz": [130.81, 98.00, 110.00, 87.31],
        "melody": [523.25, 659.25, 783.99, 659.25, 587.33, 493.88, 523.25, 587.33],
        "custom_names": ("oke_gas", "okegas", "prabowo"),
    },
    "jokowi_joget": {
        "chant": "Hidup Jokowi! Ayo semangat goyang bareng Bagusmax! Maju terus, mantap jiwa!",
        "chords_hz": [
            (196.00, 246.94, 293.66),  # G major
            (146.83, 185.00, 220.00),  # D major
            (164.81, 196.00, 246.94),  # E minor
            (261.63, 329.63, 392.00),  # C major
        ],
        "bass_hz": [98.00, 73.42, 82.41, 130.81],
        "melody": [392.00, 493.88, 587.33, 587.33, 659.25, 587.33, 493.88, 523.25],
        "custom_names": ("hidup_jokowi", "jokowi"),
    },
    "dance": {
        "chant": "Asyik! Ayo goyang bareng Bagusmax!",
        "chords_hz": [
            (261.63, 329.63, 392.00),
            (174.61, 220.00, 261.63),
            (196.00, 246.94, 293.66),
            (261.63, 329.63, 392.00),
        ],
        "bass_hz": [130.81, 87.31, 98.00, 130.81],
        "melody": [523.25, 587.33, 659.25, 783.99, 659.25, 587.33, 523.25, 392.00],
        "custom_names": ("dance",),
    },
}


def _add_at(buf: np.ndarray, start_idx: int, sig: np.ndarray, gain: float = 1.0) -> None:
    if start_idx >= len(buf) or len(sig) == 0:
        return
    end_idx = min(len(buf), start_idx + len(sig))
    n = end_idx - start_idx
    buf[start_idx:end_idx] += sig[:n] * gain


def _synth_kick(sr: int) -> np.ndarray:
    n = int(sr * 0.22)
    t = np.arange(n, dtype=np.float32) / sr
    freq = 44.0 + 115.0 * np.exp(-t * 28.0)
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    env = np.exp(-t * 14.0)
    return (np.sin(phase) * env).astype(np.float32)


def _synth_gendang_dut(sr: int) -> np.ndarray:
    """Classic Indonesian dangdut low 'dut' pitched tom."""
    n = int(sr * 0.20)
    t = np.arange(n, dtype=np.float32) / sr
    freq = 92.0 + 68.0 * np.exp(-t * 20.0)
    phase = 2.0 * np.pi * np.cumsum(freq) / sr
    env = np.exp(-t * 12.0)
    return (np.sin(phase) * env * 0.85).astype(np.float32)


def _synth_gendang_tak(sr: int) -> np.ndarray:
    """Crisp syncopated dangdut 'tak' slap."""
    n = int(sr * 0.11)
    t = np.arange(n, dtype=np.float32) / sr
    rng = np.random.default_rng(42)
    noise = rng.uniform(-1.0, 1.0, n).astype(np.float32)
    tone = np.sin(2.0 * np.pi * 420.0 * t)
    env = np.exp(-t * 42.0)
    return ((noise * 0.55 + tone * 0.45) * env).astype(np.float32)


def _synth_hat(sr: int) -> np.ndarray:
    n = int(sr * 0.06)
    t = np.arange(n, dtype=np.float32) / sr
    rng = np.random.default_rng(123)
    noise = rng.uniform(-1.0, 1.0, n).astype(np.float32)
    # Simple high-pass difference
    hp = np.diff(noise, prepend=0.0)
    return (hp * np.exp(-t * 70.0)).astype(np.float32)


def _synth_bass(freq_hz: float, dur_s: float, sr: int) -> np.ndarray:
    n = int(sr * dur_s)
    t = np.arange(n, dtype=np.float32) / sr
    sig = 0.65 * np.sin(2.0 * np.pi * freq_hz * t) + 0.35 * np.sin(4.0 * np.pi * freq_hz * t)
    env = np.minimum(1.0, t / 0.012) * np.exp(-t * 5.2)
    return (sig * env).astype(np.float32)


def _synth_lead_note(freq_hz: float, dur_s: float, sr: int) -> np.ndarray:
    n = int(sr * dur_s)
    t = np.arange(n, dtype=np.float32) / sr
    # Warm bright funkot brass/synth tone
    sig = (
        0.55 * np.sin(2.0 * np.pi * freq_hz * t)
        + 0.25 * np.sin(4.0 * np.pi * freq_hz * t)
        + 0.15 * np.sin(6.0 * np.pi * freq_hz * t)
    )
    attack = np.minimum(1.0, t / 0.015)
    release = np.exp(-t * 4.5)
    return (sig * attack * release).astype(np.float32)


def _resample_linear(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or len(audio) == 0:
        return audio.astype(np.float32, copy=False)
    ratio = float(dst_sr) / float(src_sr)
    out_len = max(1, int(round(len(audio) * ratio)))
    xs = np.linspace(0.0, len(audio) - 1, out_len, dtype=np.float64)
    return np.interp(xs, np.arange(len(audio), dtype=np.float64), audio.astype(np.float64)).astype(np.float32)


def _try_load_user_custom_track(custom_names: tuple[str, ...], target_sr: int) -> np.ndarray | None:
    """Optionally decode user-placed local audio file strictly in RAM via PyAV."""
    sounds_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OpenBagus" / "sounds"
    if not sounds_dir.is_dir():
        return None
    for base in custom_names:
        for ext in (".wav", ".mp3", ".ogg", ".m4a"):
            fp = sounds_dir / f"{base}{ext}"
            if fp.is_file():
                try:
                    import av
                    chunks: list[np.ndarray] = []
                    src_sr = target_sr
                    with av.open(str(fp)) as container:
                        stream = next((s for s in container.streams if s.type == "audio"), None)
                        if stream is None:
                            continue
                        src_sr = int(stream.rate or target_sr)
                        for frame in container.decode(audio=0):
                            arr = frame.to_ndarray()
                            if arr.ndim == 2:
                                arr = arr.mean(axis=0)
                            if arr.dtype == np.int16:
                                arr = arr.astype(np.float32) / 32768.0
                            else:
                                arr = arr.astype(np.float32)
                            chunks.append(arr)
                    if chunks:
                        audio = np.concatenate(chunks)
                        return _resample_linear(audio, src_sr, target_sr)
                except Exception as exc:
                    logger.warning("Failed decoding custom user sound %s: %s", fp, exc)
    return None


class DanceAudioSynthesizer:
    """Generates and streams upbeat RAM-only dance backsound + chanted vocals."""

    @staticmethod
    def synthesize_track(
        track_name: str,
        duration_s: float = 11.4,
        sample_rate: int = SAMPLE_RATE,
        tts_engine: Any = None,
        include_vocals: bool = True,
    ) -> np.ndarray:
        """Synthesize complete float32 mono waveform strictly in RAM (zero disk writes)."""
        key = track_name if track_name in TRACK_CONFIGS else "prabowo_okegas"
        cfg = TRACK_CONFIGS[key]

        # Check optional user custom local track first
        custom = _try_load_user_custom_track(cfg["custom_names"], sample_rate)
        if custom is not None and len(custom) > 0:
            max_len = int(sample_rate * max(duration_s, 3.0))
            out = custom[:max_len].copy()
            peak = float(np.max(np.abs(out)))
            if peak > 1e-4:
                out = out / peak * 0.85
            return np.ascontiguousarray(out, dtype=np.float32)

        n_samples = int(sample_rate * max(2.0, float(duration_s)))
        mix = np.zeros(n_samples, dtype=np.float32)

        kick = _synth_kick(sample_rate)
        dut = _synth_gendang_dut(sample_rate)
        tak = _synth_gendang_tak(sample_rate)
        hat = _synth_hat(sample_rate)

        chords = cfg["chords_hz"]
        basses = cfg["bass_hz"]
        melody = cfg["melody"]

        total_beats = int(duration_s / BEAT_SEC) + 1
        for beat in range(total_beats):
            b_idx = int(beat * BEAT_SEC * sample_rate)
            half_idx = int((beat + 0.5) * BEAT_SEC * sample_rate)
            q3_idx = int((beat + 0.75) * BEAT_SEC * sample_rate)
            bar_pos = beat % 4
            chord_idx = (beat // 4) % len(chords)

            # Punchy 4-on-the-floor kick
            _add_at(mix, b_idx, kick, 0.55)
            # Crisp off-beat hi-hat
            _add_at(mix, half_idx, hat, 0.24)
            # Syncopated dangdut koplo gendang pattern (dut-tak-dut-dut-tak)
            if bar_pos in (0, 2):
                _add_at(mix, b_idx, dut, 0.28)
                _add_at(mix, q3_idx, tak, 0.30)
            else:
                _add_at(mix, b_idx, tak, 0.32)
                _add_at(mix, half_idx, dut, 0.26)

            # Bouncy octave bassline
            bf = basses[chord_idx]
            _add_at(mix, b_idx, _synth_bass(bf, BEAT_SEC * 0.45, sample_rate), 0.34)
            _add_at(mix, half_idx, _synth_bass(bf * 2.0, BEAT_SEC * 0.40, sample_rate), 0.22)

            # Chord stabs on off-beats
            chord = chords[chord_idx]
            for f_c in chord:
                _add_at(mix, half_idx, _synth_lead_note(f_c, BEAT_SEC * 0.28, sample_rate), 0.08)

            # Bright lead melody hook
            mf = melody[beat % len(melody)]
            _add_at(mix, b_idx, _synth_lead_note(mf, BEAT_SEC * 0.42, sample_rate), 0.16)
            if beat % 2 == 1:
                mf2 = melody[(beat + 2) % len(melody)]
                _add_at(mix, half_idx, _synth_lead_note(mf2, BEAT_SEC * 0.30, sample_rate), 0.12)

        # Layer expressive chanted vocals in RAM with automatic beat ducking
        skip_tts = "unittest" in sys.modules and tts_engine is None
        if include_vocals and not skip_tts:
            try:
                engine = tts_engine
                if engine is None:
                    from openbagus.voice.tts_engine import LocalTTSEngine
                    engine = LocalTTSEngine()
                chant_text = cfg["chant"]
                vox_parts: list[np.ndarray] = []
                for chunk, _ in engine.synthesize_stream(chant_text, emotion="CHEER"):
                    if chunk is not None and len(chunk) > 0:
                        vox_parts.append(np.asarray(chunk, dtype=np.float32))
                if vox_parts:
                    vox = np.concatenate(vox_parts)
                    vox = _resample_linear(vox, int(getattr(engine, "sample_rate", sample_rate)), sample_rate)
                    v_peak = float(np.max(np.abs(vox)))
                    if v_peak > 1e-4:
                        vox = vox / v_peak * 0.88
                    # Duck beat smoothly while vocal chant plays
                    start_v = int(sample_rate * 0.35)
                    end_v = min(n_samples, start_v + len(vox))
                    duck = np.ones(n_samples, dtype=np.float32) * 0.72
                    duck[start_v:end_v] = 0.38
                    mix *= duck
                    _add_at(mix, start_v, vox, 0.92)
            except Exception as exc:
                logger.warning("Dance vocal chant skipped (playing instrumental groove): %s", exc)

        # Gentle fade-in / fade-out + soft limiting (tanh)
        fade_in = min(int(sample_rate * 0.08), n_samples // 10)
        fade_out = min(int(sample_rate * 0.45), n_samples // 6)
        if fade_in > 0:
            mix[:fade_in] *= np.linspace(0.0, 1.0, fade_in, dtype=np.float32)
        if fade_out > 0:
            mix[-fade_out:] *= np.linspace(1.0, 0.0, fade_out, dtype=np.float32)

        mix = np.tanh(mix * 1.15).astype(np.float32)
        return np.ascontiguousarray(mix, dtype=np.float32)

    @classmethod
    def play_dance_audio(
        cls,
        track_name: str,
        playback_manager: Any,
        stop_event: threading.Event | None = None,
        tts_engine: Any = None,
        duration_s: float = 11.4,
        on_level: Callable[[float], None] | None = None,
        on_finish: Callable[[], None] | None = None,
    ) -> int:
        """Stream RAM-synthesized dance track through ``AudioPlaybackManager`` with barge-in abort."""
        gen_id = playback_manager.new_turn() if hasattr(playback_manager, "new_turn") else 1
        audio = cls.synthesize_track(track_name, duration_s=duration_s, tts_engine=tts_engine)
        chunk_len = int(SAMPLE_RATE * 0.40)

        for offset in range(0, len(audio), chunk_len):
            if stop_event is not None and stop_event.is_set():
                break
            if hasattr(playback_manager, "current_generation_id") and playback_manager.current_generation_id != gen_id:
                break
            chunk = audio[offset : offset + chunk_len]
            playback_manager.enqueue(chunk, samplerate=SAMPLE_RATE, generation_id=gen_id)
            if on_level is not None:
                rms = float(np.sqrt(np.mean(np.square(chunk))))
                try:
                    on_level(min(1.0, rms * 2.8))
                except Exception:
                    pass

        if on_finish is not None:
            def _wait_done() -> None:
                while getattr(playback_manager, "is_playing", False):
                    if stop_event is not None and stop_event.is_set():
                        break
                    if hasattr(playback_manager, "current_generation_id") and playback_manager.current_generation_id != gen_id:
                        break
                    time.sleep(0.05)
                try:
                    on_finish()
                except Exception:
                    pass

            threading.Thread(target=_wait_done, daemon=True, name="DanceAudioWait").start()
        return gen_id
