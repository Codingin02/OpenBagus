from pathlib import Path
import os
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules, collect_data_files, copy_metadata

root = Path(SPECPATH).parents[1]
datas = [(str(root / "LICENSE"), ".")]
datas += collect_data_files("openbagus.domains.equities", includes=["idx_universe.json"])
binaries = []
hidden = collect_submodules("openbagus") + collect_submodules("openbagus_finance")
for package in (
    "piper",
    "faster_whisper",
    "onnxruntime",
    "ctranslate2",
    "sounddevice",
    "glfw",
    "moderngl",
    "pyrr",
    "glcontext",
    "pygltflib",
    "webview",
    "bottle",
    "clr_loader",
    "pythonnet",
    "lightweight_charts",
    "edge_tts",
    "aiohttp",
    "av",
):
    data, libs, imports = collect_all(package)
    datas += data
    binaries += libs
    hidden += imports
for directory in ("config", "schemas"):
    if (root / directory).is_dir():
        for item in (root / directory).rglob("*"):
            if item.is_file() and not any(word in item.name for word in (".local.", "_local.json", "_local.env")):
                datas.append((str(item), str(item.parent.relative_to(root))))
datas.append((str(root / "data/local_ai/voice_preferences.json"), "data/local_ai"))
ui_html = root / "openbagus" / "gui" / "ui.html"
if ui_html.is_file():
    datas.append((str(ui_html), "openbagus/gui"))
for asset_name in ("openbagus.ico", "openbagus.png"):
    asset_file = root / "assets" / asset_name
    if asset_file.is_file():
        datas.append((str(asset_file), "assets"))
runtime_assets = root / "assets" / "bagusmax" / "runtime"
if runtime_assets.is_dir():
    for glb_file in runtime_assets.glob("*.glb"):
        datas.append((str(glb_file), "assets/bagusmax/runtime"))
anim_assets = root / "assets" / "bagusmax" / "animations"
if anim_assets.is_dir():
    for anim_file in anim_assets.glob("*.json"):
        datas.append((str(anim_file), "assets/bagusmax/animations"))

# Bundle llama-server.exe and its runtime DLLs cleanly so end-users do not need external downloads or Ollama.
llama_dirs = [
    root / "runtime" / "llama_server",
    Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "OpenBagus" / "bin",
]
llama_dir = next((d for d in llama_dirs if (d / "llama-server.exe").is_file()), None)
if llama_dir is None:
    raise FileNotFoundError(f"llama-server.exe not found in any candidate directory: {llama_dirs}")
for item in llama_dir.iterdir():
    if item.is_file() and item.suffix.lower() in (".exe", ".dll"):
        binaries.append((str(item), "llama_server"))

# Bundle minimal CUDA 12 cuBLAS DLLs required by CTranslate2 / faster-whisper without bundling full Ollama/cuDNN bloat.
cublas_bin_candidates = [
    Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin",
    root / ".venv" / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin",
]
cublas_bin = next((d for d in cublas_bin_candidates if d.is_dir()), None)
if cublas_bin is not None:
    for dll_name in ("cublas64_12.dll", "cublasLt64_12.dll"):
        dll_path = cublas_bin / dll_name
        if dll_path.is_file():
            binaries.append((str(dll_path), "nvidia/cublas/bin"))

for name in ("piper-tts", "faster-whisper", "ctranslate2", "onnxruntime", "sounddevice", "pywebview", "edge-tts", "av"):
    try:
        datas += copy_metadata(name)
    except Exception:
        pass
analysis = Analysis([str(root / "packaging/windows/entrypoint.py")], pathex=[str(root)],
                    binaries=binaries, datas=datas, hiddenimports=hidden,
                    excludes=["torch", "tensorflow", "PySide6", "PyQt5", "IPython", "tkinter"],
                    noarchive=False)
icon_path = str(root / "assets" / "openbagus.ico") if (root / "assets" / "openbagus.ico").is_file() else None
archive = PYZ(analysis.pure)
exe_gui = EXE(archive, analysis.scripts, [], exclude_binaries=True, name="OpenBagus", console=False, icon=icon_path)
exe_cli = EXE(archive, analysis.scripts, [], exclude_binaries=True, name="OpenBagus-CLI", console=True, icon=icon_path)
package = COLLECT(exe_gui, exe_cli, analysis.binaries, analysis.datas, strip=False, upx=False, name="OpenBagus")
