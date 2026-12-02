"""プロンプトを画面で組み立てて生成する（python -m illustgen ui）。

標準ライブラリの http.server だけで動く小さなサーバー。生成はいつもの
`python -m illustgen generate ...` を別プロセスで実行するので、安全チェック・保存先・
prompt.txt はコマンドから実行したときと同じになる。
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import yaml

from . import lora, safety
from .character import Character, ConfigFileError

PKG = Path(__file__).resolve().parent
ROOT = PKG.parent
UI_DIR = PKG / "ui"
LORA_DIR = ROOT.parent / "ComfyUI" / "models" / "loras"
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.\-]+$")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


class UIError(Exception):
    """画面に日本語で返すエラー。"""


# --- 一覧 ----------------------------------------------------------------------
def list_characters(root: Path = ROOT) -> list[dict]:
    out = []
    base = root / "characters"
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if d.name == "example" or not (d / "character.yaml").exists():
            continue
        item = {"id": d.name}
        try:
            c = Character.load(d)
            item.update({
                "name": c.name, "lora": c.lora, "style": Path(c.style).name if c.style else "",
                "style_strength": c.style_strength, "cfg": c.cfg, "outfit": c.outfit,
                "hairstyles": list(c.hairstyles),
            })
        except (ConfigFileError, safety.SafetyError, OSError, ValueError) as e:
            item["error"] = str(e)
        out.append(item)
    return out


def list_styles(root: Path = ROOT) -> list[dict]:
    out = []
    base = root / "styles"
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if d.name == "example" or not (d / "style.yaml").exists():
            continue
        try:
            s = lora.Style.load(d)
            out.append({"id": d.name, "trigger": s.trigger or lora.default_style_trigger(d), "strength": s.strength})
        except (ConfigFileError, safety.SafetyError, OSError, ValueError) as e:
            out.append({"id": d.name, "error": str(e)})
    return out


def list_loras(lora_dir: Path = LORA_DIR) -> list[str]:
    if not lora_dir.is_dir():
        return []
    return sorted(p.stem for p in lora_dir.glob("*.safetensors"))


def load_tags() -> dict:
    return yaml.safe_load((UI_DIR / "tags.yaml").read_text(encoding="utf-8"))


# --- 自分で登録したセット（illust/my_presets.yaml。git には入れない） ---------------------
def load_my_presets(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return []
    return [p for p in data if isinstance(p, dict) and p.get("ja")]


def save_my_preset(path: Path, state: dict) -> list[dict]:
    name = str(state.get("ja") or "").strip()
    if not name or len(name) > 40:
        raise UIError("セットの名前を 1〜40 文字で入れてください。")
    scene = join_tags(state.get("scene"))
    if not scene:
        raise UIError("シーンの欄にタグを入れてから登録してください。")
    safety.check_prompt(scene, "シーン")
    mode = state.get("outfit_mode", "default")
    item = {"ja": name, "scene": scene, "negative": join_tags(state.get("negative"))}
    if mode == "nude":
        item["no_outfit"] = True
    elif mode == "custom":
        outfit = join_tags(state.get("outfit"))
        safety.check_prompt(outfit, "服装")
        if outfit:
            item["outfit"] = outfit
    presets = [p for p in load_my_presets(path) if p["ja"] != name]   # 同じ名前は上書き
    presets.append(item)
    path.write_text(yaml.safe_dump(presets, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return presets


def delete_my_preset(path: Path, name: str) -> list[dict]:
    presets = [p for p in load_my_presets(path) if p["ja"] != name]
    path.write_text(yaml.safe_dump(presets, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return presets


# --- キャラの YAML を画面で編集する ---------------------------------------------------
YAML_MAX = 50_000
BACKUP_KEEP = 20


def char_dir(root: Path, cid: str) -> Path:
    if not SAFE_NAME.match(cid or "") or cid in (".", ".."):
        raise UIError("キャラの名前に使えない文字があります。")
    d = root / "characters" / cid
    if not (d / "character.yaml").is_file():
        raise UIError(f"characters/{cid}/character.yaml がありません。")
    return d


def list_backups(d: Path) -> list[str]:
    b = d / "backups"
    return sorted((p.name for p in b.glob("character-*.yaml")), reverse=True) if b.is_dir() else []


def read_yaml_text(root: Path, cid: str) -> dict:
    d = char_dir(root, cid)
    return {"text": (d / "character.yaml").read_text(encoding="utf-8"), "backups": list_backups(d)}


def save_yaml_text(root: Path, cid: str, text: str) -> dict:
    """書き方と安全チェックを通ったときだけ保存する。前の中身は backups/ に残す。"""
    d = char_dir(root, cid)
    text = str(text or "")
    if not text.strip():
        raise UIError("中身が空です。")
    if len(text) > YAML_MAX:
        raise UIError("長すぎます。")
    if not text.endswith("\n"):
        text += "\n"
    tmp = d / ".character.check.yaml"
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            c = Character.load(tmp)
        except ConfigFileError as e:
            raise UIError(str(e).replace(str(tmp), "character.yaml")) from None
        safety.check_character(c)
        for ref in c.reference_images:
            if not ref.exists():
                raise UIError(f"reference_images の画像が見つかりません: {ref.name}")
    finally:
        tmp.unlink(missing_ok=True)
    cur = d / "character.yaml"
    old = cur.read_text(encoding="utf-8")
    if old != text:
        b = d / "backups"
        b.mkdir(exist_ok=True)
        (b / f"character-{time.strftime('%Y%m%d-%H%M%S')}.yaml").write_text(old, encoding="utf-8")
        for extra in list_backups(d)[BACKUP_KEEP:]:
            (b / extra).unlink(missing_ok=True)
        cur.write_text(text, encoding="utf-8")
    return {"text": text, "backups": list_backups(d)}


def restore_yaml(root: Path, cid: str, backup: str) -> dict:
    d = char_dir(root, cid)
    if backup not in list_backups(d):
        raise UIError("その保存の記録が見つかりません。")
    return save_yaml_text(root, cid, (d / "backups" / backup).read_text(encoding="utf-8"))


# --- コマンドを作る ---------------------------------------------------------------
def fmt_tag(tag: str, w=1.0) -> str:
    tag = str(tag).strip().strip(",").strip()
    try:
        w = round(float(w), 2)
    except (TypeError, ValueError):
        w = 1.0
    return tag if w == 1.0 else f"({tag}:{w:g})"


def join_tags(chips) -> str:
    if isinstance(chips, str):
        return chips.strip()
    return ", ".join(fmt_tag(c.get("tag", ""), c.get("w", 1.0)) for c in chips or [] if str(c.get("tag", "")).strip())


def _num(v, lo, hi, kind=float, label="値"):
    if v is None or v == "":
        return None
    try:
        x = kind(v)
    except (TypeError, ValueError):
        raise UIError(f"{label}は数字にしてください（今の値: {v}）。") from None
    if not lo <= x <= hi:
        raise UIError(f"{label}は {lo}〜{hi} にしてください（今の値: {v}）。")
    return x


def _plain(tag: str) -> str:
    return re.sub(r"[()]|:[0-9.]+", "", tag).strip().lower()


def build_args(state: dict, root: Path = ROOT, cid: str | None = None, main: bool = True,
               use_seed: bool = True, chars: dict | None = None) -> list[str]:
    """画面の状態から generate の引数を作る（python -m illustgen の後ろに付く部分）。
    main=False（続けて描くほかのキャラ）のときは、そのキャラ専用の LoRA・髪型の指定は使わない。"""
    chars = chars if chars is not None else {c["id"]: c for c in list_characters(root)}
    cid = cid or str(state.get("character") or "")
    if cid not in chars:
        raise UIError("キャラを選んでください。")
    char = chars[cid]
    if "error" in char:
        raise UIError(f"{cid} の character.yaml を読み込めません: {char['error']}")

    scene = join_tags(state.get("scene"))
    if not scene:
        raise UIError("シーンの欄にタグを1つ以上入れてください。")
    safety.check_prompt(scene, "シーン")
    args = ["generate", "-c", f"characters/{cid}"]
    if state.get("rating", "r18") == "r18":
        args += ["-r", "r18"]
    count = _num(state.get("count"), 1, 500, int, "枚数")
    if count:
        args += ["-n", str(count)]

    mode = state.get("outfit_mode", "default")
    if mode == "nude":
        args.append("--no-outfit")
    elif mode == "custom":
        outfit = join_tags(state.get("outfit"))
        if outfit:
            safety.check_prompt(outfit, "服装")
            args += ["--outfit", outfit]

    hair = (state.get("hairstyle") or "") if main else ""
    if hair:
        if hair not in char.get("hairstyles", []):
            raise UIError(f"髪型 '{hair}' は {cid} の hairstyles にありません。")
        args += ["--hairstyle", hair]

    style = state.get("style")  # None: キャラの標準 / "none": 画風なし / 名前
    if style == "none":
        args.append("--no-style")
    elif style:
        if style not in {s["id"] for s in list_styles(root)}:
            raise UIError(f"画風 '{style}' が styles/ にありません。")
        args += ["--style", f"styles/{style}"]
    ss = _num(state.get("style_strength"), 0, 3, float, "画風の強さ")
    if ss is not None and style != "none":
        args += ["--style-strength", f"{ss:g}"]

    lname = state.get("lora") if main else None
    if lname:
        if not SAFE_NAME.match(str(lname)):
            raise UIError(f"LoRA の名前に使えない文字があります: {lname}")
        ls = _num(state.get("lora_strength"), 0, 3, float, "LoRA の強さ") or 0.8
        args += ["--lora", f"{lname}:{ls:g}"]

    cfg = _num(state.get("cfg"), 1, 30, float, "CFG")
    if cfg is not None:
        args += ["--cfg", f"{cfg:g}"]
    seed = _num(state.get("seed"), 0, 2**32 - 1, int, "シード")
    if seed is not None and use_seed:
        args += ["--seed", str(seed)]

    size = str(state.get("size") or "").strip()
    if size:
        m = re.fullmatch(r"(\d{3,4})x(\d{3,4})", size)
        w, h = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if not (512 <= w <= 2048 and 512 <= h <= 2048 and w % 64 == 0 and h % 64 == 0):
            raise UIError(f"大きさ '{size}' は使えません(512〜2048 の 64 の倍数で、横x縦)。")
        args += ["--width", str(w), "--height", str(h)]
    hires = _num(state.get("hires"), 1.0, 2.0, float, "高解像度の倍率")
    if hires and hires > 1.0:
        args += ["--hires", f"{hires:g}"]
    args += ["-s", scene]
    negative = join_tags(state.get("negative"))
    if state.get("avoid_own_outfit", True) and mode in ("nude", "custom") and char.get("outfit"):
        # 服を替えたときは、そのキャラの普段の服が混ざらないようにネガティブに入れる
        keep = {_plain(t) for t in join_tags(state.get("outfit")).split(",")} if mode == "custom" else set()
        have = {_plain(t) for t in negative.split(",")}
        own = [_plain(t) for t in str(char["outfit"]).split(",")]
        own = [t for t in own if t and t not in keep and t not in have]
        if own:
            negative = ", ".join(p for p in (negative, ", ".join(dict.fromkeys(own))) if p)
    if negative:
        args += ["--negative", negative]
    name = str(state.get("name") or "").strip()
    if name:
        args += ["--name", name]
    return args


def build_runs(state: dict, root: Path = ROOT) -> list[tuple[str, list[str]]]:
    """メインのキャラ＋「続けて描く」キャラを、繰り返し回数ぶん並べる。"""
    chars = {c["id"]: c for c in list_characters(root)}
    main_id = str(state.get("character") or "")
    order = [main_id] + [c for c in (state.get("also") or []) if c != main_id]
    order = list(dict.fromkeys(order))
    for c in order[1:]:
        if c not in chars:
            raise UIError(f"続けて描くキャラ '{c}' が characters/ にありません。")
    repeat = _num(state.get("repeat"), 1, 50, int, "繰り返しの回数") or 1
    runs = []
    for r in range(repeat):
        for i, c in enumerate(order):
            # 2回目以降はシードを外す（同じシードだと同じ絵になるため）
            runs.append((c, build_args(state, root, cid=c, main=(i == 0), use_seed=(r == 0), chars=chars)))
    return runs


def command_text(args: list[str]) -> str:
    return "python -m illustgen " + shlex.join(args)


def weighted_count(state: dict) -> int:
    n = 0
    for zone in ("scene", "outfit", "negative"):
        chips = state.get(zone) or []
        if isinstance(chips, list):
            n += sum(1 for c in chips if abs(float(c.get("w", 1.0) or 1.0) - 1.0) > 1e-6)
    return n


# --- 生成ジョブ ---------------------------------------------------------------------
class Job:
    """generate を 1 つ以上、順番に実行する。"""

    def __init__(self, runs: list[tuple[str, list[str]]], cwd: Path):
        self.id = uuid.uuid4().hex[:12]
        self.runs = runs
        self.lines: list[str] = []
        self.images: list[str] = []
        self.folders: list[str] = []
        self.status = "running"
        self.returncode = None
        self.step = 0
        self.failed = 0
        self.total = sum(self._count(argv) for _, argv in runs)   # 全部で描く枚数
        self.started = time.time()
        self.cwd = cwd
        self.proc = None
        self._stop = threading.Event()
        self.env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                    "PYTHONPATH": os.pathsep.join(p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p)}
        threading.Thread(target=self._run_all, daemon=True).start()

    @staticmethod
    def _count(argv: list[str]) -> int:
        for flag in ("-n", "--count"):
            if flag in argv[:-1]:
                try:
                    return max(1, int(argv[argv.index(flag) + 1]))
                except ValueError:
                    pass
        return 1

    def _log(self, line: str):
        self.lines.append(line)
        del self.lines[:-300]

    def _run_all(self):
        for i, (label, argv) in enumerate(self.runs):
            if self._stop.is_set():
                break
            self.step = i + 1
            if len(self.runs) > 1:
                self._log(f"==== {i + 1}/{len(self.runs)}: {label} ====")
            self.proc = subprocess.Popen(argv, cwd=self.cwd, env=self.env, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                         errors="replace", bufsize=1)
            for line in self.proc.stdout:
                line = line.rstrip("\n")
                self._log(line)
                m = re.search(r"保存:\s*(.+)$", line)
                if m:
                    self.images.append(m.group(1).strip())
                m = re.search(r"フォルダ:\s*(.+)$", line)
                if m:
                    self.folders.append(m.group(1).strip())
            self.returncode = self.proc.wait()
            if self.returncode != 0 and not self._stop.is_set():
                self.failed += 1   # 1 人が失敗しても、次のキャラは続ける
        if self.status == "running":
            self.status = "done" if self.failed == 0 else "error"

    @property
    def current(self) -> str:
        return self.runs[self.step - 1][0] if self.step else ""

    def stop(self):
        if self.status == "running":
            self.status = "stopped"
            self._stop.set()
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()

    def info(self, out_root: Path) -> dict:
        def rel(p):
            try:
                return Path(p).resolve().relative_to(out_root.resolve()).as_posix()
            except ValueError:
                return None
        progress = ""
        for line in reversed(self.lines):
            m = re.match(r"\[(\d+)/(\d+)\]", line)
            if m:
                progress = f"{m.group(1)}/{m.group(2)}"
                break
            if line.startswith("===="):
                break
        folders = [r for r in map(rel, self.folders) if r]
        done = len(self.images)
        elapsed = time.time() - self.started
        eta = round(elapsed / done * (self.total - done)) if done and self.status == "running" else None
        return {"id": self.id, "status": self.status, "returncode": self.returncode, "progress": progress,
                "step": self.step, "steps": len(self.runs), "current": self.current, "failed": self.failed,
                "done": done, "total": self.total, "remaining": max(0, self.total - done),
                "elapsed": round(elapsed), "eta": eta,
                "log": self.lines[-40:], "images": [r for r in map(rel, self.images) if r],
                "folder": folders[-1] if folders else "", "folders": folders}


# --- サーバー -----------------------------------------------------------------------
class App:
    def __init__(self, root: Path = ROOT, config: str | None = None, python: str = sys.executable,
                 out_dir: Path | None = None):
        self.root = root
        self.config = config
        self.python = python
        self.out_root = out_dir or (root / "outputs")
        self.presets_path = root / "my_presets.yaml"
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def latest(self) -> Job | None:
        return max(self.jobs.values(), key=lambda j: j.started, default=None)

    def running(self) -> Job | None:
        return next((j for j in self.jobs.values() if j.status == "running"), None)

    def start(self, runs) -> Job:
        with self.lock:
            if self.running():
                raise UIError("いま生成中です。終わるか「止める」を押してから、もう一度押してください。")
            if runs and isinstance(runs[0], str):   # 引数 1 組だけ渡されたとき
                runs = [("", runs)]
            base = [self.python, "-m", "illustgen"] + (["--config", self.config] if self.config else [])
            job = Job([(label, base + args) for label, args in runs], self.root)
            self.jobs[job.id] = job
            return job

    def recent(self, cid: str, limit: int = 8) -> list[dict]:
        if not SAFE_NAME.match(cid or ""):
            return []
        base = self.out_root / cid
        if not base.is_dir():
            return []
        out = []
        for d in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)[:limit]:
            imgs = sorted(p for p in d.iterdir() if p.suffix.lower() in IMAGE_EXTS)
            out.append({"folder": d.relative_to(self.out_root).as_posix(),
                        "images": [p.relative_to(self.out_root).as_posix() for p in imgs]})
        return out

    def out_file(self, rel: str) -> Path | None:
        p = (self.out_root / unquote(rel)).resolve()
        try:
            p.relative_to(self.out_root.resolve())
        except ValueError:
            return None
        return p if p.is_file() and p.suffix.lower() in IMAGE_EXTS | {".txt"} else None


def make_handler(app: App, allowed_hosts: set[str] | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "illustgen-ui"

        def log_message(self, fmt, *a):  # 標準出力をうるさくしない
            pass

        def _host_ok(self) -> bool:
            if allowed_hosts is None:
                return True
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            return host in allowed_hosts

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _error(self, msg: str, code: int = 400):
            self._json({"error": msg}, code)

        def do_GET(self):
            if not self._host_ok():
                return self._error("このアドレスからは開けません。", 403)
            url = urlparse(self.path)
            path = url.path
            if path in ("/", "/index.html"):
                return self._send(200, (UI_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/api/meta":
                return self._json({"characters": list_characters(app.root), "styles": list_styles(app.root),
                                   "loras": list_loras(app.root.parent / "ComfyUI" / "models" / "loras")})
            if path == "/api/tags":
                return self._json({**load_tags(), "my_presets": load_my_presets(app.presets_path)})
            if path == "/api/yaml":
                try:
                    return self._json(read_yaml_text(app.root, parse_qs(url.query).get("char", [""])[0]))
                except UIError as e:
                    return self._error(str(e))
            if path == "/api/recent":
                cid = parse_qs(url.query).get("char", [""])[0]
                return self._json({"runs": app.recent(cid)})
            if path == "/api/job/current":   # 画面を開き直したとき・別の機器から開いたとき用
                job = app.latest()
                return self._json(job.info(app.out_root) if job else {})
            m = re.fullmatch(r"/api/job/([0-9a-f]+)", path)
            if m:
                job = app.jobs.get(m.group(1))
                return self._json(job.info(app.out_root)) if job else self._error("ジョブが見つかりません。", 404)
            if path.startswith("/out/"):
                f = app.out_file(path[len("/out/"):])
                if not f:
                    return self._error("ファイルが見つかりません。", 404)
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                if ctype.startswith("text/"):
                    ctype += "; charset=utf-8"
                return self._send(200, f.read_bytes(), ctype)
            return self._error("ページが見つかりません。", 404)

        def do_POST(self):
            if not self._host_ok():
                return self._error("このアドレスからは開けません。", 403)
            # 別のサイトからのなりすまし送信を防ぐため、JSON だけを受け付ける
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._error("JSON で送ってください。", 415)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                state = json.loads(self.rfile.read(min(n, 1_000_000)) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._error("送られた内容を読めません。")
            path = urlparse(self.path).path
            if path in ("/api/yaml", "/api/yaml/restore"):
                try:
                    with app.lock:
                        cid = str(state.get("character") or "")
                        if path == "/api/yaml":
                            out = save_yaml_text(app.root, cid, state.get("text"))
                        else:
                            out = restore_yaml(app.root, cid, str(state.get("backup") or ""))
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
                return self._json(out)
            if path in ("/api/presets", "/api/presets/delete"):
                try:
                    with app.lock:
                        if path == "/api/presets":
                            mine = save_my_preset(app.presets_path, state)
                        else:
                            mine = delete_my_preset(app.presets_path, str(state.get("ja") or ""))
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
                return self._json({"my_presets": mine})
            m = re.fullmatch(r"/api/job/([0-9a-f]+)/stop", path)
            if m:
                job = app.jobs.get(m.group(1))
                if job:
                    job.stop()
                return self._json({"ok": True})
            if path not in ("/api/command", "/api/generate"):
                return self._error("ページが見つかりません。", 404)
            try:
                runs = build_runs(state, app.root)
            except UIError as e:
                return self._error(str(e))
            except safety.SafetyError as e:
                return self._error(f"[安全チェック] {e}")
            commands = [command_text(a) for _, a in runs]
            if path == "/api/command":
                return self._json({"command": commands[0], "commands": commands, "runs": len(runs),
                                   "weighted": weighted_count(state)})
            try:
                job = app.start(runs)
            except UIError as e:
                return self._error(str(e), 409)
            return self._json({"id": job.id, "command": commands[0], "runs": len(runs)})

    return Handler


def output_root(config: str | None) -> Path:
    try:
        cfg = yaml.safe_load(Path(config).read_text(encoding="utf-8")) if config else {}
    except OSError:
        cfg = {}
    return ROOT / ((cfg or {}).get("output_dir") or "outputs")


def serve(host: str = "127.0.0.1", port: int = 8189, config: str | None = None) -> None:
    app = App(config=config, out_dir=output_root(config))
    allowed = None if host in ("0.0.0.0", "::") else {host.lower(), "localhost", "127.0.0.1", "::1"}
    httpd = ThreadingHTTPServer((host, port), make_handler(app, allowed))
    shown = "localhost" if host in ("127.0.0.1", "localhost") else host
    print(f"画面を開く: http://{shown}:{port}\n止めるときは Ctrl + C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        job = app.running()
        if job:
            job.stop()
        httpd.server_close()
