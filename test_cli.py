"""Fast checks for the CLI, the server options and the token guard.

No model is loaded: a stub engine stands in for VieNeu, so this runs in seconds
and is what CI runs, together with the time-stretch check from ``test_tts.py``.
The real-model path is ``test_tts.py`` itself.

    python test_cli.py
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import wave
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np

import app
import cli
import clones

TOKEN = "s3cret-token"
ROOT = Path(__file__).resolve().parent
WORD = int(app.SAMPLE_RATE * 0.1)  # samples the stub engine emits per word


class StubEngine:
    """Just enough of ``vieneu.Vieneu`` for the HTTP layer and the CLI."""

    _default_voice = "Stub A"
    VOICES = {
        "Stub A": {"gender": "Nữ", "description": "Nữ · Bắc · stub", "featured": 1},
        "Stub B": {"gender": "Nam", "description": "Nam · Nam · stub"},
    }

    _preset_voices: dict = {}  # where presets.py puts the extra voices; not listed here

    def list_preset_voices(self):
        return [(name, name) for name in self.VOICES]

    def get_preset_voice(self, name):
        return self.VOICES[name]

    def resolve_voice_name(self, name):
        return name if name in self.VOICES else None

    def encode_reference(self, ref_audio):
        # The clip's length stands in for the voice it carries.
        import soundfile

        seconds = soundfile.info(ref_audio).duration
        # Codes are frames x codebooks, as the real engine's are.
        return np.full(192, seconds, dtype=np.float32), np.arange(32, dtype=np.int64).reshape(2, 16)

    def infer_stream(self, text, voice=None, max_chars=256):
        self.last_text = text
        self.last_voice = voice
        self.last_max_chars = max_chars
        self.last_call = "infer_stream"
        # A 220 Hz tone, 0.1 s per word, in a few chunks - enough to be audible
        # and to be told apart from silence.
        n = int(app.SAMPLE_RATE * 0.1 * max(1, len(text.split())))
        t = np.arange(n) / app.SAMPLE_RATE
        tone = (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
        yield from np.array_split(tone, 4)

    def infer(self, text, voice=None, max_chars=256):
        audio = np.concatenate(list(self.infer_stream(text, voice, max_chars)))
        self.last_call = "infer"
        return audio


class SlowEngine(StubEngine):
    """The stub, but each chunk takes a while and every reading is recorded, so a
    check can see how many ran at once and in which order they started."""

    def __init__(self, chunks: int = 4, delay: float = 0.05) -> None:
        self.chunks, self.delay = chunks, delay
        self.lock = threading.Lock()
        self.active = self.peak = 0
        self.started: list[str] = []

    def infer_stream(self, text, voice=None, max_chars=256):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.started.append(text)
        try:
            for _ in range(self.chunks):
                time.sleep(self.delay)
                yield np.zeros(WORD, dtype=np.float32)
        finally:
            with self.lock:
                self.active -= 1


def request(url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def check_parser() -> None:
    p = cli.build_parser()
    assert cli.parse(p, []).command == "gui", "no arguments must open the window"
    assert cli.parse(p, ["--no-window"]).command == "serve", "--no-window is serve"
    assert cli.parse(p, ["--no-window", "--port", "9001"]).port == 9001
    assert cli.parse(p, ["--port", "9002", "--no-window"]).command == "serve", \
        "--no-window after --port no longer means serve"
    args = cli.parse(p, ["serve", "--host", "0.0.0.0", "--port", "9000", "--token", "x"])
    assert (args.command, args.host, args.port, args.token) == ("serve", "0.0.0.0", 9000, "x")
    args = cli.parse(p, ["serve"])
    assert (args.host, args.port) == ("127.0.0.1", 8760), "serve defaults moved"
    args = cli.parse(p, [])
    assert (args.background, args.api_port) == (False, None), "gui must show its window"
    args = cli.parse(p, ["gui", "--background", "--api-port", "8760"])
    assert (args.background, args.api_port) == (True, 8760), "gui --background --api-port"
    print("parser: gui default, --no-window alias, serve options, gui --background --api-port")


def check_token(base: str) -> None:
    app.set_token(None)
    assert request(f"{base}/api/status")[0] == 200, "no token configured must stay open"

    app.set_token(TOKEN)
    try:
        assert request(f"{base}/api/status")[0] == 401, "missing token accepted"
        bad = {"Authorization": "Bearer nope"}
        assert request(f"{base}/api/status", bad)[0] == 401, "wrong token accepted"
        good = {"Authorization": f"Bearer {TOKEN}"}
        assert request(f"{base}/api/status", good)[0] == 200, "Bearer token refused"
        cookie = {"Cookie": f"{app.TOKEN_COOKIE}={TOKEN}"}
        assert request(f"{base}/api/voices", cookie)[0] == 200, "cookie token refused"
        assert request(f"{base}/api/voices", {"Cookie": f"{app.TOKEN_COOKIE}=x"})[0] == 401
        assert request(f"{base}/api/version")[0] == 401, "version must sit behind the token"
        status, _, body = request(f"{base}/api/version", good)
        assert status == 200 and json.loads(body) == {"version": cli.__version__},             f"/api/version: {status} {body!r}"

        status, headers, _ = request(f"{base}/?token={TOKEN}")
        assert status == 200, f"/?token= gave {status}"
        assert f"{app.TOKEN_COOKIE}={TOKEN}" in headers.get("set-cookie", ""), \
            "/?token= did not set the cookie the web UI relies on"
        status, headers, _ = request(f"{base}/?token=wrong")
        assert "set-cookie" not in {k.lower() for k in headers}, "a wrong token set a cookie"
        # The page itself is static; only the API carries anything worth guarding.
        assert request(f"{base}/web/app.js")[0] == 200, "static files must stay open"
    finally:
        app.set_token(None)
    print("token: 401 without, 200 with Bearer or cookie, /?token= sets it; /api/version")


def run_cli(*args: str, stdin: bytes = b"") -> tuple[int, bytes, str]:
    """``cli.py`` in a fresh process, as a user runs it: exit code, stdout, stderr.

    A subprocess is the only honest test of ``-o -``: nothing but the WAV may
    reach stdout. It also proves the remote path imports nothing beyond the
    standard library, since this process never touches ``app``.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("VOICE_TTS_")}
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run([sys.executable, str(ROOT / "cli.py"), *args], input=stdin,
                          capture_output=True, env=env, timeout=60)
    return proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace")


def wav_frames(data: bytes) -> int:
    with wave.open(io.BytesIO(data)) as wav:
        assert wav.getframerate() == app.SAMPLE_RATE, f"rate {wav.getframerate()}"
        assert (wav.getnchannels(), wav.getsampwidth()) == (1, 2), "not 16-bit mono"
        frames = wav.readframes(wav.getnframes())
        assert np.abs(np.frombuffer(frames, "<i2")).max() > 3000, "WAV is silent"
        return wav.getnframes()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def check_remote(base: str, tmp: Path) -> None:
    app.set_token(TOKEN)
    try:
        remote = ("--server", base, "--token", TOKEN)

        out = tmp / "remote.wav"
        code, _, err = run_cli("speak", "xin chào", "-o", str(out), *remote)
        assert code == 0, f"speak -o failed ({code}): {err}"
        assert wav_frames(out.read_bytes()) == 2 * WORD, "WAV length does not match the stream"

        code, stdout, err = run_cli("speak", "một hai ba", "-o", "-", "-q", *remote)
        assert code == 0, f"speak -o - failed ({code}): {err}"
        assert stdout[:4] == b"RIFF", "stdout does not start with the WAV header"
        assert wav_frames(stdout) == 3 * WORD, "stdout carries more than the WAV"

        code, stdout, err = run_cli("speak", "-o", "-", "-q", *remote, stdin="một hai ba bốn".encode())
        assert code == 0 and wav_frames(stdout) == 4 * WORD, f"stdin text not read: {err}"

        src = tmp / "text.txt"
        src.write_text("năm sáu", encoding="utf-8")
        code, stdout, err = run_cli("speak", "-f", str(src), "-o", "-", "-q", *remote)
        assert code == 0 and wav_frames(stdout) == 2 * WORD, f"-f FILE not read: {err}"

        raw = tmp / "remote.f32"
        code, _, err = run_cli("speak", "xin chào", "--raw", "-o", str(raw), *remote)
        assert code == 0 and raw.stat().st_size == 2 * WORD * 4, f"--raw wrong size: {err}"

        code, _, err = run_cli("speak", "xin chào", "-v", "Không Tồn Tại", "-o", "-", *remote)
        assert code == 2 and "Không Tồn Tại" in err, f"unknown voice: exit {code}, {err!r}"
        code, _, err = run_cli("speak", "xin chào", "-s", "3", "-o", "-", *remote)
        assert code == 2, f"out-of-range speed: exit {code}"
        code, _, err = run_cli("speak", "xin chào", "--raw", *remote)
        assert code == 2, "--raw without -o must be a usage error"
        code, _, err = run_cli("speak", "xin chào", "-o", "-", "--server", base, "--token", "nope")
        assert code == 1 and "token" in err.lower(), f"wrong token: exit {code}, {err!r}"
        code, _, err = run_cli("speak", "xin chào", "-o", "-",
                               "--server", f"http://127.0.0.1:{free_port()}")
        assert code == 1 and "reach" in err.lower(), f"server down: exit {code}, {err!r}"

        code, stdout, err = run_cli("voices", "--json", *remote)
        assert code == 0, f"voices --json failed: {err}"
        info = json.loads(stdout)
        assert [v["name"] for v in info["voices"]] == ["Stub A", "Stub B"], info
        code, stdout, _ = run_cli("voices", *remote)
        table = stdout.decode("utf-8")
        assert code == 0 and "Stub A" in table and "Bắc" in table, table

        code, stdout, err = run_cli("status", *remote)
        assert code == 0 and stdout.decode().strip() == "ready", f"status: {code} {stdout!r} {err}"
        code, stdout, _ = run_cli("status", "--json", *remote)
        assert json.loads(stdout) == {"state": "ready", "loaded": True}, stdout
        code, _, _ = run_cli("status", "--server", f"http://127.0.0.1:{free_port()}")
        assert code == 1, "status of an unreachable server must fail"
    finally:
        app.set_token(None)
    print("remote: wav, stdout, stdin, -f, --raw, bad input -> 2, auth/unreachable -> 1")


def post(base: str, body: dict) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(f"{base}/api/tts/stream", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {}, exc.read()


def check_wav_format(base: str) -> None:
    """``"format": "wav"`` answers a whole, playable file; the default stays raw."""
    status, headers, body = post(base, {"text": "xin chào", "format": "wav"})
    assert status == 200, f"format wav: {status} {body[:200]!r}"
    assert headers["content-type"] == "audio/wav", headers["content-type"]
    assert int(headers["content-length"]) == len(body), "WAV must carry its length"
    assert wav_frames(body) == 2 * WORD, "WAV frames do not match the speech"

    status, headers, body = post(base, {"text": "xin chào", "format": "wav", "speed": 0.75})
    slack = app.STRETCH_FRAME + app.STRETCH_SEARCH + app.STRETCH_HOP
    assert status == 200 and abs(wav_frames(body) - 2 * WORD / 0.75) <= slack, "wav at 0.75x"

    status, headers, body = post(base, {"text": "xin chào"})
    assert headers["content-type"] == "application/octet-stream", "default is no longer raw"
    assert len(body) == 2 * WORD * 4, "raw stream length changed"

    assert post(base, {"text": "xin chào", "format": "flac"})[0] == 422, "unknown format accepted"
    assert post(base, {"text": " ", "format": "wav"})[0] == 400, "empty text as wav accepted"

    # The engine's babble guard runs only in infer(): a file and a short reading go
    # through it, a long raw stream still streams.
    long = "một câu đủ dài để đọc thành nhiều đoạn"
    for body, want in (({"text": long, "format": "wav"}, "infer"),
                       ({"text": long, "format": "mp3"}, "infer"),
                       ({"text": long}, "infer_stream"),
                       ({"text": "Vâng."}, "infer"),
                       ({"text": "Tóm lại là vậy."}, "infer_stream")):
        assert post(base, body)[0] == 200, body
        assert app._engine.last_call == want, (body, app._engine.last_call)
    print("format: wav is a whole 16-bit file with its length, raw stays the default; "
          "files and short readings go through the engine's babble guard")


MAGIC = {"mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"), "ogg": (b"OggS",)}


def decoded_frames(data: bytes, fmt: str) -> int:
    """Frames in an MP3/OGG file, checked to be 48 kHz mono and not silent."""
    import soundfile

    assert data.startswith(MAGIC[fmt]), f"{fmt} starts with {data[:4]!r}"
    audio, rate = soundfile.read(io.BytesIO(data), dtype="float32")
    assert rate == app.SAMPLE_RATE and audio.ndim == 1, f"{fmt}: {rate} Hz, shape {audio.shape}"
    assert np.abs(audio).max() > 0.1, f"{fmt} is silent"
    return len(audio)


