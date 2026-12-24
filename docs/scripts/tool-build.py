#!/usr/bin/env python3
"""Build/run helper for Voice TTS. Standard library only - run it with any Python.

    python docs/scripts/tool-build.py             # set up (if needed) and launch
    python docs/scripts/tool-build.py --check     # set up and run the smoke test
    python docs/scripts/tool-build.py --package   # set up and build dist/VoiceTTS/
    python docs/scripts/tool-build.py --installer # wrap it in dist/VoiceTTS-cpu-<ver>-setup.exe
    python docs/scripts/tool-build.py --setup     # set up only

    python docs/scripts/tool-build.py --package --server-only   # dist/voice-tts: console,
                                                                # server + CLI, no window
    python docs/scripts/tool-build.py --smoke dist/voice-tts    # run a build offline as a
                                                                # server and read a sentence
    python docs/scripts/tool-build.py --smoke-installer dist/VoiceTTS-cpu-0.6.0-setup.exe
        # install silently into a temp dir, --smoke it, uninstall it. Like every
        # install, it stops a running VoiceTTS.exe first.
    python docs/scripts/tool-build.py --smoke dist/VoiceTTS/VoiceTTS.exe --device cpu
        # --device: run the engine there, and fail unless /api/status says it does

    --variant cpu|nvidia|amd picks the engine build and its venv (default cpu).
    python docs/scripts/tool-build.py --release-notes 0.5.0     # that version's CHANGELOG
                                                                # section, for the release

Every step is skipped when it is already done, so the second run is the fast one.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Each build variant runs on its own venv, from its own requirements file; the
# later files pull the earlier ones in with -r, and all of them feed the stamp.
#   cpu    - the torch-free ONNX engine on the CPU (the default, and Docker's)
#   nvidia - vieneu's PyTorch engine on CUDA (torch cu128, ~3 GB more)
#   amd    - the ONNX engine on DirectML (onnxruntime-directml in place of onnxruntime)
VARIANTS = {
    "cpu": (".venv", ("requirements.txt", "requirements-desktop.txt")),
    "nvidia": (".venv-nvidia", ("requirements.txt", "requirements-desktop.txt",
                                "requirements-nvidia.txt")),
    "amd": (".venv-amd", ("requirements.txt", "requirements-desktop.txt",
                          "requirements-amd.txt")),
}
# The amd build's runtime, pinned in requirements-amd.txt.
DIRECTML = "onnxruntime-directml"
VARIANT = "cpu"


def use_variant(name: str) -> None:
    """Point the venv and requirements globals at ``name``'s; every step reads them."""
    global VARIANT, VENV, PY, REQ_FILES, REQS, STAMP, MODEL_STAGE, EXE_ICON
    venv, reqs = VARIANTS[name]
    VARIANT = name
    VENV = ROOT / venv
    PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    REQ_FILES = tuple(ROOT / r for r in reqs)
    REQS = REQ_FILES[-1]
    STAMP = VENV / ".requirements-sha256"
    # Staged outside build/ and dist/: PyInstaller's --clean wipes both.
    MODEL_STAGE = VENV / "model-bundle"
    EXE_ICON = VENV / "build-icon" / "voice-tts.ico"


use_variant(VARIANT)
# The engine resolves its weights from two Hub repos - the backbone and the audio
# codec - and needs both. Read off vieneu's _V3_REPO / _CODEC_REPO; verify_stage()
# is what catches this list going stale after an upgrade.
MODEL_REPOS = (
    "models--pnnbao-ump--VieNeu-TTS-v3-Turbo",
    "models--OpenMOSS-Team--MOSS-Audio-Tokenizer-Nano-ONNX",
)
HF_HUB = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")) / "hub"
# The backbone's ONNX graphs app.MODEL_PRECISION loads ("fp32" -> onnx_update,
# "int8" -> onnx_int8). The cache may hold the other set from an earlier build;
# only this one is fetched-for and shipped. test_cli.py keeps the two in step.
ONNX_SUBFOLDER = "onnx_update"
ONNX_OTHER = "onnx_int8"
# The Rust engine: its crate, and the model file rust_engine.MODEL_FILE names.
NATIVE = ROOT / "native"
RUST_MODEL = "gguf/vieneu-v3-turbo-q8_0.gguf"
# What the bundled (ONNX) build leaves out of the backbone snapshot: the other
# precision's graphs, and `update/` - the PyTorch weights the nvidia variant
# downloads into the same cache, 237 MB the CPU engine never reads.
STAGE_SKIP = (ONNX_OTHER, "update")
NSI = ROOT / "docs" / "scripts" / "voice-tts.nsi"

