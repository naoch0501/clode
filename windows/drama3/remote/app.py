"""Drama-3-Japanese をスマホから使うための小さな Web サーバー。

起動は start.ps1 から（直接なら:  python app.py）。
- speech.cpp の `speech serve` でモデルを常駐させ、生成リクエストを 1 本ずつ順番に処理する。
  serve が使えない場合は 1 本ごとに `speech tts` を呼ぶ方式に自動で切り替える。
- 台本・段落・テイクは SQLite (data/drama3.db)、音声は data/projects/<id>/ に保存する。
- 認証は data/config.json のトークン。スマホで  http://<PC>:8765/?token=...  を一度開けば Cookie に保存される。

環境変数（すべて省略可）:
  DRAMA3_MODEL / DRAMA3_MODEL_DIR   使うモデル (.gguf) / モデルのフォルダ
  DRAMA3_REMOTE_PORT                待ち受けポート（既定 8765）
  DRAMA3_REMOTE_DATA                データの保存先（既定 remote/data）
  DRAMA3_ENGINE                     auto（既定）/ serve / tts / fake（動作確認用の偽エンジン）
  DRAMA3_ASR_MODEL                  声を作るときの自動文字起こしのモデル（既定 reazonspeech-v2）
"""

from __future__ import annotations

import array
import json
import math
import os
import re
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import wave
from contextlib import closing
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

# --- パス・設定 ------------------------------------------------------------------
REMOTE_DIR = Path(__file__).resolve().parent
DRAMA3_DIR = REMOTE_DIR.parent
DATA_DIR = Path(os.environ.get("DRAMA3_REMOTE_DATA") or (REMOTE_DIR / "data"))
VOICES_DIR = DRAMA3_DIR / "voices"
STATIC_DIR = REMOTE_DIR / "static"
PORT = int(os.environ.get("DRAMA3_REMOTE_PORT", "8765"))
SERVE_PORT_ENV = os.environ.get("DRAMA3_SERVE_PORT")  # 未指定なら空いているポートを自動で選ぶ
ENGINE_MODE = os.environ.get("DRAMA3_ENGINE", "auto").lower()

DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "projects").mkdir(exist_ok=True)
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "drama3.db"
SERVE_LOG = DATA_DIR / "speech-serve.log"


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(24)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


CONFIG = load_config()
TOKEN: str = CONFIG["token"]


# --- speech.exe / モデル / ffmpeg の場所（common.ps1 と同じ規則） --------------
def find_speech_exe() -> str | None:
    exe = shutil.which("speech")
    if exe:
        return exe
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "speech.cpp"
    if base.is_dir():
        found = sorted(base.rglob("speech.exe"), key=lambda p: p.stat().st_mtime, reverse=True)
        if found:
            return str(found[0])
    return None


def find_model() -> str | None:
    env = os.environ.get("DRAMA3_MODEL")
    if env:
        return env if Path(env).is_file() else None
    model_dir = Path(os.environ.get("DRAMA3_MODEL_DIR") or (DRAMA3_DIR / "models" / "drama3-ja"))
    files = [p for p in model_dir.glob("*.gguf") if not p.name.endswith(".voice.gguf")]
    if not files:
        return None
    return str(max(files, key=lambda p: p.stat().st_size))


def find_ffmpeg() -> str | None:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    link = local / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe"
    if link.exists():
        return str(link)
    pkgs = local / "Microsoft" / "WinGet" / "Packages"
    if pkgs.is_dir():
        for p in pkgs.glob("Gyan.FFmpeg*/**/bin/ffmpeg.exe"):
            return str(p)
    return None


def list_voices() -> list[str]:
    names = sorted(p.name[: -len(".voice.gguf")] for p in VOICES_DIR.glob("*.voice.gguf"))
    return names