def check_encode(base: str, tmp: Path) -> None:
    """MP3 and OGG: whole readings over HTTP, encoded tapes, and the CLI."""
    # Encoder priming and padding move the length a little; 50 ms is far below
    # the 100 ms one stub word lasts.
    slack = app.SAMPLE_RATE // 20
    for fmt, mime in (("mp3", "audio/mpeg"), ("ogg", "audio/ogg")):
        status, headers, body = post(base, {"text": "xin chào", "format": fmt})
        assert status == 200, f"format {fmt}: {status} {body[:200]!r}"
        assert headers["content-type"] == mime, headers["content-type"]
        assert abs(decoded_frames(body, fmt) - 2 * WORD) <= slack, f"{fmt} length is off"

        # What the window sends: the 16-bit tape it already holds.
        tone = (0.3 * np.sin(2 * np.pi * 220 * np.arange(3 * WORD) / app.SAMPLE_RATE))
        pcm = (tone * 32767).astype("<i2").tobytes()
        req = urllib.request.Request(f"{base}/api/encode?format={fmt}", data=pcm,
                                     headers={"Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.headers["content-type"] == mime, resp.headers["content-type"]
            assert abs(decoded_frames(resp.read(), fmt) - 3 * WORD) <= slack, f"encode {fmt}"

    def encode_status(query: str, data: bytes) -> int:
        req = urllib.request.Request(f"{base}/api/encode{query}", data=data,
                                     headers={"Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    assert encode_status("?format=flac", b"\0\0") == 400, "unknown encode format accepted"
    assert encode_status("?format=mp3", b"") == 400, "empty tape accepted"
    assert encode_status("?format=mp3", b"\0\0\0") == 400, "half a sample accepted"

    # A plain-text POST is what another site can send without a preflight.
    req = urllib.request.Request(f"{base}/api/encode?format=mp3", data=b"\0\0",
                                 headers={"Content-Type": "text/plain"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("a text/plain encode was accepted")
    except urllib.error.HTTPError as exc:
        assert exc.code == 415, exc.code

    # The size cap holds for a chunked body too, which has no Content-Length.
    import http.client

    saved, app.ENCODE_MAX_BYTES = app.ENCODE_MAX_BYTES, 4000
    try:
        conn = http.client.HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=10)
        conn.request("POST", "/api/encode?format=mp3", body=iter([b"\0" * 1000] * 8),
                     headers={"Content-Type": "application/octet-stream"}, encode_chunked=True)
        assert conn.getresponse().status == 413, "a chunked body past the cap was taken"
        conn.close()
    finally:
        app.ENCODE_MAX_BYTES = saved

    # The CLI picks the format from the file name, or from --format; locally it
    # encodes in process, against a server it asks the server to.
    for flags in ([], ["--server", base]):
        for name, extra, fmt in (("cli.mp3", [], "mp3"), ("cli.ogg", [], "ogg"),
                                 ("cli.bin", ["--format", "mp3"], "mp3")):
            out = tmp / name
            if flags:
                code, _, err = run_cli("speak", "một hai ba", "-o", str(out), "-q", *flags, *extra)
                assert code == 0, f"remote {name}: {err}"
            else:
                assert cli.main(["speak", "một hai ba", "-o", str(out), "-q", *extra]) == 0
            assert abs(decoded_frames(out.read_bytes(), fmt) - 3 * WORD) <= slack, (flags, name)
    code, stdout, err = run_cli("speak", "một hai", "-o", "-", "-q", "--format", "ogg",
                                "--server", base)
    assert code == 0 and abs(decoded_frames(stdout, "ogg") - 2 * WORD) <= slack, err
    code, _, _ = run_cli("speak", "một", "--raw", "--format", "mp3", "-o", "-", "--server", base)
    assert code == 2, "--raw with --format must be a usage error"
    print("encode: mp3/ogg readings, /api/encode tapes, CLI by extension or --format")


def check_turns(base: str) -> None:
    """At most VOICE_TTS_MAX_STREAMS readings at once (2 unless set), the others wait
    their turn in arrival order, and a listener who hangs up mid-stream hands the
    turn on."""
    env = {k: v for k, v in os.environ.items() if k != "VOICE_TTS_MAX_STREAMS"}
    out = subprocess.run([sys.executable, "-c", "import app; print(app.MAX_STREAMS)"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split()[-1] == "2", f"unset must run 2 at once, got {out.stdout!r}"

    stub = app._engine
    engine = app._engine = SlowEngine()
    try:
        names = ("one", "two", "three", "four", "five")
        results: dict[str, int] = {}

        def read(name: str) -> None:
            results[name] = post(base, {"text": name, "format": "wav"})[0]

        threads = []
        for name in names:
            thread = threading.Thread(target=read, args=(name,))
            thread.start()
            threads.append(thread)
            time.sleep(0.03)  # arrive in this order, all before "one" is done
        for thread in threads:
            thread.join(10)
        assert results == dict.fromkeys(names, 200), results
        peak = min(app.MAX_STREAMS, len(names))
        assert engine.peak == peak, f"{engine.peak} readings ran at once, not {peak}"
        assert engine.started == list(names), f"served out of order: {engine.started}"

        # Every turn held by a 10 s stream, abandoned after its first bytes (over
        # SHORT_WORDS words, or the engine reads it in one call and nothing streams).
        engine.chunks, engine.delay = 1000, 0.01
        conns = []
        for _ in range(app.MAX_STREAMS):
            conn = http.client.HTTPConnection("127.0.0.1", urlsplit(base).port, timeout=10)
            conn.request("POST", "/api/tts/stream", json.dumps({"text": "đọc dở rồi bỏ đi"}),
                         {"Content-Type": "application/json"})
            conn.getresponse().read(WORD * 4)
            conns.append(conn)
        engine.chunks = 4  # the next reading is short again
        for conn in conns:
            conn.close()
        begun = time.monotonic()
        status = post(base, {"text": "sau đó", "format": "wav"})[0]
        waited = time.monotonic() - begun
        assert status == 200, status
        assert waited < 3, f"an abandoned stream kept the turn for {waited:.1f} s"
    finally:
        app._engine = stub
    print(f"turns: at most {app.MAX_STREAMS} at once (VOICE_TTS_MAX_STREAMS, 2 unless set), "
          "the rest in arrival order, a hang-up hands the turn on")


def openai_post(base: str, body: dict, headers: dict | None = None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(f"{base}/v1/audio/speech", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def check_openai(base: str) -> None:
    """What an OpenAI client sends is read, and refused in the shape it understands."""
    import soundfile

    ask = {"model": "tts-1", "input": "một hai ba bốn năm", "voice": "Stub B"}
    seconds = 0.5  # the stub's tone for five words
    for fmt, media in ((None, "audio/mpeg"), ("mp3", "audio/mpeg"), ("wav", "audio/wav"),
                       ("flac", "audio/flac"), ("opus", "audio/ogg")):
        status, headers, body = openai_post(base, ask | ({"response_format": fmt} if fmt else {}))
        assert status == 200 and headers["content-type"] == media, (fmt, status, body[:200])
        assert abs(soundfile.info(io.BytesIO(body)).duration - seconds) < 0.1, fmt
    assert app._engine.last_voice == "Stub B", app._engine.last_voice

    status, headers, body = openai_post(base, ask | {"response_format": "pcm"})
    assert status == 200 and headers["content-type"].startswith("audio/pcm"), (status, headers)
    pcm = np.frombuffer(body, dtype="<i2") / 32767
    assert len(pcm) == seconds * 24000, f"pcm: {len(pcm)} samples"
    tone = 0.3 * np.sin(2 * np.pi * 220 * np.arange(len(pcm)) / 24000)
    assert np.abs(pcm - tone)[100:-100].max() < 0.002, "pcm is not the tone at 24 kHz"

    # The names every OpenAI client offers stand for voices of this engine.
    stub = app._engine
    stub.VOICES = stub.VOICES | {"Ngọc Huyền": {"gender": "Nữ", "description": "Nữ · Bắc"}}
    try:
        for voice in ("nova", "Nova", {"id": "nova"}):
            assert openai_post(base, ask | {"voice": voice})[0] == 200, voice
            assert stub.last_voice == "Ngọc Huyền", (voice, stub.last_voice)
    finally:
        del stub.VOICES

    def refused(body: dict, want: int, *words: str) -> None:
        status, _, answer = openai_post(base, body)
        error = json.loads(answer).get("error")
        assert status == want and error and set(error) == {"message", "type", "param", "code"}, \
            (body, status, answer)
        for word in words:
            assert word in error["message"], (word, error)

    refused(ask | {"voice": "nobody"}, 400, "nobody")
    refused(ask | {"response_format": "aac"}, 400, "aac", "mp3")
    refused(ask | {"stream_format": "sse"}, 400, "sse")
    refused(ask | {"speed": 4.0}, 400)
    refused(ask | {"input": " "}, 400)
    refused({"model": "tts-1"}, 400, "input")

    status, _, body = request(f"{base}/v1/models")
    models = json.loads(body)
    assert status == 200 and models["object"] == "list" and models["data"][0]["object"] == "model"
    status, _, body = request(f"{base}/v1/nothing")
    assert status == 404 and "error" in json.loads(body), body
    assert "detail" in json.loads(request(f"{base}/api/nothing")[2]), "/api changed its errors"

    app.set_token(TOKEN)
    try:
        for status, _, body in (openai_post(base, ask), request(f"{base}/v1/models")):
            assert status == 401 and json.loads(body)["error"]["code"] == "invalid_api_key", body
        good = {"Authorization": f"Bearer {TOKEN}"}
        assert openai_post(base, ask, good)[0] == 200, "the token as API key was refused"
    finally:
        app.set_token(None)

    queued, app.MAX_QUEUED = app.MAX_QUEUED, 0
    try:
        refused(ask, 503)
    finally:
        app.MAX_QUEUED = queued
    print("openai: every format, voice aliases, its error shape, token as key, admission")


def check_burst(base: str) -> None:
    """More readings than the server has worker threads (anyio's 40): the ones
    waiting their turn must not hold the threads the ones being heard run on, or
    nothing ever finishes. Past ``MAX_QUEUED`` a new one is refused, not queued."""
    stub, queued = app._engine, app.MAX_QUEUED
    app._engine = SlowEngine(chunks=4, delay=0.01)
    results: list[int] = []

    def read(fmt: str) -> None:
        results.append(post(base, {"text": "một câu đủ dài để đọc", "format": fmt})[0])

    def burst(count: int) -> None:
        results.clear()
        threads = [threading.Thread(target=read, args=(("f32", "wav")[i % 2],), daemon=True)
                   for i in range(count)]
        for thread in threads:
            thread.start()
        time.sleep(0.2)
        begun = time.monotonic()
        assert request(f"{base}/api/status")[0] == 200
        assert time.monotonic() - begun < 1, "a full queue kept /api/status waiting"
        for thread in threads:
            thread.join(10)

    try:
        burst(60)
        assert results == [200] * 60, f"{results.count(200)} of 60 readings finished"
        app.MAX_QUEUED = 5
        burst(20)
        assert len(results) == 20 and set(results) == {200, 503}, results
        app.MAX_QUEUED = queued
        burst(3)
        assert results == [200] * 3, f"the refused ones kept their places: {results}"
    finally:
        app._engine, app.MAX_QUEUED = stub, queued
    print("burst: 60 readings at once all finish and /api/status answers meanwhile; "
          "past MAX_QUEUED a new one gets 503")


class GraphEngine(SlowEngine):
    """SlowEngine whose ``infer`` records what else ran beside it: on CUDA a
    whole reading may capture a graph, and nothing may run on the GPU meanwhile."""

    def __init__(self) -> None:
        super().__init__(chunks=6, delay=0.05)
        self.beside_infer = []

    def infer(self, text, voice=None, max_chars=256):
        with self.lock:
            self.beside_infer.append(self.active)
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.started.append(text)
        try:
            time.sleep(0.2)
            return np.zeros(WORD, dtype=np.float32)
        finally:
            with self.lock:
                self.active -= 1


def check_full_speed() -> None:
    """Loading the engine opts the process out of Windows' background throttling."""
    if os.name != "nt":
        print("full speed: Windows only, skipped")
        return
    # In a process of its own: the setting cannot be told from one an earlier check made.
    out = subprocess.run([sys.executable, "-c", """if 1:
        import ctypes, app
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        def throttling():
            state = (ctypes.c_ulong * 3)(1, 0, 0)
            assert kernel32.GetProcessInformation(ctypes.c_void_p(kernel32.GetCurrentProcess()), 4,
                                                  state, ctypes.sizeof(state))
            return state[1] & 1, state[2] & 1
        before = throttling()
        app.ENGINE_KIND = "none such"
        try:
            app._load_engine()
        except ValueError:
            pass
        print(before, throttling())
        """], capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert out.stdout.strip() == "(0, 0) (1, 0)", (out.stdout, out.stderr)
    print("full speed: loading the engine turns Windows' background throttling off")


def check_engine_kind() -> None:
    """On the CPU the Rust engine reads, and the ONNX one where it cannot be had."""
    import rust_engine

    class RustStub(StubEngine):
        pass

    asked = []

    def rust(threads=0):
        asked.append(threads)
        return RustStub()

    def broken(threads=0):
        raise RuntimeError("no vieneu_native module")

    fake = types.ModuleType("vieneu")
    fake.Vieneu = lambda **kwargs: StubEngine()
    saved = (rust_engine.load, app.ENGINE_KIND, app.ENGINE_DEVICE, app._engine, app._device,
             app._engine_kind, app.pick_device, app.keep_short_questions)
    saved_vieneu = sys.modules.get("vieneu")
    sys.modules["vieneu"] = fake
    app.keep_short_questions = lambda: None  # patches the real vieneu, which is not here
    app.pick_device = lambda requested: requested if requested != "auto" else "cpu"
    try:
        for kind, device, load, want in (("auto", "cpu", rust, "rust"), ("rust", "cpu", rust, "rust"),
                                         ("onnx", "cpu", rust, "onnx"), ("auto", "dml", rust, "onnx"),
                                         ("auto", "cpu", broken, "onnx")):
            rust_engine.load, app.ENGINE_KIND, app.ENGINE_DEVICE = load, kind, device
            app._engine = app._load_engine()
            got = "rust" if isinstance(app._engine, RustStub) else "onnx"
            assert got == want == app.status()["engine"], (kind, device, got, app.status())
        assert asked == [app.ENGINE_THREADS] * 2, asked
        for kind, load, words in (("rust", broken, "vieneu_native"), ("cobol", rust, "VOICE_TTS_ENGINE")):
            rust_engine.load, app.ENGINE_KIND, app.ENGINE_DEVICE = load, kind, "cpu"
            try:
                app._load_engine()
            except (RuntimeError, ValueError) as exc:
                assert words in str(exc), exc
            else:
                raise AssertionError(f"VOICE_TTS_ENGINE={kind} quietly read with something else")
    finally:
        (rust_engine.load, app.ENGINE_KIND, app.ENGINE_DEVICE, app._engine, app._device,
         app._engine_kind, app.pick_device, app.keep_short_questions) = saved
        if saved_vieneu is None:
            del sys.modules["vieneu"]
        else:
            sys.modules["vieneu"] = saved_vieneu
    print("engine kind: Rust on the CPU, ONNX where it is missing or asked for")


def check_cuda_alone(base: str) -> None:
    """On CUDA a reading taken in one call (a file, or three words or fewer) runs
    alone: vieneu may capture a CUDA graph for it, and a stream's kernels on
    another thread during a capture break both - and kill the stream scheduler
    for good. It still waits its turn in arrival order, so it starves nobody."""
    stub, device = app._engine, app._device
    engine = app._engine = GraphEngine()
    app._device = "cuda"
    try:
        order = [("s1", {"text": "một hai ba bốn năm", "format": "f32"}),
                 ("s2", {"text": "sáu bảy tám chín mười", "format": "f32"}),
                 ("w1", {"text": "cả bài một lần", "format": "wav"}),
                 ("s3", {"text": "mười một mười hai mười ba", "format": "f32"}),
                 ("w2", {"text": "chào", "format": "f32"})]  # short: infer() too
        results = {}

        def read(name, body):
            results[name] = post(base, body)[0]

        threads = []
        for name, body in order:
            threads.append(threading.Thread(target=read, args=(name, body)))
            threads[-1].start()
            time.sleep(0.03)
        for thread in threads:
            thread.join(10)
        assert results == dict.fromkeys(results, 200) and len(results) == 5, results
        assert engine.beside_infer == [0, 0], f"infer ran beside {engine.beside_infer} readings"
        texts = [body["text"] for _, body in order]
        assert engine.started == texts, f"served out of order: {engine.started}"

        # On the CPU the same mix shares the turns as before.
        engine.started.clear()
        engine.beside_infer.clear()
        app._device = "cpu"
        threads = [threading.Thread(target=read, args=(name, body)) for name, body in order[:3]]
        for thread in threads:
            thread.start()
            time.sleep(0.03)
        for thread in threads:
            thread.join(10)
        assert engine.beside_infer == [app._turns.slots - 1], engine.beside_infer
    finally:
        app._engine, app._device = stub, device
    print("cuda alone: a one-call reading runs alone on CUDA, in arrival order; "
          "the CPU still shares")


def check_idle_unload(base: str) -> None:
    """Nobody reading for IDLE_UNLOAD seconds drops the model and hands its RAM
    back; the next reading loads it again. Neither /api/status nor opening the
    page notices: the status stays ready and the voice list is kept."""
    stub, loader, idle = app._engine, app._load_engine, app.IDLE_UNLOAD
    loads = []

    def load():
        loads.append(1)
        return StubEngine()

    app._load_engine = load
    app.IDLE_UNLOAD = 0.3
    presets, default = app._presets, app._default
    # As the server starts: the warm-up loads the model, then only readings come
    # (a script on the API) - nobody has asked for the voice list yet.
    app._engine = app._presets = app._default = None
    try:
        app._warm()
        loads.clear()
        assert post(base, {"text": "xin chào", "format": "wav"})[0] == 200
        assert not app.unload_if_idle(), "unloaded right after a reading"
        time.sleep(0.4)
        # The server's own reaper may have got there first; either way it is gone.
        assert app.unload_if_idle() or app._engine is None, "an idle model was kept"
        assert app._engine is None
        assert json.loads(request(f"{base}/api/status")[2]) == {"state": "ready", "loaded": False}
        status, _, body = request(f"{base}/api/voices")
        assert status == 200 and "Stub A" in body.decode(), body
        assert not loads, "opening the page loaded the model again"

        assert post(base, {"text": "xin chào", "format": "wav"})[0] == 200
        assert len(loads) == 1, f"the next reading loaded {len(loads)} models"
        assert json.loads(request(f"{base}/api/status")[2]) == {"state": "ready", "loaded": True}

        # However long a reading runs, the model stays under it.
        app._engine = SlowEngine(chunks=10, delay=0.06)
        reading = threading.Thread(target=post, args=(base, {"text": "đọc lâu", "format": "wav"}))
        reading.start()
        time.sleep(0.45)
        assert not app.unload_if_idle(), "unloaded under a reading"
        reading.join(10)

        app.IDLE_UNLOAD = 0
        time.sleep(0.4)
        assert not app.unload_if_idle(), "VOICE_TTS_IDLE_UNLOAD=0 must keep the model"
    finally:
        app._engine, app._load_engine, app.IDLE_UNLOAD = stub, loader, idle
        app._presets, app._default = presets, default

    env = {k: v for k, v in os.environ.items() if k != "VOICE_TTS_IDLE_UNLOAD"}
    out = subprocess.run([sys.executable, "-c", "import app; print(app.IDLE_UNLOAD)"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and float(out.stdout.split()[-1]) == 300, out
    assert "idle-unload" in {t.name for t in threading.enumerate()}, "no idle reaper running"
    print("idle unload: after VOICE_TTS_IDLE_UNLOAD s (300 unless set, 0 never), never "
          "under a reading; status and voice list unaffected, the next reading reloads")


def check_load_failure(base: str) -> None:
    """A model that will not load says why, on every route that needs it, and is
    tried again: a download that failed must not need a restart of the app."""
    saved = (app._engine, app._load_engine, app._engine_error, app._engine_failed_at,
             app._engine_loaded_once, app._presets, app._default, app.LOAD_RETRY)
    attempts = []

    def load():
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError("mạng hỏng")
        return StubEngine()

    app._engine, app._load_engine, app._engine_loaded_once = None, load, False
    app._presets = app._default = None
    app.LOAD_RETRY = 60.0
    try:
        for status, body in ((lambda r: (r[0], r[2]))(post(base, {"text": "xin chào"})),
                             (lambda r: (r[0], r[2]))(request(f"{base}/api/voices"))):
            assert status == 503 and "mạng hỏng" in json.loads(body)["detail"], (status, body)
        assert len(attempts) == 1, "a burst of requests must not each repeat a failed load"
        state = json.loads(request(f"{base}/api/status")[2])
        assert state["state"] == "error" and "mạng hỏng" in state["detail"], state

        # The app tries again by itself, until it loads.
        app.LOAD_RETRY = app._engine_failed_at = 0.0
        app._warm()
        assert len(attempts) == 3, attempts
        assert json.loads(request(f"{base}/api/status")[2])["state"] == "ready"
        assert post(base, {"text": "xin chào"})[0] == 200
    finally:
        (app._engine, app._load_engine, app._engine_error, app._engine_failed_at,
         app._engine_loaded_once, app._presets, app._default, app.LOAD_RETRY) = saved
    print("load failure: 503 with the reason on every route, tried again until it loads")


def check_reading_log(base: str) -> None:
    """Every reading leaves queue, start and end lines on stderr - whatever the
    uvicorn log level - and the text itself only with VOICE_TTS_LOG_TEXT=1."""
    stub = app._engine
    engine = app._engine = SlowEngine(chunks=8, delay=0.05)
    err = io.StringIO()
    # One turn, so "bí mật" queues behind "trước" whatever VOICE_TTS_MAX_STREAMS says.
    slots, app._turns.slots = app._turns.slots, 1
    try:
        with contextlib.redirect_stderr(err):
            first = threading.Thread(target=post, args=(base, {"text": "trước", "format": "wav"}))
            first.start()
            time.sleep(0.1)  # "trước" holds the turn, so the next one queues
            assert post(base, {"text": "bí mật", "format": "wav", "speed": 1.25})[0] == 200
            first.join(10)

            # Hung up after the first bytes of a long stream (over SHORT_WORDS
            # words, or the engine reads it in one call and nothing streams).
            engine.chunks, engine.delay = 1000, 0.01
            conn = http.client.HTTPConnection("127.0.0.1", urlsplit(base).port, timeout=10)
            conn.request("POST", "/api/tts/stream", json.dumps({"text": "đọc dở rồi bỏ đi"}),
                         {"Content-Type": "application/json"})
            conn.getresponse().read(WORD * 4)
            conn.close()
            engine.chunks, engine.delay = 2, 0.0
            assert post(base, {"text": "sau đó", "format": "wav"})[0] == 200  # waits out the hang-up

            app.LOG_TEXT = True
            assert post(base, {"text": "nói to", "format": "wav"})[0] == 200
    finally:
        app.LOG_TEXT = False
        app._engine = stub
        app._turns.slots = slots
    lines = [line for line in err.getvalue().splitlines() if line.startswith("reading #")]

    def of(rid: str) -> list[str]:
        return [line.split(" ", 2)[2] for line in lines if line.split(" ", 2)[1] == rid]

    ids = list(dict.fromkeys(line.split(" ", 2)[1] for line in lines))
    assert len(ids) == 5, f"expected 5 readings in the log, got {ids}: {lines}"
    first_id, secret, dropped, after, loud = ids

    queue, start, end = of(secret)
    assert queue.startswith("queue client=127.0.0.1 format=wav ahead=1 reading=1 waiting=0"), queue
    assert "bí mật" not in "\n".join(lines), "text logged without VOICE_TTS_LOG_TEXT"
    assert start.startswith("start waited=") and "voice=Stub A" in start, start
    assert "speed=1.25 pronunciation=normal chars=6" in start, start
    waited = float(start.split("waited=")[1].split("s")[0])
    assert waited > 0.1, f"queued behind a 0.4 s reading but waited {waited} s"
    assert end.startswith("done audio=") and " rtf=" in end and " chunks=" in end, end

    assert of(first_id)[0].split(" ")[3] == "ahead=0", of(first_id)
    assert of(dropped)[-1].startswith("hung-up "), of(dropped)
    assert of(after)[-1].startswith("done "), of(after)
    assert of(loud)[0].endswith("text='nói to'"), of(loud)
    print("reading log: queue, start, done / hung-up per reading; text only on request")


def check_cli_failures(base: str, tmp: Path) -> None:
    """What goes wrong while reading is one line and exit 1, never a traceback, and
    the file that was at ``-o`` is still the one it was."""
    import http.server

    good = ("--server", base)

    def failed(what: str, *args: str, code: int = 1) -> str:
        got, _, err = run_cli("speak", *args)
        assert got == code and err.startswith("voice-tts: ") and err.count("\n") == 1, (what, got, err)
        assert sorted(p.name for p in out.iterdir()) == names, (what, list(out.iterdir()))
        assert all((out / n).read_bytes() == b"the old one" for n in names), f"{what}: file touched"
        return err

    out = tmp / "failures"
    out.mkdir()
    names = ["old.f32", "old.mp3", "old.wav"]
    for name in names:
        (out / name).write_bytes(b"the old one")

    src = tmp / "encoded.txt"
    src.write_bytes("một hai ba".encode("utf-16"))
    code, stdout, err = run_cli("speak", "-f", str(src), "-o", "-", "-q", *good)
    assert code == 0 and wav_frames(stdout) == 3 * WORD, f"UTF-16 with a BOM not read: {err}"
    src.write_bytes("đây là".encode("cp1258"))
    err = failed("cp1258", "-f", str(src), "-o", str(out / "old.wav"), *good)
    assert "UTF-8" in err, err

    class Broken(http.server.BaseHTTPRequestHandler):
        """Streams a second of audio and dies, or streams it all and cannot encode."""

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/api/encode"):
                self.send_error(500)
                return
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n%s\r\n" % (4 * WORD, bytes(4 * WORD)))
            if self.headers.get("Authorization"):  # how a check asks for a whole stream
                self.wfile.write(b"0\r\n\r\n")
            self.close_connection = True

        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Broken)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        bad = ("--server", f"http://127.0.0.1:{server.server_port}")
        for name in names:
            raw = ("--raw",) if name.endswith("f32") else ()
            failed(f"cut stream, {name}", "xin chào", "-o", str(out / name), *raw, *bad)
        failed("encoder", "xin chào", "-o", str(out / "old.mp3"), "--token", "whole", *bad)
    finally:
        server.shutdown()
        server.server_close()

    code, _, err = run_cli("speak", "xin chào", "-o", str(out / "old.wav"), "-q", *good)
    assert code == 0 and wav_frames((out / "old.wav").read_bytes()) == 2 * WORD, err
    assert sorted(p.name for p in out.iterdir()) == names, "a staged file was left behind"
    print("cli failures: UTF-16 read, other encodings, a cut stream and a failed encode are "
          "one line and leave the old file alone")


def check_local(tmp: Path) -> None:
    """The in-process engine path (the stub stands in for VieNeu)."""
    out = tmp / "local.wav"
    assert cli.main(["speak", "xin chào", "-o", str(out), "-q"]) == 0
    assert wav_frames(out.read_bytes()) == 2 * WORD, "local WAV length is off"

    assert cli.main(["speak", "xin chào", "-s", "0.75", "-o", str(out), "-q"]) == 0
    slow = wav_frames(out.read_bytes())
    slack = app.STRETCH_FRAME + app.STRETCH_SEARCH + app.STRETCH_HOP
    assert abs(slow - 2 * WORD / 0.75) <= slack, f"0.75x gave {slow} frames"

    assert cli.main(["speak", "xin chào", "-v", "Không Tồn Tại", "-o", str(out), "-q"]) == 2
    assert cli.main(["speak", " ", "-o", str(out), "-q"]) == 2, "empty text accepted"
    print("local: in-process engine, speed, validation -> 2")


def check_gui_host(base: str) -> None:
    """The window's backend answers its own address only: a page that rebinds
    a hostname to 127.0.0.1 sends that hostname, and is refused."""
    port = base.rsplit(":", 1)[1]
    app.set_gui_hosts(int(port))
    try:
        for host, want in ((f"127.0.0.1:{port}", 200), (f"localhost:{port}", 200),
                           (f"evil.example:{port}", 421), ("127.0.0.1:1", 421)):
            assert request(f"{base}/api/status", {"Host": host})[0] == want, host
        assert request(f"{base}/", {"Host": f"evil.example:{port}"})[0] == 421, "page served"
    finally:
        app.set_gui_hosts(None)
    assert request(f"{base}/api/status", {"Host": "evil.example"})[0] == 200, "serve mode refused"
    print("gui host: only 127.0.0.1/localhost on its port; serve mode takes any")


def check_gui_port() -> None:
    """The window's backend keeps one port, so the page's storage keeps one origin;
    a port already taken - by another app or a second window - falls back."""
    assert cli.parse(cli.build_parser(), []).port == cli.GUI_PORT == 8761, \
        "gui no longer defaults to the fixed port"
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        taken = holder.getsockname()[1]
        try:
            app.start_server(taken)
        except OSError:
            pass
        else:
            raise AssertionError("a second server bound a port that is in use")
        server, port, thread = app.start_gui_server(taken)
        try:
            assert port != taken and port > 0, f"no fallback from {taken}: {port}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    print("gui port: fixed by default, an occupied port is refused and falls back")


def check_gui_api_port() -> None:
    """``gui --api-port`` answers the API on a second port from the same server -
    scripts that expect ``serve`` on 8760 reach the window's process and its one
    model. A port already taken costs only that second address."""
    api = free_port()
    server, port, thread = app.start_gui_server(0, api_port=api)
    try:
        for p in (port, api):
            assert request(f"http://127.0.0.1:{p}/api/status")[0] == 200, f"port {p} silent"
        app.set_gui_hosts(port, api)
        try:
            for host, want in ((f"127.0.0.1:{api}", 200), (f"localhost:{port}", 200),
                               (f"evil.example:{api}", 421)):
                assert request(f"http://127.0.0.1:{api}/api/status", {"Host": host})[0] == want, host
        finally:
            app.set_gui_hosts(None)
        # A second window on the same API port: it starts anyway, on its own port.
        second, port2, thread2 = app.start_gui_server(0, api_port=api)
        second.should_exit = True
        thread2.join(timeout=5)
        assert port2 not in (port, api), port2
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    print("gui api port: one server on both ports, both behind the host check, taken is fine")


def check_window_show(base: str) -> None:
    """A second ``voice-tts gui`` shows the running window and exits instead of
    starting another process with another copy of the model."""
    port = int(base.rsplit(":", 1)[1])

    def show(headers: dict) -> int:
        req = urllib.request.Request(f"{base}/api/window/show", data=b"", method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    calls = []
    assert show({"X-Voice-TTS": "show"}) == 404, "serve has no window to show"
    run_gui = app.run_gui
    app._show_window = lambda: calls.append("show")
    app.run_gui = lambda *a, **k: calls.append("started")
    try:
        # Without the header a page on another site could send it with no preflight.
        assert show({}) == 400 and not calls, calls
        assert show({"X-Voice-TTS": "show"}) == 200 and calls == ["show"], calls
        assert cli.main(["gui", "--port", str(port)]) == 0
        assert calls == ["show", "show"], f"a second launch did not hand over: {calls}"
        # Autostart while the app already runs: nothing to do, nothing to show.
        assert cli.main(["gui", "--background", "--port", str(port)]) == 0
        assert calls == ["show", "show"], f"--background with one running: {calls}"
        assert cli.main(["gui", "--port", str(free_port())]) == 0
        assert calls[-1] == "started", "nobody on the port, yet no window started"
    finally:
        app._show_window = None
        app.run_gui = run_gui
    print("window show: a second gui shows the first and exits, header required, 404 in serve")


def check_tray() -> None:
    """The tray's menu and its fallback, without putting an icon on screen."""
    import tray

    calls = []
    icon = tray.Tray("http://127.0.0.1:1/", lan_url="http://192.168.0.2:1/",
                     on_show=lambda: calls.append("show"), on_quit=lambda: calls.append("quit"))
    labels = [label for label, _ in icon.menu_items()]
    assert labels == ["Mở cửa sổ", "Mở trong trình duyệt", "Sao chép URL", "Thoát"], labels
    dict(icon.menu_items())["Mở cửa sổ"]()
    assert calls == ["show"], calls

    # The popup menu draws each entry with the icon named by its key, and shows
    # the address that "Sao chép URL" copies.
    page = (ROOT / "web" / "tray.html").read_text(encoding="utf-8")
    for key, _, _ in icon.entries():
        assert f"\n  {key}: '" in page, f"web/tray.html has no icon for {key!r}"
    api = tray._PopupApi(type("Popup", (), {"tray": icon})())
    got = api.info()
    assert got["address"] == "192.168.0.2:1", got
    assert [i["label"] for i in got["items"]] == labels, got

    headless = tray.Tray("http://127.0.0.1:1/", on_quit=lambda: None)
    assert "Mở cửa sổ" not in [label for label, _ in headless.menu_items()], \
        "serve --tray has no window to open"

    # No tray backend (a Linux box without AppIndicator, say) must not take the
    # app down with it: start() reports False and the caller keeps going.
    broken = tray.Tray("http://127.0.0.1:1/", on_quit=lambda: None)
    broken._make_icon = lambda: (_ for _ in ()).throw(RuntimeError("no tray here"))
    assert broken.start() is False, "a failing backend must report False"
    assert broken.run() is False, "a failing backend must report False from run() too"

    p = cli.build_parser()
    args = cli.parse(p, ["serve", "--tray", "--open"])
    assert args.tray and args.open, "serve --tray --open not parsed"
    assert cli.parse(p, ["--no-tray"]).tray is False, "gui --no-tray not parsed"
    assert cli.parse(p, []).tray is True, "the window must use the tray by default"
    print("tray: menu, headless menu, backend failure falls back")


def check_page_fresh(base: str) -> None:
    """After an update the window runs the new page: the page and /web/* are
    revalidated on every load (a 304 when unchanged), never taken from a cache
    the browser judged fresh on its own."""
    for path in ("/", "/web/app.js", "/web/app.css", "/web/index.html"):
        status, headers, _ = request(f"{base}{path}")
        headers = {k.lower(): v for k, v in headers.items()}
        assert status == 200, f"{path}: {status}"
        assert headers.get("cache-control") == "no-cache", f"{path}: {headers.get('cache-control')}"
        assert headers.get("etag"), f"{path} has no ETag to revalidate with"
    status, headers, body = request(f"{base}/")
    assert 'id="appVersion"' in body.decode(), "the header has no place for the version"
    print("page: / and /web/* revalidate on every load; the header shows the version")


def check_icon(base: str, tmp: Path) -> None:
    """One design everywhere: a black disc, a white ring and five white bars."""
    import icon

    image = icon.image(64)
    assert image.size == (64, 64) and image.mode == "RGBA", (image.size, image.mode)
    px = image.getpixel
    assert px((0, 0))[3] == 0, "the corner outside the disc must be transparent"
    assert px((32, 32))[:3] == (255, 255, 255), "the middle bar is not white"
    assert px((32, 2))[:3] == (255, 255, 255), "the ring is not white"
    assert px((32, 8)) == (0, 0, 0, 255), "the disc between ring and bars is not black"
    white = lambda x: px((x, 32))[:3] == (255, 255, 255)
    runs = sum(1 for x in range(8, 57) if white(x) and not white(x - 1))
    assert runs == 5, f"expected 5 bars across the middle, found {runs}"
    # The title bar takes the 16 px image: there the bars once merged into one blob.
    for size in icon.ICO_SIZES:
        small = icon.image(size)
        row = [small.getpixel((x, size // 2))[:3] == (255, 255, 255) for x in range(size)]
        runs = sum(1 for x in range(size) if row[x] and (x == 0 or not row[x - 1]))
        assert runs == 7, f"{size} px: expected ring + 5 bars + ring across the middle, found {runs} runs"

    ico = tmp / "voice-tts.ico"
    icon.save_ico(ico)
    data = ico.read_bytes()
    assert data[:4] == b"\0\0\1\0", "not an ICO file"
    assert int.from_bytes(data[4:6], "little") >= 4, "the ICO lacks the small sizes"

    status, headers, body = request(f"{base}/favicon.svg")
    assert status == 200, f"/favicon.svg gave {status}"
    assert headers.get("content-type", "").startswith("image/svg+xml"), headers
    svg = body.decode()
    assert svg.count("<circle") == 1 and svg.count("<rect") == 5, svg
    page = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'href="/favicon.svg"' in page, "the page does not use the shared favicon"
    print("icon: disc + ring + 5 bars, ICO with small sizes, /favicon.svg on the page")


def check_lexicon(base: str, tmp: Path) -> None:
    """POST, AP and Board reach the engine in a spelling it reads right."""
    import lexicon
    from vieneu_utils.phonemize_text import normalize_to_chunks_v3_with_gaps,         phonemize_text_with_emotions

    cases = {
        "Gửi POST tới AP trên Board.": "Gửi post tới ây pi trên bo.",
        "GET, PUT, PATCH và DELETE": "get, put, patch và delete",
        "board, BOARD, Board-level": "bo, bo, bo-level",
        "ESP32, esp32, ESP 32, Esp32-S3":
            "i ét pi ba hai, i ét pi ba hai, i ét pi ba hai, i ét pi ba hai-S3",
        "bằng ESP HTTP client, hỏi về esp": "bằng i ét pi HTTP client, hỏi về i ét pi",
        # Whole words only, and what the user already marked as English stays.
        "POSTMAN, APP, onboard, Boards, ap, Post, ESP320, ESPs":
            "POSTMAN, APP, onboard, Boards, ap, Post, ESP320, ESPs",
        "đọc <en>AP board</en> nguyên văn, AP thì không": "đọc <en>AP board</en> nguyên văn, ây pi thì không",
    }
    for text, want in cases.items():
        assert lexicon.apply(text) == want, f"{text!r} -> {lexicon.apply(text)!r}"
    # The table is keyed by the casefolded word: a second entry for "Vout" beside
    # "VOUT" would silently replace the first.
    keys = [w.casefold() for w, _, _ in lexicon.ENTRIES]
    assert len(keys) == len(set(keys)), sorted(k for k in keys if keys.count(k) > 1)
    # The regex matches "Wıfı" case-insensitively, but its casefold is not "wifi":
    # the respelling must come from the alternative that matched, not a lookup.
    wifi = [{"word": "wifi", "say": "oai phai", "matchCase": False}]
    assert lexicon.apply("Bật Wıfı và WIFI", wifi) == "Bật oai phai và oai phai"

    # What the engine's own front end makes of it, model-free: the spelled-out
    # Vietnamese letters (phê ô ét tê) are the bug being fixed.
    def phonemes(text: str) -> str:
        chunks, _ = normalize_to_chunks_v3_with_gaps(lexicon.apply(text), max_chars=256)
        return " ".join(phonemize_text_with_emotions(c) for c in chunks)

    for text, want, wrong in (("Gửi POST lên server", "pˈoʊst", "fˈe ˈo"),
                              ("Gọi GET", "ɡˈɛt", "ɣˈəː2 ˈɛ"),
                              ("Kết nối AP wifi", "ˈəɪ pˈi", "ˈæp"),
                              ("Cắm Board vào", "bˈɔ ", "bˈɔːɹd"),
                              ("Nạp ESP32 xong", "ˈi ˈɛɜt̪ pˈi bˈaː hˈaːj", "fˈe"),
                              ("bằng ESP HTTP client", "ˈi ˈɛɜt̪ pˈi ˈeɪtʃ", "fˈe")):
        got = phonemes(text)
        assert want in got and wrong not in got, f"{text!r}: {got!r}"

    # The paragraph that looped: packed at 256 its first three sentences were one
    # 226-character chunk; at CHUNK_CHARS no chunk holds more than two of them.
    looped = ("có mạng rồi thì gửi dữ liệu. ESP32 S3 có sẵn cảm biến nhiệt độ bên trong, đo "
              "nhiệt độ của chính con chip. đọc giá trị, đóng gói thành chuỗi json, rồi gửi "
              "HTTP post bằng ESP HTTP client. gói tin đi qua router lên server. server trả về "
              "mã hai trăm, nghĩa là đã nhận. lặp lại vài giây một lần là bạn có dữ liệu theo "
              "thời gian.")
    chunks, _ = normalize_to_chunks_v3_with_gaps(lexicon.apply(looped), max_chars=app.CHUNK_CHARS)
    assert max(len(c) for c in chunks) <= app.CHUNK_CHARS, chunks
    assert all(c.count(". ") <= 1 for c in chunks), chunks

    # "normal" (the default) hands the engine the text as typed - POST is
    # spelled as before; "special" respells it first.
    raw = "Gửi POST tới AP trên Board"
    for body, want in (({"text": raw}, raw),
                       ({"text": raw, "pronunciation": "normal"}, raw),
                       ({"text": raw, "pronunciation": "special"}, "Gửi post tới ây pi trên bo")):
        status, _, answer = post(base, body)
        assert status == 200, f"{body}: {status} {answer[:200]!r}"
        assert app._engine.last_text == want, (body, app._engine.last_text)
        assert app._engine.last_max_chars == app.CHUNK_CHARS, app._engine.last_max_chars
    assert post(base, {"text": raw, "pronunciation": "loud"})[0] == 422, "unknown mode accepted"

    # The CLI, in-process and against the server, sends the same choice.
    for flags, want in (([], raw), (["--pronunciation", "special"], "Gửi post tới ây pi trên bo")):
        out = tmp / "pron.wav"
        assert cli.main(["speak", raw, "-o", str(out), "-q", *flags]) == 0
        assert app._engine.last_text == want, ("local", flags, app._engine.last_text)
        code, _, err = run_cli("speak", raw, "-o", str(out), "--server", base, *flags)
        assert code == 0, err
        assert app._engine.last_text == want, ("remote", flags, app._engine.last_text)
    code, _, _ = run_cli("speak", raw, "-o", "-", "--server", base, "--pronunciation", "loud")
    assert code == 2, "an unknown --pronunciation must be a usage error"
    print("lexicon: POST/GET/... as English words, AP as ây pi, Board as bo, whole words only")


TERM_STATES = ("on", "pending", "listen", "known-limit")
# Units sea_g2p leaves as English letters ("pf" is pi ép, "mv" em vi): a sign the
# number in front of them was not read as a quantity.
LETTER_UNITS = {"pf", "nf", "uf", "mv", "kv", "ns", "mh", "uh", "dbm"}
VOWELS = re.compile("[aeiouyɑæɐəɛɜɪɔʊʌɚɝɯɤøœɨᵻᵿɒɵʉ]")


def check_terms() -> None:
    """terms.tsv: each checked term reaches the engine as the row says, and as words
    its front end can say - no spoken punctuation, no syllable without a vowel, no
    unit left as English letters. Model-free: only sea_g2p, the engine's front end."""
    import respell
    from sea_g2p import Normalizer, SEAPipeline

    normalizer, pipeline = Normalizer(lang="vi"), SEAPipeline(lang="vi")
    lines = (ROOT / "terms.tsv").read_text(encoding="utf-8").splitlines()
    # "# " starts a comment; "#define" is a term.
    rows = [line.split("\t") for line in lines if line and not line.startswith("# ")]
    assert rows[0] == ["input", "expected", "domain", "lang", "state"], rows[0]
    counts = dict.fromkeys(TERM_STATES, 0)
    inputs = set()
    for row in rows[1:]:
        assert len(row) == 5, f"terms.tsv: {row} has {len(row)} fields"
        text, want, domain, lang, state = row
        assert state in TERM_STATES, f"terms.tsv: {text!r} has state {state!r}"
        assert text not in inputs, f"terms.tsv: {text!r} twice"
        inputs.add(text)
        counts[state] += 1
        if state != "on":
            continue
        got = respell.special(text)
        assert got == want, f"terms.tsv: {text!r} -> {got!r}, want {want!r}"
        # In a sentence, as the engine meets it: case and context change sea_g2p's mind.
        said = f"ở đây có {got} nhé"
        words = normalizer.normalize(said, punc_norm=False)
        assert "gạch dưới" not in words and "gạch nối" not in words, f"{text!r}: {words!r}"
        assert not LETTER_UNITS & set(words.split()), f"{text!r}: unit as letters in {words!r}"
        for syllable in re.split(r"[\s,.;:!?]+", pipeline.run(said, punc_norm=False)):
            assert not syllable or VOWELS.search(syllable), \
                f"{text!r}: {syllable!r} has no vowel in {pipeline.run(said, punc_norm=False)!r}"
    print("terms: " + ", ".join(f"{n} {state}" for state, n in counts.items()))


def check_hostile_text() -> None:
    """``special`` on text nobody tuned it for: icon-font characters from the very
    range the placeholders use, decomposed Vietnamese, and long runs of one
    character, which must not hold the interpreter - and every listener - for seconds."""
    import unicodedata

    import respell

    for icon in ("\U000F0000", "\U000F0001", "\U000F0A0A", "\ue0a0"):
        said = respell.special(f"{icon} Mở UART nhé")
        plain = respell.special("Mở UART nhé")
        assert said.replace(icon, "").split() == plain.split(), (icon, said)
    word = [{"word": "abc", "say": "\U000F0000 xyz", "matchCase": False}]
    assert "xyz" in respell.special("abc", word)

    text = "điện trở 1M, tụ gốm 104, lớp 5A"
    user = [{"word": "điện tử", "say": "đi en tử", "matchCase": False}]
    split = unicodedata.normalize("NFD", text)
    assert split != text and respell.special(split) == respell.special(text), \
        respell.special(split)
    assert respell.special(unicodedata.normalize("NFD", "mạch điện tử"), user) == "mạch đi en tử"

    runs = ("0", "5", "-", ".", " ", "\n", "_", "a", "A", "=-", "1-", "0.", "5V", "/a", "-/", ".-",
            "<en>", "NÀY AB.")
    slowest = max((min(_seconds(respell.special, (run * 20_000)[:20_000]) for _ in range(2)), run)
                  for run in runs)
    # Up to 0.2 s on an i5-14600K; what this is here to catch took 6 s and more.
    assert slowest[0] < 1.5, f"20 000 characters of {slowest[1]!r} took {slowest[0]:.2f} s"
    print("hostile text: icons, NFD and 20 000-character runs all go through special")


def _seconds(func, *args) -> float:
    """The CPU time ``func`` takes, so a busy machine does not fail a check."""
    begun = time.thread_time()
    func(*args)
    return time.thread_time() - begun


def lexicon_call(base: str, method: str, body=None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{base}/api/lexicon", data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


@contextlib.contextmanager
def data_dir(path: Path):
    """Point ``VOICE_TTS_DATA`` at ``path`` for the block, then put it back."""
    saved = os.environ.get("VOICE_TTS_DATA")
    os.environ["VOICE_TTS_DATA"] = str(path)
    try:
        yield
    finally:
        if saved is None:
            del os.environ["VOICE_TTS_DATA"]
        else:
            os.environ["VOICE_TTS_DATA"] = saved


def check_lexicon_user(base: str, tmp: Path) -> None:
    """Words the user adds: stored in the data dir, read in special mode only."""
    with data_dir(tmp / "data"):
        check_lexicon_user_in(base, tmp)
    print("lexicon user: data-dir JSON, overrides, longest first, 400/401, CLI local + remote")


def check_lexicon_user_in(base: str, tmp: Path) -> None:
    try:
        status, state = lexicon_call(base, "GET")
        assert status == 200 and state["user"] == [], state
        assert {"word": "POST", "say": "post", "matchCase": True} in state["builtin"], state

        mine = [{"word": "MQTT", "say": "em kiu ti ti", "matchCase": False},
                {"word": "AP", "say": "a pê", "matchCase": True},
                {"word": "ESP32 S3", "say": "i ét pi ba hai ét ba", "matchCase": False}]
        status, state = lexicon_call(base, "PUT", {"user": mine})
        assert status == 200 and state["user"] == mine, (status, state)
        stored = json.loads((tmp / "data" / "lexicon.json").read_text(encoding="utf-8"))
        assert stored == {"entries": mine}, stored

        # The user's AP replaces the built-in one; the longer ESP32 S3 wins over
        # the built-in ESP32 at the same place; mqtt matches in any case.
        raw = "Gửi mqtt qua AP tới ESP32 S3 và ESP32, POST"
        want = "Gửi em kiu ti ti qua a pê tới i ét pi ba hai ét ba và i ét pi ba hai, post"
        for body, expect in (({"text": raw, "pronunciation": "special"}, want),
                             ({"text": raw}, raw)):
            status, _, answer = post(base, body)
            assert status == 200, answer[:200]
            assert app._engine.last_text == expect, (body, app._engine.last_text)

        for bad in ([{"word": "", "say": "x"}], [{"word": "x", "say": " "}],
                    [{"word": "x" * 65, "say": "x"}], [{"word": "x", "say": "x" * 129}],
                    [{"word": "Dup", "say": "a"}, {"word": "dup", "say": "b"}]):
            status, _ = lexicon_call(base, "PUT", {"user": bad})
            assert status == 400, f"{bad} accepted ({status})"
        assert lexicon_call(base, "PUT", {"user": "MQTT"})[0] == 422, "a non-list accepted"
        assert lexicon_call(base, "GET")[1]["user"] == mine, "a rejected PUT changed the list"

        app.set_token(TOKEN)
        try:
            assert lexicon_call(base, "GET")[0] == 401, "lexicon open without the token"
            assert lexicon_call(base, "PUT", {"user": []})[0] == 401, "PUT without the token"
            good = {"Authorization": f"Bearer {TOKEN}"}
            assert lexicon_call(base, "GET", headers=good)[0] == 200
        finally:
            app.set_token(None)

        # The CLI: in this process it edits the file, with --server the server's.
        out = io.StringIO()
        assert cli.main(["lexicon", "add", "UART", "du a ét", "--local"]) == 0
        assert cli.main(["lexicon", "add", "MQTT", "mờ qui tê tê", "--case", "--local"]) == 0
        with contextlib.redirect_stdout(out):
            assert cli.main(["lexicon", "list", "--json", "--local"]) == 0
        user = json.loads(out.getvalue())["user"]
        assert {"word": "UART", "say": "du a ét", "matchCase": False} in user, user
        assert {"word": "MQTT", "say": "mờ qui tê tê", "matchCase": True} in user, user
        assert len(user) == 4, "add of an existing word must replace it"
        assert cli.main(["lexicon", "remove", "uart", "--local"]) == 0
        assert cli.main(["lexicon", "remove", "uart", "--local"]) == 2, "removing a ghost"
        assert cli.main(["lexicon", "add", "", "x", "--local"]) == 2, "empty word accepted"

        remote = ("--server", base)
        code, _, err = run_cli("lexicon", "add", "I2C", "i hai xi", *remote)
        assert code == 0, err
        assert any(e["word"] == "I2C" for e in lexicon_call(base, "GET")[1]["user"])
        code, stdout, err = run_cli("lexicon", "list", *remote)
        table = stdout.decode("utf-8")
        assert code == 0 and "I2C" in table and "i hai xi" in table and "POST" in table, table
        code, _, err = run_cli("lexicon", "remove", "I2C", *remote)
        assert code == 0, err
        assert not any(e["word"] == "I2C" for e in lexicon_call(base, "GET")[1]["user"])
        code, _, err = run_cli("lexicon", "add", "x", "y" * 129, *remote)
        assert code == 2, f"an over-long spelling over HTTP: exit {code}, {err}"
    finally:
        lexicon_call(base, "PUT", {"user": []})


def clip(seconds: float, rate: int = 16_000, pad: float = 0) -> bytes:
    """A WAV of a 180 Hz tone, ``seconds`` long - a stand-in for a voice sample -
    then ``pad`` seconds of silence."""
    t = np.arange(int(rate * seconds)) / rate
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes((0.3 * np.sin(2 * np.pi * 180 * t) * 32767).astype("<i2").tobytes()
                        + bytes(2 * int(rate * pad)))
    return buf.getvalue()


def clone_call(base: str, method: str, path: str, data: bytes | None = None,
               content_type: str = "application/octet-stream") -> tuple[int, dict]:
    req = urllib.request.Request(f"{base}{path}", data=data, method=method,
                                 headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def check_clones(base: str, tmp: Path) -> None:
    """A voice cloned from a clip: enrolled once, kept in the data dir as its
    embedding (not the clip), listed, read with, and removed."""
    from urllib.parse import quote

    name = "Giọng tôi"
    add = f"/api/voices/clone?name={quote(name)}&filename=me.wav"
    with data_dir(tmp / "clone-data"):
        status, entry = clone_call(base, "POST", add, clip(5))
        assert status == 200, entry
        assert entry == {"name": name, "region": "", "gender": "", "featured": False,
                         "cloned": True, "description": "Giọng của bạn · mẫu 5 giây"}, entry

        listed = json.loads(request(f"{base}/api/voices")[2])["voices"]
        assert listed[-1] == entry and listed[0]["name"] == "Stub A", listed

        stored = (tmp / "clone-data" / "voices.json").read_text(encoding="utf-8")
        voice = json.loads(stored)["voices"][0]
        assert voice["name"] == name and len(voice["speaker_emb"]) == 192, voice
        assert len(stored) < 10_000, "the clip itself must not be stored"

        # Read with it: the engine gets the enrolled pair, not a name.
        for fmt in ("wav", "f32"):
            status, _, answer = post(base, {"text": "xin chào các bạn nhé", "voice": name,
                                            "format": fmt})
            assert status == 200, answer[:200]
            got = app._engine.last_voice
            assert isinstance(got, dict) and float(got["speaker_emb"][0]) == 5.0, got
            assert np.array_equal(got["codes"], np.arange(32).reshape(2, 16)), got["codes"]
        post(base, {"text": "chào", "voice": "Stub B", "format": "wav"})
        assert app._engine.last_voice == "Stub B", "a preset must still go by name"

        # An update brought a preset by the name of a voice the user already had.
        clones.add("Stub B", np.full(192, 7.0), None)
        listed = json.loads(request(f"{base}/api/voices")[2])["voices"]
        assert [(v["name"], v.get("cloned", False)) for v in listed] == [
            ("Stub A", False), (name, True), ("Stub B", True)], listed
        post(base, {"text": "chào", "voice": "Stub B", "format": "wav"})
        assert float(app._engine.last_voice["speaker_emb"][0]) == 7.0, "the user's voice lost"
        assert clone_call(base, "DELETE", "/api/voices/Stub%20B")[0] == 200

        refusals = [
            (f"/api/voices/clone?name={quote('giọng TÔI')}&filename=a.wav", clip(5), 400),
            ("/api/voices/clone?name=Stub%20A&filename=a.wav", clip(5), 400),
            ("/api/voices/clone?name=Ngan&filename=a.wav", clip(1.5), 400),
            ("/api/voices/clone?name=Rac&filename=a.wav", b"not audio at all" * 100, 400),
            ("/api/voices/clone?name=Rong&filename=a.wav", b"", 400),
            ("/api/voices/clone?name=%20&filename=a.wav", clip(5), 400),
            # The page's DELETE /api/voices/. normalises to /api/voices/: never removable.
            ("/api/voices/clone?name=.&filename=a.wav", clip(5), 400),
            ("/api/voices/clone?name=..&filename=a.wav", clip(5), 400),
            # Long enough as a file, but with nothing, or next to nothing, said in it.
            ("/api/voices/clone?name=Im&filename=a.wav", clip(0, pad=5), 400),
            ("/api/voices/clone?name=It&filename=a.wav", clip(0.5, pad=5), 400),
            ("/api/voices/clone?name=a%2Fb&filename=a.wav", clip(5), 400),
            (f"/api/voices/clone?name={'x' * 41}&filename=a.wav", clip(5), 400),
            ("/api/voices/clone?filename=a.wav", clip(5), 422),
        ]
        for path, data, want in refusals:
            status, body = clone_call(base, "POST", path, data)
            assert status == want, (path, status, body)
        # Refused before the body is in: the answer must still reach a client that
        # is slow to send it, not a reset connection.
        port, data = int(base.rsplit(":", 1)[1]), clip(5)
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(b"POST /api/voices/clone?filename=a.wav HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                         b"Content-Type: application/octet-stream\r\nConnection: close\r\n"
                         + f"Content-Length: {len(data)}\r\n\r\n".encode())
            for at in range(0, len(data), 40_000):
                time.sleep(0.05)
                sock.sendall(data[at:at + 40_000])
            assert b" 422 " in sock.recv(4096).split(b"\r\n")[0]
        status, _ = clone_call(base, "POST", "/api/voices/clone?name=Text", b"x",
                               content_type="text/plain")
        assert status == 415, "a text/plain clone needs no preflight from another site"
        assert len(json.loads(stored)["voices"]) == 1

        app.set_token(TOKEN)
        try:
            assert clone_call(base, "POST", add, clip(5))[0] == 401, "clone without the token"
            assert clone_call(base, "DELETE", f"/api/voices/{quote(name)}")[0] == 401
        finally:
            app.set_token(None)

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert cli.main(["voices", "--local"]) == 0
        assert any(line.startswith(" ~ Giọng tôi") for line in out.getvalue().splitlines()),             out.getvalue()

        assert clone_call(base, "DELETE", f"/api/voices/{quote(name)}") == (200, {"removed": name})
        assert clone_call(base, "DELETE", f"/api/voices/{quote(name)}")[0] == 404
        assert clone_call(base, "DELETE", "/api/voices/Stub%20A")[0] == 404, "a preset removed"
        status, _, answer = post(base, {"text": "chào", "voice": name, "format": "wav"})
        assert status == 400, "a removed voice still reads"

    # A voices.json somebody broke costs the cloned voices, not the built-in ones,
    # and is left for them to repair.
    for broken in ("{not json", '{"voices": [{"name": "A", "speaker_emb": [{}]}]}'):
        with data_dir(tmp / "clone-broken"):
            (tmp / "clone-broken").mkdir(exist_ok=True)
            path = tmp / "clone-broken" / "voices.json"
            path.write_text(broken, encoding="utf-8")
            assert post(base, {"text": "chào", "voice": "Stub B", "format": "wav"})[0] == 200
            assert post(base, {"text": "chào", "format": "wav"})[0] == 200
            status, _, answer = post(base, {"text": "chào", "voice": name, "format": "wav"})
            assert status == 400 and "voices.json" in answer.decode(), answer
            status, _, answer = request(f"{base}/api/voices")
            info = json.loads(answer)
            assert status == 200 and [v["name"] for v in info["voices"]] == ["Stub A", "Stub B"]
            assert "voices.json" in info["cloneError"], info
            status, body = clone_call(base, "POST", add, clip(5))
            assert status == 400 and path.read_text(encoding="utf-8") == broken, body
    print("clones: enrolled into the data dir (no clip kept), listed, read with, "
          "400/401/415, removed")


def check_install_files() -> None:
    """tool-install.py copies every module of ours that the app imports.

    A new module left off APP_FILES installs fine and then dies on the first
    import, on the Docker host and in the Windows venv alike.
    """
    import ast
    import importlib.util

    spec = importlib.util.spec_from_file_location("tool_install",
                                                  ROOT / "docs/scripts/tool-install.py")
    tool_install = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool_install)
    ours = {f.stem for f in ROOT.glob("*.py")}
    docker_context = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    docker_copy = next(line for line in (ROOT / "Dockerfile").read_text(encoding="utf-8")
                       .splitlines() if line.startswith("COPY app.py")) + " "
    for name in ("app.py", "cli.py", "tray.py", "icon.py"):
        for node in ast.walk(ast.parse((ROOT / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            else:
                continue
            for mod in mods:
                if mod in ours:
                    assert f"{mod}.py" in tool_install.APP_FILES,                         f"{name} imports {mod}, which tool-install.py does not copy"
                # The image is the server: no window, so no tray.
                if mod in ours and mod != "tray" and name != "tray.py":
                    assert f"!{mod}.py" in docker_context,                         f"{name} imports {mod}, which .dockerignore keeps out of the image"
                    assert f" {mod}.py " in docker_copy,                         f"{name} imports {mod}, which the Dockerfile does not COPY"
    # presets.py reads its data file on every load of the model.
    assert "presets.json" in tool_install.APP_FILES and "!presets.json" in docker_context
    assert " presets.json " in docker_copy
    assert "presets.json" in (ROOT / "docs/scripts/tool-build.py").read_text(encoding="utf-8")
    # The Rust engine is built from source where the app is installed; what cargo left in
    # native/target here (hundreds of MB) must not travel along.
    build = (ROOT / "docs/scripts/tool-build.py").read_text(encoding="utf-8")
    assert '"vieneu_native"' in build, "PyInstaller does not see the Rust engine by itself"
    assert "native" in tool_install.APP_DIRS and "target" in tool_install.BUILT("native", ["target"])
    assert "!native/" in docker_context and "native/target" in docker_context
    assert "COPY native /native" in (ROOT / "Dockerfile").read_text(encoding="utf-8")
    sent = {}

    def ssh(cmd, **kwargs):
        sent["tar"] = kwargs.get("input") or b""
        return subprocess.CompletedProcess(cmd, 0)

    real, tool_install.subprocess.run = tool_install.subprocess.run, ssh
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            tool_install.install_remote("host", [])
    finally:
        tool_install.subprocess.run = real
    names = tarfile.open(fileobj=io.BytesIO(sent["tar"])).getnames()
    assert "native/src/lib.rs" in names and "native/Cargo.lock" in names, "no Rust source is sent"
    assert not [n for n in names if n.startswith("native/target")], "cargo's output is sent too"
    print("install: tool-install.py and the Docker image carry every module the app imports, "
          "and the Rust engine's source without its build")


def file_version_string(path: Path, field: str) -> str:
    """``field`` (FileDescription, ProductName, ...) from the file's version resource."""
    import ctypes
    from ctypes import wintypes

    ver = ctypes.WinDLL("version")
    size = ver.GetFileVersionInfoSizeW(str(path), None)
    assert size, f"{path.name} has no version resource"
    data = ctypes.create_string_buffer(size)
    assert ver.GetFileVersionInfoW(str(path), 0, size, data)
    value, length = ctypes.c_void_p(), wintypes.UINT()
    assert ver.VerQueryValueW(data, rf"\StringFileInfo\040904B0\{field}",
                              ctypes.byref(value), ctypes.byref(length)), field
    return ctypes.wstring_at(value, length.value).rstrip("\0")


def check_named_exe() -> None:
    """Windows: the install runs as voice-tts.exe, "Voice TTS" in Task Manager and
    in Startup apps, not as a pythonw.exe that starts the base Python's."""
    if sys.platform != "win32":
        print("named exe: Windows only, skipped")
        return
    import ctypes
    import importlib.util

    import icon

    spec = importlib.util.spec_from_file_location("tool_install",
                                                  ROOT / "docs/scripts/tool-install.py")
    tool_install = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool_install)
    with tempfile.TemporaryDirectory() as tmp:
        target = tool_install.Windows(Path(tmp) / "prefix")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(target.venv)],
                       check=True, timeout=120)
        target.prefix.mkdir(exist_ok=True)
        icon.save_ico(target.icon)
        assert target.launcher() == target.pyw, "no exe yet: the shortcuts keep pythonw"

        for _ in range(2):  # re-running an install replaces it in place
            assert target.make_exe(), "voice-tts.exe was not made"
        exe = target.venv / "Scripts" / "voice-tts.exe"
        assert target.launcher() == exe, "the shortcuts do not run voice-tts.exe"
        for field in ("FileDescription", "ProductName"):
            assert file_version_string(exe, field) == "Voice TTS", field
        assert file_version_string(exe, "ProductVersion") == cli.__version__
        assert file_version_string(exe, "OriginalFilename") == "voice-tts.exe"
        icons = ctypes.windll.shell32.ExtractIconExW(str(exe), -1, None, None, 0)
        assert icons == 1, f"{icons} icons in voice-tts.exe, want the app's one"

        # It is this venv's interpreter, running in-process: no base Python child.
        out = Path(tmp) / "prefix.txt"
        subprocess.run([str(exe), "-c", "import sys; open(sys.argv[1], 'w').write("
                        "f'{sys.prefix}|{sys.executable}')", str(out)], check=True, timeout=60)
        prefix, executable = out.read_text().split("|")
        assert os.path.samefile(prefix, target.venv), f"runs outside the venv: {prefix}"
        assert os.path.samefile(executable, exe), f"a child interpreter ran: {executable}"
    print("named exe: voice-tts.exe, 'Voice TTS' + app icon, the venv in-process, rebuilt in place")


def check_presets() -> None:
    """The repaired presets are changed only while they are the ones it was made for."""
    import presets

    data = json.loads(presets.DATA.read_text(encoding="utf-8"))
    fixes, extra = data["repairs"], [v["name"] for v in data["voices"]]
    assert extra == ["Bảo Trang", "Gia Huy", "Hà My", "Hữu Đức", "Kim Oanh", "Mai Chi",
                     "Quang Minh", "Tiến Đạt"], extra
    assert [f["name"] for f in fixes] == ["Thái Sơn", "Thanh Bình", "Thiện Minh"]

    class Engine:
        def __init__(self, shift: float) -> None:
            self.voices = {f["name"]: {
                "speaker_emb": np.array([x + shift for x in f["was"]] + [0.0] * 188),
                "codes": np.zeros((f["frames"], 16), dtype=np.int64)} for f in fixes[1:]}
            self.voices["Gia Huy"] = "the engine's own"
            self._preset_voices = self.voices

        def resolve_voice_name(self, name):
            return name if name in self.voices else None

        def get_preset_voice(self, name):
            return self.voices[name]

    engine = Engine(0.0)  # and one of the three is not there at all
    presets.apply(engine)
    for fix in fixes[1:]:
        voice = engine.voices[fix["name"]]
        assert np.allclose(voice["speaker_emb"], fix["speaker_emb"]), fix["name"]
        assert voice["speaker_emb"].shape == (192,) and voice["speaker_emb"].dtype == np.float32
        assert len(voice["codes"]) == fix["frames"] - fix["skip"], fix["name"]
    assert set(extra) <= set(engine.voices), "an extra voice was not added"
    assert engine.voices["Gia Huy"] == "the engine's own", "the engine's own voice was replaced"
    for name in set(extra) - {"Gia Huy"}:
        voice = engine.voices[name]
        assert voice["speaker_emb"].shape == (192,) and voice["codes"].shape[1:] == (16,), name
        assert app._region_of(voice) in app.REGIONS, name
    engine = Engine(0.01)
    presets.apply(engine)
    for fix in fixes[1:]:
        assert len(engine.voices[fix["name"]]["codes"]) == fix["frames"], "a newer preset changed"
    print("presets: the three faulty ones are repaired, a preset that changed is left alone; "
          "eight more voices")


def check_short_questions() -> None:
    """A question of fewer than five words is still a question when the model gets it."""
    from vieneu import v3turbo
    from vieneu_utils import phonemize_text

    def phonemes(text: str) -> list[str]:
        chunks, _ = phonemize_text.normalize_to_chunks_v3_with_gaps(text, max_chars=256)
        return [v3turbo._phonemize(chunk, None) for chunk in chunks]

    statements = ["Đúng rồi.", "Ồ!", "Một hai", "Hỏi gì? Không có gì.", "Hôm nay trời đẹp quá.",
                  "[cười] Vui quá.", "Anh hỏi \"sao?\" rồi đi."]
    before = [phonemes(text) for text in statements]
    app.keep_short_questions()
    app.keep_short_questions()
    for text in ("Thật không?", "Sao?!", "Đi đâu? Làm gì?", "[cười] Thật không?",
                 "Bạn có khoẻ không vậy?"):
        assert phonemes(text)[-1].endswith("?"), (text, phonemes(text))
    assert [phonemes(text) for text in statements] == before, "a statement changed"
    print("short questions: they keep their question mark, statements are as before")


def check_long_ogg() -> None:
    """Five minutes as OGG. Handed over in one piece, the encoder overflows the stack
    and takes the whole process with it - so this runs in one of its own."""
    code = ("import numpy as np, app, threading\n"
            "audio = np.random.default_rng(0).normal(0, .1, 5 * 60 * 48000).astype('f4')\n"
            "def work(): print(len(app.encode_audio(audio, 'ogg')))\n"
            "t = threading.Thread(target=work); t.start(); t.join()")
    done = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                          cwd=Path(app.__file__).parent, timeout=120)
    assert done.returncode == 0 and int(done.stdout.split()[-1]) > 100_000, \
        f"encoding a long OGG ended the process: {done.returncode:#x} {done.stderr[-200:]}"
    print("long OGG: five minutes encode without ending the process")


def check_pause_tags() -> None:
    """``[nghỉ 0.8s]`` is that much silence, whatever the speed; other brackets are text."""
    import unicodedata

    rate = app.SAMPLE_RATE
    parts = app.split_pauses
    assert parts("Một. [nghỉ 0.8s] Hai.") == ["Một.", 0.8, "Hai."], parts("Một. [nghỉ 0.8s] Hai.")
    assert parts(unicodedata.normalize("NFD", "[nghỉ 2 giây]")) == [2.0]
    for tag, seconds in (("[nghi 500ms]", 0.5), ("[PAUSE: 1,5s]", 1.5), ("[break=.3]", 0.3),
                         ("[nghỉ]", 0.45), ("[ nghỉ 99s ]", 5.0), ("[nghỉ 1ms]", 0.05)):
        assert parts(f"a {tag} b") == ["a", seconds, "b"], (tag, parts(f"a {tag} b"))
    assert parts("Xin chào [nghỉ 1s], các bạn [nghỉ 1s]!") == ["Xin chào", 1.0, "các bạn", 1.0]
    for text in ("Xem [1] và [2].", "[cười] Vui.", "[nghỉ ngơi]", "[pause/break]", "nghỉ 0.8s",
                 "<en>press [pause] now</en>"):
        assert parts(text) == [text], (text, parts(text))
    spent = _seconds(lambda: parts("[nghỉ" + " " * 19_000))
    assert spent < 1.5, f"{spent:.1f} s on a run of spaces"

    stub = StubEngine()
    app._engine, was = stub, app._engine
    try:
        for speed in (1.0, 2.0):
            for whole in (False, True):
                audio = np.concatenate(list(app.synthesize(
                    "Một hai ba bốn năm. [nghỉ 0.8s] Sáu bảy tám chín mười.", None, speed,
                    whole=whole)[1]))
                loud = np.flatnonzero(np.abs(audio) > 0)
                gap = int(np.diff(loud).max()) - 1
                # The stub's tone may start or end on a zero of its own.
                assert abs(gap - 0.8 * rate) <= (2 if speed == 1.0 else 600), (speed, whole, gap)
        # The tag is taken out before the rules for special pronunciation see it.
        list(app.synthesize("Đo 5V. [nghỉ 0.8s] Đo 5V nữa nhé bạn.", None, 1.0, "special")[1])
        assert "0" not in stub.last_text and "nghỉ" not in stub.last_text, stub.last_text
        alone = np.concatenate(list(app.synthesize("[nghỉ 2s]")[1]))
        assert len(alone) == 2 * rate and not alone.any(), "a tag alone is not just silence"
        try:
            app.synthesize("a [nghỉ 5s] " * 200)
        except ValueError as exc:
            assert "nghỉ" in str(exc), exc
        else:
            raise AssertionError("a quarter of an hour of silence was accepted")
    finally:
        app._engine = was
    print("pause tags: exact silence at any speed, other brackets stay text")


def check_engine_threads() -> None:
    """VOICE_TTS_THREADS sets the engine's CPU threads; unset, the engine picks."""
    import types

    def threads_with(value: str | None) -> int:
        env = {k: v for k, v in os.environ.items() if k != "VOICE_TTS_THREADS"}
        if value is not None:
            env["VOICE_TTS_THREADS"] = value
        out = subprocess.run([sys.executable, "-c", "import app; print(app.ENGINE_THREADS)"],
                             cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        return int(out.stdout.split()[-1])

    assert threads_with(None) == 0, "unset must leave the choice to the engine"
    assert threads_with("6") == 6
    assert threads_with("-3") == 0, "a negative count must fall back to the engine's"

    # The engine is built with it: a stand-in vieneu records what engine() passes.
    made = {}
    fake = types.ModuleType("vieneu")
    fake.Vieneu = lambda **kwargs: made.update(kwargs) or StubEngine()
    saved_module, saved_engine, saved_threads = sys.modules.get("vieneu"), app._engine, app.ENGINE_THREADS
    saved_device, saved_picked = app.ENGINE_DEVICE, app._device
    sys.modules["vieneu"], app._engine, app.ENGINE_THREADS = fake, None, 6
    app.ENGINE_DEVICE = "cpu"
    app.ENGINE_KIND, saved_kind = "onnx", app.ENGINE_KIND
    try:
        app.engine()
    finally:
        app.ENGINE_KIND, app._engine_kind = saved_kind, None
        if saved_module is None:
            del sys.modules["vieneu"]
        else:
            sys.modules["vieneu"] = saved_module
        app._engine, app.ENGINE_THREADS = saved_engine, saved_threads
        app.ENGINE_DEVICE, app._device = saved_device, saved_picked
    assert made == {"device": "cpu", "precision": app.MODEL_PRECISION, "threads": 6}, made
    print("engine threads: VOICE_TTS_THREADS reaches the engine, unset leaves it at 0")


class StreamedEngine(StubEngine):
    """The stub as the CUDA engine looks to the app: a stream scheduler to close."""

    def __init__(self) -> None:
        self.warmed = []
        self._stream_sched = types.SimpleNamespace(closed=False)
        self._stream_sched.close = lambda: setattr(self._stream_sched, "closed", True)

    def infer_stream(self, text, voice=None, max_chars=256):
        self.warmed.append(text)
        yield from super().infer_stream(text, voice, max_chars)


def check_numba_cache(tmp: Path) -> None:
    """numba (under librosa, which cloning a voice runs) caches into the data dir.

    Left alone it writes beside its package; in a Program Files install that is
    read-only, and on Windows the probe it makes there retries ~2**31 times, so
    the clone - and every reading queued behind it - hangs.
    """
    def run(code: str, value: str | None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if k != "NUMBA_CACHE_DIR"}
        env["VOICE_TTS_DATA"] = str(tmp / "data")
        if value is not None:
            env["NUMBA_CACHE_DIR"] = value
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=180)
        assert out.returncode == 0, out.stderr
        return out

    show = "import app, os; print(os.environ['NUMBA_CACHE_DIR'])"
    assert run(show, None).stdout.split()[-1] == str(tmp / "data" / "numba-cache")
    assert run(show, str(tmp / "mine")).stdout.split()[-1] == str(tmp / "mine"), \
        "a NUMBA_CACHE_DIR already set must win"

    try:
        import librosa  # noqa: F401
    except ImportError:
        return  # no librosa here: nothing to cache
    run("import app, librosa.effects", None)
    assert (tmp / "data" / "numba-cache").is_dir(), "librosa's numba cache did not land in the data dir"


def check_engine_device(base: str) -> None:
    """VOICE_TTS_DEVICE picks where the engine runs, /api/status says where it does.

    auto takes CUDA when torch sees a GPU, else DirectML when onnxruntime has it,
    else the CPU; naming a device that is not there fails the load instead of
    quietly running somewhere else.
    """
    def device_with(value: str | None) -> str:
        env = {k: v for k, v in os.environ.items() if k != "VOICE_TTS_DEVICE"}
        if value is not None:
            env["VOICE_TTS_DEVICE"] = value
        out = subprocess.run([sys.executable, "-c", "import app; print(app.ENGINE_DEVICE)"],
                             cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        return out.stdout.split()[-1]

    assert device_with(None) == "auto", "unset must pick the device by itself"
    assert device_with(" CUDA ") == "cuda"

    saved = (app._cuda_missing, app._dml_missing, app.ENGINE_DEVICE, app._engine,
             app._engine_error, app._engine_loaded_once, app._device, app._turns.slots,
             app._STREAMS_SET, app.IDLE_UNLOAD, app._engine_used)
    app.ENGINE_KIND, engine_kind = "onnx", app.ENGINE_KIND  # the stand-ins are for that one
    saved_modules = {name: sys.modules.get(name) for name in ("vieneu", "onnxruntime", "torch")}

    def available(cuda: bool, dml: bool) -> None:
        app._cuda_missing = lambda: None if cuda else "torch is not installed"
        app._dml_missing = lambda: None if dml else "no onnxruntime-directml here"

    # A stand-in onnxruntime records each session opened; a stand-in vieneu opens
    # one on the CPU provider alone, as vieneu's ONNX engine does.
    class SessionOptions:
        enable_mem_pattern = True
        execution_mode = "parallel"
        intra_op_num_threads = inter_op_num_threads = 0
        graph_optimization_level = "all"

    opened, made = [], []
    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = SessionOptions
    ort.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL="sequential")
    ort.InferenceSession = plain = \
        lambda path, so=None, providers=None: opened.append((providers, so))

    def make(**kwargs):
        made.append(kwargs)
        if kwargs.get("device") == "cuda":
            return StreamedEngine()
        import onnxruntime

        shared = onnxruntime.SessionOptions()  # vieneu opens every session with one
        for graph in ("vieneu_decode_step.onnx", "vieneu_acoustic_cached.onnx"):
            onnxruntime.InferenceSession(f"onnx_update/{graph}", shared,
                                         providers=["CPUExecutionProvider"])
        return StubEngine()

    fake = types.ModuleType("vieneu")
    fake.Vieneu = make
    emptied = []
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(empty_cache=lambda: emptied.append(1))
    sys.modules.update(vieneu=fake, onnxruntime=ort, torch=torch)

    def load(requested: str) -> object:
        opened.clear()
        made.clear()
        app.ENGINE_DEVICE, app._engine, app._engine_error = requested, None, None
        app._engine_loaded_once = False
        return app.engine()

    try:
        available(cuda=True, dml=True)
        assert app.pick_device("auto") == "cuda"
        assert app.pick_device("cpu") == "cpu", "cpu must win over a GPU that is there"
        assert app.pick_device("dml") == "dml"
        available(cuda=False, dml=True)
        assert app.pick_device("auto") == "dml"
        available(cuda=False, dml=False)
        assert app.pick_device("auto") == "cpu"
        for requested, why in (("cuda", "torch is not installed"),
                               ("dml", "no onnxruntime-directml here")):
            try:
                app.pick_device(requested)
            except RuntimeError as exc:
                assert f"VOICE_TTS_DEVICE={requested}" in str(exc) and why in str(exc), exc
            else:
                raise AssertionError(f"{requested} was picked with nothing to run it on")
        try:
            app.pick_device("tpu")
        except ValueError as exc:
            assert "VOICE_TTS_DEVICE" in str(exc), exc
        else:
            raise AssertionError("an unknown device was accepted")

        # CUDA: the PyTorch engine, its scheduler sized to the default turns, and
        # the first stream - the one that captures the CUDA graph - read during the load.
        app._STREAMS_SET = None
        available(cuda=True, dml=False)
        tts = load("auto")
        assert made == [{"device": "cuda", "max_streams": app.STREAMS_BY_DEVICE["cuda"]}], made
        assert tts.warmed, "the load must read once on CUDA, so the first listener does not wait"
        assert app._turns.slots == app.STREAMS_BY_DEVICE["cuda"], app._turns.slots
        assert app.status() == {"state": "ready", "loaded": True, "device": "cuda"}, app.status()
        app._device = "cuda"
        code, stdout, err = run_cli("status", "--server", base)
        assert code == 0 and stdout.decode().strip() == "ready (cuda)", (code, stdout, err)

        # Dropping it closes the scheduler (its thread holds the engine) and hands
        # the VRAM back.
        app.IDLE_UNLOAD, app._engine_used = 0.01, 0.0
        time.sleep(0.05)
        assert app.unload_if_idle() or app._engine is None, "an idle CUDA engine was kept"
        assert tts._stream_sched.closed, "the stream scheduler was left running"
        assert emptied, "the CUDA cache was not emptied"
        app.IDLE_UNLOAD = saved[9]

        # VOICE_TTS_MAX_STREAMS, when set, sizes both the turns and the scheduler.
        app._STREAMS_SET = "3"
        load("cuda")
        assert made[0]["max_streams"] == 3 and app._turns.slots == 3, (made, app._turns.slots)
        app._STREAMS_SET = None

        # DirectML: the ONNX engine, its backbone moved onto DirectML for the load.
        # The acoustic decoder stays on the CPU: on DirectML it made a reading 5x
        # slower than the CPU alone.
        available(cuda=False, dml=True)
        load("auto")
        assert made == [{"device": "cpu", "precision": app.MODEL_PRECISION,
                         "threads": app.ENGINE_THREADS}], made
        [(backbone, so), (acoustic, so_ac)] = opened
        assert backbone == ["DmlExecutionProvider", "CPUExecutionProvider"], backbone
        assert so.enable_mem_pattern is False and so.execution_mode == "sequential", vars(so)
        assert acoustic == ["CPUExecutionProvider"] and so_ac.enable_mem_pattern is True, acoustic
        assert ort.InferenceSession is plain, "the session constructor must be put back"
        assert app._turns.slots == app.STREAMS_BY_DEVICE["dml"]
        assert app.status()["device"] == "dml", app.status()

        # CPU: the sessions stay on the CPU provider.
        available(cuda=True, dml=True)
        load("cpu")
        assert [p for p, _ in opened] == [["CPUExecutionProvider"]] * 2, opened
        assert all(so.enable_mem_pattern is True for _, so in opened)
        assert app.status()["device"] == "cpu"

        # A device that is not there: the load fails and /api/status says why.
        available(cuda=False, dml=False)
        try:
            load("cuda")
        except RuntimeError:
            pass
        else:
            raise AssertionError("cuda loaded with no CUDA")
        state = app.status()
        assert state["state"] == "error" and "VOICE_TTS_DEVICE=cuda" in state["detail"], state
        assert not made, "the engine was built anyway"
    finally:
        (app._cuda_missing, app._dml_missing, app.ENGINE_DEVICE, app._engine,
         app._engine_error, app._engine_loaded_once, app._device, app._turns.slots,
         app._STREAMS_SET, app.IDLE_UNLOAD, app._engine_used) = saved
        app.ENGINE_KIND, app._engine_kind = engine_kind, None
        for name, module in saved_modules.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    print("engine device: auto takes cuda > dml > cpu, a missing one fails the load, "
          "status names it, turns follow it, CUDA drops close the scheduler and the cache")


def check_model_precision() -> None:
    """The build fetches and ships the ONNX graphs the app loads, and only those.

    tool-build.py runs before the venv exists, so it cannot import app and names
    the subfolder itself; this keeps the two from drifting apart.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("tool_build", ROOT / "docs/scripts/tool-build.py")
    tool_build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool_build)
    assert app.MODEL_PRECISION == "fp32", f"model precision is {app.MODEL_PRECISION}"
    want = {"fp32": "onnx_update", "int8": "onnx_int8"}[app.MODEL_PRECISION]
    assert tool_build.ONNX_SUBFOLDER == want, \
        f"tool-build.py ships {tool_build.ONNX_SUBFOLDER}, app loads {want}"
    import rust_engine

    assert tool_build.RUST_MODEL == rust_engine.MODEL_FILE, "the build ships another Rust model"
    print(f"model: {app.MODEL_PRECISION} ONNX graphs ({want}) in the app and the build")


def load_tool_build():
    import importlib.util

    spec = importlib.util.spec_from_file_location("tool_build", ROOT / "docs/scripts/tool-build.py")
    tool_build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool_build)
    return tool_build


def check_build_variants() -> None:
    """Each build variant has its own venv and a requirements chain that exists.

    The cpu variant must stay exactly the venv and files the build always used,
    so a plain `tool-build.py` run is unchanged.
    """
    tool_build = load_tool_build()
    assert tool_build.VARIANT == "cpu", tool_build.VARIANT
    assert tool_build.VENV == ROOT / ".venv", tool_build.VENV
    assert tool_build.REQS == ROOT / "requirements-desktop.txt", tool_build.REQS
    for name in tool_build.VARIANTS:
        tool_build.use_variant(name)
        assert all(f.is_file() for f in tool_build.REQ_FILES), (name, tool_build.REQ_FILES)
        # Every later file pulls in the one before it, so installing the last is enough.
        for earlier, later in zip(tool_build.REQ_FILES, tool_build.REQ_FILES[1:]):
            assert f"-r {earlier.name}" in later.read_text(encoding="utf-8"), (later, earlier)
        assert tool_build.MODEL_STAGE.parent == tool_build.VENV, name
    venvs = {tool_build.VARIANTS[n][0] for n in tool_build.VARIANTS}
    assert len(venvs) == len(tool_build.VARIANTS), f"two variants share a venv: {venvs}"
    tool_build.use_variant("nvidia")
    nvidia = (ROOT / "requirements-nvidia.txt").read_text(encoding="utf-8")
    assert "download.pytorch.org/whl/cu128" in nvidia and "torch==2.8.0" in nvidia, \
        "the nvidia build must take torch's CUDA wheels, or it silently runs on the CPU"
    assert tool_build.model_parts()[0] == "update", tool_build.model_parts()
    # The bundled build ships the ONNX graphs only, even when the cache also
    # holds the CUDA engine's weights (the subfolder model_parts names for it).
    assert tool_build.model_parts()[0] in tool_build.STAGE_SKIP, tool_build.STAGE_SKIP
    assert tool_build.ONNX_SUBFOLDER not in tool_build.STAGE_SKIP
    # The amd venv swaps onnxruntime for the DirectML build that file pins.
    assert tool_build.directml_pin().startswith("onnxruntime-directml=="), tool_build.directml_pin()
    tool_build.use_variant("cpu")
    assert tool_build.model_parts()[0] == tool_build.ONNX_SUBFOLDER
    print(f"build variants: {', '.join(tool_build.VARIANTS)} each on its own venv, "
          "cpu unchanged, nvidia on torch cu128")


def check_installer_variants() -> None:
    """Each installer names its variant, and the two installers are told apart
    everywhere Windows keeps them: folder, Settings > Apps entry, Start Menu.
    Each removes the other, since they share the ports and the one-app rule."""
    tool_build = load_tool_build()
    assert tool_build.setup_name("cpu", "1.2.3") == "VoiceTTS-cpu-1.2.3-setup.exe"
    assert tool_build.setup_name("nvidia", "1.2.3") == "VoiceTTS-nvidia-1.2.3-setup.exe"
    nsi = (ROOT / "docs/scripts/voice-tts.nsi").read_text(encoding="utf-8")
    keys = re.findall(r'!define UNINST_KEY "\$\{UNINST_ROOT\}\\(\S+)"', nsi)
    others = re.findall(r'!define OTHER_KEY "\$\{UNINST_ROOT\}\\(\S+)"', nsi)
    names = re.findall(r'!define NAME "([^"]+)"', nsi)
    assert keys == ["VoiceTTS", "VoiceTTS-NVIDIA"], keys
    assert others == keys[::-1], f"each variant must remove the other: {others}"
    assert len(set(names)) == 2 and "Voice TTS" in names, names
    # The cpu variant keeps the key and name 0.11 installed under, so it updates
    # an existing install in place instead of sitting beside it.
    assert '!if "${VARIANT}" == "cpu"\n  !define NAME "Voice TTS"' in nsi
    assert nsi.count("!insertmacro RemoveOtherVariant") == 2, "both variants remove the other"

    # The nvidia build: an embeddable Python that finds the app through its ._pth
    # (it adds no script folder of its own) and turns site-packages on for pip.
    pth = tool_build.pth_lines()
    assert "..\\app" in pth and "import site" in pth and "Lib\\site-packages" in pth, pth
    url, sha = tool_build.EMBED_PYTHON
    assert url.endswith("-embed-amd64.zip") and re.fullmatch(r"[0-9a-f]{64}", sha), (url, sha)
    assert "3.12." in url, "the venvs and every wheel the app needs are cp312"
    # It installs the nvidia requirements with pip at install time, fails loudly
    # without them, and drops torch's link libraries the app never loads.
    assert "requirements-nvidia.txt" in nsi and "${PIPWHL}\\pip\" install" in nsi
    assert re.search(r"\$\{If\} \$0 != 0\s+MessageBox MB_ICONSTOP[^\n]*\n\s+Abort", nsi)
    assert "torch\\lib\\*.lib" in nsi
    # The release builds both installers, and ships what --installer wrote for each.
    import fnmatch

    import yaml

    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]["build"]["strategy"]["matrix"]["include"]
    assets = [j["asset"] for j in jobs]
    assert assets == ["VoiceTTS-cpu-windows-x64-setup.exe",
                      "VoiceTTS-gpu-nvidia-windows-x64-setup.exe", "voice-tts-linux-x86_64"], assets
    for job in jobs[:2]:
        variant = job["flags"].split("--variant ")[1]
        made = "dist/" + tool_build.setup_name(variant, "0.11.0")
        assert fnmatch.fnmatch(made, job["ship"]), f"{job['ship']} does not match {made}"
    steps = " ".join(s.get("run", "") for s in workflow["jobs"]["build"]["steps"])
    assert "--installer ${{ matrix.flags }}" in steps, "the installer step must build the variant"
    assert steps.count("--device cpu") == 2, "both smokes must insist on the device they get"
    print("installer variants: cpu and nvidia apart in folder, Apps entry and Start Menu, "
          "each removes the other; nvidia brings its Python and pip-installs torch; "
          "the release builds and ships both")


def check_release_notes() -> None:
    """The release publishes the CHANGELOG section of ``cli.__version__``."""
    def notes(version: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(ROOT / "docs/scripts/tool-build.py"),
                               "--release-notes", version], capture_output=True,
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=60)

    proc = notes(cli.__version__)
    body = proc.stdout.decode("utf-8")
    assert proc.returncode == 0, f"no notes for {cli.__version__}: {proc.stderr!r}"
    assert body.strip() and "## [" not in body, f"section of {cli.__version__} is off: {body!r}"
    proc = notes("9.9.9")
    assert proc.returncode == 1, f"a missing version must fail the release, got {proc.returncode}"
    # The repo is private, so the README's version badge is static: a release cut
    # that bumps cli.__version__ has to bump the badge with it.
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    badge = f"https://img.shields.io/badge/version-{cli.__version__}-blue"
    assert badge in readme, f"README.md has no version badge for {cli.__version__}"
    print(f"release notes: CHANGELOG section and README badge for {cli.__version__}, "
          "a missing one fails")


def main() -> int:
    # The DSP check needs no engine either; running it here puts it in CI.
    from test_tts import check_stretch

    check_stretch()
    app._engine = StubEngine()
    # The user's own lexicon and cloned voices must not leak into the checks:
    # every one of them runs against an empty data dir unless it sets its own.
    with tempfile.TemporaryDirectory() as empty, data_dir(Path(empty)):
        return run_checks()


def run_checks() -> int:
    check_parser()
    check_install_files()
    check_named_exe()
    check_terms()
    check_hostile_text()
    check_presets()
    check_short_questions()
    check_pause_tags()
    check_long_ogg()
    check_engine_threads()
    check_model_precision()
    check_build_variants()
    check_installer_variants()
    check_release_notes()
    check_tray()
    check_gui_port()
    check_gui_api_port()

    _, port, _ = app.start_server(host="127.0.0.1", port=0)
    base = f"http://127.0.0.1:{port}"
    check_token(base)
    check_gui_host(base)
    check_window_show(base)
    with tempfile.TemporaryDirectory() as tmp:
        check_remote(base, Path(tmp))
        check_cli_failures(base, Path(tmp))
        check_wav_format(base)
        check_turns(base)
        check_openai(base)
        check_burst(base)
        check_load_failure(base)
        check_reading_log(base)
        check_idle_unload(base)
        check_numba_cache(Path(tmp))
        check_engine_device(base)
        check_engine_kind()
        check_full_speed()
        check_cuda_alone(base)
        check_encode(base, Path(tmp))
        check_lexicon(base, Path(tmp))
        check_lexicon_user(base, Path(tmp))
        check_clones(base, Path(tmp))
        check_local(Path(tmp))
        check_icon(base, Path(tmp))
        check_page_fresh(base)
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