# PyInstaller cannot see these through vieneu's lazy imports.
COLLECT = ["vieneu", "vieneu_native", "onnxruntime", "sea_g2p", "kaldi_native_fbank", "soxr", "soundfile"]
# pystray picks its backend module by name at runtime; name the Windows one.
HIDDEN = ["pystray._win32"] if os.name == "nt" else []
# vieneu ships a Gradio demo we never import; it would double the bundle.
EXCLUDE = ["gradio", "gradio_client", "matplotlib", "tkinter", "IPython"]
# A server-only build has no window and no tray.
EXCLUDE_SERVER = ["webview", "pystray", "tray"]
CHANGELOG = ROOT / "CHANGELOG.md"
SMOKE_TEXT = "Xin chào, bản đóng gói này chạy offline và đọc được tiếng Việt lẫn English."


def run(cmd: list[str], **kw) -> None:
    subprocess.run(cmd, cwd=ROOT, check=True, **kw)


def step(label: str):
    print(f"  {label} ... ", end="", flush=True)
    return time.perf_counter()


def done(t0: float, note: str = "") -> None:
    print(f"{time.perf_counter() - t0:.1f}s {note}".rstrip(), flush=True)


def ensure_venv() -> None:
    if PY.exists():
        print("  venv ... already there", flush=True)
        return
    t0 = step("venv")
    # The wheels the engine needs (kaldi-native-fbank) exist for 3.12; a newer
    # default Python falls back to a source build that fails without MSVC/CMake.
    launcher = shutil.which("py")
    if sys.version_info[:2] == (3, 12) or not launcher:
        cmd = [sys.executable, "-m", "venv", str(VENV)]
    else:
        # which() keeps the PATHEXT case, e.g. "py.EXE" on the GitHub runners.
        cmd = [launcher, "-3.12", "-m", "venv", str(VENV)]
    try:
        run(cmd)
    except subprocess.CalledProcessError:
        run([sys.executable, "-m", "venv", str(VENV)])  # no py launcher / no 3.12
    done(t0)


def ensure_deps(server_only: bool = False) -> None:
    files = REQ_FILES[:1] if server_only else REQ_FILES
    digest = hashlib.sha256(b"".join(f.read_bytes() for f in files)).hexdigest()
    if STAMP.exists() and STAMP.read_text().strip() == digest:
        print("  deps ... unchanged", flush=True)
        return
    t0 = step("deps")
    run([str(PY), "-m", "pip", "install", "--upgrade", "--quiet", "pip"])
    run([str(PY), "-m", "pip", "install", "--quiet", "-r", str(files[-1])])
    if VARIANT == "amd":
        swap_in_directml()
    STAMP.write_text(digest)
    done(t0)


def directml_pin() -> str:
    """``onnxruntime-directml==<version>`` as requirements-amd.txt pins it."""
    found = re.search(rf"^{DIRECTML}==\S+", (ROOT / "requirements-amd.txt").read_text(),
                      re.MULTILINE)
    if not found:
        sys.exit(f"ERROR: requirements-amd.txt pins no {DIRECTML}==<version>")
    return found.group(0)


def swap_in_directml() -> None:
    """Leave onnxruntime-directml alone in the venv.

    vieneu depends on the CPU ``onnxruntime``, so pip installs it beside the
    DirectML build, and both write the same ``onnxruntime`` package: whichever
    went in last wins file by file. Removing both and putting DirectML back
    without its dependencies leaves one consistent copy, with DirectML in it.
    """
    run([str(PY), "-m", "pip", "uninstall", "--yes", "--quiet", "onnxruntime", DIRECTML])
    run([str(PY), "-m", "pip", "install", "--quiet", "--no-deps", directml_pin()])
    run([str(PY), "-c", "import onnxruntime as o, sys; "
         "sys.exit('DirectML missing' if 'DmlExecutionProvider' not in "
         "o.get_available_providers() else 0)"])


