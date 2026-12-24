"""Voice TTS - a desktop app that reads mixed Vietnamese/English text aloud.

The UI is a web view hosted in a native window; this module is the HTTP backend
(FastAPI) and the entry point. The command line itself lives in ``cli.py``.

    python app.py              # native window
    python app.py serve        # backend only (``--no-window`` still works)
    python app.py --help       # every subcommand and flag
"""

from __future__ import annotations

import functools
import gc
import hmac
import io
import itertools
import math
import os
import re
import socket
import sys
import threading
import time
import unicodedata
import wave
from collections import deque
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path
from typing import Literal

import anyio
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import (http_exception_handler,
                                        request_validation_exception_handler)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from numpy.lib.stride_tricks import sliding_window_view
from pydantic import BaseModel

import clones
import lexicon
import presets
import respell
import rust_engine

SAMPLE_RATE = 48_000
MAX_CHARS = 20_000

# PyInstaller unpacks bundled data next to the executable, not next to this file.
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WEB_DIR = BASE_DIR / "web"

# The packaged build carries the model cache inside it. Point HuggingFace at that
# copy and keep it off the network, so a fresh machine never waits on a download.
# A source checkout has no such directory and keeps using the user's own cache.
# This runs at import time, long before `vieneu` pulls in huggingface_hub.
if (BASE_DIR / "hf").is_dir():
    os.environ["HF_HOME"] = str(BASE_DIR / "hf")
    os.environ["HF_HUB_OFFLINE"] = "1"

# On Linux the HuggingFace cache makes each snapshot file a symlink into blobs/.
# onnxruntime resolves the backbone through that link and then refuses its
# external .data file, a different blob, as "escaping the model directory".
# Real files in the snapshot keep the weights side by side. Windows already
# gets real files (no symlink rights), so nothing changes there.
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")

