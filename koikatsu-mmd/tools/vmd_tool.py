#!/usr/bin/env python3
"""コイカツ！スタジオ用 VMD 確認・整理ツール（標準ライブラリのみ）

使い方:
  python vmd_tool.py setup                         コイカツ！の場所を設定
  python vmd_tool.py info  <ファイル.vmd>          VMD の中身を表示
  python vmd_tool.py scan  <フォルダ>              フォルダ内の VMD を一覧
  python vmd_tool.py import <ファイル...> [--name 曲名] [--dest フォルダ] [--yes]
        モーション/カメラ/音源を判別して「曲名」フォルダにまとめてコピー

配置先は vmd_tool.py と同じフォルダの config.ini（config.example.ini をコピー）で設定します。
"""
from __future__ import annotations

import argparse
import configparser
import hashlib
import re
import shutil
import struct
import subprocess
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

FPS = 30
HEADER_V2 = b"Vocaloid Motion Data 0002"
HEADER_V1 = b"Vocaloid Motion Data file"

BONE_REC = 15 + 4 + 12 + 16 + 64      # 111
MORPH_REC = 15 + 4 + 4                # 23
CAMERA_REC = 4 + 4 + 12 + 12 + 24 + 4 + 1  # 61
LIGHT_REC = 4 + 12 + 12               # 28
SHADOW_REC = 4 + 1 + 4                # 9

AUDIO_EXT = {".wav", ".ogg", ".mp3", ".m4a", ".flac"}
NATIVE_AUDIO_EXT = {".wav", ".ogg"}   # Unity 系プラグインが確実に読める形式

# 判定用の主要ボーン名
KEY_BONES = {
    "センター": "センター",
    "グルーブ": "グルーブ",
    "左足ＩＫ": "足IK",
    "右足ＩＫ": "足IK",
    "上半身": "上半身",
    "首": "首",
    "頭": "頭",
}
FINGER_RE = re.compile(r"[左右](親指|人指|人差指|中指|薬指|小指)")
EYE_BONES = {"両目", "左目", "右目"}


def _sjis(raw: bytes) -> str:
    raw = raw.split(b"\x00", 1)[0]
    return raw.decode("shift_jis", errors="replace")


@dataclass
class VmdInfo:
    path: Path
    version: int = 2
    model_name: str = ""
    bone_keys: int = 0
    morph_keys: int = 0
    camera_keys: int = 0
    light_keys: int = 0
    shadow_keys: int = 0
    last_frame: int = 0
    bones: dict[str, int] = field(default_factory=dict)
    morphs: dict[str, int] = field(default_factory=dict)
    truncated: bool = False

    @property
    def seconds(self) -> float:
        return self.last_frame / FPS

    @property
    def kind(self) -> str:
        if self.camera_keys and not self.bone_keys and not self.morph_keys:
            return "camera"
        if self.bone_keys or self.morph_keys:
            return "motion" if self.bone_keys else "facial"
        return "empty"


KIND_JA = {"motion": "モーション", "facial": "表情のみ", "camera": "カメラ", "empty": "空"}


