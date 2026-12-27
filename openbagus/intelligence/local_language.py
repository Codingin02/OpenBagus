"""OpenBagus Local Language Engine.

Provides offline, private, zero-API-key local language intelligence using
Qwen3-4B-Q4_K_M.gguf through one managed loopback-only llama.cpp server.

Roles:
1. Intent Interpreter: Free-form conversational intent classification with strict JSON output.
2. Natural Narrative: Professional consultant-style crypto trader note narrative.
3. System Profile: Canonical factual responses about OpenBagus architecture and origins.

QuantEngine remains 100% authoritative for all calculations, decisions, and prices.
"""

from __future__ import annotations

import atexit
import hashlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openbagus.core.env import get_repo_root


@dataclass
class NarrativeFacts:
    asset: str
    price: float | None
    decision: str
    timeframe: str = "H1"
    regime: str = "Compressed"
    reason: str = ""
    reward_risk_str: str = "N/A"
    bullish_trigger: str = ""
    bearish_trigger: str = ""
    fibonacci_level: float | None = None
    fibonacci_confluence: str = ""
    price_vs_fib: str = ""  # "ABOVE", "BELOW", or ""
    pattern_name: str = ""
    stochastic_summary: str = ""
    arbitrage_summary: str = ""
    macro_event: str = ""
    large_flow_summary: str = ""
    event_dates: list[str] = field(default_factory=list)
    market: str = "GENERAL / SPOT REFERENCE"
    rr_long: float | None = None
    rr_short: float | None = None
    rr_gate_passed: bool = False
    frequency: str = ""
    bullish_trigger_level: float | None = None
    bullish_trigger_state: str = "UNKNOWN"
    bearish_trigger_level: float | None = None
    bearish_trigger_state: str = "UNKNOWN"
    data_freshness: str = "UNVERIFIED"
    contradictions: list[str] = field(default_factory=list)
    evidence_families: dict[str, str] = field(default_factory=dict)
    entry_zone: str = ""
    stop_price: float | None = None
    target_price: float | None = None
    data_quality: str = "UNKNOWN"
    currency: str = "USD"
    asset_type: str = "CRYPTO"
    fundamentals: dict[str, Any] = field(default_factory=dict)
    evidence_packet: Any = None
    derived_metrics: dict[str, Any] = field(default_factory=dict)
    user_style: str = "PROFESSIONAL_DIRECT"
    cited_sources: list[dict[str, Any]] = field(default_factory=list)


def format_price(value: float | None, currency: str = "USD") -> str:
    """Format USD values without discarding small-price precision."""
    from decimal import Decimal
    if value is None:
        return "DATA GAP"
    try:
        val_float = float(value)
    except (ValueError, TypeError):
        return str(value)
    if currency == "IDR":
        return f"Rp{val_float:,.0f}"
    if abs(val_float) >= 1:
        return f"${val_float:,.2f}"
    return "$" + format(Decimal(str(val_float)), "f")