# Cloning a voice runs librosa, whose numba functions cache beside their package.
# In a Program Files install that is read-only, and on Windows numba's probe file
# there retries up to TMP_MAX (2**31) times: the clone, and every reading queued
# behind it, hangs. The data dir is always writable. Must precede numba's import.
os.environ.setdefault("NUMBA_CACHE_DIR", str(lexicon.data_dir() / "numba-cache"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Load the model in the background so the window can paint immediately,
    and start the watch that drops it again once nobody uses it."""
    threading.Thread(target=_warm, name="warm-engine", daemon=True).start()
    _start_reaper()
    yield


app = FastAPI(title="Voice TTS", docs_url=None, redoc_url=None, lifespan=lifespan)

# Shared secret for a server reachable from the LAN. None keeps the API open,
# which is what a loopback-only desktop app wants.
TOKEN_COOKIE = "vtts_token"
_token: str | None = None


def set_token(token: str | None) -> None:
    """Require ``token`` on every ``/api`` request from now on (None: open)."""
    global _token
    _token = token or None


def _token_ok(candidate: str | None) -> bool:
    # compare_digest, so a wrong guess costs the same time however close it is.
    return candidate is not None and hmac.compare_digest(candidate.encode(), _token.encode())


# The desktop window's backend sits on a fixed loopback port. A web page that
# rebinds its own hostname to 127.0.0.1 would be same-origin with it; such a
# request still carries that hostname, so the window's backend accepts only its
# own. None (serve mode) accepts any Host - the token guards a LAN server.
_gui_hosts: frozenset[str] | None = None


def set_gui_hosts(*ports: int | None) -> None:
    """Accept only 127.0.0.1/localhost on ``ports`` from now on; none (or None): any Host."""
    global _gui_hosts
    ports = [p for p in ports if p is not None]
    _gui_hosts = frozenset(f"{name}:{p}" for p in ports
                           for name in ("127.0.0.1", "localhost")) or None


OPENAI = "/v1/"  # the paths that speak OpenAI's API, errors included


def refusal(request: Request, status: int, message: str, headers=None) -> JSONResponse:
    """An error answer in the shape the path's clients read: FastAPI's own
    ``{"detail"}``, or OpenAI's ``{"error": {...}}`` under ``/v1/``."""
    body: dict = {"detail": message}
    if request.url.path.startswith(OPENAI):
        body = {"error": {"message": message, "param": None,
                          "type": "server_error" if status >= 500 else "invalid_request_error",
                          "code": "invalid_api_key" if status == 401 else None}}
    return JSONResponse(body, status_code=status, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
    if request.url.path.startswith(OPENAI):
        return refusal(request, exc.status_code, str(exc.detail), exc.headers)
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def bad_request(request: Request, exc: RequestValidationError) -> Response:
    if request.url.path.startswith(OPENAI):
        told = "; ".join(f"{'.'.join(map(str, e['loc'][1:]))}: {e['msg']}" for e in exc.errors())
        return refusal(request, 400, told)
    # A wrong query is refused before the route reads the body. (A JSON body has
    # been read by now, and waiting for more of it would hang.)
    if request.headers.get("content-type", "").startswith("application/octet-stream"):
        await _drain(request)
    return await request_validation_exception_handler(request, exc)


@app.middleware("http")
async def require_host(request: Request, call_next):
    if _gui_hosts is not None and request.headers.get("host", "").lower() not in _gui_hosts:
        return refusal(request, 421, "Sai địa chỉ.")
    return await call_next(request)


@app.middleware("http")
async def require_token(request: Request, call_next):
    """Guard the APIs, not the page: the page is static and carries nothing.

    A script sends ``Authorization: Bearer``; the web UI cannot add a header to
    its own fetches without knowing the token, so it rides on the cookie that
    ``/?token=`` sets instead.
    """
    if _token is None or not request.url.path.startswith(("/api/", OPENAI)):
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    bearer = auth[7:] if auth.lower().startswith("bearer ") else None
    if _token_ok(bearer) or _token_ok(request.cookies.get(TOKEN_COOKIE)):
        return await call_next(request)
    await _drain(request)
    return refusal(request, 401, "Thiếu hoặc sai token.")


@app.middleware("http")
async def revalidate_page(request: Request, call_next):
    """The page and its files carry an ETag but no Cache-Control, so a browser
    - the window's WebView2 too - kept them for as long as it judged fresh
    from their age, and ran the old page after an update. Revalidating costs a
    304 on loopback."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/web/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


async def _drain(request: Request) -> None:
    """Take in what the client sent before refusing it: closing on an unread body
    makes Windows reset the connection, and the client sees an abort, not the
    error. A megabyte is plenty for any honest mistake; past it, the reset is fine.
    """
    seen = 0
    async for chunk in request.stream():
        seen += len(chunk)
        if seen > 1 << 20:
            break

# The CPU engine's ONNX graphs: "fp32" (onnx_update, 475 MB, the reference
# quality) or "int8" (onnx_int8, 165 MB; faster only where the CPU has the int8
# path onnxruntime wants, distorted where it has not - on an i5-14600K fp32 ran
# at RTF 0.29, int8 at 0.55). tool-build.py fetches and ships the matching subfolder.
MODEL_PRECISION = "fp32"

_engine = None
_engine_error: str | None = None
_engine_failed_at = 0.0  # time.monotonic() of the load that set _engine_error
_engine_lock = threading.Lock()
_engine_used = 0.0  # time.monotonic() of the last engine() call
_engine_loaded_once = False

# Where the engine runs. "auto" takes CUDA when torch sees an NVIDIA GPU (the
# nvidia build), else DirectML when onnxruntime has it (the amd build), else the
# CPU; "cpu", "cuda" or "dml" insists, and a device that is not there fails the
# load - reported by /api/status - rather than quietly running somewhere slower.
DEVICES = ("auto", "cpu", "cuda", "dml")
ENGINE_DEVICE = os.environ.get("VOICE_TTS_DEVICE", "auto").strip().lower()
_device: str | None = None  # where the engine last loaded runs

# What works out the model on the CPU. "auto" takes the Rust engine and, where its module
# or its model file is missing, the ONNX one; "rust" and "onnx" insist.
ENGINE_KINDS = ("auto", "rust", "onnx")
ENGINE_KIND = os.environ.get("VOICE_TTS_ENGINE", "auto").strip().lower()
_engine_kind: str | None = None  # "rust" or "onnx", or None for the PyTorch one on CUDA


def _cuda_missing() -> str | None:
    """Why vieneu's PyTorch engine cannot run on CUDA here; None when it can."""
    try:
        import torch
    except ImportError:
        return "torch is not installed (the nvidia build brings it)"
    except Exception as exc:  # a broken install fails to load its DLLs: OSError
        return f"torch does not load ({type(exc).__name__}: {exc})"
    if not torch.version.cuda:
        return f"torch {torch.__version__} is a CPU-only build; install the cu128 one"
    if not torch.cuda.is_available():
        return "torch sees no CUDA device (no NVIDIA GPU, or its driver is too old)"
    return None


def _dml_missing() -> str | None:
    """Why the ONNX engine cannot run on DirectML here; None when it can."""
    import onnxruntime as ort

    if "DmlExecutionProvider" not in ort.get_available_providers():
        return "this onnxruntime has no DirectML (onnxruntime-directml replaces it)"
    return None


def pick_device(requested: str) -> str:
    """``requested`` (one of ``DEVICES``) narrowed to where the engine will run."""
    if requested not in DEVICES:
        raise ValueError(f"VOICE_TTS_DEVICE={requested!r}: use one of {', '.join(DEVICES)}")
    if requested == "cpu":
        return "cpu"
    if requested in ("auto", "cuda"):
        why = _cuda_missing()
        if why is None:
            return "cuda"
        if requested == "cuda":
            raise RuntimeError(f"VOICE_TTS_DEVICE=cuda: {why}")
    why = _dml_missing()
    if why is None:
        return "dml"
    if requested == "dml":
        raise RuntimeError(f"VOICE_TTS_DEVICE=dml: {why}")
    return "cpu"


# The engine's graphs that run on DirectML: the backbone. On an RTX 5060 Ti the
# acoustic decoder there made a reading 5x slower than the CPU alone (RTF 1.64
# against 0.30) - many tiny steps a frame, each paying DirectML's dispatch - while
# the backbone alone on DirectML ran at 0.28. The codec gained nothing either way.
DML_GRAPHS = ("vieneu_prefill.onnx", "vieneu_decode_step.onnx")


@contextmanager
def onnx_sessions_on(device: str):
    """Open the backbone's ONNX sessions on ``device`` while the engine loads.

    vieneu's ONNX engine opens its sessions on the CPU provider and takes no
    provider of its own, so for "dml" the session constructor is swapped for the
    length of the load: a ``DML_GRAPHS`` session asked for on the CPU gets
    DirectML first, with the CPU behind it for any node DirectML cannot run.
    The rest, and sessions opened later - the encoders a voice clone runs - stay
    on the CPU. Only the engine opens sessions during the load, and it holds
    ``_engine_lock`` while it does.
    """
    if device != "dml":
        yield
        return
    import onnxruntime as ort

    plain = ort.InferenceSession

    def on_dml(path, sess_options=None, providers=None, **kwargs):
        if providers == ["CPUExecutionProvider"] and Path(str(path)).name in DML_GRAPHS:
            # vieneu passes one options object to every session: change a copy.
            shared, sess_options = sess_options, ort.SessionOptions()
            if shared is not None:
                sess_options.intra_op_num_threads = shared.intra_op_num_threads
                sess_options.inter_op_num_threads = shared.inter_op_num_threads
                sess_options.graph_optimization_level = shared.graph_optimization_level
            # DirectML supports neither memory patterns nor parallel execution,
            # nor two Run calls at once on one session - the engine's own lock
            # already keeps its calls one at a time.
            sess_options.enable_mem_pattern = False
            sess_options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
        return plain(path, sess_options, providers=providers, **kwargs)

    ort.InferenceSession = on_dml
    try:
        yield
    finally:
        ort.InferenceSession = plain


_ASKED = re.compile(r"\?[\s!?.…\"'”’»)]*$")


def _keep_question(change):
    """Wrap a text or phoneme step so a text that ends in "?" still does afterwards.

    :param change: function of a text (and anything else) that returns its text form.
    :return: the wrapped function; texts that do not end in a question are untouched.
    """
    @functools.wraps(change)
    def kept(text, *args, **kwargs):
        out = change(text, *args, **kwargs)
        if out.endswith(".") and _ASKED.search(text):
            return out[:-1] + "?"
        return out
    kept.keeps_question = True
    return kept


def keep_short_questions() -> None:
    """Let a question of fewer than five words reach the model with its "?".

    sea-g2p ends every such sentence in ".", so "Thật không?" was read as a statement.
    It does so once when the text is cut into chunks and once more on the phonemes, and
    both steps are wrapped. Call it before the first reading; calling it again does nothing.
    """
    from vieneu import v3turbo
    from vieneu_utils import phonemize_text

    for module, name in ((phonemize_text, "punc_norm"), (v3turbo, "_phonemize")):
        step = getattr(module, name)
        if not hasattr(step, "keeps_question"):
            setattr(module, name, _keep_question(step))


def keep_full_speed() -> None:
    """Stop Windows from slowing this process down while its window is not in front.

    Windows 11 runs a process nobody looks at - this app in the tray, or as a server - at
    low clocks and on the efficiency cores. A reading then took 2.6 times as long
    (i5-14600K: RTF 0.35 instead of 0.13) and every engine suffered, CUDA too. It costs
    nothing while nothing is being read. Does nothing on other systems.
    """
    if os.name != "nt":
        return
    import ctypes

    PROCESS_POWER_THROTTLING = 4  # PROCESS_INFORMATION_CLASS
    EXECUTION_SPEED = 1  # PROCESS_POWER_THROTTLING_EXECUTION_SPEED
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    # Version, the settings we decide, and those we want on: throttling decided, and off.
    state = (ctypes.c_ulong * 3)(1, EXECUTION_SPEED, 0)
    # A Windows without this setting refuses, and has no such throttling either.
    kernel32.SetProcessInformation(ctypes.c_void_p(kernel32.GetCurrentProcess()),
                                   PROCESS_POWER_THROTTLING, state, ctypes.sizeof(state))


def _load_on_cpu():
    """The Rust engine as ``VOICE_TTS_ENGINE`` allows, or None: use the ONNX one."""
    if ENGINE_KIND == "onnx":
        return None
    try:
        return rust_engine.load(ENGINE_THREADS)
    except Exception as exc:
        if ENGINE_KIND == "rust":
            raise
        print(f"Rust engine not used: {exc}; reading with the ONNX one", file=sys.stderr,
              flush=True)
        return None


def _load_engine():
    global _device, _engine_kind
    from vieneu import Vieneu

    keep_full_speed()
    keep_short_questions()
    if ENGINE_KIND not in ENGINE_KINDS:
        raise ValueError(f"VOICE_TTS_ENGINE={ENGINE_KIND!r}: use one of {', '.join(ENGINE_KINDS)}")
    device = pick_device(ENGINE_DEVICE)
    slots = streams_for(device)
    if device == "cuda":
        # One CUDA graph serves every stream; it is sized to the turns, so a
        # reading that gets a turn always finds a slot.
        tts = Vieneu(device="cuda", max_streams=slots)
        _capture_stream_graph(tts)
        kind = None
    else:
        tts, kind = (_load_on_cpu() if device == "cpu" else None), "rust"
        if tts is None:
            # device="cpu" keeps vieneu on its ONNX engine even where torch is installed.
            with onnx_sessions_on(device):
                tts = Vieneu(device="cpu", precision=MODEL_PRECISION, threads=ENGINE_THREADS)
            kind = "onnx"
    _engine_kind = kind
    presets.apply(tts)
    _device = device
    _turns.resize(slots)
    print(f"{kind or 'pytorch'} engine on {device}, {slots} readings at once", file=sys.stderr, flush=True)
    return tts


def _capture_stream_graph(tts) -> None:
    """Read a word on CUDA now: the first stream captures the scheduler's graph,
    which kept the first listener 2.4 s from their first audio on an RTX 5060 Ti
    (0.06 s for the next one). A load is already a wait; this hides in it."""
    voice = tts.resolve_voice_name(getattr(tts, "_default_voice", None))
    for _ in tts.infer_stream("Xin chào.", voice=voice):
        pass


# Seconds before a load that failed is tried again; requests meanwhile get its error.
LOAD_RETRY = 15.0


class EngineUnavailable(RuntimeError):
    """The model did not load; the message says why, for the user to read."""


@app.exception_handler(EngineUnavailable)
async def engine_unavailable(request: Request, exc: EngineUnavailable) -> JSONResponse:
    return refusal(request, 503, str(exc), {"Retry-After": f"{LOAD_RETRY:.0f}"})


def engine():
    """Return the shared VieNeu engine, loading it on first use.

    Loading pulls the v3 Turbo weights from the HuggingFace cache (downloading
    them on a cold machine), so it happens once and is shared by all requests -
    until ``unload_if_idle`` drops it, and then once more on the next use.

    Raises ``EngineUnavailable`` when it does not load. For ``LOAD_RETRY`` seconds
    after that every call raises the same at once, so a queue of requests does
    not each wait out another failing load.
    """
    global _engine, _engine_error, _engine_failed_at, _engine_used, _engine_loaded_once
    with _engine_lock:
        if _engine is None:
            if _engine_error is not None and time.monotonic() - _engine_failed_at < LOAD_RETRY:
                raise EngineUnavailable(f"Không tải được model: {_engine_error}")
            try:
                _engine = _load_engine()
            except Exception as exc:  # surfaced to the UI via /api/status
                _engine_error = f"{type(exc).__name__}: {exc}"
                _engine_failed_at = time.monotonic()
                raise EngineUnavailable(f"Không tải được model: {_engine_error}") from exc
            _engine_error = None
            _engine_loaded_once = True
        _engine_used = time.monotonic()
        return _engine


class Turns:
    """Let at most ``slots`` readings run at once; the rest wait in arrival order.

    ``threading.Semaphore`` wakes an arbitrary waiter, so a reader who came later
    could overtake one who has waited longer; the explicit queue cannot.
    """

    def __init__(self, slots: int) -> None:
        self.slots = slots
        self._busy = 0
        self._alone = False  # an exclusive turn is running
        self._waiting: deque[object] = deque()
        self._cv = threading.Condition()
        self._idle_since = time.monotonic()

    @contextmanager
    def turn(self, exclusive: bool = False):
        """Wait for a slot - or, ``exclusive``, for every turn before it to end -
        and hold it for the block. Either kind waits behind those who came first."""
        me = object()

        def ready() -> bool:
            if self._waiting[0] is not me:
                return False
            return not self._busy if exclusive else not self._alone and self._busy < self.slots

        with self._cv:
            self._waiting.append(me)
            self._cv.wait_for(ready)
            self._waiting.popleft()
            self._busy += 1
            self._alone = exclusive
            self._cv.notify_all()  # with slots > 1, the next in line may fit too
        try:
            yield
        finally:
            with self._cv:
                self._busy -= 1
                if exclusive:
                    self._alone = False
                if not self._busy and not self._waiting:
                    self._idle_since = time.monotonic()
                self._cv.notify_all()

    def resize(self, slots: int) -> None:
        """Let ``slots`` run at once from now on; a waiter that now fits starts."""
        with self._cv:
            self.slots = slots
            self._cv.notify_all()

    def load(self) -> tuple[int, int]:
        """``(reading, waiting)`` right now."""
        with self._cv:
            return self._busy, len(self._waiting)

    def idle_since(self) -> float | None:
        """When the last turn ended (``time.monotonic()``); None while one runs or waits."""
        with self._cv:
            return None if self._busy or self._waiting else self._idle_since


# Readings the engine runs at once. On CPU it takes one ONNX call at a time, so a
# second reading adds no throughput and only halves everyone's speed: on an
# i5-8500T, 1 reading ran at RTF 0.79, 2 at 1.65 each, 3 at 2.5 each - the same
# ~1.2 s of audio per second in total. Two at once lets a second listener start
# without waiting; on a CPU as slow as that one both then fall behind real time,
# so set VOICE_TTS_MAX_STREAMS=1 there to keep the one being heard ahead of it.
# DirectML runs the same ONNX engine one call at a time, so the same holds there.
# On CUDA every stream shares one batched graph: on an RTX 5060 Ti 8 at once each
# ran at RTF 0.34 against 0.30 alone, 16 at 0.39 - and 16 slots cost a lone stream
# 0.37, since the graph computes every slot each frame, busy or not.
STREAMS_BY_DEVICE = {"cpu": 2, "dml": 2, "cuda": 8}
_STREAMS_SET = os.environ.get("VOICE_TTS_MAX_STREAMS")
MAX_STREAMS = max(1, int(_STREAMS_SET or STREAMS_BY_DEVICE["cpu"]))
_turns = Turns(MAX_STREAMS)  # resized to the device's default once the engine loads


def streams_for(device: str) -> int:
    """Readings at once on ``device``: VOICE_TTS_MAX_STREAMS if set, else its default."""
    return max(1, int(_STREAMS_SET)) if _STREAMS_SET else STREAMS_BY_DEVICE[device]

# CPU threads one reading runs on. 0 leaves it to the engine: about one per physical
# core, at most 8. Past the performance cores more threads only slow it: on an
# i5-14600K (6 P + 8 E cores), fp32, RTF was 0.341 with 2 threads, 0.285 with 4,
# 0.267 with 6, 0.273 with 8, 0.284 with 12, 0.287 with 14 and 0.296 with 20.
ENGINE_THREADS = max(0, int(os.environ.get("VOICE_TTS_THREADS", "0")))

# Seconds with nothing read before the model is dropped; 0 keeps it for good.
# The weights are most of what the process holds - fp32 on an i5-14600K: 1.2 GB
# working set loaded, 0.13 GB once dropped - and load again in about 7 s, which
# the first reading after a quiet spell then waits.
IDLE_UNLOAD = max(0.0, float(os.environ.get("VOICE_TTS_IDLE_UNLOAD", "300")))
_reaper_started = False


def unload_if_idle() -> bool:
    """Drop the engine if nothing has used it for ``IDLE_UNLOAD`` seconds.

    A reading holds a turn for as long as it streams, so one that is running or
    waiting keeps the model however long it takes. The check runs under the
    engine lock, so a request that has just fetched the engine is seen as use.
    """
    global _engine
    if not IDLE_UNLOAD:
        return False
    with _engine_lock:
        since = _turns.idle_since()
        if _engine is None or since is None:
            return False
        idle = time.monotonic() - max(since, _engine_used)
        if idle < IDLE_UNLOAD:
            return False
        dropped, _engine = _engine, None
    # On CUDA the stream scheduler's worker thread holds the engine for good;
    # stopped, it lets go, and the collected graph and weights go back to the
    # driver once torch's cache is emptied.
    if getattr(dropped, "_stream_sched", None) is not None:
        dropped._stream_sched.close()  # no local name: it would keep the model alive
    del dropped
    gc.collect()  # the ONNX sessions hand their memory back when collected
    if _device == "cuda":
        import torch

        torch.cuda.empty_cache()
    print(f"model unloaded after {idle:.0f}s idle", file=sys.stderr, flush=True)
    return True


def _reap() -> None:
    while True:
        time.sleep(min(30.0, IDLE_UNLOAD / 4) if IDLE_UNLOAD else 30.0)
        unload_if_idle()


def _start_reaper() -> None:
    global _reaper_started
    if not _reaper_started:
        _reaper_started = True
        threading.Thread(target=_reap, name="idle-unload", daemon=True).start()

# What each reading logs carries no text unless this is set: the text is what a
# listener typed, and the journal keeps it long after the reading is gone.
LOG_TEXT = os.environ.get("VOICE_TTS_LOG_TEXT", "") == "1"
_reading_ids = itertools.count(1)


def log_reading(rid: int, event: str) -> None:
    """One line per step of a reading, on stderr whatever uvicorn's log level:
    the homelab service runs at ``warning``, which silences uvicorn's access log.
    A windowed build has no stderr, and print() then writes nothing."""
    print(f"reading #{rid} {event}", file=sys.stderr, flush=True)


REGIONS = ("Bắc", "Trung", "Nam")


def _region_of(meta: dict) -> str:
    """The engine drops the raw ``region`` field but keeps it in the description
    as ``gender · region · style`` - read it back from there."""
    if meta.get("region"):
        return meta["region"]
    parts = [p.strip() for p in meta.get("description", "").split("·")]
    return parts[1] if len(parts) > 1 and parts[1] in REGIONS else ""


# The built-in voices and the default never change while the process runs. Kept
# once read, so opening the page after the model was dropped does not load it.
_presets: list[dict] | None = None
_default: str | None = None


def preset_voices() -> list[dict]:
    """The built-in voices, already ordered with the editors' picks first.

    ``list_preset_voices()`` yields ``(label, name)``; the per-voice record adds
    the region/gender the UI groups by.
    """
    global _presets
    if _presets is not None:
        return _presets
    tts = engine()
    voices = []
    for _label, name in tts.list_preset_voices():
        meta = tts.get_preset_voice(name)
        voices.append(
            {
                "name": name,
                "region": _region_of(meta),
                "gender": meta.get("gender", ""),
                "description": meta.get("description", ""),
                "featured": meta.get("featured") is not None,
            }
        )
    _presets = voices
    return voices


def _clone_entry(record: dict) -> dict:
    return {"name": record["name"], "region": "", "gender": "",
            "description": record["description"], "featured": False, "cloned": True}


def all_voices() -> tuple[list[dict], str | None]:
    """The built-in voices, then the ones the user cloned (``cloned: true``), and why
    the cloned ones are missing when ``voices.json`` cannot be read."""
    try:
        cloned, error = [_clone_entry(v) for v in clones.load()], None
    except ValueError as exc:
        cloned, error = [], str(exc)
    # A reading takes the user's voice over a preset of the same name; list that one.
    own = {v["name"] for v in cloned}
    return [v for v in preset_voices() if v["name"] not in own] + cloned, error


def default_voice() -> str:
    global _default
    if _default is not None:
        return _default
    tts = engine()
    # The engine only exposes its own default as a private attribute; route it
    # through the public resolver so a rename degrades instead of breaking.
    name = tts.resolve_voice_name(getattr(tts, "_default_voice", None))
    _default = name or preset_voices()[0]["name"]
    return _default


SPEED_MIN, SPEED_MAX = 0.5, 2.0
# 32 ms at 48 kHz spans two periods of a 62 Hz voice. The periodic Hann sums to
# exactly 1.0 at half-frame hops, so the overlap-add needs no normalisation.
# ponytail: tuned for a 62-250 Hz speaking range; a voice below it can warble
# faintly at 0.75x, and these two constants are the knobs for that.
STRETCH_FRAME = 1536
STRETCH_HOP = STRETCH_FRAME // 2
STRETCH_SEARCH = 512  # +/- 10.7 ms, about one period at 94 Hz
_WINDOW = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(STRETCH_FRAME) / STRETCH_FRAME)


class Stretch:
    """Make a stream of samples longer or shorter without moving its pitch.

    WSOLA: each output frame is read from the position, within
    ``STRETCH_SEARCH`` of the nominal one, whose waveform best continues the
    frame just emitted. Lining the pitch periods up that way is what keeps the
    overlap-add from doubling or cancelling them, and it is the whole difference
    from resampling - where duration and pitch can only move together.

    The engine has no speed parameter, so this is where reading speed comes
    from. Feed it whatever chunks arrive; the state carried between calls is
    what makes the joins inaudible.
    """

    def __init__(self, speed: float) -> None:
        self.hop_in = max(1, round(STRETCH_HOP * speed))
        self.buf = np.zeros(0, dtype=np.float32)
        self.nominal = 0  # advances by hop_in, exactly
        self.pos = 0  # where the current frame is read from
        self.tail = np.zeros(STRETCH_HOP, dtype=np.float32)  # awaiting its partner

    def push(self, chunk) -> np.ndarray:
        """Absorb a chunk and return whatever output it completed."""
        arriving = np.asarray(chunk, dtype=np.float32).ravel()
        self.buf = np.concatenate((self.buf, arriving))
        out = []
        while len(self.buf) >= self._need():
            out.append(self._frame())
        drop = min(self.pos, self.nominal) - STRETCH_SEARCH  # no later search reaches it
        if drop > 0:
            self.buf = self.buf[drop:]
            self.pos -= drop
            self.nominal -= drop
        return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)

    def flush(self) -> np.ndarray:
        """End the stream: the pending half-frame plus the unconsumed input.

        That remainder is under 70 ms and sits at the very end of a whole read,
        so it passes through unstretched rather than earning a second code path.
        """
        if not self.nominal:  # never filled one frame: there is nothing to overlap
            return self.buf
        return np.concatenate((self.tail, self.buf[self.pos + STRETCH_HOP:]))

    def _need(self) -> int:
        """How much ``buf`` must hold before the next frame can be placed."""
        return max(self.pos + STRETCH_HOP,
                   self.nominal + self.hop_in + STRETCH_SEARCH) + STRETCH_FRAME

    def _frame(self) -> np.ndarray:
        seg = self.buf[self.pos:self.pos + STRETCH_FRAME] * _WINDOW
        out = self.tail + seg[:STRETCH_HOP]
        self.tail = seg[STRETCH_HOP:].copy()

        # What would have followed had we not stretched - match against that.
        target = self.buf[self.pos + STRETCH_HOP:self.pos + STRETCH_HOP + STRETCH_FRAME]
        self.nominal += self.hop_in
        lo = max(self.nominal - STRETCH_SEARCH, 0)
        hi = self.nominal + STRETCH_SEARCH
        cand = sliding_window_view(self.buf[lo:hi + STRETCH_FRAME], STRETCH_FRAME)
        cand = cand[:hi - lo + 1]
        score = (cand @ target) / (np.sqrt(np.einsum("ij,ij->i", cand, cand)) + 1e-9)
        # The nominal pointer carries the time scale, not the chosen one: letting
        # the search offset accumulate makes the output drift longer every frame.
        self.pos = lo + int(np.argmax(score))
        return out


def stretch(chunks, speed: float):
    """Yield ``chunks`` time-scaled by ``speed``, pitch untouched."""
    if speed == 1.0:
        yield from chunks
        return
    scaler = Stretch(speed)
    for chunk in chunks:
        out = scaler.push(chunk)
        if len(out):
            yield out
    rest = scaler.flush()
    if len(rest):
        yield rest


class SpeakRequest(BaseModel):
    text: str
    voice: str | None = None
    speed: float = 1.0
    # "f32": raw float32 streamed as it is generated. "wav", "mp3", "ogg": the
    # whole reading as one file, sent once it is complete.
    format: Literal["f32", "wav", "mp3", "ogg"] = "f32"
    # "normal": the engine reads the text as typed (POST spelled "phê ô ét tê").
    # "special": respell.py rewrites terms first (POST as "post", AP as "ây pi").
    pronunciation: Literal["normal", "special"] = "normal"


def wav_bytes(chunks) -> bytes:
    """Collect float32 chunks into a complete 16-bit mono WAV file."""
    audio = np.concatenate([np.zeros(0, dtype=np.float32), *chunks])
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SAMPLE_RATE)
        out.writeframes(pcm.tobytes())
    return buf.getvalue()