def voice_path(name: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError(f"声の名前が不正です: {name}")
    return VOICES_DIR / f"{name}.voice.gguf"


# --- 音声の解析 ------------------------------------------------------------------
def analyze_wav(path: Path) -> dict:
    """長さ・RMS・声が出ている秒数を返す（無音や途中停止の外れを見分けるため）。"""
    with closing(wave.open(str(path), "rb")) as w:
        rate, ch, width, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    duration = n / rate if rate else 0.0
    if width != 2 or n == 0:
        return {"duration": duration, "rms": None, "voiced": None}
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    if ch > 1:
        samples = samples[::ch]
    total = 0.0
    for s in samples:
        total += s * s
    rms = math.sqrt(total / len(samples)) if samples else 0.0
    win = max(1, int(rate * 0.05))
    voiced_windows = 0
    for i in range(0, len(samples), win):
        chunk = samples[i : i + win]
        e = math.sqrt(sum(x * x for x in chunk) / len(chunk))
        if e > 500:  # 約 -36 dBFS
            voiced_windows += 1
    return {"duration": duration, "rms": rms, "voiced": voiced_windows * win / rate}


def suspect_reason(info: dict, stop: str | None, text: str) -> str | None:
    if stop in ("max_seconds", "model_limit"):
        return "長さの上限で打ち切り（暴走の可能性）"
    voiced = info.get("voiced")
    if voiced is not None and voiced < 0.4:
        return "ほぼ無音"
    chars = len(re.sub(r"\[[^\]]*\]|[\s、。！？!?…♡〜ー・]", "", text))
    if voiced is not None and chars >= 6 and voiced < chars * 0.06:
        return "途中で止まっている可能性"
    if voiced is not None and info["duration"] > 8 and voiced < info["duration"] * 0.25:
        return "無音が長い"
    return None


# --- 生成エンジン ------------------------------------------------------------------
class EngineError(Exception):
    pass


class EngineDown(EngineError):
    """エンジン（speech serve）が止まっている・再起動中。テイクは失敗にせず待ちに戻す。"""


def free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_JOB = None


def kill_with_parent(proc: subprocess.Popen) -> None:
    """Windows: 子プロセスを Job Object に入れ、Python がどう終わっても（× で閉じる・強制終了）一緒に終了させる。"""
    global _JOB
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.OpenProcess.restype = wintypes.HANDLE
        if _JOB is None:
            job = k32.CreateJobObjectW(None, None)

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in
                            ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                             "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            info = EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return
            _JOB = job
        h = k32.OpenProcess(0x0001 | 0x0100, False, proc.pid)  # PROCESS_TERMINATE | PROCESS_SET_QUOTA
        if h:
            k32.AssignProcessToJobObject(_JOB, h)
            k32.CloseHandle(h)
    except Exception:
        pass


def kill_orphan_serves() -> None:
    """Windows: 前回の Python が強制終了されて残った speech serve（モデルを抱えたまま）を終了する。"""
    if os.name != "nt":
        return
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='speech.exe'\" | "
          "Where-Object { $_.CommandLine -like '* serve *' } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $_.ProcessId }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                           timeout=30, creationflags=_NO_WINDOW)
        if r.stdout.strip():
            print(f"前回残っていた speech serve を終了しました (PID {' '.join(r.stdout.split())})", flush=True)
    except Exception:
        pass


class TtsEngine:
    """1 本ごとに speech tts を起動する（遅いが確実）。"""

    name = "tts"

    def __init__(self, exe: str, model: str):
        self.exe, self.model = exe, model

    def synth(self, text: str, voice: str, seed: int, temperature: float, out: Path) -> dict:
        args = [self.exe, "tts", self.model]
        if voice == "none":
            args += ["--voice", "none"]
        else:
            args += ["--add-voice", f"v={voice_path(voice)}", "--voice", "v"]
        args += ["--seed", str(seed), "--temperature", f"{temperature:g}", "-o", str(out), text]
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, creationflags=_NO_WINDOW)
        if r.returncode != 0 or not out.exists():
            raise EngineError((r.stderr or r.stdout or f"exit {r.returncode}").strip()[-800:])
        return {"stop": None}

    def stop(self):
        pass


class ServeEngine:
    """speech serve を裏で起動してモデルを常駐させる。"""

    name = "serve"

    def __init__(self, exe: str, model: str, voices: list[str]):
        self.exe, self.model, self.voices = exe, model, voices
        self.proc: subprocess.Popen | None = None
        self.port = int(SERVE_PORT_ENV) if SERVE_PORT_ENV else free_port()
        self.url = f"http://127.0.0.1:{self.port}"

    def start(self, on_progress) -> None:
        args = [self.exe, "serve", self.model, "--host", "127.0.0.1", "--port", str(self.port)]
        for v in self.voices:
            args += ["--add-voice", f"{v}={voice_path(v)}"]
        log = open(SERVE_LOG, "a", encoding="utf-8", errors="replace")
        log.write(f"\n===== {datetime.now():%Y-%m-%d %H:%M:%S}  {' '.join(args)}\n")
        log.flush()
        self.proc = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, creationflags=_NO_WINDOW)
        kill_with_parent(self.proc)
        t0 = time.time()
        while True:
            if self.proc.poll() is not None:
                raise EngineError(f"speech serve が終了しました (exit {self.proc.returncode})。{tail(SERVE_LOG)}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    pass
                # 繋がった相手が自分の起動したプロセスか確かめる（別のプロセスがポートを使っている場合の誤判定防止）
                time.sleep(1)
                if self.proc.poll() is not None:
                    raise EngineError(f"speech serve が終了しました (exit {self.proc.returncode})。{tail(SERVE_LOG)}")
                return
            except OSError:
                pass
            if time.time() - t0 > 900:
                self.stop()
                raise EngineError("speech serve が 15 分たっても起動しません")
            on_progress(f"モデルを読み込み中… {int(time.time() - t0)} 秒")
            time.sleep(2)

    def synth(self, text: str, voice: str, seed: int, temperature: float, out: Path) -> dict:
        if voice != "none" and voice not in self.voices:
            raise EngineError(f"声 {voice} が読み込まれていません。「声を再読み込み」を押してください。")
        body = json.dumps({"input": text, "voice": voice, "seed": seed, "temperature": temperature,
                           "response_format": "wav"}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.url + "/v1/audio/speech", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                data = r.read()
                stop = r.headers.get("X-Speech-Stop")
        except urllib.error.HTTPError as e:
            raise EngineError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:800]}")
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            if not self.alive():
                raise EngineDown(f"生成中に speech serve が終了しました (exit {self.proc.returncode})。{tail(SERVE_LOG)}")
            raise EngineError(f"speech serve との通信に失敗しました: {getattr(e, 'reason', e)}")
        out.write_bytes(data)
        return {"stop": stop}

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class FakeEngine:
    """動作確認用: 文字数に応じた長さのビープ音を返す。シードが 5 の倍数のときは無音（外れの判定の確認用）。"""

    name = "fake"

    def synth(self, text: str, voice: str, seed: int, temperature: float, out: Path) -> dict:
        time.sleep(float(os.environ.get("DRAMA3_FAKE_DELAY", "0.3")))
        rate = 44100
        dur = 0.5 + 0.12 * len(text)
        freq = 220 + 40 * (seed % 7)
        silent = seed % 5 == 0
        frames = bytearray()
        for i in range(int(rate * dur)):
            v = 0 if silent else int(8000 * math.sin(2 * math.pi * freq * i / rate))
            frames += struct.pack("<h", v)
        with closing(wave.open(str(out), "wb")) as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(bytes(frames))
        return {"stop": "complete"}

    def stop(self):
        pass