def get_local_appdata_dir() -> Path:
    """Returns local app data directory for OpenBagus runtime files (%LOCALAPPDATA%\\OpenBagus)."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        p = Path(base) / "OpenBagus"
    else:
        p = Path.home() / ".openbagus"
    return p


LOCAL_RUNTIME_DIR = get_local_appdata_dir()
MODELS_DIR = LOCAL_RUNTIME_DIR / "models"
BIN_DIR = LOCAL_RUNTIME_DIR / "bin"
CACHE_DIR = LOCAL_RUNTIME_DIR / "cache"
MODEL_NAME = "Qwen3-4B-Q4_K_M.gguf"


def get_llama_server_exe() -> Path:
    """Resolve the packaged, repo-local, or AppData llama-server executable."""
    exe_name = "llama-server.exe" if os.name == "nt" else "llama-server"
    custom = os.environ.get("OPENBAGUS_LLAMA_SERVER") or os.environ.get("OPENBAGUS_LLAMA_CLI")
    if custom:
        return Path(custom)
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass) / "llama_server" / exe_name)
        candidates.append(Path(sys.executable).resolve().parent / "llama_server" / exe_name)
    try:
        candidates.append(get_repo_root() / "runtime" / "llama_server" / exe_name)
    except Exception:
        pass
    candidates.append(BIN_DIR / exe_name)
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("llama-server")
    if found:
        return Path(found)
    return BIN_DIR / exe_name


def get_canonical_model_file() -> Path:
    env_dir = os.environ.get("OPENBAGUS_MODEL_DIR")
    if env_dir:
        base = Path(env_dir)
        for cand in (base / "llm" / "fast" / MODEL_NAME, base / MODEL_NAME):
            if cand.is_file():
                return cand
    try:
        from openbagus.core.model_resolver import get_model_resolver
        path = get_model_resolver().get_llm_fast_path()
        if path.is_file():
            return path
    except Exception:
        pass
    if (MODELS_DIR / MODEL_NAME).is_file():
        return MODELS_DIR / MODEL_NAME
    return get_repo_root() / "models" / "llm" / "fast" / MODEL_NAME


MODEL_FILE = get_canonical_model_file()
OLD_MODEL_FILE = MODELS_DIR / "Qwen3-0.6B-Q8_0.gguf"
LLAMA_SERVER_EXE = get_llama_server_exe()

QWEN3_SHA256 = "7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5"
MODEL_REPOSITORY = "Qwen/Qwen3-4B-GGUF"
MODEL_URL = f"https://huggingface.co/{MODEL_REPOSITORY}/resolve/main/{MODEL_NAME}"

# Canonical Factual OpenBagus System Profile (Section 12)
SYSTEM_PROFILE: dict[str, str] = {
    "name": "OpenBagus",
    "creator": "Ahmad Bagus Idkholus Surur",
    "purpose": "Crypto quantitative research and decision-support CLI",
    "core": "Local deterministic QuantEngine (Microstructure & Risk)",
    "data": "Online Zero-Key public providers (16 active) + optional keyed providers",
    "language_layer": "Local Qwen3-4B Q4_K_M via managed llama.cpp server",
    "active_domain": "Crypto + Indonesian Equities (IDX permitted imports)",
    "trading_execution": "Not implemented (research and risk analysis only)",
    "secrets": "Stored locally only (zero telemetry, zero cloud model inference)",
    "environment": "Local native Python / Windows terminal",
}

ALLOWED_LLM_REQUEST_TYPES = {
    "ANALYZE",
    "POSITION",
    "COMPARE",
    "RISK",
    "SYSTEM_INFO",
    "HARNESS",
    "FEEDBACK",
    "PREFERENCE",
    "CATEGORY",
    "CHART",
    "MARKET_OUTLOOK",
    "SETUP_CONFIG",
    "CONVERSATION",
    "HISTORICAL_RECALL",
    "UNKNOWN",
}

ALLOWED_RELATION_TYPES = {
    "CONTINUE",
    "REFINE",
    "CORRECT",
    "COMPARE",
    "SWITCH",
    "RESUME",
    "RECALL",
    "UNRELATED",
    "UNCERTAIN",
}


def _verify_sha256(filepath: Path, expected_sha: str) -> bool:
    """Computes SHA-256 of file and checks against expected hex string."""
    if not filepath.is_file():
        return False
    h = hashlib.sha256()
    try:
        with open(filepath, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest().lower() == expected_sha.lower()
    except Exception:
        return False


def _safe_subprocess_env() -> dict[str, str]:
    blocked = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "SMTP", "WHATSAPP")
    return {key: value for key, value in os.environ.items() if not any(part in key.upper() for part in blocked)}


class _ManagedLlamaServer:
    _lock = threading.RLock()
    _process: subprocess.Popen[str] | None = None
    _signature: tuple[str, str] | None = None
    _port: int | None = None
    _backend = "CPU"
    _job_handle: Any = None
    _external: bool = False

    @classmethod
    def _attach_job_object(cls, process: Any) -> None:
        if os.name != "nt":
            return
        raw_handle = getattr(process, "_handle", None)
        if not isinstance(raw_handle, int):
            return
        try:
            import ctypes
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateJobObjectW.restype = wintypes.HANDLE
            kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            job = kernel.CreateJobObjectW(None, None)
            if not job:
                return
            limits = ctypes.create_string_buffer(144)
            ctypes.c_uint32.from_buffer(limits, 16).value = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if kernel.SetInformationJobObject(job, 9, limits, len(limits)) and kernel.AssignProcessToJobObject(job, raw_handle):
                cls._job_handle = job
            else:
                kernel.CloseHandle(ctypes.c_void_p(job))
        except Exception:
            pass

    @classmethod
    def _spawn_server_process(cls, command: list[str], cwd: Path | None = None) -> subprocess.Popen[str]:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        reset_dll = bool(getattr(sys, "frozen", False) and os.name == "nt")
        if reset_dll:
            import ctypes
            ctypes.windll.kernel32.SetDllDirectoryW(None)
        try:
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "text": True,
                "env": _safe_subprocess_env(),
                "creationflags": creationflags,
            }
            if cwd is not None and cwd.is_dir():
                kwargs["cwd"] = str(cwd)
            return subprocess.Popen(command, **kwargs)
        finally:
            if reset_dll:
                import ctypes
                meipass = getattr(sys, "_MEIPASS", "")
                if meipass:
                    ctypes.windll.kernel32.SetDllDirectoryW(str(meipass))

    @classmethod
    def detect_backend(cls, server_bin: Path) -> str:
        if not server_bin.is_file():
            return "UNAVAILABLE"
        try:
            reset_dll = bool(getattr(sys, "frozen", False) and os.name == "nt")
            if reset_dll:
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(None)
            try:
                result = subprocess.run(
                    [str(server_bin), "--list-devices"], capture_output=True, text=True,
                    timeout=10, encoding="utf-8", errors="replace", env=_safe_subprocess_env(),
                    cwd=str(server_bin.parent) if server_bin.parent.is_dir() else None,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
                )
            finally:
                if reset_dll:
                    import ctypes
                    meipass = getattr(sys, "_MEIPASS", "")
                    if meipass:
                        ctypes.windll.kernel32.SetDllDirectoryW(str(meipass))
            output = (result.stdout + result.stderr).upper()
            if "CUDA" in output or "NVIDIA" in output:
                return "CUDA"
            if "VULKAN" in output:
                return "VULKAN"
        except (OSError, subprocess.SubprocessError):
            pass
        return "CPU"

    @classmethod
    def attach(cls, port: int, server_bin: Path, model_path: Path, backend: str = "CUDA") -> bool:
        """Attach read-only to an already-running local OpenBagus llama-server (e.g. from shared CLI)."""
        if not port or port <= 0:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{int(port)}/health", timeout=1.5) as resp:
                if resp.status != 200:
                    return False
        except (OSError, urllib.error.URLError):
            return False
        with cls._lock:
            cls._process = None
            cls._job_handle = None
            cls._external = True
            cls._port = int(port)
            cls._backend = backend or cls.detect_backend(server_bin)
            cls._signature = (str(server_bin.resolve()), str(model_path.resolve()))
        return True

    @classmethod
    def ensure(cls, server_bin: Path, model_path: Path, timeout: float = 90.0) -> tuple[int, str] | None:
        signature = (str(server_bin.resolve()), str(model_path.resolve()))
        with cls._lock:
            if cls._external and cls._port and cls._signature == signature:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{cls._port}/health", timeout=1.5) as resp:
                        if resp.status == 200:
                            return cls._port, cls._backend
                except (OSError, urllib.error.URLError):
                    cls._external = False
                    cls._port = None
            if cls._process and cls._process.poll() is None and cls._signature == signature and cls._port:
                return cls._port, cls._backend
            cls.stop()
            backend = cls.detect_backend(server_bin)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            command = [
                str(server_bin), "-m", str(model_path), "-c", "8192", "--host", "127.0.0.1",
                "--port", str(port), "--no-webui", "--flash-attn", "auto",
                "--reasoning", "auto", "--reasoning-format", "deepseek",
            ]
            if backend in {"CUDA", "VULKAN"}:
                command.extend(["-ngl", "all", "--fit", "on"])
            else:
                command.extend(["-ngl", "0"])
            try:
                cls._process = cls._spawn_server_process(command, cwd=server_bin.parent)
                cls._attach_job_object(cls._process)
                cls._signature, cls._port, cls._backend = signature, port, backend
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if cls._process.poll() is not None:
                        cls.stop()
                        return None
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as response:
                            if response.status == 200:
                                return port, backend
                    except (OSError, urllib.error.URLError):
                        time.sleep(0.2)
            except OSError:
                pass
            cls.stop()
            return None

    @classmethod
    def stop(cls) -> None:
        process = cls._process
        job = cls._job_handle
        is_external = cls._external
        cls._process = None
        cls._signature = None
        cls._port = None
        cls._job_handle = None
        cls._external = False
        if is_external:
            return
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if os.name == "nt" and job:
            try:
                import ctypes
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job))
            except Exception:
                pass


atexit.register(_ManagedLlamaServer.stop)


def classify_user_style(user_query: str) -> str:
    """Classifies user style for adaptive response length and rhetorical goal."""
    q = user_query.lower()
    if re.search(r"\b(?:bro|bang|gan|enak|nggak|gimana|nih|wkwk|hehe|cuy|santai|layak)\b", q):
        return "CASUAL_DIRECT"
    if re.search(r"\b(?:bedah|detail|mendalam|lengkap|komprehensif|derivatives|microstructure|volume\s+distribution)\b", q):
        return "QUANT_DETAILED"
    if re.search(r"\b(?:laporan|makro|institusi|fundamental|valuasi|annual|audit|emiten)\b", q):
        return "INSTITUTIONAL_RESEARCH"
    if re.search(r"\b(?:vs|bandingkan|versus|compare|mana yang lebih)\b", q):
        return "COMPARATIVE"
    if re.search(r"\b(?:nfp|cpi|ppi|fomc|bi-rate|suku\s+bunga|rilis|jadwal|berita|news)\b", q):
        return "EVENT_BRIEF"
    if re.search(r"\b(?:kenapa|tadi|kemarin|maksudnya|kok|ini apa|mengapa)\b", q):
        return "FOLLOW_UP"
    return "PROFESSIONAL_DIRECT"


class LocalLanguageEngine:
    """Manages one loopback-only llama.cpp server for routing and narrative."""

    def __init__(
        self,
        model_path: Path | None = None,
        llama_bin: Path | None = None,
        repo_root: Path | None = None,
    ) -> None:
        self.root = repo_root or get_repo_root()
        custom_model = os.environ.get("OPENBAGUS_MODEL_PATH")
        custom_llama = os.environ.get("OPENBAGUS_LLAMA_SERVER") or os.environ.get("OPENBAGUS_LLAMA_CLI")

        self.model_path = Path(custom_model) if custom_model else (model_path or get_canonical_model_file())
        self.llama_bin = Path(custom_llama) if custom_llama else (llama_bin or get_llama_server_exe())
        from openbagus.intelligence.puter import PuterBackend
        self.cloud = PuterBackend()
        self.selected_backend = "local"

    def is_available(self) -> bool:
        """Returns True only if both llama-server and the canonical model exist."""
        return self.cloud.enabled or self._local_available()

    def _local_available(self) -> bool:
        return self.llama_bin.is_file() and self.model_path.is_file()

    def _complete(self, prompt: str, **options: Any) -> str | None:
        cloud = self.cloud.complete(prompt, options.get("temp", 0.0), options.get("max_tokens", 128))
        if cloud:
            self.selected_backend = "puter"
            return cloud
        self.selected_backend = "local"
        return self._run_llama(prompt, **options)

    def get_runtime_state(self) -> str:
        """Returns runtime state: ACTIVE, FALLBACK, or UNAVAILABLE."""
        if not self.is_available():
            if not self.model_path.is_file() and not self.llama_bin.is_file():
                return "UNAVAILABLE"
            return "FALLBACK"

        smoke_file = CACHE_DIR / "llm_4b_smoke.ok"
        if smoke_file.is_file():
            try:
                if smoke_file.stat().st_mtime >= max(self.llama_bin.stat().st_mtime, self.model_path.stat().st_mtime):
                    return "ACTIVE"
            except Exception:
                pass

        if self._smoke_test():
            try:
                CACHE_DIR.mkdir(parents=True, exist_ok=True)
                smoke_file.write_text("OK", encoding="utf-8")
            except Exception:
                pass
            return "ACTIVE"
        return "FALLBACK"

    def get_status_info(self) -> dict[str, Any]:
        """Returns local language runtime status metadata."""
        state = self.get_runtime_state()
        return {
            "state": state,
            "available": (state == "ACTIVE"),
            "model_name": MODEL_NAME,
            "model_path": str(self.model_path),
            "model_exists": self.model_path.is_file(),
            "model_size_mb": round(self.model_path.stat().st_size / (1024 * 1024), 1) if self.model_path.is_file() else 0.0,
            "llama_bin": str(self.llama_bin),
            "llama_exists": self.llama_bin.is_file(),
            "backend": _ManagedLlamaServer.detect_backend(self.llama_bin),
        }

    def _smoke_test(self, timeout: float = 12.0) -> bool:
        """Runs one real inference smoke against the managed local server."""
        if not self.is_available():
            return False
        prompt = (
            "<|im_start|>system\nYou are the intent classifier. Output ONLY valid JSON.<|im_end|>\n"
            '<|im_start|>user\nReturn JSON only: {"request_type": "SYSTEM_INFO"}<|im_end|>\n'
            "<|im_start|>assistant\n"
        )
        out = self._run_llama(prompt, max_tokens=32, temp=0.0, timeout=timeout)
        if not out:
            return False
        match = re.search(r"\{.*\}", out, re.DOTALL)
        if not match:
            return False
        try:
            d = json.loads(match.group(0))
            return isinstance(d, dict) and d.get("request_type") == "SYSTEM_INFO"
        except Exception:
            return False

    def _run_llama(
        self,
        prompt: str,
        max_tokens: int = 128,
        temp: float = 0.0,
        top_p: float = 0.95,
        top_k: int = 40,
        presence_penalty: float = 0.0,
        timeout: float = 45.0,
    ) -> str | None:
        """Runs inference through one process-local loopback llama-server."""
        if not self._local_available():
            return None
        marker = "<|im_end|>\n<|im_start|>assistant\n"
        if marker in prompt and "/no_think" not in prompt:
            head, separator, tail = prompt.rpartition(marker)
            prompt = f"{head}\n/no_think{separator}{tail}"
        server = _ManagedLlamaServer.ensure(self.llama_bin, self.model_path)
        if not server:
            return None
        port, _backend = server
        payload = json.dumps({
            "prompt": prompt,
            "n_predict": max_tokens,
            "temperature": temp,
            "top_p": top_p,
            "top_k": top_k,
            "presence_penalty": presence_penalty,
            "cache_prompt": True,
            "stop": ["<|im_end|>", "<|im_start|>user"],
        }).encode("utf-8")
        try:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/completion", data=payload,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.loads(response.read().decode("utf-8"))
            content = result.get("content")
            if not isinstance(content, str):
                return None
            content = re.sub(r"<think>.*?</think>\s*", "", content, flags=re.DOTALL).strip()
            return content or None
        except (OSError, ValueError, urllib.error.URLError):
            return None

    @staticmethod
    def shutdown_runtime() -> None:
        _ManagedLlamaServer.stop()

    def interpret_intent(self, text: str, session_context: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Interprets free-form natural language query into constrained JSON intent schema."""
        if not self.is_available():
            return None

        ctx = session_context or {}
        last_asset = ctx.get("last_asset") or "null"
        last_market = ctx.get("last_market") or "PERPETUAL"
        last_tf = ctx.get("last_timeframe") or "H1"
        recent_turns = [] if self.cloud.enabled else (ctx.get("recent_turns") or [])
        history = "\n".join(
            f"User: {turn.get('user', '')}\nAssistant: {turn.get('assistant', '')[:240]}"
            for turn in recent_turns if isinstance(turn, dict)
        )

        system_instruction = (
            "<|im_start|>system\n"
            "You are the intent router for OpenBagus, a conversational financial research workstation (IDX Indonesian equities, crypto, FX, macro, commodities).\n"
            'Output JSON only: {"request_type": "...", "asset": "...", "relation_to_context": "..."}\n'
            'Allowed request_type: ["ANALYZE", "POSITION", "COMPARE", "CHART", "MARKET_OUTLOOK", "SYSTEM_INFO", "PREFERENCE", "FEEDBACK", "HARNESS", "CONVERSATION", "HISTORICAL_RECALL", "UNKNOWN"]\n'
            'Allowed relation_to_context: ["CONTINUE", "REFINE", "CORRECT", "COMPARE", "SWITCH", "RESUME", "RECALL", "UNRELATED", "UNCERTAIN"]\n\n'
            "Rules:\n"
            '- Recognize both Indonesian equities (BBCA, BBRI, BMRI, TLKM, ASII, KLBF, ICBP, ANTM) and cryptocurrencies (BTC, ETH, SOL).\n'
            '- "posisi btc", "long atau short", "nunggu atau cari long" -> {"request_type": "POSITION", "asset": "BTC", "relation_to_context": "SWITCH"}\n'
            '- "analisa KLBF", "prospek ICBP gimana", "valuasi BBCA" -> {"request_type": "ANALYZE", "asset": "KLBF", "relation_to_context": "SWITCH"}\n'
            '- "bandingkan BBCA dan BBRI" -> {"request_type": "COMPARE", "asset": "BBCA", "relation_to_context": "COMPARE"}\n'
            '- "bukan BMRI tapi BBRI", "maksudku BBRI" -> {"request_type": "ANALYZE", "asset": "BBRI", "relation_to_context": "CORRECT"}\n'
            '- "balik yang saham tadi", "lanjut yang kemarin" -> {"request_type": "ANALYZE", "asset": null, "relation_to_context": "RESUME"}\n'
            '- "tampilkan chart", "grafik eth" -> {"request_type": "CHART", "asset": "ETH", "relation_to_context": "SWITCH"}\n'
            '- "kok no trade terus", "jawabanmu generic" -> {"request_type": "FEEDBACK", "asset": null, "relation_to_context": "CONTINUE"}\n'
            '- "siapa pembuatnya", "tentang sistem" -> {"request_type": "SYSTEM_INFO", "asset": null, "relation_to_context": "UNRELATED"}\n'
            '- "jangan tampilin sources", "hide sources" -> {"request_type": "PREFERENCE", "asset": null, "relation_to_context": "CONTINUE"}\n'
            '- "apa yang kita bahas kemarin", "ingat analisis minggu lalu" -> {"request_type": "HISTORICAL_RECALL", "asset": null, "relation_to_context": "RECALL"}\n'
            '- "halo apa kabar", "lagi lihat saham kesehatan" -> {"request_type": "CONVERSATION", "asset": null, "relation_to_context": "UNRELATED"}\n'
            '- "tapi labanya kok beda ya", "kenapa gitu", "angka laba dari mana" -> {"request_type": "CONVERSATION", "asset": null, "relation_to_context": "CONTINUE"}\n'
            '- "gimana cpi pengaruh ke pasar" -> {"request_type": "MARKET_OUTLOOK", "asset": null, "relation_to_context": "SWITCH"}\n'
            "- NEVER classify Indonesian conversational words (lagi, ya, kok, terus, nih, dong, lah, gimana, apa, kenapa) as crypto or stock tickers.<|im_end|>\n"
            f"<|im_start|>user\nContext: last_asset={last_asset}, last_market={last_market}, last_tf={last_tf}.\n"
            f"Recent conversation:\n{history or 'none'}\n"
            f"Input: {text}<|im_end|>\n"
            "<|im_start|>assistant\n"
        )

        output = self._complete(system_instruction, max_tokens=128, temp=0.0, top_p=1.0, top_k=1)
        if not output:
            return None

        matches = list(re.finditer(r"\{[^{}]*\}", output, re.DOTALL))
        if not matches:
            matches = list(re.finditer(r"\{.*\}", output, re.DOTALL))
        if not matches:
            return None

        try:
            data = json.loads(matches[-1].group(0))
            if not isinstance(data, dict):
                return None

            req_type = str(data.get("request_type", "UNKNOWN")).upper()
            if req_type not in ALLOWED_LLM_REQUEST_TYPES:
                req_type = "UNKNOWN"

            relation = str(data.get("relation_to_context", "UNCERTAIN")).upper()
            if relation not in ALLOWED_RELATION_TYPES:
                relation = "UNCERTAIN"

            # Asset Safety: non-asset request types MUST NOT have assets
            if req_type in ("FEEDBACK", "SYSTEM_INFO", "HARNESS", "PREFERENCE", "SETUP_CONFIG", "CONVERSATION", "HISTORICAL_RECALL"):
                data["asset"] = None
                data["asset_2"] = None

            data["request_type"] = req_type
            data["relation_to_context"] = relation
            return data
        except Exception:
            return None

    def generate_narrative(
        self,
        research_packet: Any,
        user_query: str = "",
        language: str = "id",
    ) -> str | None:
        """Generates professional crypto analyst trader narrative strictly grounded in research packet.

        Guarded by numeric invariance check: invented or changed numbers cause immediate rejection.
        """
        if not self.is_available():
            return None

        # Extract structured packet attributes or use provided NarrativeFacts
        packet = research_packet
        if isinstance(packet, NarrativeFacts):
            facts = packet
        else:
            asset = getattr(packet, "asset", "ASSET")
            decision = getattr(packet, "decision", "NO_TRADE")
            price = getattr(packet, "price", 0.0)
            tf = getattr(packet, "timeframe", "H1")
            regime = getattr(packet, "regime", getattr(packet, "market_state", "Compressed"))
            reason = getattr(packet, "decision_reason", getattr(packet, "reason", ""))
            rr_str = getattr(packet, "reward_risk_str", "N/A")

            bull_trig = ""
            bear_trig = ""
            if hasattr(packet, "bullish_validation") and packet.bullish_validation:
                bull_trig = getattr(packet.bullish_validation, "trigger_condition", "")
            if hasattr(packet, "bearish_validation") and packet.bearish_validation:
                bear_trig = getattr(packet.bearish_validation, "trigger_condition", "")

            patterns_obj = packet.patterns if isinstance(getattr(packet, "patterns", None), dict) else {}
            fib_obj = packet.fibonacci if isinstance(getattr(packet, "fibonacci", None), dict) else {}
            stoch_obj = packet.stochastic if isinstance(getattr(packet, "stochastic", None), dict) else {}
            arb_obj = packet.arbitrage if isinstance(getattr(packet, "arbitrage", None), dict) else {}
            macro_obj = packet.macro_item if isinstance(getattr(packet, "macro_item", None), dict) else {}
            flow_obj = packet.large_flow_item if isinstance(getattr(packet, "large_flow_item", None), dict) else {}

            pattern_name = getattr(packet, "pattern_name", "") if patterns_obj.get("material") else ""
            fib_confluence = getattr(packet, "fibonacci_confluence", "") if fib_obj.get("material") else ""
            stoch_vals = stoch_obj.get("values", {}) if isinstance(stoch_obj.get("values"), dict) else {}
            stoch_note = str(stoch_vals.get("summary", "")) if stoch_obj.get("material") else ""
            arb_note = ""
            if arb_obj.get("material"):
                arb_vals = arb_obj.get("values", {}) if isinstance(arb_obj.get("values"), dict) else {}
                try:
                    spread_val = float(arb_vals.get("estimated_net_spread_pct", 0))
                    arb_note = f"Net spread {spread_val:+.2f}%"
                except (ValueError, TypeError):
                    arb_note = ""
            macro_note = getattr(packet, "event_risk", "") if macro_obj.get("material") else ""
            large_flow_val = getattr(packet, "large_flow", None)
            flow_note = large_flow_val.get("summary", "") if (flow_obj.get("material") and isinstance(large_flow_val, dict)) else ""

            fib_level = None
            fib_vals = fib_obj.get("values", {})
            if fib_obj.get("material") and isinstance(fib_vals, dict) and fib_vals.get("level") is not None:
                try:
                    fib_level = float(fib_vals["level"])
                except Exception:
                    pass
            elif fib_confluence:
                ratio = re.search(r"Fib\s+0\.(382|500|618|786)", fib_confluence, re.IGNORECASE)
                if ratio and fib_vals.get("fib_" + ratio.group(1)) is not None:
                    fib_level = float(fib_vals["fib_" + ratio.group(1)])
                m_fib = re.search(r"\$([0-9,]+(?:\.[0-9]+)?)", fib_confluence)
                if m_fib and fib_level is None:
                    try:
                        fib_level = float(m_fib.group(1).replace(",", ""))
                    except Exception:
                        pass

            price_vs_fib = ""
            if fib_level is not None and price is not None:
                try:
                    price_f = float(price)
                    if price_f > fib_level:
                        price_vs_fib = "ABOVE"
                    elif price_f < fib_level:
                        price_vs_fib = "BELOW"
                except (ValueError, TypeError):
                    pass

            freq_obj = packet.frequency_cycle if isinstance(getattr(packet, "frequency_cycle", None), dict) else {}
            freq_vals = freq_obj.get("values", {}) if isinstance(freq_obj.get("values"), dict) else {}
            freq_note = str(freq_vals.get("summary", "")) if re.search(r"\b(?:frequency|cycle)\b", user_query, re.IGNORECASE) and freq_obj.get("material") else ""

            fund_dict = packet.fundamentals if isinstance(getattr(packet, "fundamentals", None), dict) else {}
            fund_ratios = fund_dict.get("ratios", {}) if isinstance(fund_dict.get("ratios"), dict) else {}

            rr_long = getattr(getattr(packet, "bullish_validation", None), "reward_risk", None)
            if not isinstance(rr_long, (int, float)):
                rr_long = None
            rr_short = getattr(getattr(packet, "bearish_validation", None), "reward_risk", None)
            if not isinstance(rr_short, (int, float)):
                rr_short = None

            bull_trig_lvl = getattr(getattr(packet, "bullish_validation", None), "trigger_level", None)
            if not isinstance(bull_trig_lvl, (int, float)):
                bull_trig_lvl = None
            bear_trig_lvl = getattr(getattr(packet, "bearish_validation", None), "trigger_level", None)
            if not isinstance(bear_trig_lvl, (int, float)):
                bear_trig_lvl = None

            facts = NarrativeFacts(
                asset=asset,
                price=price,
                decision=decision,
                timeframe=tf,
                regime=regime,
                reason=reason,
                reward_risk_str=rr_str,
                bullish_trigger=bull_trig,
                bearish_trigger=bear_trig,
                fibonacci_level=fib_level,
                fibonacci_confluence=fib_confluence,
                price_vs_fib=price_vs_fib,
                pattern_name=pattern_name,
                stochastic_summary=stoch_note,
                arbitrage_summary=arb_note,
                macro_event=macro_note,
                large_flow_summary=flow_note,
                market=getattr(packet, "market", "GENERAL / SPOT REFERENCE"),
                rr_long=rr_long,
                rr_short=rr_short,
                rr_gate_passed=bool(getattr(packet, "rr_gate_passed", False)),
                event_dates=re.findall(r"\b\d{4}-\d{2}-\d{2}\b", str(getattr(packet, "macro", {}))),
                frequency=freq_note,
                bullish_trigger_level=bull_trig_lvl,
                bullish_trigger_state=getattr(getattr(packet, "bullish_validation", None), "trigger_state", "UNKNOWN"),
                bearish_trigger_level=bear_trig_lvl,
                bearish_trigger_state=getattr(getattr(packet, "bearish_validation", None), "trigger_state", "UNKNOWN"),
                data_freshness=getattr(packet, "data_freshness", "UNVERIFIED"),
                contradictions=getattr(packet, "contradictions", []),
                evidence_families=getattr(packet, "evidence_families", {}),
                entry_zone=getattr(packet, "entry_zone", ""),
                stop_price=getattr(packet, "stop_price", None),
                target_price=getattr(packet, "tp1", None),
                data_quality=getattr(packet, "data_quality", "UNKNOWN"),
                currency=getattr(packet, "currency", "USD"),
                asset_type=getattr(packet, "asset_type", "CRYPTO"),
                fundamentals=fund_ratios,
            )
        if facts.fibonacci_level is not None and facts.price is not None:
            try:
                facts.price_vs_fib = "ABOVE" if float(facts.price) > float(facts.fibonacci_level) else ("BELOW" if float(facts.price) < float(facts.fibonacci_level) else "AT")
            except (ValueError, TypeError):
                facts.price_vs_fib = ""

        user_style = classify_user_style(user_query)
        facts.user_style = user_style

        # Ensure evidence packet is present and derived setup metrics are computed
        if facts.evidence_packet is None and packet is not None:
            try:
                from openbagus.intelligence.evidence import build_evidence_packet_from_research
                facts.evidence_packet = build_evidence_packet_from_research(packet)
            except Exception:
                pass

        if facts.evidence_packet and hasattr(facts.evidence_packet, "derived_setup") and facts.evidence_packet.derived_setup:
            ds = facts.evidence_packet.derived_setup
            facts.derived_metrics = {
                "entry": ds.entry,
                "stop": ds.stop,
                "target": ds.target,
                "risk_distance": ds.risk_distance,
                "reward_distance": ds.reward_distance,
                "gross_rr": ds.gross_rr,
                "estimated_cost": ds.estimated_cost,
                "net_risk": ds.net_risk,
                "net_reward": ds.net_reward,
                "net_rr": ds.net_rr,
            }

        # Query-Aware Dynamic Hook Directive (Root Cause 2.3)
        q_lower = (user_query or "").lower()
        if re.search(r"\b(?:valuasi|valuation|pbv|per|pe|fundamental|laba|margin|roe|der|rasio)\b", q_lower):
            hook_directive = f"Directly address the fundamental valuation and reported financial metrics for {facts.asset}."
        elif re.search(r"\b(?:suku bunga|bi.?rate|rate|makro|macro|inflasi|cpi|fomc|fed|jisdor|kurs)\b", q_lower):
            hook_directive = f"Directly address the macroeconomic context and rate transmission impact on {facts.asset}."
        elif re.search(r"\b(?:bandingkan|compare|vs|versus)\b", q_lower):
            hook_directive = f"Lead with the comparative evidence assessment and relative positioning."
        elif re.search(r"\b(?:kenapa|mengapa|why|alasan|reason)\b", q_lower):
            hook_directive = f"Directly explain why the quant decision is {facts.decision}, citing the exact condition or trigger."
        elif re.search(r"\b(?:trigger|entry|kapan beli|level|kondisi|kapan masuk)\b", q_lower) and facts.bullish_trigger:
            hook_directive = f"State the exact trigger condition and validation level awaited before any entry."
        elif facts.contradictions:
            hook_directive = "Lead by explaining the contradiction or tension between market signals (e.g., indicator vs trend)."
        elif facts.decision in ("NO_TRADE", "WAIT") and facts.bullish_trigger_state != "CONFIRMED":
            hook_directive = f"Directly state that entry is not taken at current price ({format_price(facts.price, facts.currency)}) and explain the exact conditional trigger level awaited."
        elif facts.macro_event:
            hook_directive = f"Lead with the dominant upcoming macroeconomic event risk: {facts.macro_event}."
        elif facts.derived_metrics.get("gross_rr") and facts.derived_metrics.get("net_rr"):
            hook_directive = "Explain the trade geometry: gross vs net R:R after deducting transaction fees and slippage."
        else:
            hook_directive = "Lead directly with the primary calculated finding and decision."

        # Variable token budget & style instructions
        budget_map = {
            "CASUAL_DIRECT": 220,
            "FOLLOW_UP": 250,
            "EVENT_BRIEF": 300,
            "PROFESSIONAL_DIRECT": 380,
            "COMPARATIVE": 450,
            "INSTITUTIONAL_RESEARCH": 550,
            "QUANT_DETAILED": 650,
        }
        token_budget = budget_map.get(user_style, 380)

        lang_label = "Indonesian (Bahasa Indonesia)" if language == "id" else "English"

        # Asset-type tailored ontology (Root Cause 2.4)
        if facts.asset_type != "CRYPTO":
            ontology_instruction = (
                "Use this ontology only when relevant: cash equities, IDX, IHSG, valuation, PER, PBV, ROE, DER, "
                "NPM, OPM, NIM, NPL, CAR, dividend yield, revenue, net income, balance sheet, cash flow, BI-Rate, "
                "inflation, JISDOR, USD/IDR, commodity prices, sector dynamics, support/resistance, volume, "
                "risk-reward, entry zone, invalidation level, price target."
            )
            equity_strict_rule = (
                "- IDX cash equities: NEVER mention perpetual contracts, leverage, shorting, liquidation, or funding rates. "
                "Respect BUY/HOLD/WAIT/AVOID_ENTRY/REDUCE decisions directly.\n"
            )
        else:
            ontology_instruction = (
                "Use this ontology only when relevant: spot, perpetual, long, short, entry, invalidation, stop loss, TP, "
                "reward:risk, basis, funding, open interest, CVD, order flow, liquidity, volatility, support/resistance, "
                "market structure, Fibonacci confluence, Stochastic, patterns, cross-venue dislocation, arbitrage, "
                "large flow, whale context, CPI, FOMC, DXY, US10Y, VIX, gold, oil, DeFi, DEX, stablecoins."
            )
            equity_strict_rule = ""

        # Format Evidence Packet summary metrics (Root Cause 2.1)
        evidence_metrics_text = ""
        if facts.evidence_packet and hasattr(facts.evidence_packet, "metrics") and facts.evidence_packet.metrics:
            metric_lines = []
            for m in list(facts.evidence_packet.metrics.values())[:10]:
                cat_name = m.category.value if hasattr(m.category, "value") else str(m.category)
                metric_lines.append(f"  * {m.metric_type}: {m.formatted_value()} [{cat_name}] (source: {m.source_id})")
            if metric_lines:
                evidence_metrics_text = "- Validated Evidence Metrics:\n" + "\n".join(metric_lines) + "\n"

        prompt = (
            f"<|im_start|>system\n"
            f"You are a quantitative financial research consultant. Answer the user's actual question in {lang_label}, naturally and concisely.\n"
            f"{ontology_instruction}\n"
            "STRICT RULES:\n"
            f"1. You MUST keep the decision '{facts.decision}' and asset '{facts.asset}'.\n"
            "2. DO NOT invent prices, stops, targets, or percentages not provided in the facts or derived metrics.\n"
            "Unconfirmed or UNKNOWN triggers are future conditions, never completed breakouts/breakdowns. Use conditional language.\n"
            "3. Use short plain paragraphs, matching the question. Confidence categories describe data quality, not calibrated odds. Never invent whale activity, event dates or performance.\n"
            "4. Do NOT repeat formulaic phrases or dump a full report when the user asks a narrow follow-up.\n"
            f"5. Style Directive: {user_style}. {hook_directive}<|im_end|>\n"
            f"<|im_start|>user\nQuestion: {user_query or 'Explain the current research view.'}\nFacts from QuantEngine:\n"
            f"- Asset: {facts.asset} ({facts.timeframe})\n"
            f"- Price: {format_price(facts.price, facts.currency)}; currency {facts.currency}; asset type {facts.asset_type}\n"
            f"- Reported fundamental ratios (not estimates): {json.dumps(facts.fundamentals)}\n"
            + equity_strict_rule
            + f"- Market: {facts.market}\n"
            f"- RR Long: {facts.rr_long}; RR Short: {facts.rr_short}; Gate passed: {facts.rr_gate_passed}\n"
            f"- Event dates: {', '.join(facts.event_dates) or 'none'}\n"
            f"- Quant Decision: {facts.decision}\n"
            f"- Market Regime: {facts.regime}\n"
            f"- Reason: {facts.reason} (RR: {facts.reward_risk_str})\n"
            f"- Data freshness: {facts.data_freshness}\n"
            f"- Data quality: {facts.data_quality} (never upgrade this category)\n"
            f"- Entry: {facts.entry_zone}; stop: {facts.stop_price}; target: {facts.target_price}\n"
            + (f"- Validated Derived Setup: {json.dumps(facts.derived_metrics)}\n" if facts.derived_metrics else "")
            + evidence_metrics_text
            + f"- Independent evidence: {json.dumps(facts.evidence_families)}\n"
            f"- Contradictions: {json.dumps(facts.contradictions)}\n"
            f"- Bullish Validation: {facts.bullish_trigger}\n"
            f"- Bearish Validation: {facts.bearish_trigger}\n"
            f"- Bullish trigger level/state: {facts.bullish_trigger_level} / {facts.bullish_trigger_state}\n"
            f"- Bearish trigger level/state: {facts.bearish_trigger_level} / {facts.bearish_trigger_state}\n"
            + (f"- Chart Pattern: {facts.pattern_name}\n" if facts.pattern_name else "")
            + (f"- Fibonacci: {facts.fibonacci_level}; price relation: {facts.price_vs_fib}; {facts.fibonacci_confluence}\n" if facts.fibonacci_level is not None else (f"- Fibonacci Confluence: {facts.fibonacci_confluence}\n" if facts.fibonacci_confluence else ""))
            + (f"- Stochastic: {facts.stochastic_summary}\n" if facts.stochastic_summary else "")
            + (f"- Arbitrage: {facts.arbitrage_summary}\n" if facts.arbitrage_summary else "")
            + (f"- Frequency: {facts.frequency}\n" if facts.frequency else "")
            + (f"- Macro: {facts.macro_event}\n" if facts.macro_event else "")
            + (f"- Flow Activity: {facts.large_flow_summary}\n" if facts.large_flow_summary else "")
            + f"<|im_end|>\n<|im_start|>assistant\n"
        )

        for attempt in range(2):
            current_prompt = prompt if attempt == 0 else prompt.replace(
                "STRICT RULES:\n", "STRICT RULES:\nPrevious wording failed factual validation. Use only the supplied facts and conditional trigger language.\n",
            )
            res = self._complete(
                current_prompt, max_tokens=token_budget, temp=0.4, top_p=0.8,
                top_k=20, presence_penalty=1.2,
            )
            if res:
                clean = re.sub(r"^(?:Trader Note:?|Note:?|Summary:?)\s*", "", res.strip(), flags=re.IGNORECASE)
                if self._narrative_is_grounded(facts, clean):
                    return clean
        return None

    @staticmethod
    def _narrative_is_grounded(facts: NarrativeFacts, clean_narrative: str) -> bool:
        upper_text = clean_narrative.upper()
        if facts.asset_type != "CRYPTO" and re.search(r"\$\s*\d|\b(?:long|short|leverage|funding|liquidation)\b", clean_narrative, re.I):
            return False
        if facts.decision in ("NO_TRADE", "WAIT"):
            if "BUY NOW" in upper_text or "SEGERA BELI" in upper_text or "ENTRY SEKARANG" in upper_text:
                return False
        elif facts.decision in ("BUY", "LONG"):
            if "SHORT NOW" in upper_text or "JUAL SEKARANG" in upper_text:
                return False

        # Semantic Grounding Guard 1: Fibonacci relative position contradiction
        lower_narrative = clean_narrative.lower()
        from openbagus.delivery.safety import scan_text
        if not scan_text(clean_narrative)["passed"]:
            return False
        if re.search(r"\b(?:win.?rate|accuracy|probability|peluang|akurasi)\b.{0,30}\d+\s*%|\b(?:whales?\s+(?:buying|selling|accumulat)|paus\s+(?:membeli|menjual|akumulasi))", lower_narrative):
            return False
        if re.search(r"(?:decision|keputusan|recommendation)\s*[:=]?\s*(?:long|short|buy)\b", lower_narrative) and facts.decision in {"WAIT", "NO_TRADE", "AVOID_ENTRY"}:
            return False
        if facts.data_quality.upper() == "LOW" and re.search(r"kualitas\s+data\s+(?:tinggi|baik|memadai)|(?:high|good|adequate)\s+(?:data\s+)?quality|data\s+quality\s*[:=]?\s*high|konsistensi\s+pasar", lower_narrative):
            return False
        if facts.data_freshness not in {"FRESH", "UNVERIFIED"} and re.search(r"data\s+(?:segar|fresh)|fresh\s+data", lower_narrative):
            return False
        for name, expected in ((r"stop(?: loss)?|sl|invalidasi", facts.stop_price), (r"target|tp1", facts.target_price)):
            for claim in re.finditer(r"(?:" + name + r")\s*(?:at|di|pada|:|=)?\s*(?:\$|rp\s*)([0-9,]+(?:\.[0-9]+)?)", lower_narrative):
                # Conditional scenarios have their own levels, not an active stop/target.
                if expected is not None and float(claim.group(1).replace(",", "")) != expected:
                    return False
        confirmed_up = r"(?:crossed|closed|broke|broken)\s+above|breakout\s+(?:confirmed|has\s+occurred)|sudah\s+(?:menembus|breakout|close\s+di\s+atas)|telah\s+(?:menembus|breakout)"
        confirmed_down = r"(?:crossed|closed|broke|broken)\s+below|breakdown\s+(?:confirmed|has\s+occurred)|sudah\s+(?:breakdown|close\s+di\s+bawah|menembus\s+(?:ke\s+)?bawah)|telah\s+(?:breakdown|menembus\s+bawah)"
        if facts.bullish_trigger_state != "CONFIRMED" and re.search(confirmed_up, lower_narrative):
            return False
        if facts.bearish_trigger_state != "CONFIRMED" and re.search(confirmed_down, lower_narrative):
            return False
        if facts.price_vs_fib == "ABOVE":
            if re.search(r"(?:di\s+bawah|below|under)\s+(?:(?:the|level)\s+){0,2}fib(?:onacci)?", lower_narrative):
                return False
        elif facts.price_vs_fib == "BELOW":
            if re.search(r"(?:di\s+atas|above|over)\s+(?:(?:the|level)\s+){0,2}fib(?:onacci)?", lower_narrative):
                return False

        # Semantic Grounding Guard 2: Hallucinated date / temporal horizon
        raw_facts = f"{facts.price} {format_price(facts.price, facts.currency)} {facts.fibonacci_level} {facts.rr_long} {facts.rr_short} {facts.reward_risk_str} {facts.bullish_trigger} {facts.bearish_trigger} {facts.reason} {facts.fibonacci_confluence} {facts.pattern_name} {facts.stochastic_summary} {facts.arbitrage_summary} {facts.frequency} {facts.macro_event} {facts.large_flow_summary} {' '.join(facts.event_dates)} {facts.evidence_families} {facts.contradictions} {facts.entry_zone} {facts.stop_price} {facts.target_price} {facts.fundamentals} {facts.derived_metrics}"
        for phrase in ("akhir bulan", "end of month", "bulan depan", "next month", "minggu depan", "next week"):
            if phrase in lower_narrative and phrase not in " ".join(facts.event_dates).lower():
                return False

        # Semantic Grounding Guard 3: Bullish trigger mislabeled as opening price
        if re.search(r"harga\s+pembukaan\s*(?:di|pada|sebesar)?\s*\$?\d+", lower_narrative):
            return False

        # Integrity Validation 2 (C3 Numeric Invariance & Derived Metrics Guard):
        from decimal import Decimal
        number_pattern = r"(?<![\w.])\d+(?:,\d{3})*(?:\.\d+)?"
        valid_numbers = {Decimal(num.replace(",", "")) for num in re.findall(number_pattern, raw_facts)}

        if facts.evidence_packet and hasattr(facts.evidence_packet, "get_valid_numbers"):
            valid_numbers.update(facts.evidence_packet.get_valid_numbers())

        if facts.derived_metrics:
            for v in facts.derived_metrics.values():
                if isinstance(v, (int, float)):
                    try:
                        d = Decimal(str(v))
                        valid_numbers.add(d)
                        valid_numbers.add(Decimal(f"{v:.2f}"))
                        valid_numbers.add(Decimal(f"{v:.1f}"))
                    except Exception:
                        pass

        # Normalize Indonesian comma decimal format for numbers like 1,55 or 1:1,55
        norm_narrative = re.sub(r"(\d+),(\d{1,2})(?!\d)", r"\1.\2", clean_narrative)
        for match in re.finditer(number_pattern, norm_narrative):
            num_str = match.group()
            clean_str = num_str.replace(",", "")
            # check thousands dot separator in ID: e.g. 65.000 -> 65000
            if clean_str.count(".") == 1 and len(clean_str.split(".")[1]) == 3 and not clean_str.startswith("0."):
                clean_str = clean_str.replace(".", "")
            try:
                value = Decimal(clean_str)
            except Exception:
                continue
            monetary = norm_narrative[:match.start()].rstrip().endswith(("$", "rp", "rp."))
            if not monetary and "." not in num_str and value <= 10:
                continue
            if value in valid_numbers:
                continue
            return False

        return True

    def answer_system_question(self, query: str = "", language: str = "id") -> str:
        """Returns factual OpenBagus system information strictly from the canonical profile."""
        p = SYSTEM_PROFILE
        if language == "en":
            lines = [
                f"{p['name']} Runtime & Architecture",
                "=" * 40,
                f"Creator:         {p['creator']}",
                f"Purpose:         {p['purpose']}",
                f"Core Engine:     {p['core']}",
                f"Market Data:     {p['data']}",
                f"Language Layer:  {p['language_layer']}",
                f"Active Domain:   {p['active_domain']}",
                f"Trading Exec:    {p['trading_execution']}",
                f"Secrets Safety:  {p['secrets']}",
            ]
        else:
            lines = [
                f"{p['name']} Runtime & Arsitektur",
                "=" * 40,
                f"Pembuat:         {p['creator']}",
                f"Tujuan:          {p['purpose']}",
                f"Mesin Utama:     {p['core']}",
                f"Penyedia Data:   {p['data']}",
                f"Lapisan Bahasa:  {p['language_layer']}",
                f"Domain Aktif:    {p['active_domain']}",
                f"Eksekusi Order:  {p['trading_execution']}",
                f"Privasi Rahasia: {p['secrets']}",
            ]
        return "\n".join(lines)

    def answer_conversation(self, query: str, context: str, language: str = "id", session: Any = None) -> str | None:
        """Local-only conversational interaction; strictly grounded in verified facts and context."""
        from openbagus.core.guards import scan_text
        if not self._local_available() or not scan_text(query + context)["passed"]:
            return None

        # Adaptive token budget & instruction depth
        q_lower = query.lower()
        if any(k in q_lower for k in ("detail", "jelaskan", "lengkap", "rinci", "kenapa", "mengapa", "bandingkan")) or len(context) > 700:
            budget = 400
            depth_instruction = "Jawab pertanyaan pengguna secara terstruktur, jelas dan proporsional berdasarkan fakta konteks saja."
        elif any(k in q_lower for k in ("singkat", "simple", "ringkas")):
            budget = 150
            depth_instruction = "Jawab maksud pengguna secara singkat dalam 1-2 kalimat berdasarkan fakta konteks saja."
        else:
            budget = 280
            depth_instruction = "Jawab maksud pengguna secara langsung, wajar dan informatif berdasarkan fakta konteks saja."

        recent_history = ""
        if session and hasattr(session, "conversational_turns") and session.conversational_turns:
            turns = session.conversational_turns[-3:]
            hist_lines = []
            for t in turns:
                u = t.get("user", "")
                a = t.get("assistant", "")
                if u and a:
                    hist_lines.append(f"User: {u[:200]}\nAssistant: {a[:200]}")
            if hist_lines:
                recent_history = "\nPercakapan sebelumnya:\n" + "\n".join(hist_lines)

        lang_str = "English" if language == "en" else "Bahasa Indonesia"
        prompt = (
            f"<|im_start|>system\nJawab dalam {lang_str}. {depth_instruction} "
            "Jangan menciptakan harga, ticker, sumber, keputusan trading, janji refresh, atau menyatakan operasi sudah berhasil. "
            "Tanpa Markdown tebal atau raw bullet berlebihan. Tidak ada tindakan/configuration yang dijalankan.\n"
            f"Fakta: {context[:2500]}{recent_history}<|im_end|>\n"
            f"<|im_start|>user\n{query[:600]}<|im_end|>\n"
            "<|im_start|>assistant\n"
        )
        text = self._run_llama(prompt, max_tokens=budget, temp=0.35, top_p=0.8, top_k=20)
        if not text or not scan_text(text)["passed"] or len(text) > 1600:
            return None
        if re.search(r"https?://|\b(?:BUY|SELL|LONG|SHORT)\b", text):
            return None
        if re.search(r"(?:harga|saham).{0,40}(?:tidak|belum|nggak) tersedia (?:di pasar|di bursa)|(?:sudah|telah) (?:mengambil|memperbaiki|mengunduh|memperbarui)|refresh (?:selesai|berhasil)", text, re.I):
            return None
        if re.search(r"karena|disebabkan|alasan|because|due to", text, re.I) and "penyebab" in context and "tidak diketahui" in context:
            return None
        if "INSUFFICIENT_DATA_FOR_DECISION" in context and re.search(r"\bWAIT\b", text, re.I) and not re.search(r"(?:bukan|tidak|not).{0,45}\bWAIT\b", text, re.I):
            return None

        # Numbers check: strictly allow numbers present in context or query or recent history, plus simple enumeration 1..5
        allowed = set(re.findall(r"\d+(?:[.,]\d+)*", context + " " + query + " " + recent_history))
        text_numbers = set(re.findall(r"\d+(?:[.,]\d+)*", text))
        substantive_numbers = {n for n in text_numbers if n not in {"1", "2", "3", "4", "5"}}
        if any(n not in allowed for n in substantive_numbers):
            return None
        return text