def read_vmd(path: Path) -> VmdInfo:
    data = path.read_bytes()
    info = VmdInfo(path=path)
    head = data[:30]
    if head.startswith(HEADER_V2):
        name_len = 20
    elif head.startswith(HEADER_V1):
        info.version = 1
        name_len = 10
    else:
        raise ValueError("VMD ファイルではありません（ヘッダ不一致）")
    off = 30
    info.model_name = _sjis(data[off:off + name_len])
    off += name_len

    def count() -> int | None:
        nonlocal off
        if off + 4 > len(data):
            return None
        (n,) = struct.unpack_from("<I", data, off)
        off += 4
        return n

    # ボーン
    n = count()
    if n is None:
        return info
    info.bone_keys = n
    for _ in range(n):
        if off + BONE_REC > len(data):
            info.truncated = True
            return info
        name = _sjis(data[off:off + 15])
        (frame,) = struct.unpack_from("<I", data, off + 15)
        info.bones[name] = info.bones.get(name, 0) + 1
        info.last_frame = max(info.last_frame, frame)
        off += BONE_REC

    # モーフ（表情）
    n = count()
    if n is None:
        return info
    info.morph_keys = n
    for _ in range(n):
        if off + MORPH_REC > len(data):
            info.truncated = True
            return info
        name = _sjis(data[off:off + 15])
        (frame,) = struct.unpack_from("<I", data, off + 15)
        info.morphs[name] = info.morphs.get(name, 0) + 1
        info.last_frame = max(info.last_frame, frame)
        off += MORPH_REC

    # カメラ
    n = count()
    if n is None:
        return info
    info.camera_keys = n
    for _ in range(n):
        if off + CAMERA_REC > len(data):
            info.truncated = True
            return info
        (frame,) = struct.unpack_from("<I", data, off)
        info.last_frame = max(info.last_frame, frame)
        off += CAMERA_REC

    # 照明・セルフ影（あれば）
    n = count()
    if n is None:
        return info
    info.light_keys = n
    off += n * LIGHT_REC
    n = count()
    if n is not None:
        info.shadow_keys = n
    return info


def pad(text: str, width: int, right: bool = False) -> str:
    """全角文字を幅 2 として揃える。"""
    w = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)
    fill = " " * max(0, width - w)
    return fill + text if right else text + fill


def fmt_time(sec: float) -> str:
    m, s = divmod(sec, 60)
    return f"{int(m)}:{s:05.2f}"


def cmd_info(args: argparse.Namespace) -> int:
    rc = 0
    for p in args.files:
        path = Path(p)
        try:
            v = read_vmd(path)
        except (OSError, ValueError) as e:
            print(f"[エラー] {path}: {e}")
            rc = 1
            continue
        print(f"=== {path.name} ===")
        print(f"  種別        : {KIND_JA[v.kind]}")
        print(f"  作成モデル名: {v.model_name or '(なし)'}")
        print(f"  長さ        : {v.last_frame} フレーム ≒ {fmt_time(v.seconds)} ({FPS}fps)")
        print(f"  キー数      : ボーン {v.bone_keys} / 表情 {v.morph_keys} / "
              f"カメラ {v.camera_keys} / 照明 {v.light_keys}")
        if v.truncated:
            print("  ⚠ ファイルが途中で切れています（壊れている可能性）")
        if v.bones:
            found = sorted({label for b, label in KEY_BONES.items() if b in v.bones})
            fingers = any(FINGER_RE.match(b) for b in v.bones)
            eyes = bool(EYE_BONES & v.bones.keys())
            print(f"  主要ボーン  : {', '.join(found) or '(なし)'}")
            print(f"  指          : {'あり' if fingers else 'なし（手は開いたまま）'}")
            print(f"  目線        : {'あり' if eyes else 'なし'}")
            if "センター" not in v.bones:
                print("  ⚠ センターのキーがありません（その場で動くだけのモーションかも）")
            if args.verbose:
                print("  ボーン一覧  :")
                for b, c in sorted(v.bones.items(), key=lambda x: -x[1]):
                    print(f"     {b}  ({c})")
        if v.morphs:
            top = sorted(v.morphs.items(), key=lambda x: -x[1])
            shown = top if args.verbose else top[:10]
            print("  表情モーフ  : " + ", ".join(m for m, _ in shown)
                  + (" ..." if len(top) > len(shown) else ""))
        print()
    return rc


def cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.folder)
    files = sorted(root.rglob("*.vmd")) + sorted(root.rglob("*.VMD"))
    files = sorted(set(files))
    if not files:
        print(f"{root} に VMD がありません")
        return 1
    def row(kind: str, length: str = "", b: str = "", m: str = "", c: str = "", name: str = ""):
        print(pad(kind, 12) + pad(length, 9, True) + pad(b, 8, True) + pad(m, 6, True)
              + pad(c, 8, True) + "  " + name)

    row("種別", "長さ", "ボーン", "表情", "カメラ", "ファイル")
    for f in files:
        rel = str(f.relative_to(root))
        try:
            v = read_vmd(f)
        except (OSError, ValueError) as e:
            row("エラー", name=f"{rel} ({e})")
            continue
        row(KIND_JA[v.kind], fmt_time(v.seconds), str(v.bone_keys), str(v.morph_keys),
            str(v.camera_keys), rel)
    for a in sorted(p for p in root.rglob("*") if p.suffix.lower() in AUDIO_EXT):
        row("音源", name=str(a.relative_to(root)))
    return 0