_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def tail(path: Path, n: int = 6) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return " / ".join(lines[-n:])
    except Exception:
        return ""


class EngineManager:
    def __init__(self):
        self.engine = None
        self.state = "starting"  # starting / ready / error
        self.message = "起動中…"
        self.lock = threading.Lock()
        self.ready = threading.Event()

    def start_async(self):
        threading.Thread(target=self._start, daemon=True).start()

    def restart(self):
        with self.lock:
            self.ready.clear()
            if self.engine:
                self.engine.stop()
            self.engine = None
            self.state, self.message = "starting", "再起動中…"
        self.start_async()

    def _progress(self, msg: str):
        self.message = msg

    def _start(self):
        try:
            if ENGINE_MODE == "fake":
                eng, note = FakeEngine(), "テスト用の偽エンジン（本物の音声ではありません）"
            else:
                exe, model = find_speech_exe(), find_model()
                if not exe:
                    raise EngineError("speech.exe が見つかりません。install.ps1 を実行してください。")
                if not model:
                    raise EngineError("モデル (.gguf) が見つかりません。install.ps1 を実行してください。")
                eng, note = None, ""
                if ENGINE_MODE in ("auto", "serve"):
                    try:
                        s = ServeEngine(exe, model, list_voices())
                        s.start(self._progress)
                        eng, note = s, "モデル常駐モード（速い）"
                    except EngineError as e:
                        if ENGINE_MODE == "serve":
                            raise
                        note = f"常駐モードが使えないため 1 本ずつ起動するモードで動作中（遅い）。理由: {e}"
                if eng is None:
                    eng = TtsEngine(exe, model)
                    note = note or "1 本ずつ起動するモード（遅い）"
            with self.lock:
                self.engine = eng
                self.state, self.message = "ready", note
            self.ready.set()
        except Exception as e:
            with self.lock:
                self.state, self.message = "error", str(e)

    def synth(self, *a, **kw):
        eng = self.engine
        if eng is None:
            raise EngineDown("エンジンが準備できていません")
        if isinstance(eng, ServeEngine) and not eng.alive():
            self._down(eng)
            raise EngineDown("speech serve が止まっていたので再起動しています")
        try:
            return eng.synth(*a, **kw)
        except EngineDown:
            self._down(eng)
            raise

    def _down(self, eng):
        reason = tail(SERVE_LOG, 3)
        self.restart()
        self.message = f"speech serve が終了したため再起動中…（ログ: {reason}）" if reason else "speech serve を再起動中…"

    def stop(self):
        if self.engine:
            self.engine.stop()


ENGINE = EngineManager()