# format -> (libsndfile container, codec, media type). The libsndfile that the
# soundfile wheels bundle carries LAME and Vorbis, so no encoder is installed.
ENCODINGS = {
    "mp3": ("MP3", "MPEG_LAYER_III", "audio/mpeg"),
    "ogg": ("OGG", "VORBIS", "audio/ogg"),
}
# A tape the window sends to /api/encode: 20 000 characters read at 0.5x is
# under an hour of 16-bit audio at 48 kHz, about 330 MB; past that it is a mistake.
ENCODE_MAX_BYTES = 400 * 1024 * 1024


# What /v1/audio/speech can answer with besides WAV and raw PCM.
OPENAI_ENCODINGS = {
    "mp3": ENCODINGS["mp3"],
    "opus": ("OGG", "OPUS", "audio/ogg"),
    "flac": ("FLAC", "PCM_16", "audio/flac"),
}


def encode_audio(audio: np.ndarray, fmt: str) -> bytes:
    """``audio`` (float32 mono at ``SAMPLE_RATE``) as a complete file in ``fmt``, a key
    of ``ENCODINGS`` or ``OPENAI_ENCODINGS``."""
    import soundfile

    container, codec, _ = (ENCODINGS | OPENAI_ENCODINGS)[fmt]
    buf = io.BytesIO()
    with soundfile.SoundFile(buf, "w", SAMPLE_RATE, 1, format=container, subtype=codec) as out:
        # A second at a time: libvorbis works on the stack, and a minute of audio
        # handed over at once overflows it, which ends the process.
        for at in range(0, len(audio), SAMPLE_RATE):
            out.write(np.clip(audio[at:at + SAMPLE_RATE], -1.0, 1.0))
    return buf.getvalue()