def ensure_native(required: bool = False) -> None:
    """Build ``native/`` and install it in the venv; needs cargo.

    Without it the app reads with the ONNX engine, at half the speed, so a missing
    cargo stops only a build that is going to be shipped (``required``).
    """
    if VARIANT != "cpu":
        return
    sources = sorted(p for p in [*NATIVE.glob("*.toml"), NATIVE / "Cargo.lock",
                                 *NATIVE.glob("src/**/*.rs")])
    digest = hashlib.sha256(b"".join(p.read_bytes() for p in sources)).hexdigest()
    stamp = VENV / ".native-sha256"
    if stamp.exists() and stamp.read_text().strip() == digest:
        print("  Rust engine ... unchanged", flush=True)
        return
    if not shutil.which("cargo"):
        why = "cargo not found: install Rust from https://rustup.rs"
        if required:
            sys.exit(f"ERROR: {why}")
        print(f"  Rust engine ... skipped, the slower ONNX one reads instead ({why})", flush=True)
        return
    t0 = step("Rust engine (a few minutes the first time)")
    run([str(PY), "-m", "pip", "install", "--quiet", "--force-reinstall", "--no-deps",
         str(NATIVE)])
    stamp.write_text(digest)
    done(t0)


def engine_kinds() -> tuple[str, ...]:
    """The engines this variant's venv can read with, as ``VOICE_TTS_ENGINE`` names them."""
    has_rust = VARIANT == "cpu" and (VENV / ".native-sha256").exists()
    return ("rust", "onnx") if has_rust else ("onnx",)


def model_parts() -> tuple[str, tuple[str, ...]]:
    """The backbone subfolder and the Hub repos this variant's engine loads.

    The CUDA engine reads the PyTorch weights (``update``) and the PyTorch codec;
    the ONNX engines - CPU and DirectML - read the ONNX graphs and the ONNX codec.
    """
    if VARIANT == "nvidia":
        return "update", (MODEL_REPOS[0], "models--OpenMOSS-Team--MOSS-Audio-Tokenizer-Nano")
    return ONNX_SUBFOLDER, MODEL_REPOS


def ensure_model() -> None:
    """Pull the weights now, so the first launch is not a silent 30 s wait."""
    subfolder, repos = model_parts()
    backbone = HF_HUB / repos[0] / "snapshots"
    wanted = [subfolder] + ([RUST_MODEL] if "rust" in engine_kinds() else [])
    graphs = backbone.is_dir() and any(all((s / part).exists() for part in wanted)
                                       for s in backbone.iterdir())
    if graphs and all((HF_HUB / repo).is_dir() for repo in repos):
        print("  model ... cached", flush=True)
        return
    t0 = step("model (first download, this takes a while)")
    for kind in engine_kinds():
        run([str(PY), "-c", "import app; app.engine()"],
            env={**os.environ, "PYTHONIOENCODING": "utf-8", "VOICE_TTS_ENGINE": kind})
    done(t0)


def setup(server_only: bool = False, shipping: bool = False) -> None:
    print(f"Voice TTS build ({VARIANT}" + (", server only)" if server_only else ")"), flush=True)
    ensure_venv()
    ensure_deps(server_only)
    ensure_native(required=shipping)
    ensure_model()


