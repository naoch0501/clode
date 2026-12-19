"""Drama-3 デスクトップ版。

セリフを入力して「作成」を押すと、シードごとのテイクができる。ソフトの中で再生・保存できる。
生成そのものはスマホ用サーバー（windows/drama3/remote/app.py）が行い、このソフトはその画面。
［起動］でサーバーを起動するので、同時にスマホからも使える。

標準ライブラリ（tkinter）だけで動く。build.ps1 で Drama3.exe にする。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "Drama-3"
PORT = int(os.environ.get("DRAMA3_REMOTE_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
POLL_MS = 2000


# --- 場所 -------------------------------------------------------------------------
def app_dir() -> Path:
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


def find_drama3_dir() -> Path | None:
    """windows/drama3 フォルダ（remote/app.py があるところ）を探す。"""
    cands = []
    p = app_dir()
    for d in [p, *p.parents]:
        cands += [d, d / "drama3", d / "windows" / "drama3"]
    cands += [Path(r"C:\clode\windows\drama3")]
    for c in cands:
        if (c / "remote" / "app.py").exists():
            return c
    return None


SETTINGS = app_dir() / "drama3_settings.json"


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_settings(d: dict) -> None:
    try:
        SETTINGS.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


# --- サーバーとの通信 ------------------------------------------------------------------
class Api:
    def __init__(self, drama3: Path):
        self.drama3 = drama3
        self.remote = drama3 / "remote"
        self.data = Path(os.environ.get("DRAMA3_REMOTE_DATA") or (self.remote / "data"))
        self.token = ""

    def load_token(self) -> str:
        try:
            self.token = json.loads((self.data / "config.json").read_text(encoding="utf-8"))["token"]
        except Exception:
            self.token = ""
        return self.token

    def call(self, method: str, path: str, body=None, timeout=10, raw=False, data: bytes | None = None,
             headers_out: dict | None = None):
        if not self.token:
            self.load_token()
        if data is None and body is not None:
            data = json.dumps(body).encode("utf-8")
        ctype = "application/octet-stream" if body is None and data is not None else "application/json"
        req = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"x-token": self.token, "content-type": ctype})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                b = r.read()
                if headers_out is not None:
                    headers_out.update({k.lower(): v for k, v in r.headers.items()})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self.load_token()  # トークンが作り直された
            msg = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(msg).get("detail", msg)
                if isinstance(msg, list):  # 入力チェックのエラー
                    msg = "入力が正しくありません: " + ", ".join(str(m.get("loc", [""])[-1]) for m in msg)
            except Exception:
                pass
            raise RuntimeError(f"{msg}") from None
        return b if raw else json.loads(b.decode("utf-8"))


# --- 画面 ---------------------------------------------------------------------------
DENOISE_JA = {"なし": "off", "弱（声への影響が少ない）": "weak", "標準": "normal", "強（ノイズが多いとき）": "strong"}


def parse_time(s: str) -> float:
    """12.5 / 1:30.5 / 0:01:30 を秒にする。"""
    parts = s.strip().replace("：", ":").split(":")
    if not parts or len(parts) > 3:
        raise ValueError(s)
    sec = 0.0
    for p in parts:
        sec = sec * 60 + float(p)
    if sec < 0:
        raise ValueError(s)
    return sec


def fmt_time(sec: float) -> str:
    m, s_ = divmod(sec, 60)
    return f"{int(m)}:{s_:04.1f}" if m else f"{s_:.1f}"


STATUS_JA = {"queued": "待ち", "running": "生成中…", "failed": "失敗", "cancelled": "取り消し"}


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("1120x760")
        root.minsize(760, 520)
        self.settings = load_settings()

        d3 = find_drama3_dir()
        if d3 is None and self.settings.get("drama3_dir"):
            c = Path(self.settings["drama3_dir"])
            d3 = c if (c / "remote" / "app.py").exists() else None
        if d3 is None:
            messagebox.showinfo(APP_TITLE, "clode の windows\\drama3 フォルダを選んでください。")
            sel = filedialog.askdirectory(title="windows\\drama3 フォルダを選ぶ")
            if not sel or not (Path(sel) / "remote" / "app.py").exists():
                messagebox.showerror(APP_TITLE, "remote\\app.py が見つかりません。終了します。")
                root.destroy()
                sys.exit(1)
            d3 = Path(sel)
        self.settings["drama3_dir"] = str(d3)
        self.api = Api(d3)
        self.outputs = d3 / "outputs"
        self.tmp = Path(tempfile.gettempdir()) / "drama3_desktop"
        self.tmp.mkdir(exist_ok=True)

        self.launcher: subprocess.Popen | None = None
        self.server_up = False
        self.engine_state = ""
        self.project_id: int | None = self.settings.get("project_id")
        self.project_sig = None
        self.playing: int | None = None
        self.voices: list[str] = []

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.poll()

    # ---- UI 構築 ----
    def _build_ui(self):
        st = ttk.Style()
        try:
            st.theme_use("vista" if os.name == "nt" else "clam")
        except tk.TclError:
            pass
        st.configure("Big.TButton", font=("", 11, "bold"), padding=(14, 6))
        st.configure("Para.TLabel", font=("", 10, "bold"))

        # 上: サーバー
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="サーバー:").pack(side="left")
        self.status_var = tk.StringVar(value="確認中…")
        self.status_lbl = tk.Label(top, textvariable=self.status_var, font=("", 10, "bold"), fg="#666")
        self.status_lbl.pack(side="left", padx=(4, 12))
        self.btn_start = ttk.Button(top, text="▶ 起動", command=self.start_server)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(top, text="■ 停止", command=self.stop_server)
        self.btn_stop.pack(side="left", padx=4)
        ttk.Button(top, text="ブラウザで開く", command=self.open_browser).pack(side="right")
        ttk.Button(top, text="スマホ用 URL をコピー", command=self.copy_url).pack(side="right", padx=4)
        ttk.Separator(self.root).pack(fill="x")

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=6, pady=6)
        body = ttk.PanedWindow(self.nb, orient="horizontal")
        self.nb.add(body, text="  作成  ")
        self.nb.add(self._build_voice_tab(self.nb), text="  声を作る  ")

        # 左: 入力
        left = ttk.Frame(body, padding=10)
        body.add(left, weight=2)
        ttk.Label(left, text="しゃべらせたい内容（空行で段落を分けると、段落ごとに作ります）").pack(anchor="w")
        self.text = tk.Text(left, height=12, width=38, wrap="char", font=("Meiryo UI", 11), undo=True)
        self.text.pack(fill="both", expand=True, pady=(4, 8))
        self.text.insert("1.0", self.settings.get("text", ""))

        opts = ttk.Frame(left)
        opts.pack(fill="x")
        ttk.Label(opts, text="声").grid(row=0, column=0, sticky="w")
        self.voice_var = tk.StringVar(value=self.settings.get("voice", "none"))
        self.voice_cb = ttk.Combobox(opts, textvariable=self.voice_var, state="readonly", width=16)
        self.voice_cb.grid(row=0, column=1, sticky="w", padx=(4, 14))
        ttk.Label(opts, text="温度").grid(row=0, column=2, sticky="w")
        self.temp_var = tk.StringVar(value=self.settings.get("temperature", "0.8"))
        ttk.Combobox(opts, textvariable=self.temp_var, values=["0.7", "0.75", "0.8", "0.85", "0.9"],
                     width=6).grid(row=0, column=3, sticky="w", padx=(4, 0))
        ttk.Label(opts, text="シード数").grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.seeds_var = tk.StringVar(value=self.settings.get("seeds", "3"))
        ttk.Spinbox(opts, from_=1, to=10, textvariable=self.seeds_var, width=5).grid(
            row=1, column=1, sticky="w", padx=(4, 14), pady=(6, 0))
        ttk.Label(opts, text="最初のシード").grid(row=1, column=2, sticky="w", pady=(6, 0))
        self.seed0_var = tk.StringVar(value=self.settings.get("start_seed", "1"))
        ttk.Spinbox(opts, from_=0, to=99999, textvariable=self.seed0_var, width=7).grid(
            row=1, column=3, sticky="w", padx=(4, 0), pady=(6, 0))

        self.btn_make = ttk.Button(left, text="作成", style="Big.TButton", command=self.create)
        self.btn_make.pack(fill="x", pady=(12, 0))
        ttk.Label(left, text="例: [明るく]おはよう！[ささやき]今日もがんばろうね。", foreground="#777").pack(
            anchor="w", pady=(6, 0))

        # 右: 結果
        right = ttk.Frame(body, padding=10)
        body.add(right, weight=3)
        head = ttk.Frame(right)
        head.pack(fill="x")
        ttk.Label(head, text="結果").pack(side="left")
        self.proj_var = tk.StringVar()
        self.proj_cb = ttk.Combobox(head, textvariable=self.proj_var, state="readonly", width=30)
        self.proj_cb.pack(side="left", padx=8, fill="x", expand=True)
        self.proj_cb.bind("<<ComboboxSelected>>", self.on_pick_project)
        self.proj_cb.bind("<Button-1>", lambda e: self.refresh_projects())
        head2 = ttk.Frame(right)
        head2.pack(fill="x", pady=(4, 0))
        ttk.Button(head2, text="■ 再生停止", command=self.stop_sound).pack(side="left")
        self.cancel_btn = ttk.Button(head2, text="残りを取り消し", command=self.cancel_project)
        self.cancel_btn.pack(side="left", padx=4)
        ttk.Button(head2, text="保存先を開く", command=self.open_outputs).pack(side="right")

        wrap = ttk.Frame(right)
        wrap.pack(fill="both", expand=True, pady=(6, 0))
        self.canvas = tk.Canvas(wrap, highlightthickness=0)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.list = ttk.Frame(self.canvas)
        self.list_id = self.canvas.create_window((0, 0), window=self.list, anchor="nw")
        self.list.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.list_id, width=e.width))
        self.canvas.bind_all("<MouseWheel>", lambda e: self.canvas.yview_scroll(int(-e.delta / 120), "units"))
        self.canvas.bind_all("<Button-4>", lambda e: self.canvas.yview_scroll(-2, "units"))
        self.canvas.bind_all("<Button-5>", lambda e: self.canvas.yview_scroll(2, "units"))
        self.empty_lbl = ttk.Label(self.list, text="まだありません。左に入力して「作成」を押してください。",
                                   foreground="#777")
        self.empty_lbl.pack(anchor="w", pady=20)

    # ---- 声を作る タブ ----
    def _build_voice_tab(self, parent):
        f = ttk.Frame(parent, padding=14)
        self.vw_id = None
        self.vw_total = 0.0
        self.vw_clip_file = self.tmp / "voice_clip.wav"
        r = 0

        def step(text):
            nonlocal r
            ttk.Label(f, text=text, style="Para.TLabel").grid(row=r, column=0, columnspan=4, sticky="w", pady=(10, 4))
            r += 1

        ttk.Label(f, text="10〜30 秒くらいの、1 人だけが話していて BGM の無い録音から、声ファイルを作ります。\n"
                          "使ってよいのは、自分の声か、本人から許可をもらった声だけです。",
                  foreground="#555").grid(row=r, column=0, columnspan=4, sticky="w")
        r += 1

        step("① 録音ファイルを選ぶ（mp3 / wav / m4a など）")
        ttk.Button(f, text="ファイルを選ぶ…", command=self.vw_pick).grid(row=r, column=0, sticky="w")
        self.vw_file_var = tk.StringVar(value="まだ選んでいません")
        ttk.Label(f, textvariable=self.vw_file_var).grid(row=r, column=1, columnspan=3, sticky="w", padx=8)
        r += 1

        step("② 使う区間とノイズ除去を決めて、試聴する")
        rng = ttk.Frame(f)
        rng.grid(row=r, column=0, columnspan=4, sticky="w")
        ttk.Label(rng, text="開始").pack(side="left")
        self.vw_start = tk.StringVar(value="0")
        ttk.Entry(rng, textvariable=self.vw_start, width=8).pack(side="left", padx=(4, 2))
        ttk.Label(rng, text="秒 〜 終了").pack(side="left")
        self.vw_end = tk.StringVar(value="30")
        ttk.Entry(rng, textvariable=self.vw_end, width=8).pack(side="left", padx=(4, 2))
        ttk.Label(rng, text="秒（1:30.5 のような書き方も可）").pack(side="left")
        r += 1
        dn = ttk.Frame(f)
        dn.grid(row=r, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(dn, text="ノイズ除去").pack(side="left")
        self.vw_dn = tk.StringVar(value="なし")
        ttk.Combobox(dn, textvariable=self.vw_dn, values=list(DENOISE_JA), state="readonly", width=24).pack(
            side="left", padx=6)
        r += 1
        pl = ttk.Frame(f)
        pl.grid(row=r, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.vw_btn_clip = ttk.Button(pl, text="▶ この区間を試聴", command=self.vw_make_clip)
        self.vw_btn_clip.pack(side="left")
        ttk.Button(pl, text="■ 停止", command=lambda: self.stop_sound(refresh=False)).pack(side="left", padx=4)
        self.vw_clip_var = tk.StringVar()
        self.vw_clip_lbl = tk.Label(pl, textvariable=self.vw_clip_var)
        self.vw_clip_lbl.pack(side="left", padx=8)
        r += 1

        step("③ 文字起こし（自動で入れたあと、聞こえたとおりに一字一句直してください。品質に直結します）")
        self.vw_btn_asr = ttk.Button(f, text="自動で文字起こし", command=self.vw_transcribe)
        self.vw_btn_asr.grid(row=r, column=0, sticky="w")
        self.vw_asr_var = tk.StringVar()
        ttk.Label(f, textvariable=self.vw_asr_var, foreground="#777").grid(row=r, column=1, columnspan=3, sticky="w",
                                                                            padx=8)
        r += 1
        self.vw_text = tk.Text(f, height=5, wrap="char", font=("Meiryo UI", 11), undo=True)
        self.vw_text.grid(row=r, column=0, columnspan=4, sticky="nsew", pady=(6, 0))
        f.rowconfigure(r, weight=1)
        r += 1

        step("④ 名前を付けて作る")
        nm = ttk.Frame(f)
        nm.grid(row=r, column=0, columnspan=4, sticky="w")
        ttk.Label(nm, text="声の名前（半角英数字・_・-）").pack(side="left")
        self.vw_name = tk.StringVar()
        ttk.Entry(nm, textvariable=self.vw_name, width=20).pack(side="left", padx=6)
        r += 1
        self.vw_ok = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="自分の声、または本人から許可をもらった声です", variable=self.vw_ok).grid(
            row=r, column=0, columnspan=4, sticky="w", pady=(6, 0))
        r += 1
        self.vw_btn_make = ttk.Button(f, text="声を作る", style="Big.TButton", command=self.vw_make_voice)
        self.vw_btn_make.grid(row=r, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        r += 1
        self.vw_msg = tk.StringVar()
        ttk.Label(f, textvariable=self.vw_msg, foreground="#1e8449").grid(row=r, column=0, columnspan=4, sticky="w",
                                                                           pady=(6, 0))
        f.columnconfigure(3, weight=1)
        return f

    def vw_need_server(self) -> bool:
        if not self.server_up:
            messagebox.showinfo(APP_TITLE, "サーバーが動いていません。先に［▶ 起動］を押してください。")
            return False
        return True

    def vw_pick(self):
        if not self.vw_need_server():
            return
        path = filedialog.askopenfilename(title="録音ファイルを選ぶ", filetypes=[
            ("音声", "*.wav *.mp3 *.m4a *.aac *.flac *.ogg *.opus *.wma *.mp4"), ("すべて", "*.*")])
        if not path:
            return
        name = Path(path).name
        self.vw_file_var.set(f"{name} を読み込み中…")
        self.vw_id = None

        def go():
            data = Path(path).read_bytes()
            from urllib.parse import quote
            return self.api.call("POST", f"/api/voicework/upload?filename={quote(name)}", data=data, timeout=600)

        def done(res):
            self.vw_id, self.vw_total = res["id"], res["duration"]
            self.vw_file_var.set(f"{name}（{fmt_time(self.vw_total)}{'' if self.vw_total >= 60 else ' 秒'}）")
            self.vw_start.set("0")
            self.vw_end.set(fmt_time(min(self.vw_total, 30)))
            self.vw_clip_var.set("")
            self.vw_msg.set("")

        def err(e):
            self.vw_file_var.set("読み込めませんでした")
            messagebox.showerror(APP_TITLE, f"読み込めませんでした。\n{e}")
        self.bg(go, done, err)

    def vw_make_clip(self):
        if not self.vw_need_server():
            return
        if not self.vw_id:
            messagebox.showinfo(APP_TITLE, "先に ① で録音ファイルを選んでください。")
            return
        try:
            start, end = parse_time(self.vw_start.get()), parse_time(self.vw_end.get())
        except ValueError:
            messagebox.showerror(APP_TITLE, "開始・終了は 12.5 や 1:30.5 のように入力してください。")
            return
        if end <= start:
            messagebox.showerror(APP_TITLE, "終了は開始より後にしてください。")
            return
        self.vw_btn_clip.state(["disabled"])
        self.vw_clip_var.set("切り出し中…")
        self.vw_clip_lbl.configure(fg="#777")
        hdr = {}
        body = {"start": start, "end": end, "denoise": DENOISE_JA[self.vw_dn.get()]}

        def go():
            b = self.api.call("POST", f"/api/voicework/{self.vw_id}/clip", body, raw=True, timeout=180,
                              headers_out=hdr)
            self.vw_clip_file.write_bytes(b)
            return float(hdr.get("x-clip-seconds", "0"))

        def done(sec):
            self.vw_btn_clip.state(["!disabled"])
            if sec < 5:
                self.vw_clip_var.set(f"{sec:.1f} 秒 ⚠ 短すぎます（10〜30 秒がおすすめ）")
                self.vw_clip_lbl.configure(fg="#c0392b")
            elif sec > 30:
                self.vw_clip_var.set(f"{sec:.1f} 秒 ⚠ 長めです（10〜30 秒がおすすめ）")
                self.vw_clip_lbl.configure(fg="#b8860b")
            else:
                self.vw_clip_var.set(f"{sec:.1f} 秒")
                self.vw_clip_lbl.configure(fg="#1e8449")
            self.stop_sound(refresh=False)
            self.play_file(self.vw_clip_file)

        def err(e):
            self.vw_btn_clip.state(["!disabled"])
            self.vw_clip_var.set("")
            messagebox.showerror(APP_TITLE, str(e))
        self.bg(go, done, err)

    def vw_transcribe(self):
        if not self.vw_need_server():
            return
        if not self.vw_id:
            messagebox.showinfo(APP_TITLE, "先に ① で録音ファイルを選んでください。")
            return
        self.vw_btn_asr.state(["disabled"])
        self.vw_asr_var.set("文字起こし中…（初回は音声認識モデル 約 660MB のダウンロードで数分かかります）")

        def done(res):
            self.vw_btn_asr.state(["!disabled"])
            self.vw_asr_var.set("できました。聞き直して、違うところを直してください。")
            self.vw_text.delete("1.0", "end")
            self.vw_text.insert("1.0", res["text"])

        def err(e):
            self.vw_btn_asr.state(["!disabled"])
            self.vw_asr_var.set("")
            messagebox.showerror(APP_TITLE, str(e))
        self.bg(lambda: self.api.call("POST", f"/api/voicework/{self.vw_id}/transcribe", {}, timeout=1000),
                done, err)

    def vw_make_voice(self, overwrite=False):
        if not self.vw_need_server():
            return
        name = self.vw_name.get().strip()
        text = self.vw_text.get("1.0", "end").strip()
        if not self.vw_id:
            messagebox.showinfo(APP_TITLE, "先に ① で録音ファイルを選んでください。")
            return
        if not text:
            messagebox.showinfo(APP_TITLE, "③ の文字起こしを入れてください。")
            return
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name):
            messagebox.showinfo(APP_TITLE, "声の名前は半角の英数字・_・- で付けてください（例: myvoice_e）。")
            return
        if not self.vw_ok.get():
            messagebox.showinfo(APP_TITLE, "自分の声、または本人から許可をもらった声のときだけ作れます。\n"
                                           "そうであれば、チェックを入れてください。")
            return
        self.vw_btn_make.state(["disabled"])
        self.vw_msg.set("声ファイルを作成中…")

        def go():
            return self.api.call("POST", f"/api/voicework/{self.vw_id}/make",
                                 {"name": name, "transcript": text, "overwrite": overwrite}, timeout=1000)

        def done(res):
            self.vw_btn_make.state(["!disabled"])
            self.vw_msg.set(f"「{name}」を作りました。")
            if messagebox.askyesno(APP_TITLE, f"「{name}」を作りました。\n\n作成タブで使うには、声の再読み込みが必要です。"
                                              "今すぐ再読み込みしますか？\n（数分かかります。生成中のテイクは待ちに戻り、あとで続きます）"):
                self.bg(lambda: self.api.call("POST", "/api/engine/restart", {}),
                        lambda r: self.vw_msg.set(f"「{name}」を作りました。再読み込み中です（上の表示が「準備OK」になれば使えます）。"))

        def err(e):
            self.vw_btn_make.state(["!disabled"])
            self.vw_msg.set("")
            if "もうあります" in str(e):
                if messagebox.askyesno(APP_TITLE, f"「{name}」という声はもうあります。上書きしますか？"):
                    self.vw_make_voice(overwrite=True)
                return
            messagebox.showerror(APP_TITLE, f"作れませんでした。\n{e}")
        self.bg(go, done, err)

    # ---- 背景処理（通信は別スレッド、画面の更新は after で） ----
    def bg(self, fn, done=None, err=None):
        def run():
            try:
                r = fn()
            except Exception as e:
                if err:
                    self.root.after(0, err, e)
                else:
                    self.root.after(0, lambda: messagebox.showerror(APP_TITLE, str(e)))
                return
            if done:
                self.root.after(0, done, r)
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        def fetch():
            s = self.api.call("GET", "/api/status", timeout=3)
            p = self.api.call("GET", f"/api/projects/{self.project_id}", timeout=5) if self.project_id else None
            return s, p
        self.bg(fetch, self.on_poll, self.on_poll_error)
        self.root.after(POLL_MS, self.poll)

    def on_poll_error(self, e):
        self.server_up = False
        launching = self.launcher is not None and self.launcher.poll() is None
        if launching:
            self.set_status("起動中…（初回は数分かかります）", "#b8860b")
        elif self.launcher is not None and self.launcher.returncode not in (None, 0):
            self.set_status("起動に失敗しました", "#c0392b")
        elif isinstance(e, RuntimeError) and "トークン" in str(e):
            self.set_status("トークンが合いません（再読み込み中）", "#c0392b")
        else:
            self.set_status("停止中", "#666")
        self.btn_start.state(["disabled"] if launching else ["!disabled"])

    def on_poll(self, r):
        s, p = r
        self.server_up = True
        eng = s["engine"]
        self.engine_state = eng["state"]
        q = f" ・ 残り {s['queue']} 本" if s["queue"] else ""
        if eng["state"] == "ready":
            self.set_status(f"準備OK{q}", "#1e8449")
        elif eng["state"] == "starting":
            self.set_status(f"{eng['message'] or 'モデルを読み込み中…'}{q}", "#b8860b")
        else:
            self.set_status(f"エラー: {eng['message']}"[:120], "#c0392b")
        self.btn_start.state(["disabled"])
        if s["voices"] != self.voices:
            self.voices = s["voices"]
            self.voice_cb["values"] = self.voices
            if self.voice_var.get() not in self.voices:
                self.voice_var.set(self.voices[-1] if len(self.voices) > 1 else "none")
        if p is not None:
            self.render_project(p)
        elif not self.proj_cb["values"]:
            self.refresh_projects()

    def set_status(self, text, color):
        self.status_var.set(text)
        self.status_lbl.configure(fg=color)

    # ---- サーバーの起動・停止 ----
    def run_ps(self, script: str, log: Path | None = None) -> subprocess.Popen:
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.api.remote / script)]
        out = open(log, "w", encoding="utf-8", errors="replace") if log else subprocess.DEVNULL
        env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        return subprocess.Popen(args, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                creationflags=NO_WINDOW, cwd=str(self.api.remote), env=env)

    def launcher_log(self) -> Path:
        self.api.data.mkdir(parents=True, exist_ok=True)
        return self.api.data / "launcher.log"

    def start_server(self):
        if self.server_up:
            return
        if os.name != "nt":
            messagebox.showinfo(APP_TITLE, "起動ボタンは Windows 専用です。")
            return
        self.launcher = self.run_ps("start.ps1", self.launcher_log())
        self.btn_start.state(["disabled"])
        self.set_status("起動中…（初回は数分かかります）", "#b8860b")
        self.root.after(5000, self.watch_launcher)

    def watch_launcher(self):
        if self.launcher is None:
            return
        if self.launcher.poll() is None:
            self.root.after(3000, self.watch_launcher)
            return
        if not self.server_up and self.launcher.returncode != 0:
            messagebox.showerror(APP_TITLE, "サーバーの起動に失敗しました。\n\n" + self.log_tail())

    def log_tail(self, n=15) -> str:
        try:
            lines = self.launcher_log().read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except Exception:
            return "(ログがありません)"

    def stop_server(self, quiet=False):
        if os.name != "nt":
            return
        p = self.run_ps("stop.ps1")
        try:
            p.wait(timeout=20)
        except Exception:
            pass
        if self.launcher is not None and self.launcher.poll() is None:
            self.launcher.kill()
        self.launcher = None
        self.set_status("停止中", "#666")
        if not quiet:
            self.btn_start.state(["!disabled"])

    def phone_url(self) -> str:
        tok = self.api.load_token()
        try:
            text = self.launcher_log().read_text(encoding="utf-8", errors="replace")
            urls = re.findall(r"http://[0-9A-Za-z.\-]+:\d+/\?token=\S+", text)
            urls.sort(key=lambda u: 0 if "//100." in u else 1)
            if urls:
                return urls[0]
        except Exception:
            pass
        return f"{BASE}/?token={tok}"

    def copy_url(self):
        if not self.api.load_token():
            messagebox.showinfo(APP_TITLE, "先に［起動］を押してください。")
            return
        url = self.phone_url()
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        messagebox.showinfo(APP_TITLE, "スマホ用の URL をコピーしました。自分宛てのメモなどに貼ってスマホで開いてください。\n"
                                       "（URL のトークンは人に見せないでください）")

    def open_browser(self):
        if not self.api.load_token():
            messagebox.showinfo(APP_TITLE, "先に［起動］を押してください。")
            return
        webbrowser.open(f"{BASE}/?token={self.api.token}")

    # ---- 作成 ----
    def create(self):
        text = self.text.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo(APP_TITLE, "しゃべらせたい内容を入力してください。")
            return
        if not self.server_up:
            messagebox.showinfo(APP_TITLE, "サーバーが動いていません。先に［▶ 起動］を押してください。")
            return
        try:
            temp = float(self.temp_var.get())
            seeds = max(1, min(10, int(self.seeds_var.get())))
            seed0 = max(0, int(self.seed0_var.get()))
        except ValueError:
            messagebox.showerror(APP_TITLE, "温度・シード数・最初のシードは数字で入力してください。")
            return
        self.remember()
        voice = self.voice_var.get() or "none"

        def go():
            paras = self.api.call("POST", "/api/split", {"text": text})["paragraphs"]
            return self.api.call("POST", "/api/projects", {
                "title": text.splitlines()[0][:30], "voice": voice, "temperature": temp, "start_seed": seed0,
                "paragraphs": [{"text": t, "seeds": seeds} for t in paras]})

        self.btn_make.state(["disabled"])

        def done(r):
            self.btn_make.state(["!disabled"])
            self.open_project(r["id"])
            self.refresh_projects()

        def err(e):
            self.btn_make.state(["!disabled"])
            messagebox.showerror(APP_TITLE, f"作成できませんでした。\n{e}")
        self.bg(go, done, err)

    def remember(self):
        self.settings.update(text=self.text.get("1.0", "end").rstrip("\n"), voice=self.voice_var.get(),
                             temperature=self.temp_var.get(), seeds=self.seeds_var.get(),
                             start_seed=self.seed0_var.get(), project_id=self.project_id)
        save_settings(self.settings)

    # ---- 結果一覧 ----
    def refresh_projects(self):
        if not self.server_up:
            return

        def done(rows):
            self.projects = rows
            vals = [f"#{r['id']} {r['title']}（{r['finished']}/{r['total']}）" for r in rows]
            self.proj_cb["values"] = vals
            for v, r in zip(vals, rows):
                if r["id"] == self.project_id:
                    self.proj_var.set(v)
        self.bg(lambda: self.api.call("GET", "/api/projects"), done, lambda e: None)

    def on_pick_project(self, _e=None):
        i = self.proj_cb.current()
        if i >= 0:
            self.open_project(self.projects[i]["id"])

    def open_project(self, pid: int):
        self.project_id = pid
        self.project_sig = None
        self.remember()
        self.bg(lambda: self.api.call("GET", f"/api/projects/{pid}"), self.render_project)

    def render_project(self, p: dict):
        if p["id"] != self.project_id:
            return
        sig = json.dumps(p["paragraphs"], sort_keys=True) + str(self.playing)
        if sig == self.project_sig:
            return
        self.project_sig = sig
        for w in self.list.winfo_children():
            w.destroy()
        busy = False
        for g in p["paragraphs"]:
            box = ttk.Frame(self.list, padding=(0, 8, 0, 4))
            box.pack(fill="x")
            hdr = ttk.Frame(box)
            hdr.pack(fill="x")
            ttk.Label(hdr, text=f"段落 {g['idx'] + 1}", style="Para.TLabel").pack(side="left")
            ttk.Button(hdr, text="＋ もう 3 本", command=lambda gid=g["id"]: self.more(gid)).pack(side="right")
            msg = ttk.Label(box, text=g["text"], foreground="#555", wraplength=460, justify="left")
            msg.pack(anchor="w", fill="x", pady=(2, 4))
            for t in g["takes"]:
                busy |= t["status"] in ("queued", "running")
                self.take_row(box, p, g, t)
            ttk.Separator(self.list).pack(fill="x", pady=(4, 0))
        self.cancel_btn.state(["!disabled"] if busy else ["disabled"])

    def take_row(self, parent, p, g, t):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=1)
        selected = g["selected"] == t["id"]
        if t["status"] == "done":
            playing = self.playing == t["id"]
            ttk.Button(row, text="■ 停止" if playing else "▶ 再生", width=7,
                       command=(self.stop_sound if playing else lambda tid=t["id"]: self.play(tid))).pack(side="left")
            ttk.Button(row, text="保存…", width=6,
                       command=lambda: self.save(p, g, t)).pack(side="left", padx=3)
            ttk.Button(row, text="★" if selected else "☆", width=3,
                       command=lambda tid=t["id"]: self.select(tid)).pack(side="left")
        elif t["status"] in ("failed", "cancelled"):
            ttk.Button(row, text="再試行", width=7,
                       command=lambda tid=t["id"]: self.post(f"/api/takes/{tid}/retry")).pack(side="left")
        else:
            ttk.Label(row, text="", width=20).pack(side="left")
        label = f"シード {t['seed']} ・ 温度 {t['temperature']:g}"
        if t["voice"] != p["voice"]:
            label += f" ・ {t['voice']}"
        if t["status"] == "done":
            label += f" ・ {t['duration']:.1f} 秒" if t["duration"] else ""
        else:
            label += f" ・ {STATUS_JA.get(t['status'], t['status'])}"
        ttk.Label(row, text=label).pack(side="left", padx=(8, 0))
        if t["status"] == "done" and t["suspect"]:
            ttk.Label(row, text=f"⚠ {t['suspect']}", foreground="#c0392b").pack(side="left", padx=6)
        if t["status"] == "failed" and t["error"]:
            err = ttk.Label(row, text="⚠ " + t["error"][:60], foreground="#c0392b", cursor="hand2")
            err.pack(side="left", padx=6)
            err.bind("<Button-1>", lambda e, m=t["error"]: messagebox.showinfo(APP_TITLE, m))

    def post(self, path, body=None):
        self.bg(lambda: self.api.call("POST", path, body or {}), lambda r: self.force_refresh())

    def force_refresh(self):
        if self.project_id:
            self.project_sig = None
            self.bg(lambda: self.api.call("GET", f"/api/projects/{self.project_id}"), self.render_project)

    def more(self, gid):
        try:
            temp = float(self.temp_var.get())
        except ValueError:
            temp = None
        self.post(f"/api/paragraphs/{gid}/more", {"count": 3, "temperature": temp, "voice": self.voice_var.get()})

    def select(self, tid):
        self.post(f"/api/takes/{tid}/select")

    def cancel_project(self):
        if self.project_id:
            self.post(f"/api/projects/{self.project_id}/cancel")

    # ---- 再生・保存 ----
    def fetch_audio(self, tid) -> bytes:
        return self.api.call("GET", f"/api/takes/{tid}/audio", raw=True, timeout=30)

    def play(self, tid):
        def go():
            f = self.tmp / f"take_{tid}.wav"
            if not f.exists():
                f.write_bytes(self.fetch_audio(tid))
            return f

        def done(f):
            self.stop_sound(refresh=False)
            self.play_file(f, lambda: self._ended(tid))
            self.playing = tid
            self.force_refresh()
        self.bg(go, done)

    def play_file(self, f: Path, on_end=None):
        if os.name == "nt":
            import winsound
            winsound.PlaySound(None, 0)
            winsound.PlaySound(str(f), winsound.SND_FILENAME | winsound.SND_ASYNC)
            if on_end:
                self.root.after(int(self.wav_seconds(f) * 1000) + 300, on_end)

    def _ended(self, tid):
        if self.playing == tid:
            self.playing = None
            self.force_refresh()

    @staticmethod
    def wav_seconds(f: Path) -> float:
        import wave
        try:
            with wave.open(str(f)) as w:
                return w.getnframes() / float(w.getframerate())
        except Exception:
            return 5.0

    def stop_sound(self, refresh=True):
        if os.name == "nt":
            import winsound
            winsound.PlaySound(None, 0)
        if self.playing is not None:
            self.playing = None
            if refresh:
                self.force_refresh()

    def open_outputs(self):
        self.outputs.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(self.outputs))

    def save(self, p, g, t):
        self.outputs.mkdir(parents=True, exist_ok=True)
        name = f"p{p['id']}_段落{g['idx'] + 1}_s{t['seed']}_t{t['temperature']:g}.wav"
        dest = filedialog.asksaveasfilename(title="名前を付けて保存", initialdir=str(self.outputs),
                                            initialfile=name, defaultextension=".wav",
                                            filetypes=[("WAV", "*.wav")])
        if not dest:
            return
        self.bg(lambda: Path(dest).write_bytes(self.fetch_audio(t["id"])),
                lambda r: self.set_status(f"保存しました: {Path(dest).name}", "#1e8449"))

    # ---- 終了 ----
    def on_close(self):
        self.remember()
        self.stop_sound(refresh=False)
        if self.server_up and os.name == "nt":
            ans = messagebox.askyesnocancel(
                APP_TITLE, "サーバーも止めますか？\n\n「はい」: 止める（メモリを空ける）\n"
                           "「いいえ」: 動かしたままにする（スマホから使い続ける）")
            if ans is None:
                return
            if ans:
                self.stop_server(quiet=True)
        self.root.destroy()


def main():
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # 高 DPI でぼやけないように
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