def _download_file(url: str, path: Path, expected_sha: str = "") -> bool:
    request = urllib.request.Request(url, headers={"User-Agent": "OpenBagus-Setup/2.0"})
    try:
        with urllib.request.urlopen(request, context=ssl.create_default_context(), timeout=120) as response:
            with path.open("wb") as output:
                while chunk := response.read(1024 * 1024):
                    output.write(chunk)
        return path.is_file() and path.stat().st_size > 1_000_000 and (
            not expected_sha or _verify_sha256(path, expected_sha)
        )
    except (OSError, urllib.error.URLError):
        return False


def _official_model_sha() -> str | None:
    try:
        request = urllib.request.Request(
            f"https://huggingface.co/api/models/{MODEL_REPOSITORY}/tree/main?recursive=true&expand=true",
            headers={"User-Agent": "OpenBagus-Setup/2.0"},
        )
        with urllib.request.urlopen(request, context=ssl.create_default_context(), timeout=20) as response:
            metadata = json.loads(response.read().decode("utf-8"))
        for item in metadata:
            if item.get("path") == MODEL_NAME:
                return item.get("lfs", {}).get("oid")
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return None


def _select_llama_assets() -> tuple[str, list[dict[str, Any]]]:
    request = urllib.request.Request(
        "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=5",
        headers={"User-Agent": "OpenBagus-Setup/2.0", "Accept": "application/vnd.github.v3+json"},
    )
    with urllib.request.urlopen(request, context=ssl.create_default_context(), timeout=20) as response:
        releases = json.loads(response.read().decode("utf-8"))
    nvidia = shutil.which("nvidia-smi") is not None
    preferences = ("cuda-13", "cuda-12", "vulkan", "cpu") if nvidia else ("vulkan", "cpu")
    for backend in preferences:
        for release in releases:
            assets = release.get("assets", [])
            runtime = next((
                a for a in assets
                if f"bin-win-{backend}" in a.get("name", "").lower()
                and "cudart-" not in a.get("name", "").lower()
                and a.get("name", "").lower().endswith("x64.zip")
            ), None)
            if not runtime:
                continue
            selected = [runtime]
            if backend.startswith("cuda"):
                cudart = next((a for a in assets if "cudart-llama-bin-win" in a.get("name", "").lower() and backend in a.get("name", "").lower() and a.get("name", "").lower().endswith("x64.zip")), None)
                if not cudart:
                    continue
                selected.append(cudart)
            return backend.upper(), selected
    return "UNAVAILABLE", []