def stage_model() -> Path:
    """Copy the revision each repo currently points at into ``MODEL_STAGE``.

    The HuggingFace cache keeps every revision it has ever seen; only the one
    ``refs/main`` names goes into the exe, which is a third of what is on disk.
    On Windows ``blobs/`` stays empty and the snapshot holds the real files, so
    a plain copy is all an offline ``hf_hub_download`` needs to resolve.
    """
    if MODEL_STAGE.exists():
        shutil.rmtree(MODEL_STAGE)
    for repo in MODEL_REPOS:
        src = HF_HUB / repo
        if not src.is_dir():
            sys.exit(f"ERROR: model cache missing at {src} - run --setup first")
        revision = (src / "refs" / "main").read_text().strip()
        out = MODEL_STAGE / "hub" / repo
        (out / "refs").mkdir(parents=True)
        (out / "refs" / "main").write_text(revision)
        # The other precision's graphs, left from an earlier build, stay behind,
        # and so do the CUDA engine's weights a GPU variant put in the same cache.
        shutil.copytree(src / "snapshots" / revision, out / "snapshots" / revision,
                        ignore=shutil.ignore_patterns(*STAGE_SKIP))
    return MODEL_STAGE


def verify_stage(stage: Path) -> None:
    """Load the engine against the staged cache alone, with the network off.

    This is the same situation the packaged exe is in, and it costs seconds
    against the minutes PyInstaller spends - so a missing repo surfaces here
    rather than on the machine the exe was carried to. Both engines are tried: the
    ONNX one ships as the way back (``VOICE_TTS_ENGINE=onnx``).
    """
    for kind in engine_kinds():
        run([str(PY), "-c", "import app; app.engine()"],
            env={**os.environ, "HF_HOME": str(stage), "HF_HUB_OFFLINE": "1",
                 "PYTHONIOENCODING": "utf-8", "VOICE_TTS_ENGINE": kind})


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def exe_path(server_only: bool) -> Path:
    """The server build is one file; the desktop build is a folder the installer ships."""
    name = "voice-tts" if server_only else "VoiceTTS"
    exe = f"{name}.exe" if os.name == "nt" else name
    return ROOT / "dist" / exe if server_only else ROOT / "dist" / name / exe


def package(server_only: bool = False) -> Path:
    t0 = step("pyinstaller")
    run([str(PY), "-m", "pip", "install", "--quiet", "pyinstaller"])
    done(t0)

    t0 = step("model")
    stage = stage_model()
    done(t0, f"{dir_size(stage) / 1e6:.0f} MB")

    t0 = step("offline check")
    verify_stage(stage)
    done(t0)

    exe = exe_path(server_only)
    # The desktop exe carries the app icon (Explorer, and the window falls back to
    # it); without one PyInstaller stamps its own. Only Windows exes have icons,
    # and only the desktop build has Pillow declared to draw it.
    icon_flags = []
    if os.name == "nt" and not server_only:
        run([str(PY), "-c", "import sys, icon; icon.save_ico(sys.argv[1])", str(EXE_ICON)])
        icon_flags = ["--icon", str(EXE_ICON)]

    t0 = step("bundle (this takes a while)")
    # The desktop build is windowed: no console flashes up behind the window.
    # It is a folder, which the installer ships: one file would unpack its
    # ~400 MB into %TEMP% on every launch. The server build is a console
    # program run from a shell, and one file is what makes it easy to carry.
    cmd = [str(PY), "-m", "PyInstaller", "--noconfirm", "--clean",
           "--onefile" if server_only else "--onedir",
           "--console" if server_only else "--windowed",
           "--name", exe.stem, *icon_flags,
           "--add-data", f"web{os.pathsep}web",
           "--add-data", f"presets.json{os.pathsep}.",
           "--add-data", f"{stage}{os.pathsep}hf"]
    for mod in COLLECT:
        cmd += ["--collect-all", mod]
    for mod in [] if server_only else HIDDEN:
        cmd += ["--hidden-import", mod]
    for mod in EXCLUDE + (EXCLUDE_SERVER if server_only else []):
        cmd += ["--exclude-module", mod]
    cmd.append("app.py")
    run(cmd)
    done(t0)

    if not exe.exists():
        sys.exit(f"ERROR: PyInstaller finished but {exe} is missing")
    size = exe.stat().st_size if server_only else dir_size(exe.parent)
    print(f"\n{exe}  ({size / 1e6:.0f} MB)")
    if server_only:
        print("Model and runtime are inside the file; it needs no network and no install.")
    else:
        print("Model and runtime are inside the folder; --installer wraps it in a setup.exe.")
    return exe


