"""Low-latency audio playback manager with persistent OutputStream and instant barge-in abort."""

from __future__ import annotations

from collections import deque
import atexit
import logging
import sys
import threading
import time
from typing import Any, Callable
import weakref
import numpy as np

from openbagus.voice.audio_devices import AudioDeviceManager

logger = logging.getLogger(__name__)

try:
    import sounddevice as sd
except ImportError:
    sd = None

_ACTIVE_PLAYBACK_MANAGERS: weakref.WeakSet[AudioPlaybackManager] = weakref.WeakSet()


def _shutdown_all_playback_managers() -> None:
    """Close open AudioPlaybackManager streams BEFORE sounddevice atexit calls Pa_Terminate()."""
    for mgr in list(_ACTIVE_PLAYBACK_MANAGERS):
        try:
            mgr.close()
        except Exception:
            pass


atexit.register(_shutdown_all_playback_managers)


class AudioPlaybackManager:
    """Manages audio playback via a single persistent OutputStream with lock-safe barge-in abort.

    Using global ``sd.play()`` / ``sd.stop()`` across chunks and barge-in threads tears down and
    re-creates PortAudio WASAPI streams concurrently, triggering Windows heap corruption
    (0xC0000374). This manager owns one persistent callback-driven ``sd.OutputStream`` and aborts
    turns deterministically by draining in-memory sample buffers and bumping generation IDs without
    closing the active PortAudio stream until ``close()``.
    """

    def __init__(
        self,
        device_id: int | None = None,
        default_samplerate: int = 22050,  # Piper default
        volume: float = 1.0,
        on_start: Callable[[], None] | None = None,
        on_finish: Callable[[], None] | None = None,
        on_interrupted: Callable[[], None] | None = None,
        on_playback_level: Callable[[float], None] | None = None,
    ) -> None:
        self.device_id = device_id
        self.default_samplerate = default_samplerate
        self.volume = max(0.0, min(1.0, volume))
        self.on_start = on_start
        self.on_finish = on_finish
        self.on_interrupted = on_interrupted
        self.on_playback_level = on_playback_level

        # Lock hierarchy: _stream_lock -> _buffer_lock (callback acquires ONLY _buffer_lock).
        self._stream_lock = threading.RLock()
        self._buffer_lock = threading.Lock()
        self._lock = self._buffer_lock

        # Queue items: tuple[np.ndarray (frames, ch) float32, int generation_id]
        self._chunk_queue: deque[tuple[np.ndarray, int]] = deque()
        self._current_chunk: np.ndarray | None = None
        self._current_offset: int = 0
        self._current_chunk_gen: int = 0

        self._current_generation_id: int = 1
        self._is_playing: bool = False
        self._is_muted: bool = False
        self._stop_event = threading.Event()
        self._monitor_stop_event = threading.Event()
        self._monitor_wakeup = threading.Event()
        self._worker_thread: threading.Thread | None = None

        # Persistent stream state
        self._stream: Any = None
        self._current_stream: Any = None
        self._stream_device_id: int | None = None
        self._stream_samplerate: int = int(default_samplerate)
        self._stream_channels: int = 1
        self._fallback_no_device: bool = False

        # Deferred event notifications dispatched outside audio/buffer locks
        self._needs_on_start: bool = False
        self._needs_on_finish: bool = False
        self._sim_chunk_started_at: float = 0.0

        # Render-reference tracking for echo suppression / full-duplex double-talk
        self._current_render_rms: float = 0.0
        self._render_energy_timestamp: float = 0.0
        _ACTIVE_PLAYBACK_MANAGERS.add(self)

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def is_muted(self) -> bool:
        return self._is_muted

    @property
    def queue_size(self) -> int:
        with self._buffer_lock:
            return len(self._chunk_queue)

    @property
    def current_generation_id(self) -> int:
        return self._current_generation_id

    def get_current_render_energy(self) -> float:
        """Returns the RMS energy of audio actively rendering to speakers (0.0 if not rendering)."""
        if not self._is_playing or (time.time() - self._render_energy_timestamp > 0.15):
            return 0.0
        return self._current_render_rms

    def new_turn(self) -> int:
        """Starts a new generation turn, invalidating any previous turn's pending audio."""
        with self._buffer_lock:
            self._current_generation_id += 1
            self._chunk_queue.clear()
            self._current_chunk = None
            self._current_offset = 0
            self._current_chunk_gen = 0
            self._needs_on_start = False
            self._needs_on_finish = False
            self._stop_event.clear()
            self._monitor_stop_event.clear()
            return self._current_generation_id

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(1.0, volume))

    def set_muted(self, muted: bool) -> None:
        self._is_muted = muted
        if muted:
            self.stop_playback(interrupted=False)

    def enqueue(
        self,
        audio: np.ndarray,
        samplerate: int | None = None,
        generation_id: int | None = None,
    ) -> None:
        """Enqueues audio data for sequential callback playback with generation validation."""
        if audio is None or len(audio) == 0:
            return

        with self._buffer_lock:
            target_gen = generation_id if generation_id is not None else self._current_generation_id
            if target_gen != self._current_generation_id:
                logger.debug(
                    "Discarding stale audio chunk (chunk gen %d != current gen %d)",
                    target_gen,
                    self._current_generation_id,
                )
                return
            if self._is_muted:
                return
            self._stop_event.clear()
            self._monitor_stop_event.clear()

        sr = int(samplerate or self.default_samplerate)
        if audio.dtype == np.int16:
            audio_f = (audio.astype(np.float32) / 32768.0) * self.volume
        else:
            audio_f = audio.astype(np.float32) * self.volume

        stream_sr, stream_ch = self._ensure_stream_open(preferred_sr=sr)
        prepared = self._prepare_chunk_for_stream(audio_f, sr, stream_sr, stream_ch)
        if len(prepared) == 0:
            return

        with self._buffer_lock:
            if target_gen != self._current_generation_id or self._is_muted or self._stop_event.is_set():
                logger.debug(
                    "Discarding stale/aborted audio chunk after preparation (chunk gen %d vs current %d)",
                    target_gen,
                    self._current_generation_id,
                )
                return
            self._chunk_queue.append((prepared, target_gen))
            if not self._is_playing:
                self._is_playing = True
                self._needs_on_start = True
                self._needs_on_finish = False
                self._sim_chunk_started_at = 0.0
            self._monitor_wakeup.set()

        self._ensure_worker_running()

    def _resolve_output_device_id(self) -> int | None:
        if self.device_id is not None:
            return self.device_id
        if not AudioDeviceManager.is_available():
            return None
        d = AudioDeviceManager.get_default_output_device()
        return d.id if d else None

    def _is_stream_active(self) -> bool:
        stream = self._stream
        if stream is None or self._fallback_no_device or sys.is_finalizing():
            return False
        try:
            return bool(stream.active)
        except Exception:
            return False

    def _ensure_stream_open(self, preferred_sr: int) -> tuple[int, int]:
        """Lazily open one persistent callback OutputStream; fallback safely if no device."""
        with self._stream_lock:
            if sys.is_finalizing():
                self._fallback_no_device = True
                return int(preferred_sr or self.default_samplerate), 1
            dev_out = self._resolve_output_device_id()
            if (
                self._stream is not None
                and self._is_stream_active()
                and self._stream_device_id == dev_out
            ):
                return self._stream_samplerate, self._stream_channels

            if self._stream is not None:
                self._close_stream_locked()

            if sd is None or not AudioDeviceManager.is_available():
                self._fallback_no_device = True
                self._stream_device_id = dev_out
                self._stream_samplerate = int(preferred_sr or self.default_samplerate)
                self._stream_channels = 1
                return self._stream_samplerate, self._stream_channels

            native_sr = int(preferred_sr or self.default_samplerate)
            stream_ch = 1
            if dev_out is not None:
                try:
                    info = sd.query_devices(dev_out)
                    native_sr = int(round(float(info.get("default_samplerate", 48000) or 48000)))
                    max_ch = int(info.get("max_output_channels", 2) or 2)
                    stream_ch = max(1, min(2, max_ch))
                except Exception as exc:
                    logger.debug("Playback device query fallback: %s", exc)

            candidates: list[tuple[int | None, int, int]] = [
                (dev_out, native_sr, stream_ch),
                (dev_out, native_sr, 1),
                (dev_out, int(preferred_sr or self.default_samplerate), 1),
                (None, 48000, 2),
                (None, int(preferred_sr or self.default_samplerate), 1),
            ]
            seen: set[tuple[int | None, int, int]] = set()
            last_err: Exception | None = None

            for cand_dev, cand_sr, cand_ch in candidates:
                key = (cand_dev, cand_sr, cand_ch)
                if key in seen or cand_sr <= 0 or cand_ch <= 0:
                    continue
                seen.add(key)
                try:
                    stream = sd.OutputStream(
                        device=cand_dev,
                        samplerate=cand_sr,
                        channels=cand_ch,
                        dtype="float32",
                        blocksize=1024,
                        callback=self._output_callback,
                    )
                    stream.start()
                    self._stream = stream
                    self._current_stream = stream
                    self._stream_device_id = dev_out
                    self._stream_samplerate = cand_sr
                    self._stream_channels = cand_ch
                    self._fallback_no_device = False
                    logger.info(
                        "Persistent OutputStream opened (device=%s, sr=%d, ch=%d)",
                        cand_dev,
                        cand_sr,
                        cand_ch,
                    )
                    return cand_sr, cand_ch
                except Exception as exc:
                    last_err = exc
                    logger.debug("OutputStream open candidate %s failed: %s", key, exc)

            logger.warning("OutputStream unavailable (%s); using software timing fallback", last_err)
            self._fallback_no_device = True
            self._stream = None
            self._current_stream = None
            self._stream_device_id = dev_out
            self._stream_samplerate = int(preferred_sr or self.default_samplerate)
            self._stream_channels = 1
            return self._stream_samplerate, self._stream_channels

    def _close_stream_locked(self) -> None:
        stream = self._stream
        self._stream = None
        self._current_stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def _prepare_chunk_for_stream(
        self,
        audio_f: np.ndarray,
        orig_sr: int,
        target_sr: int,
        target_ch: int,
    ) -> np.ndarray:
        """Resample and shape audio into contiguous float32 (frames, target_ch)."""
        if audio_f.ndim == 1:
            mono = audio_f
            if orig_sr != target_sr:
                mono = self._resample_audio(mono, orig_sr, target_sr)
            if len(mono) == 0:
                return np.empty((0, target_ch), dtype=np.float32)
            out = np.column_stack([mono] * target_ch).astype(np.float32, copy=False)
            return np.ascontiguousarray(out, dtype=np.float32)

        # Already 2D (samples, channels)
        in_ch = audio_f.shape[1] if audio_f.shape[1] > 0 else 1
        cols: list[np.ndarray] = []
        for ch_idx in range(min(in_ch, target_ch)):
            col = audio_f[:, ch_idx]
            if orig_sr != target_sr:
                col = self._resample_audio(col, orig_sr, target_sr)
            cols.append(col)
        if not cols or len(cols[0]) == 0:
            return np.empty((0, target_ch), dtype=np.float32)
        while len(cols) < target_ch:
            cols.append(cols[0])
        out = np.column_stack(cols[:target_ch]).astype(np.float32, copy=False)
        return np.ascontiguousarray(out, dtype=np.float32)

    def _output_callback(
        self,
        outdata: np.ndarray,
        frames: int,
        time_info: Any,
        status: Any,
    ) -> None:
        """PortAudio real-time callback; acquires only _buffer_lock with zero PortAudio API calls."""
        with self._buffer_lock:
            if self._is_muted or self._stop_event.is_set():
                outdata.fill(0.0)
                self._current_render_rms = 0.0
                self._render_energy_timestamp = 0.0
                return

            written = 0
            cur_gen = self._current_generation_id
            while written < frames:
                if self._current_chunk is None or self._current_chunk_gen != cur_gen:
                    self._current_chunk = None
                    self._current_offset = 0
                    self._current_chunk_gen = 0
                    while self._chunk_queue:
                        nxt_audio, nxt_gen = self._chunk_queue.popleft()
                        if nxt_gen == cur_gen and len(nxt_audio) > 0:
                            self._current_chunk = nxt_audio
                            self._current_offset = 0
                            self._current_chunk_gen = nxt_gen
                            break
                    if self._current_chunk is None:
                        break

                avail = len(self._current_chunk) - self._current_offset
                if avail <= 0:
                    self._current_chunk = None
                    self._current_offset = 0
                    continue

                take = min(frames - written, avail)
                src_slice = self._current_chunk[self._current_offset : self._current_offset + take]
                if src_slice.ndim == outdata.ndim:
                    outdata[written : written + take] = src_slice
                else:
                    outdata[written : written + take, :] = src_slice.reshape(-1, 1)

                self._current_offset += take
                written += take
                if self._current_offset >= len(self._current_chunk):
                    self._current_chunk = None
                    self._current_offset = 0
                    self._current_chunk_gen = 0

            if written < frames:
                outdata[written:] = 0.0

            if written > 0:
                active = outdata[:written]
                curr_rms = float(np.sqrt(np.mean(np.square(active))))
                self._current_render_rms = curr_rms
                self._render_energy_timestamp = time.time()
            else:
                self._current_render_rms = 0.0
                self._render_energy_timestamp = 0.0
                if self._is_playing and not self._chunk_queue and self._current_chunk is None:
                    self._is_playing = False
                    self._needs_on_finish = True
                    self._monitor_wakeup.set()

    def _ensure_worker_running(self) -> None:
        with self._buffer_lock:
            self._monitor_stop_event.clear()
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._worker_thread = threading.Thread(
                    target=self._playback_loop,
                    daemon=True,
                    name="AudioPlaybackMonitor",
                )
                self._worker_thread.start()

    @staticmethod
    def _resample_audio(audio: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
        if orig_sr == target_sr or len(audio) == 0:
            return audio
        target_len = int(round(len(audio) * target_sr / orig_sr))
        if target_len <= 0:
            return np.empty(0, dtype=np.float32)
        return np.interp(
            np.linspace(0, len(audio), target_len, endpoint=False),
            np.arange(len(audio)),
            audio,
        ).astype(np.float32)

    def _advance_software_fallback_locked(self, now_mono: float) -> None:
        """Advance simulated chunk queue ONLY when hardware OutputStream could not open."""
        if self._is_muted or self._stop_event.is_set():
            return

        cur_gen = self._current_generation_id
        if self._current_chunk is None or self._current_chunk_gen != cur_gen:
            self._current_chunk = None
            while self._chunk_queue:
                nxt_audio, nxt_gen = self._chunk_queue.popleft()
                if nxt_gen == cur_gen and len(nxt_audio) > 0:
                    self._current_chunk = nxt_audio
                    self._current_offset = 0
                    self._current_chunk_gen = nxt_gen
                    self._sim_chunk_started_at = now_mono
                    break

        if self._current_chunk is not None:
            sr = max(1, self._stream_samplerate)
            chunk_dur = len(self._current_chunk) / sr
            elapsed = max(0.0, now_mono - self._sim_chunk_started_at)
            if elapsed >= chunk_dur:
                self._current_chunk = None
                self._sim_chunk_started_at = 0.0
                if not self._chunk_queue:
                    self._is_playing = False
                    self._needs_on_finish = True
                    self._current_render_rms = 0.0
                    self._render_energy_timestamp = 0.0
            else:
                curr_s = int(elapsed * sr)
                w_len = max(1, int(0.04 * sr))
                start_i = max(0, min(len(self._current_chunk) - 1, curr_s))
                end_i = max(start_i + 1, min(len(self._current_chunk), start_i + w_len))
                sub = self._current_chunk[start_i:end_i]
                self._current_render_rms = float(np.sqrt(np.mean(np.square(sub))))
                self._render_energy_timestamp = time.time()
        elif self._is_playing and not self._chunk_queue:
            self._is_playing = False
            self._needs_on_finish = True
            self._current_render_rms = 0.0
            self._render_energy_timestamp = 0.0

    def _playback_loop(self) -> None:
        """Lightweight monitor dispatching companion/UI events outside PortAudio and locks."""
        last_level_emit = 0.0
        last_rms = 0.0
        emitted_nonzero = False

        while not self._monitor_stop_event.is_set() and not sys.is_finalizing():
            self._monitor_wakeup.wait(timeout=0.03)
            self._monitor_wakeup.clear()
            if self._monitor_stop_event.is_set() or sys.is_finalizing():
                break

            with self._buffer_lock:
                stream_active = self._is_stream_active()
                if not stream_active and self._fallback_no_device and self._is_playing:
                    self._advance_software_fallback_locked(time.monotonic())

                fire_start = self._needs_on_start
                self._needs_on_start = False
                fire_finish = self._needs_on_finish
                self._needs_on_finish = False
                playing = self._is_playing and not self._stop_event.is_set() and not self._is_muted
                curr_rms = self._current_render_rms if playing else 0.0

            if fire_start and self.on_start:
                try:
                    self.on_start()
                except Exception:
                    pass

            now = time.time()
            if playing:
                if self.on_playback_level and (now - last_level_emit >= 0.033):
                    last_level_emit = now
                    smoothed = 0.60 * last_rms + 0.40 * curr_rms
                    last_rms = smoothed
                    amp = min(1.0, max(0.0, smoothed * 3.5))
                    emitted_nonzero = True
                    try:
                        self.on_playback_level(amp)
                    except Exception:
                        pass
            elif emitted_nonzero:
                last_rms = 0.0
                emitted_nonzero = False
                if self.on_playback_level:
                    try:
                        self.on_playback_level(0.0)
                    except Exception:
                        pass

            if fire_finish and self.on_finish:
                try:
                    self.on_finish()
                except Exception:
                    pass

    def stop_playback(self, interrupted: bool = True) -> None:
        """Instantly aborts playback by bumping generation and clearing buffers (lock-safe barge-in)."""
        with self._buffer_lock:
            self._current_generation_id += 1
            self._stop_event.set()
            self._chunk_queue.clear()
            self._current_chunk = None
            self._current_offset = 0
            self._current_chunk_gen = 0
            self._needs_on_start = False
            self._needs_on_finish = False
            self._sim_chunk_started_at = 0.0

            was_playing = self._is_playing
            self._is_playing = False
            self._current_render_rms = 0.0
            self._render_energy_timestamp = 0.0
            self._monitor_wakeup.set()

        if self.on_playback_level:
            try:
                self.on_playback_level(0.0)
            except Exception:
                pass

        if was_playing and interrupted and self.on_interrupted:
            try:
                self.on_interrupted()
            except Exception:
                pass

    def close(self) -> None:
        """Stop playback, shut down monitor thread, and close the persistent OutputStream."""
        self.stop_playback(interrupted=False)
        self._monitor_stop_event.set()
        self._monitor_wakeup.set()
        worker = self._worker_thread
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=1.0)
        self._worker_thread = None
        with self._stream_lock:
            self._close_stream_locked()

    def __del__(self) -> None:
        try:
            lock = getattr(self, "_stream_lock", None)
            if lock is not None:
                with lock:
                    self._close_stream_locked()
        except Exception:
            pass
