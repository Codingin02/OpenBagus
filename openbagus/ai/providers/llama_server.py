"""Native llama.cpp loopback provider with GPU acceleration."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Iterator

from openbagus.ai.providers.base import (
    BaseModelProvider,
    ChatCompletionChunk,
    ChatCompletionResponse,
    ChatMessage,
    ToolCall,
    ToolDefinition,
)
from openbagus.intelligence.local_language import (
    MODEL_NAME,
    _ManagedLlamaServer,
    get_canonical_model_file,
    get_llama_server_exe,
)


class LlamaServerProvider(BaseModelProvider):
    """Unified local loopback inference provider using llama-server with CUDA/CPU."""

    def __init__(
        self,
        server_bin: Path | None = None,
        model_path: Path | None = None,
        think: bool = False,
        context_window: int = 8192,
        keep_alive: str = "30m",
    ) -> None:
        self.server_bin = server_bin or get_llama_server_exe()
        self.model_path = model_path or get_canonical_model_file()
        self.model = self.model_path.name if self.model_path else MODEL_NAME
        self.think = think
        self.context_window = context_window
        self.keep_alive = keep_alive
        self._port: int | None = None
        self._backend: str = "UNKNOWN"
        self.last_generation: dict[str, Any] | None = None

    def get_provider_name(self) -> str:
        backend = self._backend if self._backend != "UNKNOWN" else _ManagedLlamaServer.detect_backend(self.server_bin)
        return f"LLAMA_CPP_{backend}"

    def is_available(self) -> bool:
        return self.server_bin.is_file() and self.model_path.is_file()

    def is_model_warm(self) -> bool:
        proc = _ManagedLlamaServer._process
        port = _ManagedLlamaServer._port or self._port
        is_ext = bool(getattr(_ManagedLlamaServer, "_external", False))
        if (not is_ext and (proc is None or proc.poll() is not None)) or not port:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def unload_model(self) -> None:
        """Unified single-model server stays resident in VRAM across FAST/DEEP switches."""
        return

    def get_model_info(self) -> dict[str, Any]:
        return {
            "model_name": self.model_path.name if self.model_path else MODEL_NAME,
            "model_path": str(self.model_path),
            "backend": self.get_provider_name(),
            "provider": "llama-server",
            "base_url": f"http://127.0.0.1:{self._port}" if self._port else None,
            "think": self.think,
            "keep_alive": self.keep_alive,
            "gpu_layers": "all" if "CUDA" in self.get_provider_name() or "VULKAN" in self.get_provider_name() else 0,
            "is_warm": self.is_model_warm(),
            "context_window": self.context_window,
            "quantization": "Q4_K_M",
            "local_loopback": True,
            "last_generation": self.last_generation,
        }

    def _ensure_server(self, timeout: float = 90.0) -> int:
        if not self.is_available():
            raise RuntimeError(f"Llama server binary or model not found: bin={self.server_bin}, model={self.model_path}")
        res = _ManagedLlamaServer.ensure(self.server_bin, self.model_path, timeout=timeout)
        if not res:
            raise RuntimeError("Failed to initialize local llama-server loopback process")
        port, backend = res
        self._port = port
        self._backend = backend
        return port

    def check_health(self) -> dict[str, Any]:
        """Queries /health on the local llama-server instance."""
        if not self._port:
            try:
                self._ensure_server(timeout=5.0)
            except Exception as e:
                return {"status": "offline", "error": str(e)}
        url = f"http://127.0.0.1:{self._port}/health"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def check_slots(self) -> list[dict[str, Any]]:
        """Queries /slots on the local llama-server instance."""
        if not self._port:
            try:
                self._ensure_server(timeout=5.0)
            except Exception:
                return []
        url = f"http://127.0.0.1:{self._port}/slots"
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, list) else data.get("slots", [])
        except Exception:
            return []

    def generate(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        stream: bool = False,
        timeout: float = 120.0,
    ) -> ChatCompletionResponse | Iterator[ChatCompletionChunk]:
        port = self._ensure_server(timeout=timeout)
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"

        payload: dict[str, Any] = {
            "model": self.model_path.name,
            "messages": [m.to_dict() for m in messages],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": stream,
            "chat_template_kwargs": {"enable_thinking": self.think},
        }
        if tools:
            payload["tools"] = [t.to_dict() for t in tools]
            payload["tool_choice"] = "auto"

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )

        t_start = time.perf_counter()
        if stream:
            return self._stream_response(req, timeout)

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if tools and (e.code == 400 or "tool" in err_body.lower() or "closing" in err_body.lower()):
                retry_payload = dict(payload)
                retry_payload.pop("tools", None)
                retry_payload.pop("tool_choice", None)
                req_retry = urllib.request.Request(
                    endpoint,
                    data=json.dumps(retry_payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req_retry, timeout=timeout) as resp_retry:
                        data = json.loads(resp_retry.read().decode("utf-8"))
                except Exception as retry_err:
                    raise RuntimeError(f"Llama server HTTP error {e.code}: {err_body}") from retry_err
            elif e.code == 503:
                raise RuntimeError(f"Llama server slots busy/unavailable (HTTP 503): {err_body}") from e
            elif e.code == 400:
                raise RuntimeError(f"Llama server context/argument error (HTTP 400): {err_body}") from e
            else:
                raise RuntimeError(f"Llama server HTTP error {e.code}: {e.reason} - {err_body}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if "timed out" in str(e).lower() or isinstance(e, TimeoutError):
                raise TimeoutError(f"Llama server timed out after {timeout}s: {e}") from e
            raise RuntimeError(f"Llama server connection error: {e}") from e

        choice = data.get("choices", [{}])[0]
        msg = choice.get("message", {})
        finish_reason = choice.get("finish_reason") or "stop"
        recovery = None
        remaining = timeout - (time.perf_counter() - t_start)
        if self.think and not (msg.get("content") or "").strip() and not msg.get("tool_calls") and finish_reason == "length" and remaining > 1:
            retry_payload = dict(payload)
            retry_payload["chat_template_kwargs"] = {"enable_thinking": False}
            retry_payload["max_tokens"] = min(max_tokens, 512)
            req_retry = urllib.request.Request(
                endpoint,
                data=json.dumps(retry_payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_retry, timeout=min(30.0, remaining)) as resp_retry:
                data = json.loads(resp_retry.read().decode("utf-8"))
            choice = data.get("choices", [{}])[0]
            msg = choice.get("message", {})
            finish_reason = choice.get("finish_reason") or "stop"
            recovery = "THINKING_LIMIT_FINALIZATION"

        content = msg.get("content") or ""
        thinking_trace = msg.get("reasoning_content") or ""
        if "<think>" in content:
            extracted = re.findall(r"<think>(.*?)</think>", content, flags=re.DOTALL)
            if extracted and not thinking_trace:
                thinking_trace = "\n".join(extracted).strip()
            content = re.sub(r"<think>.*?</think>\s*", "", content, flags=re.DOTALL).strip()

        latency = (time.perf_counter() - t_start) * 1000
        self.last_generation = {
            "model": data.get("model", self.model_path.name),
            "requested_think": self.think,
            "effective_think": False if recovery else self.think,
            "recovery": recovery,
            "finish_reason": finish_reason,
            "completion_tokens": data.get("usage", {}).get("completion_tokens"),
        }

        tool_calls: list[ToolCall] = []
        raw_tools = msg.get("tool_calls", [])
        for rt in raw_tools:
            fn = rt.get("function", {})
            name = fn.get("name", "")
            args_raw = fn.get("arguments", "{}")
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except Exception:
                args = {"raw": args_raw}
            tool_calls.append(ToolCall(
                id=rt.get("id", f"call_{len(tool_calls)}"),
                function_name=name,
                arguments=args if isinstance(args, dict) else {},
            ))

        resp_obj = ChatCompletionResponse(
            content=content,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            model=data.get("model", self.model_path.name),
            usage=data.get("usage", {}),
            provider_name=self.get_provider_name(),
            latency_ms=round(latency, 1),
        )
        resp_obj.thinking_trace = thinking_trace  # type: ignore[attr-defined]
        return resp_obj

    def _stream_response(self, req: urllib.request.Request, timeout: float) -> Iterator[ChatCompletionChunk]:
        req.add_header("Accept", "text/event-stream")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for line in resp:
                    decoded = line.decode("utf-8").strip()
                    if not decoded or not decoded.startswith("data: "):
                        continue
                    data_str = decoded[6:]
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_json = json.loads(data_str)
                        choice = chunk_json.get("choices", [{}])[0]
                        delta = choice.get("delta", {})
                        # Skip reasoning tokens in user-facing output stream
                        if delta.get("reasoning_content") and not delta.get("content"):
                            continue
                        text = delta.get("content", "")
                        finish = choice.get("finish_reason")
                        if text or finish:
                            yield ChatCompletionChunk(delta_content=text, finish_reason=finish)
                    except Exception:
                        continue
        except Exception as e:
            yield ChatCompletionChunk(delta_content=f"\n[Kesalahan Streaming Model: {e}]", finish_reason="error")