# --- DB ---------------------------------------------------------------------
DB_LOCK = threading.RLock()


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with DB_LOCK, closing(db()) as con:
        con.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS projects (
              id INTEGER PRIMARY KEY, title TEXT, created TEXT, voice TEXT, temperature REAL,
              final_path TEXT, final_opts TEXT);
            CREATE TABLE IF NOT EXISTS paragraphs (
              id INTEGER PRIMARY KEY, project_id INTEGER, idx INTEGER, text TEXT, selected_take_id INTEGER);
            CREATE TABLE IF NOT EXISTS takes (
              id INTEGER PRIMARY KEY, paragraph_id INTEGER, seed INTEGER, temperature REAL, voice TEXT,
              status TEXT, path TEXT, duration REAL, stop TEXT, suspect TEXT, error TEXT,
              created TEXT, finished TEXT);
            CREATE INDEX IF NOT EXISTS takes_status ON takes(status);
            """
        )
        # 前回の途中で止まったものは待ちに戻す
        con.execute("UPDATE takes SET status='queued' WHERE status='running'")
        con.commit()


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def project_dir(pid: int) -> Path:
    d = DATA_DIR / "projects" / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- ワーカー（1 本ずつ生成） ---------------------------------------------------------
WORK_EVENT = threading.Event()
CURRENT = {"take_id": None}
CRASHES: dict[int, int] = {}


def worker_loop():
    while True:
        if not ENGINE.ready.wait(timeout=5):
            continue
        with DB_LOCK, closing(db()) as con:
            row = con.execute(
                "SELECT t.*, p.text, p.project_id FROM takes t JOIN paragraphs p ON p.id=t.paragraph_id "
                "WHERE t.status='queued' ORDER BY t.id LIMIT 1").fetchone()
            if row:
                con.execute("UPDATE takes SET status='running' WHERE id=?", (row["id"],))
                con.commit()
        if not row:
            WORK_EVENT.wait(timeout=3)
            WORK_EVENT.clear()
            continue
        CURRENT["take_id"] = row["id"]
        out = project_dir(row["project_id"]) / f"take_{row['id']}.wav"
        try:
            res = ENGINE.synth(row["text"], row["voice"], row["seed"], row["temperature"], out)
            info = analyze_wav(out)
            sus = suspect_reason(info, res.get("stop"), row["text"])
            with DB_LOCK, closing(db()) as con:
                # 生成中にキャンセルされたものは結果だけ残す
                con.execute(
                    "UPDATE takes SET status='done', path=?, duration=?, stop=?, suspect=?, finished=? WHERE id=?",
                    (str(out), info["duration"], res.get("stop"), sus, now(), row["id"]))
                con.commit()
        except EngineDown as e:
            # エンジンの再起動待ち: 失敗にせず待ちに戻す。同じテイクで何度も落ちる場合だけ失敗にする
            n = CRASHES[row["id"]] = CRASHES.get(row["id"], 0) + 1
            with DB_LOCK, closing(db()) as con:
                if n <= 2:
                    con.execute("UPDATE takes SET status='queued', error=NULL WHERE id=?", (row["id"],))
                else:
                    con.execute("UPDATE takes SET status='failed', error=?, finished=? WHERE id=?",
                                (f"このテイクの生成中に speech serve が {n} 回終了しました（メモリ不足の可能性）。{e}",
                                 now(), row["id"]))
                con.commit()
            time.sleep(3)
        except Exception as e:
            msg = str(e) if isinstance(e, EngineError) else traceback.format_exc()[-800:]
            with DB_LOCK, closing(db()) as con:
                con.execute("UPDATE takes SET status='failed', error=?, finished=? WHERE id=?",
                            (msg, now(), row["id"]))
                con.commit()
            if ENGINE.state != "ready":
                time.sleep(3)
        finally:
            CURRENT["take_id"] = None


# --- 台本の分割 ------------------------------------------------------------------
def split_paragraphs(text: str) -> list[str]:
    text = text.replace("\r", "")
    parts = re.split(r"\n\s*\n", text)
    out = []
    for p in parts:
        p = re.sub(r"\s*\n\s*", "", p).strip()
        if p:
            out.append(p)
    return out


# --- API ----------------------------------------------------------------------
app = FastAPI(title="Drama-3 Remote", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def auth(request: Request, call_next):
    tok = request.query_params.get("token")
    if request.url.path == "/" and tok:
        if secrets.compare_digest(tok, TOKEN):
            # メールや LINE のリンクから開いたときも Cookie が使えるように Lax にし、
            # リダイレクトせずにそのまま画面を返す（URL のトークンは画面側の JS で消す）
            resp = index()
            resp.set_cookie("d3token", TOKEN, max_age=3600 * 24 * 365, httponly=True, samesite="lax")
            return resp
    given = request.cookies.get("d3token") or request.headers.get("x-token") or ""
    if not secrets.compare_digest(given, TOKEN):
        if request.url.path == "/":
            return HTMLResponse(NEED_TOKEN_HTML, status_code=401)
        return JSONResponse({"detail": "認証が必要です"}, status_code=401)
    return await call_next(request)


NEED_TOKEN_HTML = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Drama-3 Remote</title><body style="font-family:sans-serif;padding:24px;line-height:1.7">
<h1 style="font-size:20px">トークンが必要です</h1>
<p>PC で start.ps1 を起動したときに表示される URL（<code>?token=</code> 付き）をスマホで開いてください。</p></body>"""


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((STATIC_DIR / "index.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    with closing(db()) as con:
        queued = con.execute("SELECT COUNT(*) FROM takes WHERE status IN ('queued','running')").fetchone()[0]
    model = find_model() if ENGINE_MODE != "fake" else "fake"
    return {
        "engine": {"state": ENGINE.state, "message": ENGINE.message,
                   "mode": getattr(ENGINE.engine, "name", None)},
        "queue": queued, "current_take": CURRENT["take_id"],
        "voices": ["none"] + list_voices(),
        "model": Path(model).name if model else None,
        "ffmpeg": bool(find_ffmpeg()),
    }


@app.post("/api/engine/restart")
def engine_restart():
    ENGINE.restart()
    return {"ok": True}


class ParagraphIn(BaseModel):
    text: str
    seeds: int = Field(3, ge=1, le=50)


class ProjectIn(BaseModel):
    title: str = ""
    voice: str = "none"
    temperature: float = Field(0.8, ge=0.1, le=2.0)
    start_seed: int = Field(1, ge=0)
    paragraphs: list[ParagraphIn]


def check_voice(v: str):
    if v != "none" and not voice_path(v).exists():
        raise HTTPException(400, f"声ファイルがありません: {v}")


@app.post("/api/split")
def api_split(body: dict):
    return {"paragraphs": split_paragraphs(body.get("text", ""))}


@app.post("/api/projects")
def create_project(body: ProjectIn):
    check_voice(body.voice)
    paras = [p for p in body.paragraphs if p.text.strip()]
    if not paras:
        raise HTTPException(400, "段落がありません")
    title = body.title.strip() or paras[0].text[:20]
    with DB_LOCK, closing(db()) as con:
        cur = con.execute("INSERT INTO projects(title, created, voice, temperature) VALUES (?,?,?,?)",
                          (title, now(), body.voice, body.temperature))
        pid = cur.lastrowid
        for i, p in enumerate(paras):
            c2 = con.execute("INSERT INTO paragraphs(project_id, idx, text) VALUES (?,?,?)",
                             (pid, i, p.text.strip()))
            for k in range(p.seeds):
                con.execute("INSERT INTO takes(paragraph_id, seed, temperature, voice, status, created) "
                            "VALUES (?,?,?,?, 'queued', ?)",
                            (c2.lastrowid, body.start_seed + k, body.temperature, body.voice, now()))
        con.commit()
    WORK_EVENT.set()
    return {"id": pid}


def project_json(con, pid: int) -> dict:
    p = con.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "見つかりません")
    paras = []
    for para in con.execute("SELECT * FROM paragraphs WHERE project_id=? ORDER BY idx", (pid,)):
        takes = [
            {k: t[k] for k in ("id", "seed", "temperature", "voice", "status", "duration", "stop", "suspect", "error")}
            for t in con.execute("SELECT * FROM takes WHERE paragraph_id=? ORDER BY id", (para["id"],))
        ]
        paras.append({"id": para["id"], "idx": para["idx"], "text": para["text"],
                      "selected": para["selected_take_id"], "takes": takes})
    final = None
    if p["final_path"] and Path(p["final_path"]).exists():
        final = {"url": f"/api/projects/{pid}/final", "opts": json.loads(p["final_opts"] or "{}"),
                 "mtime": int(Path(p["final_path"]).stat().st_mtime)}
    return {"id": pid, "title": p["title"], "created": p["created"], "voice": p["voice"],
            "temperature": p["temperature"], "paragraphs": paras, "final": final}


@app.get("/api/projects")
def list_projects():
    with closing(db()) as con:
        rows = con.execute(
            "SELECT p.id, p.title, p.created, p.voice, "
            " (SELECT COUNT(*) FROM takes t JOIN paragraphs g ON g.id=t.paragraph_id WHERE g.project_id=p.id) AS total,"
            " (SELECT COUNT(*) FROM takes t JOIN paragraphs g ON g.id=t.paragraph_id WHERE g.project_id=p.id AND t.status IN ('done','failed','cancelled')) AS finished,"
            " (SELECT COUNT(*) FROM paragraphs g WHERE g.project_id=p.id) AS paragraphs "
            "FROM projects p ORDER BY p.id DESC").fetchall()
    return [dict(r) for r in rows]


@app.get("/api/projects/{pid}")
def get_project(pid: int):
    with closing(db()) as con:
        return project_json(con, pid)


@app.delete("/api/projects/{pid}")
def delete_project(pid: int):
    with DB_LOCK, closing(db()) as con:
        ids = [r[0] for r in con.execute("SELECT id FROM paragraphs WHERE project_id=?", (pid,))]
        for i in ids:
            con.execute("DELETE FROM takes WHERE paragraph_id=?", (i,))
        con.execute("DELETE FROM paragraphs WHERE project_id=?", (pid,))
        con.execute("DELETE FROM projects WHERE id=?", (pid,))
        con.commit()
    shutil.rmtree(DATA_DIR / "projects" / str(pid), ignore_errors=True)
    return {"ok": True}


class MoreIn(BaseModel):
    count: int = Field(3, ge=1, le=50)
    temperature: float | None = Field(None, ge=0.1, le=2.0)
    voice: str | None = None
    text: str | None = None  # 段落の本文を書き換えて追加生成する場合


@app.post("/api/paragraphs/{gid}/more")
def more_takes(gid: int, body: MoreIn):
    with DB_LOCK, closing(db()) as con:
        g = con.execute("SELECT g.*, p.voice, p.temperature FROM paragraphs g JOIN projects p ON p.id=g.project_id "
                        "WHERE g.id=?", (gid,)).fetchone()
        if not g:
            raise HTTPException(404, "見つかりません")
        voice = body.voice or g["voice"]
        check_voice(voice)
        temp = body.temperature if body.temperature is not None else g["temperature"]
        if body.text is not None and body.text.strip() and body.text.strip() != g["text"]:
            con.execute("UPDATE paragraphs SET text=? WHERE id=?", (body.text.strip(), gid))
        top = con.execute("SELECT COALESCE(MAX(seed), 0) FROM takes WHERE paragraph_id=?", (gid,)).fetchone()[0]
        for k in range(body.count):
            con.execute("INSERT INTO takes(paragraph_id, seed, temperature, voice, status, created) "
                        "VALUES (?,?,?,?, 'queued', ?)", (gid, top + 1 + k, temp, voice, now()))
        con.commit()
    WORK_EVENT.set()
    return {"ok": True}


@app.post("/api/takes/{tid}/select")
def select_take(tid: int):
    with DB_LOCK, closing(db()) as con:
        t = con.execute("SELECT * FROM takes WHERE id=?", (tid,)).fetchone()
        if not t or t["status"] != "done":
            raise HTTPException(400, "生成が終わったテイクだけ選べます")
        g = con.execute("SELECT selected_take_id FROM paragraphs WHERE id=?", (t["paragraph_id"],)).fetchone()
        new = None if g["selected_take_id"] == tid else tid  # もう一度押すと解除
        con.execute("UPDATE paragraphs SET selected_take_id=? WHERE id=?", (new, t["paragraph_id"]))
        con.commit()
    return {"selected": new}


@app.post("/api/projects/{pid}/cancel")
def cancel_project(pid: int):
    with DB_LOCK, closing(db()) as con:
        n = con.execute("UPDATE takes SET status='cancelled' WHERE status='queued' AND paragraph_id IN "
                        "(SELECT id FROM paragraphs WHERE project_id=?)", (pid,)).rowcount
        con.commit()
    return {"cancelled": n}


@app.post("/api/takes/{tid}/retry")
def retry_take(tid: int):
    with DB_LOCK, closing(db()) as con:
        con.execute("UPDATE takes SET status='queued', error=NULL WHERE id=? AND status IN ('failed','cancelled')",
                    (tid,))
        con.commit()
    WORK_EVENT.set()
    return {"ok": True}


@app.get("/api/takes/{tid}/audio")
def take_audio(tid: int, dl: int = 0):
    with closing(db()) as con:
        t = con.execute("SELECT t.*, g.idx, g.project_id FROM takes t JOIN paragraphs g ON g.id=t.paragraph_id "
                        "WHERE t.id=?", (tid,)).fetchone()
    if not t or not t["path"] or not Path(t["path"]).exists():
        raise HTTPException(404, "音声がありません")
    name = f"p{t['project_id']}_段落{t['idx'] + 1}_s{t['seed']}_t{t['temperature']:g}.wav"
    return FileResponse(t["path"], media_type="audio/wav",
                        filename=name if dl else None,
                        content_disposition_type="attachment" if dl else "inline")


class RenderIn(BaseModel):
    gap: float = Field(0.4, ge=0, le=5)
    trim: bool = True
    fade: bool = True
    asmr: str = Field("none", pattern="^(none|left|right)$")
    denoise: str = Field("off", pattern="^(off|weak|strong)$")


@app.post("/api/projects/{pid}/render")
def render(pid: int, body: RenderIn):
    ff = find_ffmpeg()
    if not ff:
        raise HTTPException(400, "ffmpeg が見つかりません（winget install Gyan.FFmpeg）")
    with closing(db()) as con:
        rows = con.execute(
            "SELECT g.idx, g.selected_take_id, t.path FROM paragraphs g LEFT JOIN takes t ON t.id=g.selected_take_id "
            "WHERE g.project_id=? ORDER BY g.idx", (pid,)).fetchall()
    if not rows:
        raise HTTPException(404, "見つかりません")
    missing = [r["idx"] + 1 for r in rows if not r["path"]]
    if missing:
        raise HTTPException(400, f"段落 {', '.join(map(str, missing))} のテイクが選ばれていません（★を押して選んでください）")

    n = len(rows)
    chains = []
    for i in range(n):
        f = f"[{i}:a]aresample=44100,aformat=sample_fmts=s16:channel_layouts=mono"
        # 参照音声のヒスノイズが再現されている場合の除去（無音を詰める処理より前に入れる）
        if body.denoise == "weak":
            f += ",afftdn=nf=-30"
        elif body.denoise == "strong":
            f += ",highpass=f=80,afftdn=nf=-22"
        if body.trim:
            f += ",silenceremove=start_periods=1:start_threshold=-50dB"
        if i < n - 1 and body.gap > 0:
            f += f",apad=pad_dur={body.gap:g}"
        chains.append(f + f"[a{i}]")
    graph = ";".join(chains) + ";" + "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1"
    if body.fade:
        graph += ",areverse,afade=t=in:d=0.08,areverse,apad=pad_dur=0.5"
    if body.asmr == "none":
        graph += "[out]"
    else:
        graph += "[mono];[mono]asplit[near][f];[f]adelay=30S,lowpass=f=3000,volume=0.2[far];"
        graph += ("[near][far]" if body.asmr == "left" else "[far][near]") + "join=inputs=2:channel_layout=stereo[out]"

    out = project_dir(pid) / "final.wav"
    tmp = project_dir(pid) / "final.tmp.wav"
    args = [ff, "-y", "-hide_banner", "-loglevel", "error"]
    for r in rows:
        args += ["-i", r["path"]]
    args += ["-filter_complex", graph, "-map", "[out]", "-c:a", "pcm_s16le", str(tmp)]
    r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=_NO_WINDOW)
    if r.returncode != 0:
        raise HTTPException(500, f"ffmpeg でエラー: {r.stderr.strip()[-600:]}")
    os.replace(tmp, out)
    with DB_LOCK, closing(db()) as con:
        con.execute("UPDATE projects SET final_path=?, final_opts=? WHERE id=?",
                    (str(out), json.dumps(body.model_dump()), pid))
        con.commit()
    return {"ok": True}