def find_makensis() -> str:
    found = shutil.which("makensis")
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        if not found and base and (Path(base) / "NSIS" / "makensis.exe").exists():
            found = str(Path(base) / "NSIS" / "makensis.exe")
    if not found:
        sys.exit("ERROR: makensis not found - install NSIS (winget install NSIS.NSIS)")
    return found


# The nvidia installer ships a Python of its own instead of a frozen bundle:
# torch cu128 is ~3.3 GB, past what NSIS and a GitHub Release file can hold, so
# the installer fetches it with pip at install time. The embeddable zip's SHA256
# was taken from the file whose MD5 matched python.org's published one.
EMBED_PYTHON = ("https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip",
                "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3")
PIP_PIN = "pip==26.3"
# Downloads kept between builds; outside build/ and dist/, which --clean wipes.
BUILD_CACHE = ROOT / ".build-cache"
NVIDIA_STAGE = ROOT / "dist" / "VoiceTTS-nvidia"


def load_tool_install():
    """docs/scripts/tool-install.py as a module: its file list and exe resource writer."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("tool_install", ROOT / "docs/scripts/tool-install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fetch(url: str, sha256: str) -> Path:
    """``url`` in BUILD_CACHE, downloaded once and checked against ``sha256``."""
    import urllib.request

    path = BUILD_CACHE / url.rsplit("/", 1)[-1]
    if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
        BUILD_CACHE.mkdir(exist_ok=True)
        with urllib.request.urlopen(url, timeout=120) as resp:
            data = resp.read()
        got = hashlib.sha256(data).hexdigest()
        if got != sha256:
            sys.exit(f"ERROR: {url} has SHA256 {got}, expected {sha256}")
        path.write_bytes(data)
    return path


def pth_lines() -> list[str]:
    """The embedded Python's search path: its own stdlib, its site-packages, the app.

    An embeddable Python reads only what python312._pth lists - not even the
    running script's folder - so the app's folder goes in here, and ``import
    site`` turns on site-packages for what pip installs.
    """
    return ["python312.zip", ".", r"Lib\site-packages", r"..\app", "import site"]


def stage_nvidia() -> Path:
    """Lay out ``dist/VoiceTTS-nvidia``: the embeddable Python, its launcher, the app.

    python/            Python 3.12 embeddable, python312._pth pointing at ../app
    python/VoiceTTS.exe  its pythonw.exe under the app's name, version and icon
    python/pip-*.whl   pip, run straight from the wheel by the installer
    app/               the app's sources, web/ and the requirements chain
    """
    import zipfile

    tool_install = load_tool_install()
    sys.path.insert(0, str(ROOT))
    import cli

    if NVIDIA_STAGE.exists():
        shutil.rmtree(NVIDIA_STAGE)
    python, app_dir = NVIDIA_STAGE / "python", NVIDIA_STAGE / "app"
    with zipfile.ZipFile(fetch(*EMBED_PYTHON)) as zf:
        zf.extractall(python)
    (python / "python312._pth").write_bytes(("\r\n".join(pth_lines()) + "\r\n").encode("ascii"))

    run([sys.executable, "-m", "pip", "download", "--quiet", "--no-deps", "--dest",
         str(BUILD_CACHE), PIP_PIN])
    wheel = BUILD_CACHE / f"pip-{PIP_PIN.split('==')[1]}-py3-none-any.whl"
    shutil.copy2(wheel, python / wheel.name)
    build_sdist_wheels(python / "wheels")

    app_dir.mkdir()
    for name in (*tool_install.APP_FILES, "requirements-nvidia.txt"):
        shutil.copy2(ROOT / name, app_dir / name)
    for name in tool_install.APP_DIRS:
        shutil.copytree(ROOT / name, app_dir / name)

    launcher = python / "VoiceTTS.exe"
    shutil.copy2(python / "pythonw.exe", launcher)
    tool_install.set_exe_resources(launcher, cli.__version__, nvidia_icon(), launcher.name)
    return NVIDIA_STAGE


def build_sdist_wheels(dest: Path) -> list[str]:
    """Wheels, in ``dest``, for every package of the nvidia requirements that
    PyPI has only as source; the installer's pip takes them from there.

    Building a source package needs setuptools in an isolated environment, and
    an embeddable Python ignores the PYTHONPATH pip points that environment
    with - so the installed Python cannot build one (proxy_tools, which
    pywebview needs, failed exactly so). This Python resolves the same set, so
    it has to be the 3.12 the installer ships.
    """
    import json
    import tempfile

    if sys.version_info[:2] != (3, 12):
        sys.exit("ERROR: run this with Python 3.12, the version the nvidia build ships")
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        run([sys.executable, "-m", "pip", "install", "--quiet", "--dry-run", "--ignore-installed",
             "--report", str(report), "-r", str(ROOT / "requirements-nvidia.txt")])
        resolved = json.loads(report.read_text(encoding="utf-8"))["install"]
    sdists = [f"{p['metadata']['name']}=={p['metadata']['version']}" for p in resolved
              if not p["download_info"]["url"].endswith(".whl")]
    if sdists:
        run([sys.executable, "-m", "pip", "wheel", "--quiet", "--no-deps", "--wheel-dir",
             str(dest), *sdists])
    print(f"  wheels built from source: {', '.join(sdists) or 'none'}", flush=True)
    return sdists


def nvidia_icon() -> Path:
    """The app icon for the nvidia build, drawn with the Python running this
    script (it needs Pillow): that build has no venv of its own to draw it with."""
    BUILD_CACHE.mkdir(exist_ok=True)
    ico = BUILD_CACHE / "voice-tts.ico"
    run([sys.executable, "-c", "import sys, icon; icon.save_ico(sys.argv[1])", str(ico)])
    return ico


def setup_name(variant: str, version: str) -> str:
    """The installer file a variant's --installer writes into dist/."""
    return f"VoiceTTS-{variant}-{version}-setup.exe"