def _warm() -> None:
    """Load the model, trying again until it does: the first start downloads it,
    and a network that was down then must not leave the app dead until a restart."""
    while True:
        try:
            engine()
            # Read the voice list now, while the model is loaded: a page opened
            # after it was dropped for being idle then lists them without a reload.
            preset_voices()
            default_voice()
            return
        except EngineUnavailable as exc:  # /api/status reports it meanwhile
            print(exc, file=sys.stderr, flush=True)
            time.sleep(LOAD_RETRY)


@app.get("/api/status")
def status() -> dict:
    """``ready`` once the model has loaded; ``loaded`` is false while it is
    dropped for being idle - still ready, the next reading loads it again."""
    if _engine is not None or (_engine_loaded_once and _engine_error is None):
        state = {"state": "ready", "loaded": _engine is not None}
        if _device is not None:  # "cpu", "cuda" or "dml": where it runs, or will again
            state["device"] = _device
        if _engine_kind is not None:  # "rust" or "onnx"
            state["engine"] = _engine_kind
        return state
    if _engine_error is not None:
        return {"state": "error", "detail": _engine_error}
    return {"state": "loading"}


@app.get("/api/version")
def version() -> dict:
    """The version this server runs, so a client can tell it from its own."""
    import cli  # standard library only at import; the version lives there

    return {"version": cli.__version__}


@app.get("/api/voices")
def voices() -> dict:
    listed, error = all_voices()
    info = {
        "voices": listed,
        "default": default_voice(),
        "sampleRate": SAMPLE_RATE,
        "maxChars": MAX_CHARS,
    }
    if error is not None:
        info["cloneError"] = error
    return info


PRONUNCIATIONS = ("normal", "special")

# The engine packs sentences into chunks of up to 256 characters by default.
# Three sentences packed into one 226-character chunk made it speak a phrase
# twice ("post bằng ESP HTTP post bằng ESP HTTP client") in 5 of 20 readings,
# about as often once ESP was respelled; at 120 none of 20 did. A sentence longer than
# this is still split at its commas, as before.
CHUNK_CHARS = 120