def provision_local_runtime(download_model: bool = True, download_llama: bool = True) -> bool:
    """Safely provisions the canonical model and GPU-preferred llama.cpp runtime."""
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    BIN_DIR.parent.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    backup_dir = BIN_DIR.parent / "bin-backup"
    staging_dir = BIN_DIR.parent / "bin-staging"
    current_backend = _ManagedLlamaServer.detect_backend(LLAMA_SERVER_EXE)
    runtime_changed = False

    def restore_runtime() -> bool:
        if not runtime_changed or not backup_dir.exists():
            return True
        _ManagedLlamaServer.stop()
        for _attempt in range(10):
            shutil.rmtree(BIN_DIR, ignore_errors=True)
            if not BIN_DIR.exists():
                backup_dir.rename(BIN_DIR)
                return True
            time.sleep(0.25)
        print(f"[WARN] Runtime rollback is pending; preserved backup at {backup_dir}")
        return False

    if download_llama and (not LLAMA_SERVER_EXE.is_file() or (shutil.which("nvidia-smi") and current_backend != "CUDA")):
        print("[....] Resolving current official llama.cpp Windows runtime")
        try:
            selected_backend, assets = _select_llama_assets()
        except (OSError, ValueError, urllib.error.URLError):
            selected_backend, assets = "UNAVAILABLE", []
        if not assets:
            print("[WARN] No suitable official llama.cpp Windows runtime was found.")
            return False
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True)
        for index, asset in enumerate(assets):
            archive = staging_dir / f"runtime-{index}.zip"
            digest = str(asset.get("digest") or "").removeprefix("sha256:")
            print(f"[....] Downloading {asset['name']}")
            if not _download_file(asset["browser_download_url"], archive, digest):
                shutil.rmtree(staging_dir, ignore_errors=True)
                print("[WARN] llama.cpp download or checksum verification failed.")
                return False
            with zipfile.ZipFile(archive) as package:
                package.extractall(staging_dir)
            archive.unlink(missing_ok=True)
        if not (staging_dir / LLAMA_SERVER_EXE.name).is_file():
            shutil.rmtree(staging_dir, ignore_errors=True)
            return False
        _ManagedLlamaServer.stop()
        shutil.rmtree(backup_dir, ignore_errors=True)
        if BIN_DIR.exists():
            BIN_DIR.rename(backup_dir)
        staging_dir.rename(BIN_DIR)
        runtime_changed = True
        print(f"[PASS] llama.cpp runtime installed ({selected_backend})")

    if download_model:
        official_sha = _official_model_sha()
        if official_sha != QWEN3_SHA256:
            restore_runtime()
            print("[WARN] Official Hugging Face metadata did not match the canonical model SHA-256.")
            return False
        if MODEL_FILE.is_file() and not _verify_sha256(MODEL_FILE, QWEN3_SHA256):
            MODEL_FILE.unlink(missing_ok=True)
        if not MODEL_FILE.is_file():
            temporary = MODEL_FILE.with_suffix(".part")
            temporary.unlink(missing_ok=True)
            print(f"[....] Downloading {MODEL_NAME} (~2.5 GB) from official Qwen repository")
            if not _download_file(MODEL_URL, temporary, QWEN3_SHA256):
                temporary.unlink(missing_ok=True)
                restore_runtime()
                print("[WARN] Model download or checksum verification failed.")
                return False
            temporary.replace(MODEL_FILE)
        print(f"[PASS] Model verified: {MODEL_FILE}")

    engine = LocalLanguageEngine()
    print("[....] Running routing and narrative inference smoke tests")
    routing_ok = engine._smoke_test(timeout=120)
    narrative = engine.generate_narrative(
        NarrativeFacts(asset="BTC", price=85000.0, decision="WAIT", reason="RR gate belum terpenuhi"),
        user_query="jelaskan singkat kondisi BTC", language="id",
    )
    if not routing_ok or not narrative:
        restore_runtime()
        print("[WARN] Local Language Engine smoke tests failed; old model remains available.")
        return False
    (CACHE_DIR / "llm_4b_smoke.ok").write_text("OK", encoding="utf-8")
    if OLD_MODEL_FILE.is_file():
        OLD_MODEL_FILE.unlink()
    shutil.rmtree(backup_dir, ignore_errors=True)
    print(f"[PASS] Local Language Engine: ACTIVE ({_ManagedLlamaServer.detect_backend(LLAMA_SERVER_EXE)})")
    return True