def installer() -> Path:
    """Wrap the variant's build in ``dist/VoiceTTS-<variant>-<version>-setup.exe``."""
    sys.path.insert(0, str(ROOT))
    import cli

    if VARIANT == "cpu":
        src = exe_path(False).parent
        icon = EXE_ICON
        run([str(PY), "-c", "import sys, icon; icon.save_ico(sys.argv[1])", str(icon)])
        extra = []
    elif VARIANT == "nvidia":
        src, icon = NVIDIA_STAGE, nvidia_icon()
        wheels = sorted((src / "python").glob("pip-*.whl"))
        if not wheels:
            sys.exit(f"ERROR: {src} has no pip wheel - run --package --variant nvidia first")
        extra = [f"/DPIPWHL={wheels[-1].name}"]
    else:
        sys.exit(f"ERROR: there is no installer for the {VARIANT} variant")
    if not src.exists():
        sys.exit(f"ERROR: {src} is missing - run --package first")
    out = ROOT / "dist" / setup_name(VARIANT, cli.__version__)
    t0 = step("installer (NSIS)")
    # The .nsi is UTF-8 without a BOM; makensis would read it as ANSI.
    run([find_makensis(), "/V2", "/INPUTCHARSET", "UTF8", f"/DVARIANT={VARIANT}",
         f"/DVERSION={cli.__version__}", f"/DSRC={src}", f"/DICON={icon}", *extra,
         f"/DOUT={out}", str(NSI)])
    done(t0)
    print(f"\n{out}  ({out.stat().st_size / 1e6:.0f} MB)")
    return out


def installed_command(target: Path) -> tuple[list[str], bool]:
    """How to start what an installer put in ``target``, and whether it runs offline.

    The cpu build is a frozen exe with the model inside. The nvidia build is a
    Python of its own that runs the app's sources, with the model in the user's
    HuggingFace cache - fetched on the first start.
    """
    frozen = target / "VoiceTTS.exe"
    if frozen.exists():
        return [str(frozen)], True
    launcher = target / "python" / "VoiceTTS.exe"
    if launcher.exists():
        return [str(launcher), str(target / "app" / "cli.py")], False
    sys.exit(f"ERROR: the installer put no VoiceTTS.exe in {target}")