# The engine's babble guard - a chunk of three syllables or fewer that says more than
# it was given ("Vâng." as "Vâng khi tại.") is generated again, twice at most - runs
# in infer() only, never in infer_stream(). A reading the client takes whole loses
# nothing by waiting for it, and a reading this short is one tiny chunk anyway.
SHORT_WORDS = 3


# A pause written in the text: [nghỉ 0.8s], [pause: 500ms], [nghỉ]. Whatever is inside
# <en>...</en> is text. The spaces are bounded so that a long run of them stays cheap.
# web/text.js has the same pattern (PAUSE).
_PAUSE = re.compile(
    r"<en>.*?</en>|(?P<tag>\[\s{0,4}(?:"
    + "|".join(form for word in ("nghỉ", "nghi", "pause", "break")
               for form in (word, unicodedata.normalize("NFD", word)))
    + r")\s{0,4}[:=]?\s{0,4}(?:(?P<n>\d{1,6}(?:[.,]\d{1,6})?|[.,]\d{1,6})"
      r"\s{0,4}(?P<unit>ms|gi(?:â|a\u0302)y|s)?)?\s{0,4}\])", re.IGNORECASE | re.DOTALL)
PAUSE_DEFAULT = 0.45           # seconds, for a tag that names none
PAUSE_MIN, PAUSE_MAX = 0.05, 5.0
# All the pauses of one reading, in seconds: 20 000 characters of tags would
# otherwise ask for hours of silence, held in memory when a whole file is made.
PAUSE_TOTAL = 600.0


def split_pauses(text: str) -> list[str | float]:
    """The text cut at its pause tags.

    :return: strings to read and, between them, the pauses in seconds (held within
        ``PAUSE_MIN``-``PAUSE_MAX``). A string has something to say: punctuation left
        alone between two tags is dropped. A text without a tag comes back whole.
    """
    parts: list[str | float] = []

    def say(piece: str) -> None:
        piece = piece.strip()
        if parts:  # "một [nghỉ 1s], hai": the comma has nothing before it any more
            piece = piece.lstrip(",.;:!?… ")
        if any(c.isalnum() for c in piece):
            parts.append(piece)

    at = 0
    for match in _PAUSE.finditer(text):
        if not match["tag"]:
            continue
        say(text[at:match.start()])
        seconds = PAUSE_DEFAULT
        if match["n"]:
            seconds = float(match["n"].replace(",", "."))
            if (match["unit"] or "").lower() == "ms":
                seconds /= 1000
        parts.append(min(max(seconds, PAUSE_MIN), PAUSE_MAX))
        at = match.end()
    if not at:
        return [text]
    say(text[at:])
    return parts


def synthesize(text: str, voice: str | None = None, speed: float = 1.0,
               pronunciation: str = "normal", origin: str | None = None,
               whole: bool = False):
    """Validate a request and return ``(voice, chunks)``.

    ``chunks`` yields float32 arrays at ``SAMPLE_RATE`` as the engine produces
    them, time-scaled by ``speed``. Validation runs here, eagerly, and raises
    ``ValueError`` - so the HTTP route can still answer 400 before streaming,
    and the CLI can report it before opening any output.

    ``origin`` (``"client=<ip> format=<fmt>"``) logs the reading's queue, start
    and end; the CLI passes none and logs nothing. ``whole``: the caller collects
    the whole reading before using it (a WAV, MP3 or OGG file), so the engine reads
    it in one call, with its babble guard, instead of streaming it.

    A pause tag in the text (see :func:`split_pauses`) is that much silence on top of
    what the voice leaves around it; ``speed`` does not change it.
    """
    text = text.strip()
    if not text:
        raise ValueError("Chưa có văn bản để đọc.")
    if len(text) > MAX_CHARS:
        raise ValueError(f"Văn bản dài quá {MAX_CHARS} ký tự.")
    if pronunciation not in PRONUNCIATIONS:
        raise ValueError(f"Cách đọc phải là {' hoặc '.join(PRONUNCIATIONS)}.")
    if not SPEED_MIN <= speed <= SPEED_MAX:
        raise ValueError(f"Tốc độ phải trong khoảng {SPEED_MIN}-{SPEED_MAX}.")

    parts = split_pauses(text)
    if sum(part for part in parts if isinstance(part, float)) > PAUSE_TOTAL:
        raise ValueError(f"Tổng các khoảng nghỉ dài quá {PAUSE_TOTAL / 60:.0f} phút.")

    tts = engine()
    # A cloned voice travels to the engine as its enrolled pair; like a word in
    # the user's lexicon, it wins over a preset that later takes the same name.
    preset = tts.resolve_voice_name(voice) if voice else None
    try:
        clone = clones.find(voice)
    except ValueError:
        if preset is None:  # the voice asked for may be in the file that is broken
            raise
        clone = None
    if clone is not None:
        resolved = clone["name"]
        ref = {"speaker_emb": clone["speaker_emb"], "codes": clone["codes"]}
    else:
        resolved = ref = preset or (None if voice else default_voice())
    if resolved is None:
        raise ValueError(f"Không có giọng '{voice}'.")

    if pronunciation == "special":
        user = lexicon.load_user()
        parts = [part if isinstance(part, float) else respell.special(part, user)
                 for part in parts]
    spoken = [part for part in parts if isinstance(part, str)]

    def in_one_call(piece: str) -> bool:
        return whole or len(piece.split()) <= SHORT_WORDS

    # On CUDA a one-call reading may capture a CUDA graph for its batch size, and
    # a stream's kernels on the scheduler's thread meanwhile break the capture and
    # kill the scheduler for good. So it runs alone; at RTF ~0.01 that is brief.
    alone = _device == "cuda" and any(map(in_one_call, spoken))

    def generate():
        if alone:
            _wait_streams_drained(tts)
        for part in parts:
            if isinstance(part, float):
                yield np.zeros(round(part * SAMPLE_RATE), dtype=np.float32)
                continue
            if in_one_call(part):
                source = iter([tts.infer(part, voice=ref, max_chars=CHUNK_CHARS)])
            else:
                source = tts.infer_stream(part, voice=ref, max_chars=CHUNK_CHARS)
            for chunk in stretch(source, speed):
                yield np.asarray(chunk, dtype=np.float32)

    def chunks():
        # The turn is taken on the first chunk asked for, not here, so a
        # request that fails validation never queues; closing the generator
        # (the listener hung up) gives the turn back.
        with _turns.turn(exclusive=alone):
            yield from generate()

    def logged_chunks():
        # chunks(), plus a line when the reading queues, when its turn comes and
        # when it ends - done, hung-up or error - with what it cost.
        rid = next(_reading_ids)
        reading, waiting = _turns.load()
        log_reading(rid, f"queue {origin} ahead={reading + waiting} reading={reading} "
                         f"waiting={waiting}" + (f" text={text!r}" if LOG_TEXT else ""))
        arrived = time.monotonic()
        with _turns.turn(exclusive=alone):
            waited = time.monotonic() - arrived
            log_reading(rid, f"start waited={waited:.2f}s voice={resolved} speed={speed:.2f} "
                             f"pronunciation={pronunciation} chars={len(text)} "
                             f"spoken_chars={sum(map(len, spoken))}")
            source = generate()
            frames = count = 0
            compute = first = 0.0
            outcome, detail = "done", ""
            try:
                while True:
                    # Only the time spent in the engine counts toward the RTF: a
                    # stream sits at the yield below while the client drains it.
                    begun = time.monotonic()
                    try:
                        chunk = next(source)
                    except StopIteration:
                        break
                    now = time.monotonic()
                    compute += now - begun
                    if not count:
                        first = now - arrived
                    frames += len(chunk)
                    count += 1
                    yield chunk
            except GeneratorExit:
                outcome = "hung-up"
                raise
            except Exception as exc:
                outcome, detail = "error", f" error={exc!r}"
                raise
            finally:
                source.close()
                audio = frames / SAMPLE_RATE
                rtf = f"{compute / audio:.2f}" if audio else "-"
                log_reading(rid, f"{outcome} audio={audio:.2f}s compute={compute:.2f}s "
                                 f"rtf={rtf} first={first:.2f}s chunks={count} "
                                 f"wall={time.monotonic() - arrived:.2f}s{detail}")

    return resolved, (logged_chunks() if origin else chunks())


def _wait_streams_drained(tts, timeout: float = 5.0) -> None:
    """Wait until the CUDA stream scheduler has no slot busy.

    A listener who hangs up hands the turn back at once, but the scheduler only
    notices the cancelled slot on its next frame; until then it is still
    launching kernels. Past ``timeout`` the reading goes ahead regardless.
    """
    sched = getattr(tts, "_stream_sched", None)
    deadline = time.monotonic() + timeout
    while sched is not None and sched.n_active and time.monotonic() < deadline:
        time.sleep(0.01)


