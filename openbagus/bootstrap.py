"""Windows application bootstrap and owned local-provider lifecycle."""

from __future__ import annotations

import ctypes
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def _show_error_dialog(message: str) -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.user32.MessageBoxW(None, message, "OpenBagus", 0x10)
    except Exception:
        pass


def main() -> int:
    if "--internal-companion-renderer" in sys.argv:
        port = 7432
        if "--port" in sys.argv:
            idx = sys.argv.index("--port")
            if idx + 1 < len(sys.argv):
                try:
                    port = int(sys.argv[idx + 1])
                except ValueError:
                    pass
        from openbagus.companion.renderer import run_renderer
        run_renderer(port=port)
        return 0

    frozen = bool(getattr(sys, "frozen", False))
    exe_stem = Path(sys.executable).stem.lower()
    is_cli_exe = exe_stem.endswith("-cli") or exe_stem == "openbagus-cli"
    is_diagnostics = "--diagnostics" in sys.argv
    is_shared = "--shared" in sys.argv
    cli_args = [a for a in sys.argv[1:] if a not in ("--gui", "--shared")]
    is_gui_mode = (
        "--gui" in sys.argv
        or (frozen and not is_cli_exe and not cli_args and not is_diagnostics and "--cli" not in sys.argv)
    )
    if "--cli" in sys.argv or is_diagnostics or is_cli_exe:
        is_gui_mode = False

    user_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "OpenBagus"
    logs = user_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)

    # In Windows windowed EXE builds (console=False), sys.stdout/sys.stderr are None.
    gui_log_stream = None
    if sys.stdout is None or sys.stderr is None:
        gui_log_stream = (logs / "gui_runtime.log").open("a", encoding="utf-8", errors="replace")
        if sys.stdout is None:
            sys.stdout = gui_log_stream
        if sys.stderr is None:
            sys.stderr = gui_log_stream

    print("OpenBagus | STARTING", flush=True)
    resources = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    app_dir = Path(sys.executable).parent if frozen else resources
    logging.basicConfig(filename=logs / "application.log", level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    report = {"state": "STARTING", "executable": sys.executable, "frozen": frozen}
    lock_file = None
    shell = None
    running_instance_detected = False
    try:
        if os.name == "nt" and not is_diagnostics and not is_shared:
            import msvcrt
            lock_file = (user_dir / "application.lock").open("a+b")
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                if is_gui_mode:
                    from openbagus.gui.app import send_focus_to_running_gui
                    if send_focus_to_running_gui(user_dir):
                        return 0
                running_instance_detected = True
                raise RuntimeError("OpenBagus sudah berjalan. Gunakan jendela yang tersedia.") from error
        elif os.name == "nt":
            # Probe whether the main OpenBagus instance already holds the lock (read-only)
            import msvcrt
            probe_lock = (user_dir / "application.lock").open("a+b")
            probe_lock.seek(0)
            try:
                msvcrt.locking(probe_lock.fileno(), msvcrt.LK_NBLCK, 1)
                msvcrt.locking(probe_lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                running_instance_detected = True
            finally:
                probe_lock.close()
        print("CONFIG_LOADING", flush=True)
        config_path = app_dir / "openbagus.json"
        config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
        default_voice = resources / "data/local_ai/voice_preferences.json"
        if not (user_dir / "voice_preferences.json").exists() and default_voice.is_file():
            shutil.copyfile(default_voice, user_dir / "voice_preferences.json")

        def _has_local_weights(root_dir: Path) -> bool:
            return root_dir.is_dir() and (
                (root_dir / "llm" / "fast" / "Qwen3-4B-Q4_K_M.gguf").is_file()
                or (root_dir / "Qwen3-4B-Q4_K_M.gguf").is_file()
                or (root_dir / "asr" / "faster_whisper" / "model.bin").is_file()
            )

        candidates: list[Path] = []
        if os.environ.get("OPENBAGUS_MODEL_DIR"):
            candidates.append(Path(os.environ["OPENBAGUS_MODEL_DIR"]))
        if config.get("model_root"):
            candidates.append(Path(config["model_root"]))
        candidates.extend([
            app_dir / "models",
            app_dir.parent.parent / "models",
            resources / "models",
            Path(__file__).resolve().parents[1] / "models",
            user_dir / "models",
            Path("E:/Projects/Tools Windows/OpenBagus/models"),
        ])
        chosen_models = next((c.resolve() for c in candidates if _has_local_weights(c)), None)
        if chosen_models is None:
            fallback_cfg = config.get("model_root") or str(app_dir / "models")
            raise FileNotFoundError(
                f"Direktori model tidak ditemukan atau belum berisi Qwen3-4B-Q4_K_M.gguf (dicek mulai: {fallback_cfg})"
            )
        os.environ["OPENBAGUS_MODEL_DIR"] = str(chosen_models)
        os.environ["HF_HUB_OFFLINE"] = "1"
        for name in ("OPENBAGUS_LLM_ENDPOINT", "OPENBAGUS_LLM_MODEL", "OPENBAGUS_LLM_KEY"):
            os.environ.pop(name, None)

        print("MODEL_DISCOVERY", flush=True)
        from openbagus.core.model_resolver import ModelResolver, get_model_resolver
        ModelResolver._instance = None
        resolver = get_model_resolver()
        resolver.configure_environment_caches()
        report["models"] = str(resolver.models_dir)

        from openbagus.intelligence.local_language import (
            _ManagedLlamaServer,
            get_canonical_model_file,
            get_llama_server_exe,
        )
        llama_exe = get_llama_server_exe()
        if not llama_exe.is_file():
            raise FileNotFoundError(f"Runtime llama-server tidak ditemukan: {llama_exe}")
        model_file = get_canonical_model_file()
        if not model_file.is_file():
            raise FileNotFoundError(f"File model GGUF tidak ditemukan: {model_file}")

        print("HARDWARE_CHECK", flush=True)
        from openbagus.ai.runtime.hardware import HardwareDetector
        report["hardware"] = HardwareDetector.detect().to_dict()
        print("PROVIDER_INITIALIZATION | memuat llama-server lokal...", flush=True)
        from openbagus.ai.providers.base import ChatMessage
        from openbagus.ai.providers.llama_server import LlamaServerProvider
        from openbagus.ai.providers.manager import ProviderManager
        from openbagus.voice.preferences import load_voice_preferences

        manager = ProviderManager.get_instance()
        manager._fast_provider = LlamaServerProvider(server_bin=llama_exe, model_path=model_file, think=False)
        manager._deep_provider = LlamaServerProvider(server_bin=llama_exe, model_path=model_file, think=True)
        preferred_mode = load_voice_preferences().default_mode
        provider = manager.switch_to_deep() if preferred_mode == "DEEP_REASONING" else manager.switch_to_fast()
        report.update(
            provider=provider.get_provider_name(),
            model=model_file.name,
            llama_server=str(llama_exe),
        )

        def _run_warmup_and_checks() -> dict[str, Any]:
            started = time.monotonic()
            probe_provider: Any = LlamaServerProvider(server_bin=llama_exe, model_path=model_file, think=False)
            probe = probe_provider.generate(
                [ChatMessage(role="user", content="Jawab 1 kata: siap")],
                max_tokens=16,
                timeout=90,
            )
            if not probe.content.strip() or probe.provider_name == "DETERMINISTIC_FALLBACK":
                raise RuntimeError("llama-server lokal belum menghasilkan respons inferensi yang valid.")

            host = f"http://127.0.0.1:{_ManagedLlamaServer._port}" if _ManagedLlamaServer._port else None
            from openbagus.data.registry import BinanceVisionCryptoProvider, YahooFinanceEquitiesProvider
            binance_ok, binance_detail = BinanceVisionCryptoProvider().health_check()
            yahoo_ok, yahoo_detail = YahooFinanceEquitiesProvider().health_check()
            if binance_ok and yahoo_ok:
                fin_label = "LIVE (Kripto) • Delay ~15m (Saham)"
            elif binance_ok:
                fin_label = "LIVE (Kripto)"
            elif yahoo_ok:
                fin_label = "DELAYED"
            else:
                fin_label = "OFFLINE"
            from openbagus.voice.audio_devices import AudioDeviceManager
            mic_st = AudioDeviceManager.get_microphone_status()[0]
            spk_st = "READY" if AudioDeviceManager.get_default_output_device() else "UNAVAILABLE"
            updates = {
                "provider": provider.get_provider_name(),
                "model": Path(probe.model or model_file.name).name,
                "host": host,
                "load_probe_seconds": round(time.monotonic() - started, 3),
                "crypto_data": "LIVE (Binance)" if binance_ok else "OFFLINE",
                "equities_data": "Delay ~15m (Yahoo IDX)" if yahoo_ok else "OFFLINE",
                "financial_data": fin_label,
                "data_provider_detail": f"Binance: {binance_detail} | Yahoo: {yahoo_detail}",
                "microphone": mic_st,
                "speaker": spk_st,
                "state": "READY" if (binance_ok or yahoo_ok) else "DEGRADED_READY",
                "warmup_done": True,
            }
            report.update(updates)
            (logs / "startup.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            return updates

        if is_gui_mode:
            from openbagus.voice.audio_devices import AudioDeviceManager
            report["microphone"] = AudioDeviceManager.get_microphone_status()[0]
            report["speaker"] = "READY" if AudioDeviceManager.get_default_output_device() else "UNAVAILABLE"
            report["state"] = "STARTING"
            report["warmup_done"] = False
            from openbagus.cli import OpenBagusShell
            shell = OpenBagusShell()
            shell.startup_report = dict(report)

            def _bg_warmup(notify: Any) -> None:
                try:
                    updates = _run_warmup_and_checks()
                    notify(updates)
                except Exception as exc:
                    err_upd = {"state": "DEGRADED_READY", "warmup_done": True, "error": str(exc)}
                    report.update(err_upd)
                    (logs / "startup.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                    notify(err_upd)

            from openbagus.gui.app import launch_desktop_gui
            return launch_desktop_gui(
                shell=shell,
                startup_report=report,
                warmup_callback=_bg_warmup,
                user_dir=user_dir,
                auto_launch_companion=True,
                start_hidden=True,
                auto_start_live=True,
            )

        # Reuse already-running local llama-server when launched from OpenBagus GUI (--shared)
        attached_shared = False
        if (is_shared or (is_diagnostics and running_instance_detected)) and (logs / "startup.json").is_file():
            try:
                prev_startup = json.loads((logs / "startup.json").read_text(encoding="utf-8"))
                prev_host = str(prev_startup.get("host") or "")
                if prev_host.startswith("http://127.0.0.1:"):
                    port_num = int(prev_host.rsplit(":", 1)[1].split("/", 1)[0])
                    if _ManagedLlamaServer.attach(port_num, llama_exe, model_file):
                        attached_shared = True
                        report.update(
                            host=prev_host,
                            attached_to_running=True,
                            state=prev_startup.get("state", "READY"),
                            financial_data=prev_startup.get("financial_data", "-"),
                            crypto_data=prev_startup.get("crypto_data", "-"),
                            equities_data=prev_startup.get("equities_data", "-"),
                        )
                        print(f"SHARED_ATTACH | terhubung ke llama-server aktif di {prev_host}", flush=True)
            except Exception:
                pass

        if is_diagnostics and running_instance_detected:
            from openbagus.voice.audio_devices import AudioDeviceManager
            report["microphone"] = AudioDeviceManager.get_microphone_status()[0]
            report["speaker"] = "READY" if AudioDeviceManager.get_default_output_device() else "UNAVAILABLE"
            report["logs_dir"] = str(logs)
            report["running_instance_detected"] = True
            try:
                from openbagus.companion.controller import CompanionController
                comp = CompanionController.get_instance()
                report["companion_connected"] = bool(comp._connect())
            except Exception:
                report["companion_connected"] = False
            print("=== OpenBagus Diagnostics (Live Read-Only) ===", flush=True)
            print(json.dumps(report, indent=2), flush=True)
            if frozen and sys.stdin and sys.stdin.isatty():
                try:
                    input("\nTekan Enter untuk menutup...")
                except (EOFError, KeyboardInterrupt):
                    pass
            return 0

        if not attached_shared:
            _run_warmup_and_checks()
        print("DATA_PROVIDER_HEALTH_CHECK", flush=True)
        print("VOICE_INITIALIZATION", flush=True)
        from openbagus.cli import OpenBagusShell
        shell = OpenBagusShell()
        shell.startup_report = report
        if not is_shared and not is_diagnostics:
            (logs / "startup.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        if is_diagnostics:
            print("=== OpenBagus Diagnostics ===", flush=True)
            print(json.dumps(report, indent=2), flush=True)
            if frozen and sys.stdin and sys.stdin.isatty():
                try:
                    input("\nTekan Enter untuk menutup...")
                except (EOFError, KeyboardInterrupt):
                    pass
        else:
            shell.use_rawinput = bool(sys.stdin and sys.stdin.isatty())
            shell.cmdloop()
        return 0
    except KeyboardInterrupt:
        print("\nOpenBagus dihentikan.", flush=True)
        return 0
    except Exception as error:
        report.update(state="BLOCKED", error_type=type(error).__name__, error=str(error))
        if not is_shared and not is_diagnostics:
            (logs / "startup.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"BLOCKED: {error}\nDiagnostik: {logs}", flush=True)
        if is_gui_mode:
            _show_error_dialog(f"OpenBagus gagal dibuka:\n\n{error}\n\nLog: {logs}")
        elif frozen and sys.stdin and sys.stdin.isatty():
            try:
                input("Tekan Enter untuk menutup...")
            except (EOFError, KeyboardInterrupt):
                pass
        return 1
    finally:
        if shell and shell.voice_session:
            shell.voice_session.stop()
        if shell and hasattr(shell, "_shutdown_live_services"):
            try:
                shell._shutdown_live_services()
            except Exception:
                pass
        try:
            from openbagus.intelligence.local_language import _ManagedLlamaServer
            _ManagedLlamaServer.stop()
        except Exception:
            pass
        if lock_file:
            lock_file.close()
        if gui_log_stream:
            gui_log_stream.close()


if __name__ == "__main__":
    raise SystemExit(main())