def smoke_installer(setup_exe: Path, device: str | None = None) -> int:
    """Install ``setup_exe`` silently into a temp dir, smoke-test it, uninstall it.

    That is what a user gets: the installed app runs, and the uninstaller
    leaves nothing behind in its folder.
    """
    import tempfile

    target = Path(tempfile.mkdtemp(prefix="voice-tts-install-")) / "Voice TTS"
    # NSIS wants /D last and unquoted, even with spaces in it - hence one string.
    try:
        subprocess.run(f'"{setup_exe.resolve()}" /S /D={target}', check=True)
    except subprocess.CalledProcessError:
        # The nvidia installer runs pip; its log says why that failed.
        pip_log = target / "pip-install.log"
        if pip_log.exists():
            print(pip_log.read_text(encoding="utf-8", errors="replace")[-4000:], flush=True)
        # It registers itself before pip runs: take that back off the machine.
        if (target / "uninstall.exe").exists():
            subprocess.run(f'"{target / "uninstall.exe"}" /S _?={target}')
        raise
    except OSError as exc:
        # 740: the installer asks for admin, which CreateProcess cannot grant.
        if getattr(exc, "winerror", None) == 740:
            sys.exit("ERROR: the installer needs admin - run this from an elevated terminal")
        raise
    command, offline = installed_command(target)
    print(f"installer: installed into {target}", flush=True)
    code = smoke(command, device=device, offline=offline)
    # _?= runs the uninstaller in place and waits for it, instead of it copying
    # itself to %TEMP% and returning at once; it then cannot delete itself.
    # Unquoted and last, like /D: NSIS takes the rest of the line as the path.
    subprocess.run(f'"{target / "uninstall.exe"}" /S _?={target}', check=True)
    (target / "uninstall.exe").unlink(missing_ok=True)
    left = [p.name for p in target.iterdir()] if target.exists() else []
    if left:
        print(f"ERROR: the uninstaller left {left} in {target}", flush=True)
        return 1
    print("installer: uninstalled cleanly", flush=True)
    return code


def smoke(command: list[str], device: str | None = None, offline: bool = True) -> int:
    """Run a packaged build as a server and have it read one sentence.

    This is the check a release ships on: the build starts - with no network
    when its model is inside (``offline``) - the model loads, on ``device`` when
    one is named, and the audio it returns is speech-length and not silence.
    The CLI side is ``cli.py`` from this checkout, standard library only.
    """
    import json
    import socket
    import tempfile
    import urllib.request
    import wave
    from array import array

    sys.path.insert(0, str(ROOT))
    import cli

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    if offline:
        env["HF_HUB_OFFLINE"] = "1"
    if device:
        env["VOICE_TTS_DEVICE"] = device
    log = tempfile.TemporaryFile()
    proc = subprocess.Popen([*command, "serve", "--port", str(port), "--log-level", "warning"],
                            env=env, stdout=log, stderr=subprocess.STDOUT)
    print(f"smoke: {Path(command[0]).name} serving on {url} (pid {proc.pid})", flush=True)
    passed = False
    try:
        # A build that downloads its model first may take a while longer.
        if cli.main(["status", "--server", url, "--wait", "600" if offline else "1800"]) != 0:
            raise SystemExit("ERROR: the build never reported ready")
        with urllib.request.urlopen(f"{url}/api/status", timeout=30) as resp:
            state = json.load(resp)
        ran_on, kind = state.get("device"), state.get("engine")
        print(f"smoke: {kind or 'pytorch'} engine on {ran_on}", flush=True)
        if device and ran_on != device:
            raise SystemExit(f"ERROR: asked for {device}, the engine runs on {ran_on}")
        # A build with the model inside has the Rust engine; reading without it would
        # only be slower, so nothing else would show that it is missing.
        if offline and kind != "rust":
            raise SystemExit(f"ERROR: the build reads with {kind}, not with the Rust engine")
        out = ROOT / "out" / "package-smoke.wav"
        out.parent.mkdir(exist_ok=True)
        if cli.main(["speak", SMOKE_TEXT, "--server", url, "-o", str(out)]) != 0:
            raise SystemExit("ERROR: speak against the build failed")
        with wave.open(str(out)) as wav:
            pcm = array("h", wav.readframes(wav.getnframes()))
            seconds = wav.getnframes() / wav.getframerate()
        peak = max(map(abs, pcm), default=0)
        print(f"smoke: {seconds:.2f} s, peak {peak}", flush=True)
        if seconds < 2.0 or peak < 3000:
            raise SystemExit(f"ERROR: audio too short or silent ({seconds:.2f} s, peak {peak})")
        print("smoke: OK")
        passed = True
        return 0
    finally:
        # A one-file build is a bootloader plus the real process; take both down.
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        if not passed:  # the build's own output is the first thing to read then
            log.seek(0)
            print(log.read().decode("utf-8", "replace")[-2000:], flush=True)