# Readings admitted at once, being read or waiting; one more is answered 503. A
# waiting reading holds a thread, so the queue needs an end.
MAX_QUEUED = 200
_admitted = 0
_admitted_lock = threading.Lock()

# Whatever may wait for a turn runs on threads of its own. On anyio's shared 40, as
# many waiting readings left none to fetch the next chunk of the ones holding the
# turns, so no turn ever ended and the server hung for good.
_reading_threads = anyio.CapacityLimiter(math.inf)


async def in_reading_thread(func, *args):
    """``func(*args)`` on a thread that may wait for a turn."""
    return await anyio.to_thread.run_sync(func, *args, limiter=_reading_threads)


def admit_reading() -> None:
    """Take a place in the queue, or raise the 503; ``release_reading`` gives it back."""
    global _admitted
    with _admitted_lock:
        if _admitted >= MAX_QUEUED:
            raise HTTPException(503, "Đang có quá nhiều lượt đọc, hãy thử lại sau ít phút.",
                                headers={"Retry-After": "30"})
        _admitted += 1


def release_reading() -> None:
    global _admitted
    with _admitted_lock:
        _admitted -= 1


class ClosingStream(StreamingResponse):
    """An admitted reading's stream: each chunk is fetched on a reading thread, and
    however the response ends its generator is closed and its place given back.

    When the listener hangs up, Starlette stops iterating and skips the
    background task, leaving the generator open until the garbage collector
    finds it - and an open reading holds its turn, so the queue behind it stalls.
    """

    def __init__(self, content, **kwargs) -> None:
        async def chunks():
            # None ends it: StopIteration cannot cross from the thread into a coroutine.
            while (chunk := await in_reading_thread(next, content, None)) is not None:
                yield chunk

        super().__init__(chunks(), **kwargs)
        self._source = content

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            release_reading()
            # Shielded: a cancelled request would otherwise skip the close.
            with anyio.CancelScope(shield=True):
                await in_reading_thread(self._source.close)


@app.post("/api/tts/stream")
async def tts_stream(req: SpeakRequest, request: Request):
    """Stream raw float32 LE samples at 48 kHz as they are generated.

    ``speed`` scales the duration and leaves the pitch where it is, so the
    stream is always 48 kHz and the client plays it back untouched.

    ``format: "wav"`` (or ``"mp3"``, ``"ogg"``) trades the streaming for a file
    any player opens: the whole reading is synthesized first, then sent as one
    file with its real length in ``Content-Length``.
    """
    return await _admitted_reading(_read_aloud, req, request)


async def _admitted_reading(read, req, request: Request) -> Response:
    """``read(req, client address)`` on a reading thread, holding a place in the queue
    until its response is done with."""
    admit_reading()
    response = None
    try:
        response = await in_reading_thread(read, req,
                                           request.client.host if request.client else "-")
        return response
    finally:
        if not isinstance(response, ClosingStream):  # that one gives its place back itself
            release_reading()


def _read_aloud(req: SpeakRequest, client: str) -> Response:
    """The response to ``req``: the whole file, or a stream still to be generated."""
    try:
        _, chunks = synthesize(req.text, req.voice, req.speed, req.pronunciation,
                               origin=f"client={client} format={req.format}",
                               whole=req.format != "f32")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    if req.format != "f32":
        if req.format == "wav":
            body, media = wav_bytes(chunks), "audio/wav"
        else:
            audio = np.concatenate([np.zeros(0, dtype=np.float32), *chunks])
            body, media = encode_audio(audio, req.format), ENCODINGS[req.format][2]
        return Response(
            body,
            media_type=media,
            headers={"X-Sample-Rate": str(SAMPLE_RATE), "Cache-Control": "no-store",
                     "Content-Disposition": f'inline; filename="speech.{req.format}"'},
        )

    def samples():
        # A failure here lands mid-body, so the client sees a short stream
        # rather than an HTTP error; it reports that as a playback failure.
        with closing(chunks):
            for chunk in chunks:
                yield chunk.tobytes()

    return ClosingStream(
        samples(),
        media_type="application/octet-stream",
        headers={"X-Sample-Rate": str(SAMPLE_RATE), "Cache-Control": "no-store"},
    )


# The voices every OpenAI client offers, as the nearest of this engine's.
OPENAI_VOICES = {"alloy": "Hải Đăng", "echo": "Minh Đức", "fable": "Thanh Bình",
                 "onyx": "Đức Trí", "nova": "Ngọc Huyền", "shimmer": "Mai Anh"}
OPENAI_MODEL = "vieneu-v3-turbo"
OPENAI_PCM_RATE = 24_000  # what OpenAI's "pcm" is, and its clients assume


class OpenAISpeech(BaseModel):
    """OpenAI's ``audio/speech`` request. Any ``model`` is this engine; fields it does
    not have (``instructions``) are ignored, as clients send them unasked."""

    input: str
    model: str = OPENAI_MODEL
    voice: str | dict | None = None
    response_format: str = "mp3"
    speed: float = 1.0
    stream_format: str = "audio"
    # Not OpenAI's; see SpeakRequest.
    pronunciation: Literal["normal", "special"] = "normal"


def _half_rate(chunks):
    """Mono float32 ``chunks`` at half their sample rate, as they come.

    A 95-tap low-pass first, so what lies above the new limit does not fold back into
    the speech. Yields half the samples in all, with no delay.
    """
    reach = 47
    n = np.arange(-reach, reach + 1)
    taps = (np.sinc(n * 0.46) * np.blackman(2 * reach + 3)[1:-1]).astype(np.float32)
    taps /= taps.sum()
    held = np.zeros(reach, dtype=np.float32)
    for chunk in itertools.chain(chunks, [np.zeros(reach, dtype=np.float32)]):
        held = np.concatenate([held, chunk])
        if len(held) >= len(taps):
            half = np.convolve(held, taps, "valid")[::2]
            held = held[2 * len(half):]
            yield half


def _openai_speech(req: OpenAISpeech, client: str) -> Response:
    """The response to an OpenAI request: a file, or raw PCM still to be generated."""
    formats = (*OPENAI_ENCODINGS, "wav", "pcm")
    if req.response_format not in formats:
        raise HTTPException(400, f"response_format '{req.response_format}' không có; "
                                 f"dùng {', '.join(formats)}.")
    if req.stream_format != "audio":
        raise HTTPException(400, f"stream_format '{req.stream_format}' không có; dùng audio.")
    voice = req.voice.get("id") if isinstance(req.voice, dict) else req.voice
    if voice is not None and not isinstance(voice, str):
        raise HTTPException(400, "voice phải là tên giọng.")
    alias = OPENAI_VOICES.get((voice or "").lower())
    if alias and not any(v["name"] == voice for v in all_voices()[0]):
        voice = alias
    pcm = req.response_format == "pcm"
    try:
        _, chunks = synthesize(req.input, voice, req.speed, req.pronunciation,
                               origin=f"client={client} format=openai-{req.response_format}",
                               whole=not pcm)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None

    headers = {"Cache-Control": "no-store"}
    if pcm:
        def samples():
            with closing(chunks):
                for chunk in _half_rate(chunks):
                    yield (np.clip(chunk, -1.0, 1.0) * 32767).astype("<i2").tobytes()

        return ClosingStream(samples(), media_type="audio/pcm",
                             headers={**headers, "X-Sample-Rate": str(OPENAI_PCM_RATE)})
    if req.response_format == "wav":
        return Response(wav_bytes(chunks), media_type="audio/wav", headers=headers)
    audio = np.concatenate([np.zeros(0, dtype=np.float32), *chunks])
    return Response(encode_audio(audio, req.response_format), headers=headers,
                    media_type=OPENAI_ENCODINGS[req.response_format][2])


@app.post("/v1/audio/speech")
async def openai_speech(req: OpenAISpeech, request: Request):
    """OpenAI's text to speech, so that its clients can use this server. ``pcm`` is
    streamed as it is generated; the other formats are whole files."""
    return await _admitted_reading(_openai_speech, req, request)


@app.get("/v1/models")
def openai_models() -> dict:
    """The one model there is, under its own name and the one clients ask for."""
    return {"object": "list", "data": [
        {"id": name, "object": "model", "created": 0, "owned_by": "voice-tts"}
        for name in (OPENAI_MODEL, "tts-1")]}


class LexiconEntry(BaseModel):
    word: str
    say: str
    matchCase: bool = False


class LexiconBody(BaseModel):
    user: list[LexiconEntry]


def _lexicon_state(user: list[dict]) -> dict:
    return {"builtin": lexicon.builtin(), "user": user}


@app.get("/api/lexicon")
def lexicon_get() -> dict:
    """The built-in words and the user's own, which ``special`` reads with."""
    try:
        return _lexicon_state(lexicon.load_user())
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from None


