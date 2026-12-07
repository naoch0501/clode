"""録音から「環境音の入っていない区間」だけを切り出し、参照音声 / 学習素材を作る。

モード:
  drama (既定)  Aratako/Drama-3-Japanese などのゼロショット TTS 用。
                10〜15 秒にまとめたクリップ + 書き起こし (.lab) を refs/<name>/ に保存し、
                品質の高い上位 3 本を refs/<name>/best/ にコピーする。
  sbv2          Style-Bert-VITS2 の学習素材用。2〜12 秒のクリップを inputs/<name>/ に保存する
                （書き起こしは従来どおり train.sh prepare が行う）。

使い方:
  source scripts/env.sh
  python scripts/make_refs.py sources/myvoice -n myvoice
  python scripts/make_refs.py rec1.m4a rec2.wav -n myvoice --mode sbv2
  python scripts/make_refs.py sources/myvoice -n myvoice --dry-run    # 判定結果だけ表示

雑音の判定:
  1. DNSMOS P.835 (Microsoft, CC BY 4.0) の BAK（背景雑音の少なさ, 1〜5）と OVRL（総合品質）
  2. 発話の合間に、周囲の無音レベルより大きな物音が続いていないか（silero-VAD の音声確率と音量）
  両方を通ったクリップだけを採用し、それ以外は保存しない。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

REPO_ROOT = Path(__file__).resolve().parent.parent
SR = 44100  # 保存するサンプリングレート
VSR = 16000  # VAD / DNSMOS / Whisper 用
FRAME = 512  # silero-VAD の 1 フレーム (16kHz で 32ms)
AUDIO_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".mp4"}

DNSMOS_URL = "https://github.com/microsoft/DNS-Challenge/raw/master/DNSMOS/DNSMOS/sig_bak_ovr.onnx"
DNSMOS_PATH = REPO_ROOT / "models" / "dnsmos" / "sig_bak_ovr.onnx"
DNSMOS_INPUT_SEC = 9.01

MODE_DEFAULTS = {
    # min_sec, max_sec, 発話の切れ目とみなす無音(ms), 前後の余白(ms), 出力先
    "drama": dict(min_sec=10.0, max_sec=15.0, min_silence_ms=300, pad_ms=150, out="refs"),
    "sbv2": dict(min_sec=2.0, max_sec=12.0, min_silence_ms=700, pad_ms=200, out="inputs"),
}


# ---------------------------------------------------------------------------
# 音声の読み込み
# ---------------------------------------------------------------------------
def load_audio(path: Path) -> np.ndarray:
    """ffmpeg で任意形式を 44.1kHz モノラル float32 に変換して読み込む。"""
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    try:
        out = subprocess.run(cmd, check=True, capture_output=True).stdout
    except FileNotFoundError:
        sys.exit("ffmpeg が見つかりません。sudo apt-get install -y ffmpeg を実行してください。")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.stderr.decode(errors="replace").strip()) from e
    return np.frombuffer(out, dtype=np.float32).copy()


def to_16k(x: np.ndarray) -> np.ndarray:
    return resample_poly(x, 160, 441).astype(np.float32)


def collect_inputs(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files += sorted(f for f in p.rglob("*") if f.suffix.lower() in AUDIO_EXTS)
        elif p.is_file():
            files.append(p)
        else:
            print(f"警告: 見つかりません: {p}", file=sys.stderr)
    return files


# ---------------------------------------------------------------------------
# VAD (silero) — Style-Bert-VITS2 の slice.py と同じモデル
# ---------------------------------------------------------------------------
class Vad:
    def __init__(self) -> None:
        import torch

        self.torch = torch
        local = os.environ.get("SILERO_VAD_DIR")  # オフライン用: clone 済みのフォルダを指定できる
        if local:
            self.model, utils = torch.hub.load(local, "silero_vad", source="local", onnx=True)
        else:
            self.model, utils = torch.hub.load(
                repo_or_dir="litagin02/silero-vad", model="silero_vad", onnx=True, trust_repo=True
            )
        self.get_speech_timestamps = utils[0]

    def probs(self, wav16: np.ndarray) -> np.ndarray:
        """32ms ごとの音声確率。"""
        self.model.reset_states()
        n = int(np.ceil(len(wav16) / FRAME))
        padded = np.zeros(n * FRAME, dtype=np.float32)
        padded[: len(wav16)] = wav16
        out = np.empty(n, dtype=np.float32)
        for i in range(n):
            chunk = self.torch.from_numpy(padded[i * FRAME : (i + 1) * FRAME])
            out[i] = float(self.model(chunk, VSR).item())
        return out

    def utterances(self, wav16: np.ndarray, min_silence_ms: int, min_speech_ms: int, max_sec: float):
        ts = self.get_speech_timestamps(
            self.torch.from_numpy(wav16),
            self.model,
            sampling_rate=VSR,
            min_silence_duration_ms=min_silence_ms,
            min_speech_duration_ms=min_speech_ms,
            max_speech_duration_s=max_sec,
        )
        return [(t["start"], t["end"]) for t in ts]  # 16kHz のサンプル位置


def group_utterances(utts, min_sec: float, max_sec: float, max_gap_sec: float):
    """連続する発話を、間の無音ごとつないで min_sec〜max_sec にまとめる（16kHz サンプル位置）。

    長くなりすぎるときは先頭の発話から順に外していく（スライド）ので、素材をなるべく無駄にしない。
    """
    lo, hi, gap = int(min_sec * VSR), int(max_sec * VSR), int(max_gap_sec * VSR)
    groups, cur = [], []
    for s, e in utts:
        if e - s > hi:  # 1 発話だけで長すぎる
            cur = []
            continue
        if cur and s - cur[-1][1] > gap:  # 間が空きすぎ → 仕切り直し
            cur = []
        cur.append((s, e))
        while e - cur[0][0] > hi:
            cur.pop(0)
        if e - cur[0][0] >= lo:
            groups.append((cur[0][0], e))
            cur = []
    return groups


# ---------------------------------------------------------------------------
# 雑音判定
# ---------------------------------------------------------------------------
class Dnsmos:
    """DNSMOS P.835 (sig_bak_ovr.onnx)。microsoft/DNS-Challenge の dnsmos_local.py と同じ計算。"""

    def __init__(self) -> None:
        import onnxruntime as ort

        if not DNSMOS_PATH.exists():
            DNSMOS_PATH.parent.mkdir(parents=True, exist_ok=True)
            print(f"DNSMOS モデルをダウンロード: {DNSMOS_URL}")
            tmp = DNSMOS_PATH.with_suffix(".part")
            urllib.request.urlretrieve(DNSMOS_URL, tmp)
            tmp.rename(DNSMOS_PATH)
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(DNSMOS_PATH), sess_options=opts, providers=["CPUExecutionProvider"])
        self.p_sig = np.poly1d([-0.08397278, 1.22083953, 0.0052439])
        self.p_bak = np.poly1d([-0.13166888, 1.60915514, -0.39604546])
        self.p_ovr = np.poly1d([-0.06766283, 1.11546468, 0.04602535])

    def __call__(self, wav16: np.ndarray) -> tuple[float, float, float]:
        audio = wav16.astype(np.float32)
        need = int(DNSMOS_INPUT_SEC * VSR)
        while len(audio) < need:
            audio = np.append(audio, audio)
        hops = int(np.floor(len(audio) / VSR) - DNSMOS_INPUT_SEC) + 1
        sig, bak, ovr = [], [], []
        for i in range(hops):
            seg = audio[int(i * VSR) : int((i + DNSMOS_INPUT_SEC) * VSR)]
            if len(seg) < need:
                continue
            s, b, o = self.sess.run(None, {"input_1": seg[np.newaxis, :]})[0][0]
            sig.append(self.p_sig(s))
            bak.append(self.p_bak(b))
            ovr.append(self.p_ovr(o))
        return float(np.mean(sig)), float(np.mean(bak)), float(np.mean(ovr))


def runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """True が連続する区間 [start, end) の一覧。"""
    edges = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
    return list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))


def frame_db(wav16: np.ndarray, n_frames: int) -> np.ndarray:
    padded = np.zeros(n_frames * FRAME, dtype=np.float32)
    padded[: len(wav16)] = wav16[: n_frames * FRAME]
    rms = np.sqrt(np.mean(padded.reshape(n_frames, FRAME) ** 2, axis=1))
    return 20 * np.log10(rms + 1e-10)


# ---------------------------------------------------------------------------
# 文字起こし
# ---------------------------------------------------------------------------
class Transcriber:
    def __init__(self, model: str) -> None:
        import torch
        from transformers import pipeline

        cuda = torch.cuda.is_available()
        repo = model if "/" in model else f"openai/whisper-{model}"
        print(f"Whisper ({repo}) を読み込み中 / デバイス: {'GPU' if cuda else 'CPU'}")
        self.pipe = pipeline(
            "automatic-speech-recognition",
            model=repo,
            torch_dtype=torch.float16 if cuda else torch.float32,
            device=0 if cuda else -1,
        )

    def __call__(self, wav16: np.ndarray) -> str:
        out = self.pipe(
            {"raw": wav16, "sampling_rate": VSR},
            generate_kwargs={"language": "ja", "task": "transcribe"},
        )
        return out["text"].strip()


# ---------------------------------------------------------------------------
@dataclass
class Clip:
    src: Path
    start: int  # 44.1kHz サンプル位置
    end: int
    bak: float = 0.0
    ovrl: float = 0.0
    event_db: float = 0.0  # 発話の合間の最大の物音（無音レベルからの dB）
    verdict: str = ""
    text: str = ""

    @property
    def seconds(self) -> float:
        return (self.end - self.start) / SR

    @property
    def name(self) -> str:
        return f"{self.src.stem}_{int(self.start / SR * 1000):07d}"


def analyze(path: Path, args, vad: Vad, dnsmos: Dnsmos) -> tuple[np.ndarray, list[Clip]]:
    wav = load_audio(path)
    wav16 = to_16k(wav)
    probs = vad.probs(wav16)
    db = frame_db(wav16, len(probs))

    # ファイル全体の「静かなときの音量」。デジタル無音で極端に低くならないよう -70dB で下限
    quiet = db[probs < 0.2]
    floor = max(float(np.percentile(quiet, 10)) if len(quiet) else float(db.min()), -70.0)

    # 声の前後（減衰部分）は物音扱いしないよう、音声フレームの周囲 ~100ms を除外
    # VAD は短い物音（ドア・食器・咳払いなど）も「声っぽい」と判定することがあるので、
    # 250ms 未満で前後が空いている短い島は「声」ではなく物音として扱う
    speech = probs >= 0.5
    short_island = np.zeros_like(speech)
    rs = runs(speech)
    for i, (a, b) in enumerate(rs):
        gap_before = a - rs[i - 1][1] if i > 0 else a
        gap_after = rs[i + 1][0] - b if i + 1 < len(rs) else len(speech) - b
        # 8 フレーム = 256ms 未満で、前後とも 10 フレーム (320ms) 以上空いている島
        if b - a < 8 and gap_before >= 10 and gap_after >= 10:
            short_island[a:b] = True
    real_speech = speech & ~short_island
    near = np.convolve(real_speech.astype(int), np.ones(7, dtype=int), mode="same") > 0
    gap_frames = ~near & ((probs < 0.2) | short_island)

    utts = vad.utterances(
        wav16,
        min_silence_ms=args.min_silence_ms,
        min_speech_ms=250 if args.mode == "drama" else int(args.min_sec * 1000),
        max_sec=args.max_sec,
    )
    if args.mode == "drama":
        pad_sec = 2 * args.pad_ms / 1000  # 前後の余白を含めた長さで min/max を満たすようにする
        spans = group_utterances(utts, args.min_sec - pad_sec, args.max_sec - pad_sec, args.max_gap)
    else:
        spans = [(s, e) for s, e in utts if args.min_sec * VSR <= e - s <= args.max_sec * VSR]

    pad16 = int(args.pad_ms / 1000 * VSR)
    min_event_frames = max(1, round(0.1 * VSR / FRAME))  # 合計 ~100ms 以上の物音で除外
    clips = []
    for s, e in spans:
        s, e = max(0, s - pad16), min(len(wav16), e + pad16)
        clip = Clip(path, int(s * SR / VSR), min(len(wav), int(e * SR / VSR)))
        _, clip.bak, clip.ovrl = dnsmos(wav16[s:e])

        f0, f1 = s // FRAME, int(np.ceil(e / FRAME))
        loud = gap_frames[f0:f1] & (db[f0:f1] > floor + args.event_db)
        rel = db[f0:f1][gap_frames[f0:f1]] - floor
        clip.event_db = float(rel.max()) if len(rel) else 0.0

        if clip.bak < args.bak:
            clip.verdict = "除外: 背景雑音"
        elif clip.ovrl < args.ovrl:
            clip.verdict = "除外: 音質"
        elif int(loud.sum()) >= min_event_frames:
            clip.verdict = "除外: 物音"
        else:
            clip.verdict = "採用"
        clips.append(clip)
    return wav, clips


def write_list(out_dir: Path, entries: dict[str, Clip | list[str]]) -> None:
    lines = []
    for name in sorted(entries):
        c = entries[name]
        if isinstance(c, Clip):
            lines.append(f"{name}.wav|{c.bak:.2f}|{c.ovrl:.2f}|{c.seconds:.1f}|{c.text}")
        else:
            lines.append("|".join(c))
    (out_dir / "refs.list").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="*", type=Path, help="音声ファイルまたはフォルダ（省略時 sources/<name>/）")
    ap.add_argument("-n", "--name", default="myvoice", help="話者名（出力フォルダ名）")
    ap.add_argument("--mode", choices=MODE_DEFAULTS, default="drama")
    ap.add_argument("--out", type=Path, help="出力先（既定 drama: refs/<name>, sbv2: inputs/<name>）")
    ap.add_argument("--min-sec", type=float)
    ap.add_argument("--max-sec", type=float)
    ap.add_argument("--max-gap", type=float, default=1.5, help="drama: 1 クリップ内で許す発話の間 (秒)")
    ap.add_argument("--bak", type=float, default=3.8, help="背景雑音スコアの下限 (1〜5, 大きいほど厳しい)")
    ap.add_argument("--ovrl", type=float, default=3.0, help="総合品質スコアの下限 (1〜5)")
    ap.add_argument("--event-db", type=float, default=15.0, help="発話の合間で物音とみなす音量 (無音レベル +dB)")
    ap.add_argument("--whisper-model", default="large-v3", help="drama の書き起こしに使う Whisper")
    ap.add_argument("--best", type=int, default=3, help="drama: best/ にコピーする本数")
    ap.add_argument("--dry-run", action="store_true", help="保存・書き起こしせず判定結果だけ表示")
    args = ap.parse_args()

    d = MODE_DEFAULTS[args.mode]
    args.min_sec = args.min_sec or d["min_sec"]
    args.max_sec = args.max_sec or d["max_sec"]
    args.min_silence_ms, args.pad_ms = d["min_silence_ms"], d["pad_ms"]
    out_dir = args.out or REPO_ROOT / d["out"] / args.name
    files = collect_inputs(args.inputs or [REPO_ROOT / "sources" / args.name])
    if not files:
        sys.exit(f"音声ファイルがありません。{REPO_ROOT / 'sources' / args.name} に置くか、パスを指定してください。")

    print(f"モード: {args.mode} ({args.min_sec:g}〜{args.max_sec:g} 秒) / 判定: BAK>={args.bak} OVRL>={args.ovrl} "
          f"物音<+{args.event_db:g}dB / 出力: {out_dir}{'（dry-run: 保存しません）' if args.dry_run else ''}")
    vad, dnsmos = Vad(), Dnsmos()
    transcriber = None

    total_kept, total_sec = 0, 0.0
    new_clips: list[Clip] = []
    for path in files:
        try:
            wav, clips = analyze(path, args, vad, dnsmos)
        except RuntimeError as e:
            print(f"\n{path.name}: 読み込めませんでした ({e})")
            continue
        kept = [c for c in clips if c.verdict == "採用"]
        reasons: dict[str, int] = {}
        for c in clips:
            if c.verdict != "採用":
                reasons[c.verdict[4:]] = reasons.get(c.verdict[4:], 0) + 1
        why = "、".join(f"{k} {v}" for k, v in reasons.items()) or "なし"
        print(f"\n{path.name}: 候補 {len(clips)} / 採用 {len(kept)} ({sum(c.seconds for c in kept):.0f} 秒) / 除外 {len(clips) - len(kept)}（{why}）")
        if args.dry_run:
            for c in clips:
                print(f"  {c.start / SR:7.1f}s〜{c.end / SR:7.1f}s ({c.seconds:4.1f}s)  "
                      f"BAK {c.bak:.2f}  OVRL {c.ovrl:.2f}  物音 +{c.event_db:4.1f}dB  {c.verdict}")
            continue

        out_dir.mkdir(parents=True, exist_ok=True)
        for c in kept:
            wav_path = out_dir / f"{c.name}.wav"
            if wav_path.exists():
                continue  # 再実行時の重複を防ぐ
            seg = wav[c.start : c.end]
            if args.mode == "drama":
                if transcriber is None:
                    transcriber = Transcriber(args.whisper_model)
                c.text = transcriber(to_16k(seg))
                if not c.text:
                    continue
                (out_dir / f"{c.name}.lab").write_text(c.text + "\n", encoding="utf-8")
                print(f"  {c.name}.wav ({c.seconds:.1f}s, BAK {c.bak:.2f}): {c.text}")
            sf.write(wav_path, seg, SR, subtype="PCM_16")
            new_clips.append(c)
            total_kept += 1
            total_sec += c.seconds

    if args.dry_run:
        return
    print(f"\n保存: {total_kept} 本 / 合計 {total_sec / 60:.1f} 分 -> {out_dir}")

    if args.mode == "drama" and out_dir.exists():
        # 過去の実行分も含めて一覧を更新し、上位を best/ にコピー
        entries: dict[str, Clip | list[str]] = {}
        list_path = out_dir / "refs.list"
        if list_path.exists():
            for line in list_path.read_text(encoding="utf-8").splitlines():
                cols = line.split("|", 4)
                if len(cols) == 5 and (out_dir / cols[0]).exists():
                    entries[cols[0][:-4]] = cols
        for c in new_clips:
            entries[c.name] = c
        write_list(out_dir, entries)

        def score(v: Clip | list[str]) -> float:
            return v.bak + v.ovrl if isinstance(v, Clip) else float(v[1]) + float(v[2])

        best_dir = out_dir / "best"
        shutil.rmtree(best_dir, ignore_errors=True)
        best_dir.mkdir()
        ranked = sorted(entries, key=lambda k: score(entries[k]), reverse=True)[: args.best]
        print(f"\nDrama-3 に渡すおすすめ（品質上位 {len(ranked)} 本）-> {best_dir}")
        for name in ranked:
            for ext in (".wav", ".lab"):
                if (out_dir / f"{name}{ext}").exists():
                    shutil.copy2(out_dir / f"{name}{ext}", best_dir / f"{name}{ext}")
            lab = out_dir / f"{name}.lab"
            print(f"  {name}.wav  {lab.read_text(encoding='utf-8').strip() if lab.exists() else ''}")


if __name__ == "__main__":
    main()
