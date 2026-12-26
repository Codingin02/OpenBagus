"""Model provider discovery, registry and lifecycle manager.

Standardized on one strongest local GGUF model (Qwen3-4B-Q4_K_M.gguf)
served via loopback llama-server, with FAST (think=False) and
DEEP_REASONING (think=True) toggled per request on the same warm VRAM instance.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from openbagus.ai.providers.base import BaseModelProvider
from openbagus.ai.providers.fallback import DeterministicFallbackProvider
from openbagus.ai.providers.llama_server import LlamaServerProvider
from openbagus.ai.providers.ollama import OLLAMA_FAST_MODEL, OllamaProvider
from openbagus.ai.providers.openai_compat import OpenAICompatibleProvider
from openbagus.ai.runtime.hardware import HardwareDetector

logger = logging.getLogger(__name__)


class ProviderManager:
    """Manages local llama-server provider discovery and FAST/DEEP reasoning toggles."""

    _instance: ProviderManager | None = None

    def __init__(self) -> None:
        self._provider: BaseModelProvider | None = None
        self._active_type: str = "AUTO"
        self._current_mode: str = "FAST"
        self.detector = HardwareDetector()

        # Typed FAST and DEEP accessors sharing the same warm llama-server model
        self._fast_provider: LlamaServerProvider | None = None
        self._deep_provider: LlamaServerProvider | None = None

    @classmethod
    def get_instance(cls) -> ProviderManager:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def get_fast_provider(self) -> LlamaServerProvider:
        """Return the FAST llama-server provider (Qwen3-4B-Q4_K_M, think=False)."""
        if self._fast_provider is None:
            self._fast_provider = LlamaServerProvider(think=False, context_window=8192)
        return self._fast_provider

    def get_deep_provider(self) -> LlamaServerProvider:
        """Return the DEEP llama-server provider (Qwen3-4B-Q4_K_M, think=True)."""
        if self._deep_provider is None:
            self._deep_provider = LlamaServerProvider(think=True, context_window=8192)
        return self._deep_provider

    def switch_to_fast(self) -> BaseModelProvider:
        """Switch active provider to FAST mode on the unified llama-server model."""
        fast = self.get_fast_provider()
        if fast.is_available():
            self._provider = fast
            self._active_type = fast.get_provider_name()
            self._current_mode = "FAST"
            return fast

        ollama_fast = OllamaProvider(model=OLLAMA_FAST_MODEL, think=False, keep_alive="30m", context_window=4096)
        if ollama_fast.is_available():
            self._provider = ollama_fast
            self._active_type = "OLLAMA_FAST"
            self._current_mode = "FAST"
            return ollama_fast

        self._provider = DeterministicFallbackProvider()
        self._active_type = "FALLBACK"
        self._current_mode = "FAST"
        return self._provider

    def switch_to_deep(self) -> BaseModelProvider:
        """Switch active provider to DEEP_REASONING mode on the unified llama-server model."""
        deep = self.get_deep_provider()
        if deep.is_available():
            self._provider = deep
            self._active_type = deep.get_provider_name()
            self._current_mode = "DEEP_REASONING"
            return deep

        ollama_fast = OllamaProvider(model=OLLAMA_FAST_MODEL, think=True, keep_alive="30m", context_window=4096)
        if ollama_fast.is_available():
            self._provider = ollama_fast
            self._active_type = "OLLAMA_DEEP"
            self._current_mode = "DEEP_REASONING"
            return ollama_fast

        self._provider = DeterministicFallbackProvider()
        self._active_type = "FALLBACK"
        self._current_mode = "DEEP_REASONING"
        return self._provider

    def get_provider(self) -> BaseModelProvider:
        if self._provider is None:
            self._provider = self._auto_discover()
        return self._provider

    def _auto_discover(self) -> BaseModelProvider:
        custom_endpoint = os.environ.get("OPENBAGUS_LLM_ENDPOINT")
        if custom_endpoint:
            p = OpenAICompatibleProvider(
                base_url=custom_endpoint,
                model=os.environ.get("OPENBAGUS_LLM_MODEL", "default"),
                api_key=os.environ.get("OPENBAGUS_LLM_KEY"),
                provider_label="CUSTOM_REMOTE_ENDPOINT",
            )
            if p.is_available():
                self._active_type = "CUSTOM_REMOTE"
                return p

        fast = self.get_fast_provider()
        if fast.is_available():
            self._active_type = fast.get_provider_name()
            self._current_mode = "FAST"
            return fast

        self._active_type = "FALLBACK"
        return DeterministicFallbackProvider()

    def switch_provider(self, provider_type: str, **kwargs: Any) -> BaseModelProvider:
        pt = provider_type.upper().strip()
        if pt in {"FAST", "OLLAMA_FAST"}:
            return self.switch_to_fast()
        elif pt in {"DEEP", "DEEP_REASONING", "OLLAMA_DEEP"}:
            return self.switch_to_deep()
        elif pt in {"LLAMA", "LLAMA_CPP", "LOCAL"}:
            p = LlamaServerProvider(
                server_bin=kwargs.get("server_bin"),
                model_path=kwargs.get("model_path"),
                think=bool(kwargs.get("think", False)),
            )
        elif pt in {"OLLAMA"}:
            p = OllamaProvider(
                base_url=kwargs.get("base_url", "http://127.0.0.1:11434"),
                model=kwargs.get("model", OLLAMA_FAST_MODEL),
                think=kwargs.get("think", False),
                keep_alive=kwargs.get("keep_alive", "30m"),
            )
        elif pt in {"OPENAI_OFFICIAL", "OPENAI"}:
            from openbagus.ai.providers.openai_provider import OpenAIProvider
            p = OpenAIProvider(
                api_key=kwargs.get("api_key"),
                default_model=kwargs.get("model", "gpt-4o-mini"),
            )
        elif pt in {"GEMINI", "GEMINI_OFFICIAL"}:
            from openbagus.ai.providers.gemini_provider import GeminiProvider
            p = GeminiProvider(
                api_key=kwargs.get("api_key"),
                default_model=kwargs.get("model", "gemini-2.5-flash"),
            )
        elif pt in {"REMOTE", "CUSTOM", "OPENAI_COMPAT"}:
            p = OpenAICompatibleProvider(
                base_url=kwargs.get("base_url", "http://127.0.0.1:8000/v1"),
                model=kwargs.get("model", "default"),
                api_key=kwargs.get("api_key"),
            )
        elif pt in {"FALLBACK", "DETERMINISTIC"}:
            p = DeterministicFallbackProvider()
        else:
            raise ValueError(f"Unknown provider type: {provider_type}")

        self._provider = p
        self._active_type = pt
        return p

    def get_status(self) -> dict[str, Any]:
        p = self.get_provider()
        hw = self.detector.detect()
        fast = self.get_fast_provider()
        deep = self.get_deep_provider()
        is_warm = fast.is_model_warm() if fast.is_available() else False
        return {
            "active_type": self._active_type,
            "current_mode": self._current_mode,
            "provider_name": p.get_provider_name(),
            "is_available": p.is_available(),
            "model_info": p.get_model_info(),
            "hardware": hw.to_dict(),
            "fast_model": {
                "model": fast.model,
                "is_available": fast.is_available(),
                "is_warm": is_warm,
            },
            "deep_model": {
                "model": deep.model,
                "is_available": deep.is_available(),
                "is_warm": is_warm,
            },
        }