def safe_name(name: str) -> str:
    """ファイル名をプラグインで文字化けしにくい ASCII に寄せる。"""
    s = unicodedata.normalize("NFKC", name)
    ascii_part = re.sub(r"[^A-Za-z0-9_\-]+", "_", s).strip("_")
    if len(ascii_part) >= 3:
        return ascii_part
    # 日本語だけの名前は英数字が残らないので、元の名前から短い ID を作る
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    return f"song_{digest}"


def load_config() -> configparser.ConfigParser:
    cfg = configparser.ConfigParser()
    here = Path(__file__).resolve().parent
    for name in ("config.ini", "config.example.ini"):
        p = here / name
        if p.exists():
            cfg.read(p, encoding="utf-8")
            break
    return cfg


def resolve_dest(cfg: configparser.ConfigParser, override: str | None) -> Path:
    if override:
        return Path(override)
    game = cfg.get("koikatsu", "game_dir", fallback="").strip()
    sub = cfg.get("koikatsu", "vmd_dir", fallback="UserData/VMD").strip()
    if not game:
        return Path(__file__).resolve().parent / "out"
    return Path(game) / sub


COMMON_GAME_DIRS = [
    r"C:\illusion\Koikatu",
    r"D:\illusion\Koikatu",
    r"C:\Program Files (x86)\Steam\steamapps\common\Koikatsu Party",
    r"D:\SteamLibrary\steamapps\common\Koikatsu Party",
    r"C:\Koikatu",
    r"D:\Koikatu",
]


def _is_game_dir(p: Path) -> bool:
    return (p / "CharaStudio.exe").exists()