@app.get("/api/projects/{pid}/final")
def final_audio(pid: int, dl: int = 0):
    with closing(db()) as con:
        p = con.execute("SELECT title, final_path FROM projects WHERE id=?", (pid,)).fetchone()
    if not p or not p["final_path"] or not Path(p["final_path"]).exists():
        raise HTTPException(404, "まだ完成品がありません")
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", p["title"])[:40] or f"project{pid}"
    return FileResponse(p["final_path"], media_type="audio/wav",
                        filename=f"{safe}.wav" if dl else None,
                        content_disposition_type="attachment" if dl else "inline")


# --- 起動 ---------------------------------------------------------------------
# --- 声を作る（参照音声 → 切り出し・ノイズ除去 → 自動文字起こし → 声ファイル） --------------------------
VOICEWORK_DIR = DATA_DIR / "voicework"
ASR_MODEL = os.environ.get("DRAMA3_ASR_MODEL", "reazonspeech-v2")
DENOISE_FILTERS = {
    "off": "",
    "weak": "highpass=f=80,afftdn=nf=-30",
    "normal": "highpass=f=80,afftdn=nf=-25,lowpass=f=12000",
    "strong": "highpass=f=80,afftdn=nf=-20,lowpass=f=11000",
}
VOICE_LOCK = threading.Lock()