def release_notes(version: str) -> int:
    """Print the body of ``## [version]`` in CHANGELOG.md - the GitHub Release notes.

    A version with no section fails, so a tag nobody wrote notes for stops the
    release before it spends an hour building.
    """
    text = CHANGELOG.read_text(encoding="utf-8")
    heading = re.search(rf"^## \[{re.escape(version)}\].*$", text, re.MULTILINE)
    if heading is None:
        print(f"ERROR: {CHANGELOG.name} has no '## [{version}]' section", file=sys.stderr)
        return 1
    rest = text[heading.end():]
    following = re.search(r"^## \[", rest, re.MULTILINE)
    body = rest[:following.start()] if following else rest
    if not body.strip():
        print(f"ERROR: the '## [{version}]' section of {CHANGELOG.name} is empty", file=sys.stderr)
        return 1
    # Bytes, not print(): a Windows console or pipe would encode it as cp1252 and
    # choke on the Vietnamese in the notes.
    sys.stdout.buffer.write(body.strip().encode("utf-8") + b"\n")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="run the smoke test instead of the app")
    mode.add_argument("--package", action="store_true", help="build a standalone bundle")
    mode.add_argument("--setup", action="store_true", help="prepare the environment and stop")
    mode.add_argument("--smoke", type=Path, metavar="EXE",
                      help="run a packaged build offline as a server and read a sentence")
    mode.add_argument("--installer", action="store_true",
                      help="wrap the --package desktop build in an NSIS setup.exe (Windows)")
    mode.add_argument("--smoke-installer", type=Path, metavar="SETUP",
                      help="install a setup.exe into a temp dir, --smoke it, uninstall it")
    mode.add_argument("--release-notes", metavar="VERSION",
                      help="print that version's CHANGELOG.md section and stop")
    ap.add_argument("--server-only", action="store_true",
                    help="with --setup/--package: server + CLI only, no window or tray")
    ap.add_argument("--device", choices=["cpu", "cuda", "dml"],
                    help="with --smoke/--smoke-installer: run the engine there and fail "
                         "unless it does")
    ap.add_argument("--variant", choices=list(VARIANTS), default="cpu",
                    help="engine build: cpu (default), nvidia (CUDA) or amd (DirectML); "
                         "each has its own venv")
    args = ap.parse_args()
    if args.server_only and args.variant != "cpu":
        ap.error("--server-only is the CPU server; it takes no --variant")
    use_variant(args.variant)

    if args.release_notes:
        return release_notes(args.release_notes)
    if args.smoke:
        return smoke([str(args.smoke.resolve())], device=args.device)
    if args.smoke_installer:
        return smoke_installer(args.smoke_installer, device=args.device)
    if args.installer:
        installer()
        return 0
    if args.package and VARIANT == "nvidia":
        # Nothing frozen and no model inside: no venv to set up for it either.
        print(f"\n{stage_nvidia()}  (torch and the model come at install / first start)")
        return 0
    if args.package and VARIANT == "amd":
        sys.exit("ERROR: the amd variant is for trying DirectML out; it has no package")
    setup(args.server_only, shipping=args.package)
    if args.setup:
        return 0
    if args.package:
        package(args.server_only)
        return 0

    print()
    target = ["test_tts.py"] if args.check else ["app.py"]
    return subprocess.run([str(PY), *target], cwd=ROOT,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"}).returncode


if __name__ == "__main__":
    sys.exit(main())