def cmd_setup(args: argparse.Namespace) -> int:
    """コイカツ！の場所を聞いて config.ini を作る。"""
    cfg_path = Path(__file__).resolve().parent / "config.ini"
    found = next((Path(d) for d in COMMON_GAME_DIRS if _is_game_dir(Path(d))), None)
    game: Path | None = None
    if found:
        print(f"コイカツ！が見つかりました: {found}")
        if ask("ここを使いますか？", False):
            game = found
    while game is None:
        print()
        print("コイカツ！のフォルダ（CharaStudio.exe が入っているフォルダ）を、")
        print("この黒い画面にドラッグ＆ドロップして Enter を押してください。")
        try:
            raw = input("> ").strip().strip('"')
        except EOFError:
            return 1
        if not raw:
            continue
        cand = Path(raw)
        if cand.is_file():
            cand = cand.parent
        if _is_game_dir(cand):
            game = cand
        else:
            print(f"⚠ {cand} に CharaStudio.exe がありません。もう一度お願いします。")
    vmd_dir = "UserData/VMD"
    cfg = configparser.ConfigParser()
    cfg["koikatsu"] = {"game_dir": str(game), "vmd_dir": vmd_dir, "ascii_filenames": "true"}
    with cfg_path.open("w", encoding="utf-8") as f:
        cfg.write(f)
    (game / vmd_dir).mkdir(parents=True, exist_ok=True)
    print()
    print(f"設定しました。VMD はこれから {game / vmd_dir} にまとめられます。")
    print(f"（変更したいときは {cfg_path} を削除して、もう一度 vmd_drop.bat を起動）")
    return 0


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def ask(msg: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        return input(f"{msg} [y/N]: ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_import(args: argparse.Namespace) -> int:
    cfg = load_config()
    dest_root = resolve_dest(cfg, args.dest)
    use_ascii = cfg.getboolean("koikatsu", "ascii_filenames", fallback=True)

    paths: list[Path] = []
    for p in args.files:
        p = Path(p)
        if p.is_dir():
            paths += [q for q in p.rglob("*")
                      if (q.suffix.lower() == ".vmd" or q.suffix.lower() in AUDIO_EXT)
                      and not _inside(q, dest_root)]
        elif p.exists():
            paths.append(p)
        else:
            print(f"[警告] 見つかりません: {p}")
    if not paths:
        print("取り込むファイルがありません")
        return 1

    motions, cameras, facials, audios = [], [], [], []
    for p in paths:
        if p.suffix.lower() in AUDIO_EXT:
            audios.append(p)
            continue
        try:
            v = read_vmd(p)
        except (OSError, ValueError) as e:
            print(f"[スキップ] {p.name}: {e}")
            continue
        {"motion": motions, "camera": cameras, "facial": facials}.get(v.kind, []).append((p, v))

    base = args.name or (motions[0][0].stem if motions else paths[0].stem)
    folder_name = safe_name(base) if use_ascii else base
    out = dest_root / folder_name
    print(f"配置先: {out}")

    plan: list[tuple[Path, Path]] = []

    def add(group, suffix: str, ext: str = ".vmd"):
        for i, item in enumerate(group):
            src = item[0] if isinstance(item, tuple) else item
            tag = suffix if len(group) == 1 else f"{suffix}{i + 1}"
            plan.append((src, out / f"{folder_name}_{tag}{ext}"))

    add(motions, "motion")
    add(facials, "facial")
    add(cameras, "camera")
    for i, a in enumerate(audios):
        tag = "" if len(audios) == 1 else f"_{i + 1}"
        plan.append((a, out / f"{folder_name}{tag}{a.suffix.lower()}"))

    for src, dst in plan:
        print(f"  {src.name}  ->  {dst.name}")
    if not motions:
        print("⚠ モーション VMD がありません（カメラ/表情だけでは踊りません）")

    exists = [d for _, d in plan if d.exists()]
    if exists and not ask(f"{len(exists)} 個のファイルが既にあります。上書きしますか？", args.yes):
        print("中止しました")
        return 1
    out.mkdir(parents=True, exist_ok=True)
    for src, dst in plan:
        shutil.copy2(src, dst)

    for src, dst in plan:
        if dst.suffix in AUDIO_EXT and dst.suffix not in NATIVE_AUDIO_EXT:
            wav = dst.with_suffix(".wav")
            if shutil.which("ffmpeg"):
                r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(dst), str(wav)])
                print(f"  {dst.name} を WAV に変換しました -> {wav.name}" if r.returncode == 0
                      else f"  ⚠ {dst.name} の WAV 変換に失敗しました")
            else:
                print(f"  ⚠ {dst.name} は {dst.suffix} です。読めない場合は WAV/OGG に変換してください"
                      "（ffmpeg を入れると自動変換します）")

    print(f"完了: {len(plan)} 個のファイルを {out} にコピーしました")
    for p, v in motions:
        print(f"  モーション長さ {fmt_time(v.seconds)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description="コイカツ！スタジオ用 VMD 確認・整理ツール")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("setup", help="コイカツ！の場所を設定（config.ini を作成）")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("info", help="VMD の中身を表示")
    p.add_argument("files", nargs="+")
    p.add_argument("-v", "--verbose", action="store_true", help="ボーン/表情を全部表示")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("scan", help="フォルダ内の VMD を一覧")
    p.add_argument("folder")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("import", help="VMD と音源を曲ごとのフォルダにまとめてコピー")
    p.add_argument("files", nargs="+", help="VMD / 音源ファイル、またはフォルダ")
    p.add_argument("--name", help="曲名（フォルダ名）。省略時はモーション VMD の名前")
    p.add_argument("--dest", help="配置先フォルダ（config.ini より優先）")
    p.add_argument("-y", "--yes", action="store_true", help="上書き確認をしない")
    p.set_defaults(func=cmd_import)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