def vw_dir(wid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", wid):
        raise HTTPException(404, "見つかりません")
    d = VOICEWORK_DIR / wid
    if not (d / "src.wav").exists():
        raise HTTPException(404, "音声がありません。もう一度ファイルを選んでください")
    return d


def run_tool(args: list[str], timeout: int, what: str) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise HTTPException(500, f"{what}が時間内に終わりませんでした")
    if r.returncode != 0:
        err = (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-800:]
        raise HTTPException(500, f"{what}に失敗しました: {err}")
    return r


def need_ffmpeg() -> str:
    ff = find_ffmpeg()
    if not ff:
        raise HTTPException(400, "ffmpeg がありません。winget install Gyan.FFmpeg を実行してから、サーバーを起動し直してください")
    return ff


def need_speech() -> str:
    exe = find_speech_exe()
    if not exe:
        raise HTTPException(400, "speech.exe が見つかりません。install.ps1 を実行してください")
    return exe


def wav_seconds(path: Path) -> float:
    with wave.open(str(path)) as w:
        return w.getnframes() / float(w.getframerate())


@app.post("/api/voicework/upload")
async def vw_upload(request: Request, filename: str = "audio"):
    ff = need_ffmpeg()
    data = await request.body()
    if not data:
        raise HTTPException(400, "ファイルが空です")
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(400, "ファイルが大きすぎます（200MB まで）")
    wid = secrets.token_hex(6)
    d = VOICEWORK_DIR / wid
    d.mkdir(parents=True, exist_ok=True)
    ext = re.sub(r"[^A-Za-z0-9]", "", Path(filename).suffix)[:8] or "bin"
    raw = d / f"input.{ext}"
    raw.write_bytes(data)
    from starlette.concurrency import run_in_threadpool
    await run_in_threadpool(run_tool, [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw), "-ac", "1",
                                       "-ar", "44100", "-c:a", "pcm_s16le", str(d / "src.wav")], 300, "音声の変換")
    raw.unlink(missing_ok=True)
    # 古い作業フォルダ（1 日以上前）を片付ける
    for old in VOICEWORK_DIR.iterdir():
        try:
            if old.is_dir() and old.name != wid and time.time() - old.stat().st_mtime > 86400:
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    return {"id": wid, "duration": round(wav_seconds(d / "src.wav"), 2)}