@app.put("/api/lexicon")
def lexicon_put(body: LexiconBody) -> dict:
    """Replace the user's words. One list for the whole server: on a LAN server
    everyone who holds the token reads, and edits, the same one."""
    try:
        return _lexicon_state(lexicon.save_user([e.model_dump() for e in body.user]))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


async def _read_octets(request: Request, limit: int, too_big: str) -> bytes:
    """The whole ``application/octet-stream`` body, at most ``limit`` bytes."""
    # Octets only: a text/plain POST is one another site may send with no
    # preflight, and nothing of ours sends that.
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/octet-stream":
        await _drain(request)
        raise HTTPException(415, "Cần Content-Type application/octet-stream.")
    # Read the body before any other refusal: answering while the client is
    # still sending makes Windows abort the connection instead of showing a 400.
    # Counted as it arrives, since a chunked body has no Content-Length to trust.
    if int(request.headers.get("content-length") or 0) > limit:
        raise HTTPException(413, too_big)
    parts, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, too_big)
        parts.append(chunk)
    return b"".join(parts)


@app.post("/api/encode")
async def encode(request: Request, format: str):
    """Encode a tape the client already holds: 16-bit LE mono PCM at 48 kHz in,
    an MP3 or OGG file out. Saving a reading as MP3 then costs no second synthesis.
    """
    body = await _read_octets(request, ENCODE_MAX_BYTES, "Âm thanh quá dài để mã hoá.")
    if format not in ENCODINGS:
        raise HTTPException(400, f"Định dạng phải là {' hoặc '.join(ENCODINGS)}.")
    if not body or len(body) % 2:
        raise HTTPException(400, "Cần âm thanh 16-bit mono 48 kHz.")
    audio = np.frombuffer(body, dtype="<i2").astype(np.float32) / 32767
    # Encoding blocks for seconds on a long tape; keep the event loop free.
    data = await run_in_threadpool(encode_audio, audio, format)
    return Response(data, media_type=ENCODINGS[format][2],
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": f'inline; filename="speech.{format}"'})


# A clip to clone from. The engine enrolls the first 8 s once its edges are
# trimmed; under 3 s it has too little of the voice to go on.
CLONE_MAX_BYTES = 20 * 1024 * 1024
CLONE_MIN_SECONDS = 3.0
CLONE_SUFFIXES = (".wav", ".mp3", ".flac", ".ogg")
# Of that, how long somebody must be heard, pauses inside the speech included.
CLONE_MIN_SPEECH = 2.0


def _speech_seconds(path: str) -> float:
    """From the first to the last sound in the clip's first minute, in seconds; 0 when
    all of it is below -50 dBFS, as a muted microphone records."""
    import soundfile

    with soundfile.SoundFile(path) as clip:
        audio = clip.read(60 * clip.samplerate, dtype="float32", always_2d=True).mean(axis=1)
        frame = max(1, clip.samplerate // 50)
    audio = audio[: len(audio) // frame * frame].reshape(-1, frame)
    level = np.sqrt((audio ** 2).mean(axis=1))
    if not len(level) or level.max() < 10 ** (-50 / 20):
        return 0.0
    heard = np.flatnonzero(level > level.max() * 10 ** (-35 / 20))
    return float(heard[-1] - heard[0] + 1) / 50


def _enroll_clip(body: bytes, name: str, suffix: str) -> dict:
    """Enroll ``body`` (an audio file) and store it as the voice ``name``."""
    import tempfile

    import soundfile

    tts = engine()
    taken = lambda n: tts.resolve_voice_name(n) is not None  # noqa: E731
    clones.check_new(name, taken)
    fd, tmp = tempfile.mkstemp(prefix="voice-tts-clone-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(body)
        try:
            seconds = soundfile.info(tmp).duration
        except Exception:
            raise ValueError("Không đọc được file âm thanh - dùng WAV, MP3, FLAC hoặc OGG.") from None
        if seconds < CLONE_MIN_SECONDS:
            raise ValueError(f"Mẫu giọng cần ít nhất {CLONE_MIN_SECONDS:.0f} giây "
                             f"(file này {seconds:.1f} giây).")
        speech = _speech_seconds(tmp)
        if speech < CLONE_MIN_SPEECH:
            raise ValueError("Không nghe thấy tiếng nói trong mẫu - kiểm tra lại micro." if not speech
                             else f"Mẫu chỉ có {speech:.1f} giây tiếng nói, "
                                  f"cần ít nhất {CLONE_MIN_SPEECH:.0f} giây.")
        # Enrolling runs the engine for a few seconds of CPU: it waits its turn
        # like a reading, rather than slowing the ones being heard.
        with _turns.turn():
            speaker_emb, codes = tts.encode_reference(tmp)
    finally:
        os.remove(tmp)
    used = min(seconds, 8.0)
    return clones.add(name, speaker_emb, codes, f"Giọng của bạn · mẫu {used:.0f} giây", taken)


@app.post("/api/voices/clone")
async def voice_clone(request: Request, name: str, filename: str = "") -> dict:
    """Clone a voice from an audio file in the body (``application/octet-stream``).

    ``filename`` only lends its extension, so the decoder knows an MP3 when it
    sees one. The clip is enrolled once and dropped; what is kept is the speaker
    embedding and reference codes, in ``voices.json`` in the data dir.
    """
    body = await _read_octets(request, CLONE_MAX_BYTES, "File mẫu giọng quá lớn (tối đa 20 MB).")
    if not body:
        raise HTTPException(400, "Chưa có file mẫu giọng.")
    suffix = Path(filename).suffix.lower()
    try:
        record = await in_reading_thread(_enroll_clip, body, name,
                                         suffix if suffix in CLONE_SUFFIXES else "")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return _clone_entry(record)


@app.delete("/api/voices/{name}")
def voice_delete(name: str) -> dict:
    """Forget a cloned voice. A built-in one cannot be removed."""
    try:
        removed = clones.remove(name)
    except ValueError as exc:
        raise HTTPException(500, str(exc)) from None
    if not removed:
        raise HTTPException(404, f"Không có giọng của bạn tên '{name}'.")
    return {"removed": name}


# Set by run_gui: brings its window up. A second `voice-tts gui` asks for this
# instead of starting another process with another copy of the model.
_show_window = None


@app.post("/api/window/show")
def window_show(request: Request) -> dict:
    """Show the desktop window - what a second launch asks of the running app.

    The custom header makes a browser preflight the request, and this server
    answers no preflight, so a page on another site cannot pop the window up.
    """
    if _show_window is None:
        raise HTTPException(404, "Không có cửa sổ để mở.")
    if request.headers.get("x-voice-tts") != "show":
        raise HTTPException(400, "Thiếu header X-Voice-TTS: show.")
    _show_window()
    return {"shown": True}


@app.get("/")
def index(token: str | None = None) -> FileResponse:
    """The page; ``?token=`` hands the web UI its cookie for a guarded server."""
    page = FileResponse(WEB_DIR / "index.html")
    if _token is not None and _token_ok(token):
        page.set_cookie(TOKEN_COOKIE, token, httponly=True, samesite="strict",
                        max_age=365 * 24 * 3600)
    return page


@app.get("/favicon.svg")
def favicon() -> Response:
    """The app icon, drawn from the same geometry as the tray and the window icon."""
    import icon

    return Response(icon.svg(), media_type="image/svg+xml",
                    headers={"Cache-Control": "max-age=86400"})


app.mount("/web", StaticFiles(directory=WEB_DIR), name="web")


def start_server(port: int = 0, host: str = "127.0.0.1",
                 log_level: str = "warning") -> tuple[uvicorn.Server, int, threading.Thread]:
    """Bind a socket, serve on it in a daemon thread, return the bound port."""
    sock = bind(port, host)
    server, thread = serve_sockets([sock], log_level)
    return server, sock.getsockname()[1], thread


def serve_sockets(socks: list[socket.socket],
                  log_level: str = "warning") -> tuple[uvicorn.Server, threading.Thread]:
    """One uvicorn server answering on every socket in ``socks``, in a daemon thread."""
    server = uvicorn.Server(uvicorn.Config(app, log_level=log_level))
    thread = threading.Thread(target=server.run, kwargs={"sockets": socks}, daemon=True)
    thread.start()
    return server, thread


def bind(port: int = 0, host: str = "127.0.0.1") -> socket.socket:
    """A socket listening on ``host:port``; OSError if the port is taken.

    Binding before handing the socket to uvicorn avoids the race of picking a
    free port and then losing it to another process. Listening here too means a
    request made the moment the server starts waits in the backlog instead of
    being refused while uvicorn is still starting - Linux refuses at once,
    Windows only hides it by retrying the connect for a second or two.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if sys.platform == "win32":
        # Windows' SO_REUSEADDR lets a second socket bind a port that is in use,
        # and the two then split the connections; claim the port outright.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.listen(2048)  # uvicorn's default backlog; its own listen() is then a no-op
    return sock


def start_gui_server(port: int, api_port: int | None = None
                     ) -> tuple[uvicorn.Server, int, threading.Thread]:
    """Serve on ``port``, or on any free port if that one is taken.

    The window asks for a fixed port so its page keeps one origin - the settings
    and history it stores belong to that origin. A second window, or another
    program on the port, still gets a working app, just without those.

    ``api_port``: the same server answers there too (loopback), so scripts that
    expect ``serve`` on that port share this process and its one model. Taken,
    it is skipped with a warning.
    """
    try:
        sock = bind(port)
    except OSError:
        if not port:
            raise
        print(f"voice-tts: port {port} is taken; this window will not see saved "
              "settings or history", file=sys.stderr)
        sock = bind(0)
    socks = [sock]
    if api_port:
        try:
            socks.append(bind(api_port))
        except OSError:
            print(f"voice-tts: port {api_port} is taken; the API is not served there",
                  file=sys.stderr)
    server, thread = serve_sockets(socks)
    return server, sock.getsockname()[1], thread


def lan_address() -> str:
    """This machine's address on the LAN, for a URL another machine can open.

    Connecting a UDP socket sends nothing; it only makes the OS pick the
    interface it would route through.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: never routed anywhere
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def page_urls(host: str, port: int) -> tuple[str, str]:
    """``(local, shareable)`` URLs of the page, carrying the token if one is set."""
    query = f"?token={_token}" if _token else ""
    wildcard = host in ("0.0.0.0", "::", "")
    local_host = "127.0.0.1" if wildcard else host
    shared_host = lan_address() if wildcard else host
    return f"http://{local_host}:{port}/{query}", f"http://{shared_host}:{port}/{query}"


def serve(host: str = "127.0.0.1", port: int = 8760, log_level: str = "info",
          tray: bool = False, open_browser: bool = False) -> None:
    """Run the backend until interrupted, or until "Thoát" with ``tray``."""
    import webbrowser

    local_url, shared_url = page_urls(host, port)
    if not tray:
        if open_browser:
            threading.Timer(1.0, webbrowser.open, [local_url]).start()
        uvicorn.run(app, host=host, port=port, log_level=log_level)
        return

    from tray import Tray

    server, _, thread = start_server(port, host, log_level)
    if open_browser:
        webbrowser.open(local_url)
    if Tray(local_url, on_quit=lambda: None, lan_url=shared_url).run():
        server.should_exit = True  # "Thoát": let uvicorn finish what it is sending
        thread.join(timeout=5)
    else:
        thread.join()  # no tray on this desktop: keep serving in the foreground


def window_icon() -> str | None:
    """Write the app icon as an ``.ico`` for the window; None if that fails.

    Without one, pywebview takes the icon of ``sys.executable`` - the Python
    logo for ``pythonw app.py``. The file is rewritten on every launch (it takes
    milliseconds), so it can live in the temp dir and never goes stale.
    """
    import tempfile

    import icon

    target = Path(tempfile.gettempdir()) / "voice-tts.ico"
    # Write beside it and swap in, so two windows starting at once never hand
    # WinForms a half-written file.
    staged = target.with_name(f"voice-tts-{os.getpid()}.ico")
    try:
        os.replace(icon.save_ico(staged), target)
        return str(target)
    except (OSError, ImportError, ValueError):  # no icon is cosmetic, not fatal
        staged.unlink(missing_ok=True)
        return None


def allow_microphone(origin: str) -> None:
    """Let the page at ``origin`` record from the microphone (voice cloning).

    pywebview leaves WebView2's ``PermissionRequested`` unhandled, and the request
    then fails or prompts depending on the runtime. Our own page is the only one
    the window shows, so its microphone request is granted - nothing else is: no
    other origin, no camera, no location. Windows' own privacy switch for desktop
    apps still applies on top. Must run before the first window is created.

    The profile is kept across runs and remembers a decision per origin: once a
    run without this answered "deny", WebView2 applied that and never raised
    ``PermissionRequested`` again. So the grant is also written to the profile
    itself, on every start.
    """
    try:
        # edgechromium loads the WebView2 interop assembly; only then can its
        # .NET types be imported.
        from webview.platforms import edgechromium
        from Microsoft.Web.WebView2.Core import (
            CoreWebView2PermissionKind,
            CoreWebView2PermissionState,
        )
    except Exception:
        return  # not WebView2 (no runtime, another platform): its own rules apply

    ready = edgechromium.EdgeChrome.on_webview_ready
    if getattr(ready, "allows_microphone", False):
        return

    def on_permission(_sender, args) -> None:
        if (args.PermissionKind == CoreWebView2PermissionKind.Microphone
                and str(args.Uri).startswith(origin)):
            args.State = CoreWebView2PermissionState.Allow

    def on_webview_ready(self, sender, args):
        if args.IsSuccess:
            core = sender.CoreWebView2
            core.PermissionRequested += on_permission
            try:
                # Before the page loads, so it is in place by the first click.
                core.Profile.SetPermissionStateAsync(
                    CoreWebView2PermissionKind.Microphone, origin.rstrip("/"),
                    CoreWebView2PermissionState.Allow)
            except Exception:
                pass  # a runtime older than the API: the handler above still asks
        ready(self, sender, args)

    on_webview_ready.allows_microphone = True
    # EdgeChrome subscribes ``self.on_webview_ready`` per window as it is built,
    # so patching the class covers every window created after this.
    edgechromium.EdgeChrome.on_webview_ready = on_webview_ready


def run_gui(port: int = 0, tray: bool = True, background: bool = False,
            api_port: int | None = None) -> None:
    """The desktop app: the backend on loopback plus a native window over it.

    With ``tray`` the window hides into the system tray when minimized or
    closed, and the server keeps running; "Thoát" in the tray menu ends it.
    ``background`` starts with the window already hidden there (autostart at
    login); with no tray to hide in, it is shown anyway. ``api_port``: see
    ``start_gui_server``.
    """
    import webview

    # WebView2 cancels every download while this is off - that is why "Lưu WAV"
    # used to do nothing at all. With it on, the platform shows its Save dialog.
    webview.settings["ALLOW_DOWNLOADS"] = True

    if sys.platform == "win32":
        # The taskbar groups windows by app id, and by default that is the
        # interpreter's: the button would show pythonw's logo, not ours. Set it
        # before the first window exists.
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VoiceTTS.Desktop")

    global _show_window

    _, port, _ = start_gui_server(port, api_port)
    set_gui_hosts(port, api_port)
    url = f"http://127.0.0.1:{port}/"
    if sys.platform == "win32":
        allow_microphone(url)

    window = None  # made below, once it is known whether it starts hidden
    quitting = threading.Event()

    def show() -> None:
        if window is not None:
            window.show()
            window.restore()

    def quit_app() -> None:
        quitting.set()
        window.destroy()

    # The tray comes first: only once it is up may the window start hidden in it.
    icon = None
    if tray:
        from tray import Tray

        icon = Tray(url, on_quit=quit_app, on_show=show)
        if not icon.start():
            icon = None  # no tray here: closing the window quits, as before

    # pywebview asks WinForms for FormStartPosition.CenterScreen, but it does so
    # after the form handle exists, so the window lands at 78,78 instead. Passing
    # a screen takes the branch that computes the position itself.
    # ponytail: screens[0], not a "primary" lookup pywebview does not expose - on a
    # multi-monitor box where it is not the primary, centre on that one instead.
    window = webview.create_window(
        "Voice TTS",
        url,
        width=980,
        height=760,
        resizable=False,   # drops the maximize box too; minimize and close stay
        screen=webview.screens[0],
        background_color="#000000",
        hidden=background and icon is not None,
    )
    _show_window = show

    if icon is not None:
        def on_closing():
            if quitting.is_set():
                return True
            # This handler runs on the UI thread while the close is pending;
            # hiding from here would wait on that same thread, so hand it off.
            threading.Thread(target=window.hide, daemon=True).start()
            return False  # cancel the close: the app lives on in the tray

        window.events.closing += on_closing
        window.events.minimized += window.hide
        if sys.platform == "win32":
            from tray import PopupMenu

            # Right-click opens the app's own dark menu, not the native one.
            icon.popup = PopupMenu(icon, url)

    # Returns when the window is destroyed; daemon threads go with it. pywebview
    # defaults to a private profile, wiped on exit; a profile kept in the data dir
    # is what lets the page remember settings, the draft and the history.
    webview.start(icon=window_icon(), private_mode=False,
                  storage_path=str(lexicon.data_dir() / "webview"))
    if icon is not None:
        icon.stop()


def main(argv: list[str] | None = None) -> int:
    import cli

    return cli.main(argv)


if __name__ == "__main__":
    sys.exit(main())