class ClipIn(BaseModel):
    start: float = Field(0, ge=0)
    end: float = Field(30, gt=0)
    denoise: str = Field("off", pattern="^(off|weak|normal|strong)$")


@app.post("/api/voicework/{wid}/clip")
def vw_clip(wid: str, body: ClipIn):
    d = vw_dir(wid)
    ff = need_ffmpeg()
    total = wav_seconds(d / "src.wav")
    start, end = min(body.start, total), min(body.end, total)
    if end - start < 1:
        raise HTTPException(400, f"区間が短すぎます（元の音声は {total:.1f} 秒です）")
    af = DENOISE_FILTERS[body.denoise]
    args = [ff, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
            "-i", str(d / "src.wav")]
    if af:
        args += ["-af", af]
    args += ["-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(d / "clip.wav")]
    run_tool(args, 120, "切り出し")
    (d / "clip.json").write_text(json.dumps(body.model_dump()), encoding="utf-8")
    dur = wav_seconds(d / "clip.wav")
    return FileResponse(d / "clip.wav", media_type="audio/wav", headers={"X-Clip-Seconds": f"{dur:.2f}"})


def need_clip(d: Path) -> Path:
    c = d / "clip.wav"
    if not c.exists():
        raise HTTPException(400, "先に「この区間を試聴」を押して区間を決めてください")
    return c


@app.post("/api/voicework/{wid}/transcribe")
def vw_transcribe(wid: str):
    clip = need_clip(vw_dir(wid))
    exe = need_speech()
    try:
        r = subprocess.run([exe, "asr", ASR_MODEL, str(clip), "--format", "json", "--device", "cpu"],
                           capture_output=True, timeout=900, creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise HTTPException(500, "文字起こしが時間内に終わりませんでした")
    out = r.stdout.decode("utf-8", "replace").strip()
    if r.returncode != 0:
        err = (r.stderr.decode("utf-8", "replace").strip() or out)[-600:]
        hint = ""
        if any(k in err.lower() for k in ("unknown", "usage", "invalid command", "not a model")):
            hint = "\n（speech.cpp が古い可能性があります。install.ps1 をもう一度実行すると更新できます）"
        raise HTTPException(500, f"文字起こしに失敗しました: {err}{hint}")
    texts = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            texts.append(json.loads(line).get("text", ""))
        except ValueError:
            texts.append(line)
    return {"text": "".join(texts).strip()}


class MakeVoiceIn(BaseModel):
    name: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,40}$")
    transcript: str = Field(..., min_length=1)
    overwrite: bool = False


@app.post("/api/voicework/{wid}/make")
def vw_make(wid: str, body: MakeVoiceIn):
    d = vw_dir(wid)
    clip = need_clip(d)
    exe = need_speech()
    model = find_model()
    if not model:
        raise HTTPException(400, "モデルが見つかりません。install.ps1 を実行してください")
    out = voice_path(body.name)
    if out.exists() and not body.overwrite:
        raise HTTPException(409, f"「{body.name}」という声はもうあります")
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with VOICE_LOCK:
        run_tool([exe, "voice", model, str(clip), "--transcript", body.transcript.strip(), str(tmp)],
                 900, "声ファイルの作成")
        if not tmp.exists():
            raise HTTPException(500, "声ファイルができませんでした")
        os.replace(tmp, out)
        shutil.copyfile(clip, VOICES_DIR / f"{body.name}.ref.wav")
        (VOICES_DIR / f"{body.name}.txt").write_text(body.transcript.strip() + "\n", encoding="utf-8")
    return {"ok": True, "name": body.name, "voices": list_voices()}


def local_urls() -> list[str]:
    urls = []
    ts = shutil.which("tailscale")
    if not ts:
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if base and (Path(base) / "Tailscale" / "tailscale.exe").exists():
                ts = str(Path(base) / "Tailscale" / "tailscale.exe")
                break
    if ts:
        try:
            r = subprocess.run([ts, "ip", "-4"], capture_output=True, text=True, timeout=5,
                               creationflags=_NO_WINDOW)
            for ip in r.stdout.split():
                urls.append(f"http://{ip}:{PORT}/?token={TOKEN}  （Tailscale・外出先から）")
        except Exception:
            pass
    urls.append(f"http://{socket.gethostname()}:{PORT}/?token={TOKEN}  （PC 名。Tailscale の MagicDNS でも可）")
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        urls.append(f"http://{s.getsockname()[0]}:{PORT}/?token={TOKEN}  （自宅の Wi-Fi から）")
        s.close()
    except Exception:
        pass
    return urls


class _DropClientResets:
    """スマホ側が接続を切ったときに Windows の asyncio が出す ConnectionResetError (WinError 10054) を表示しない。"""

    def filter(self, record) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return False
        msg = record.getMessage()
        return "WinError 10054" not in msg and "WinError 10053" not in msg


def main():
    import logging

    import uvicorn

    for name in ("asyncio", "uvicorn.error"):
        logging.getLogger(name).addFilter(_DropClientResets())
    init_db()
    kill_orphan_serves()
    if os.name == "nt":
        # サーバーが動いている間は PC をスリープさせない（画面は消えてもよい）
        try:
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
        except Exception:
            pass
    ENGINE.start_async()
    threading.Thread(target=worker_loop, daemon=True).start()
    print("=" * 70)
    print("Drama-3 Remote を起動しました。スマホで次のどれかを開いてください:")
    for u in local_urls():
        print("  " + u)
    print("（この URL のトークンは人に見せないでください。止めるときはこの画面で Ctrl + C）")
    print("=" * 70, flush=True)
    try:
        # スマホとの接続が残っていても Ctrl + C で数秒以内に止まるように、終了待ちを 2 秒にする
        uvicorn.run(app, host=os.environ.get("DRAMA3_REMOTE_HOST", "0.0.0.0"), port=PORT, log_level="warning",
                    timeout_graceful_shutdown=2, timeout_keep_alive=5)
    finally:
        ENGINE.stop()


if __name__ == "__main__":
    main()
