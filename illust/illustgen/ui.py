"""プロンプトを画面で組み立てて生成する（python -m illustgen ui）。

標準ライブラリの http.server だけで動く小さなサーバー。生成はいつもの
`python -m illustgen generate ...` を別プロセスで実行するので、安全チェック・保存先・
prompt.txt はコマンドから実行したときと同じになる。
"""
from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import re
import shlex
import shutil
import socket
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
VIDEO_EXTS = {".mp4", ".webm"}
ANIM_EXTS = {".gif"}
mimetypes.add_type("video/mp4", ".mp4")
mimetypes.add_type("video/webm", ".webm")
APP_FILES = {"/manifest.webmanifest": "application/manifest+json", "/icon-180.png": "image/png",
             "/icon-512.png": "image/png"}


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
                "hairstyles": list(c.hairstyles), "outfits": c.outfits,
                "hair": c.hair, "appearance": c.appearance, "hairstyle_tags": dict(c.hairstyles),
                "triggers": [t for t in (c.trigger, *c.outfit_triggers) if t],
            })
        except (ConfigFileError, safety.SafetyError, OSError, ValueError) as e:
            item["error"] = str(e)
        out.append(item)
    return out


def list_styles(root: Path = ROOT, lora_dir: Path | None = None) -> list[dict]:
    """画風の一覧。trained は、その画風の LoRA(<trigger>.safetensors)がもうあるか。"""
    lora_dir = lora_dir or (root.parent / "ComfyUI" / "models" / "loras")
    out = []
    base = root / "styles"
    if not base.is_dir():
        return out
    for d in sorted(base.iterdir()):
        if d.name == "example" or not (d / "style.yaml").exists():
            continue
        try:
            s = lora.Style.load(d)
            trig = s.trigger or lora.default_style_trigger(d)
            out.append({"id": d.name, "trigger": trig, "strength": s.strength,
                        "trained": (lora_dir / f"{trig}.safetensors").is_file()})
        except (ConfigFileError, safety.SafetyError, OSError, ValueError) as e:
            out.append({"id": d.name, "error": str(e)})
    return out


def list_loras(lora_dir: Path = LORA_DIR) -> list[str]:
    if not lora_dir.is_dir():
        return []
    return sorted(p.stem for p in lora_dir.glob("*.safetensors"))


def load_tags() -> dict:
    return yaml.safe_load((UI_DIR / "tags.yaml").read_text(encoding="utf-8"))


def load_tag_ja() -> dict[str, str]:
    """欄のタグに出す日本語の訳(付属の辞書 ui/tag_ja.yaml)。キーは小文字。"""
    try:
        data = yaml.safe_load((UI_DIR / "tag_ja.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return {str(k).strip().lower(): str(v).strip() for k, v in data.items() if k and v} if isinstance(data, dict) else {}


# --- 自分で登録したセット（illust/my_presets.yaml。git には入れない） ---------------------
def load_my_presets(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return []
    return [p for p in data if isinstance(p, dict) and p.get("ja")]


def save_my_preset(path: Path, state: dict, builtins: set[str] | None = None) -> list[dict]:
    """自分のセットを保存する。old があれば、そのセットを置きかえる(並びの位置はそのまま)。
    組み込みのセットと同じ名前で保存すると、組み込みのほうの代わりになる(直したとき)。"""
    name = str(state.get("ja") or "").strip()
    old = str(state.get("old") or "").strip()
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
    elif mode == "preset" and state.get("outfit_preset"):
        item["outfit_preset"] = str(state["outfit_preset"])   # キャラの outfits の名前。ないキャラではいつもの服
    presets = load_my_presets(path)
    if old and old != name:
        if any(p["ja"] == name for p in presets):
            raise UIError(f"「{name}」という名前のセットがもうあります。")
        if name in (builtins or set()):
            raise UIError(f"「{name}」は組み込みのセットの名前です。別の名前にしてください。")
    idx = next((i for i, p in enumerate(presets) if p["ja"] in (old or name, name)), None)
    presets = [p for p in presets if p["ja"] not in (name, old)]   # 同じ名前は上書き
    presets.insert(len(presets) if idx is None else min(idx, len(presets)), item)
    path.write_text(yaml.safe_dump(presets, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return presets


# 消した組み込みのセット(illust/hidden_presets.yaml。tags.yaml は書き換えない)
def load_hidden(path: Path) -> list[str]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return []
    return [str(x) for x in data] if isinstance(data, list) else []


def set_hidden(path: Path, name: str, on: bool) -> list[str]:
    hidden = [x for x in load_hidden(path) if x != name]
    if on:
        hidden.append(name)
    path.write_text(yaml.safe_dump(hidden, allow_unicode=True), encoding="utf-8")
    return hidden


# --- タグ置き場の自分の変更(illust/my_tags.yaml。tags.yaml は書き換えない) --------------------
def load_my_tags(path: Path | None) -> dict:
    data = {}
    if path:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            data = {}
    if not isinstance(data, dict):
        data = {}
    def lst(v):
        return v if isinstance(v, list) else []
    def dct(v):
        return v if isinstance(v, dict) else {}
    return {"categories": [c for c in lst(data.get("categories")) if isinstance(c, dict) and c.get("id") and c.get("ja")],
            "add": {str(k): [t for t in lst(v) if isinstance(t, dict) and t.get("tag")] for k, v in dct(data.get("add")).items()},
            "edit": {str(k): v for k, v in dct(data.get("edit")).items() if isinstance(v, dict) and v.get("tag")},
            "cat_names": {str(k): str(v) for k, v in dct(data.get("cat_names")).items() if v},
            "hidden": [str(x) for x in lst(data.get("hidden"))],
            "hidden_categories": [str(x) for x in lst(data.get("hidden_categories"))]}


def save_my_tags(path: Path, data: dict) -> None:
    out = {k: v for k, v in data.items() if v}
    out["add"] = {k: v for k, v in data.get("add", {}).items() if v}
    if not out["add"]:
        out.pop("add")
    path.write_text(yaml.safe_dump(out, allow_unicode=True, sort_keys=False), encoding="utf-8")


def merged_categories(tags: dict, mine: dict) -> dict:
    """組み込みのカテゴリに自分の変更を当てる。各タグに key(元のタグ)・src・edited を付ける。"""
    cats, hidden_tags, hidden_cats = [], [], []
    for c in tags.get("categories", []) or []:
        cid = c["id"]
        ja = mine["cat_names"].get(cid, c["ja"])
        if cid in mine["hidden_categories"]:
            hidden_cats.append({"id": cid, "ja": ja})
            continue
        items = []
        for t in c.get("tags", []) or []:
            key = f"{cid}/{t['tag']}"
            if key in mine["hidden"]:
                hidden_tags.append({"cat": cid, "cat_ja": ja, "key": t["tag"], "ja": t["ja"], "tag": t["tag"]})
            elif key in mine["edit"]:
                items.append({**mine["edit"][key], "key": t["tag"], "src": "builtin", "edited": True})
            else:
                items.append({**t, "key": t["tag"], "src": "builtin"})
        items += [{**t, "key": t["tag"], "src": "mine"} for t in mine["add"].get(cid, [])]
        cats.append({**{k: v for k, v in c.items() if k != "tags"}, "ja": ja, "renamed": cid in mine["cat_names"],
                     "src": "builtin", "tags": items})
    for c in mine["categories"]:
        cats.append({"id": c["id"], "ja": c["ja"], "zone": c.get("zone") or "", "src": "mine",
                     "tags": [{**t, "key": t["tag"], "src": "mine"} for t in mine["add"].get(c["id"], [])]})
    return {"categories": cats, "hidden_tags": hidden_tags, "hidden_categories": hidden_cats}


def _tag_item(t: dict, zone: str) -> dict:
    raw = re.sub(r"\s+", " ", str(t.get("tag") or "")).strip()
    m = re.search(r":\s*([0-9.]+)\s*\)?\s*$", raw)
    w = t.get("w")
    if w in (None, "") and m:
        w = m.group(1)
    tag = _plain(raw)
    if not tag or len(tag) > 100:
        raise UIError("タグを 1〜100 文字で入れてください。")
    if "," in tag:
        raise UIError(f"「{tag}」: 1つの欄には1つのタグだけにしてください(まとめて足すときは「まとめて貼り付け」へ)。")
    try:
        w = round(float(w if w not in (None, "") else 1), 2)
    except (TypeError, ValueError):
        raise UIError("強さは数字で入れてください(例: 1.2)。")
    if not 0.1 <= w <= 2.0:
        raise UIError("強さは 0.1〜2.0 にしてください。")
    ja = re.sub(r"\s+", " ", str(t.get("ja") or "")).strip() or tag
    if len(ja) > 40:
        raise UIError("日本語の名前は 40 文字までにしてください。")
    neg = zone != "negative" and bool(t.get("neg"))   # ふつうのカテゴリの中の「ネガティブに入れる」タグ
    if zone != "negative" and not neg:
        safety.check_prompt(tag, "タグ")
    item = {"ja": ja, "tag": tag}
    if abs(w - 1) > 1e-6:
        item["w"] = w
    if neg:
        item["neg"] = True
    return item


def mytags_op(path: Path, state: dict) -> dict:
    """タグ置き場の変更を1つ当てる。返事は {added, skipped}。"""
    tags = load_tags()
    mine = load_my_tags(path)
    merged = merged_categories(tags, mine)["categories"]
    builtin = {c["id"]: c for c in tags.get("categories", []) or []}
    op = str(state.get("op") or "")
    cid = str(state.get("cat") or "")
    out = {"added": 0, "skipped": 0}

    def find_cat(visible=True):
        c = next((c for c in merged if c["id"] == cid), None)
        if visible and not c:
            raise UIError("カテゴリが見つかりません。")
        return c

    def check_name(ja, skip=None):
        ja = re.sub(r"\s+", " ", str(ja or "")).strip()
        if not ja or len(ja) > 20:
            raise UIError("カテゴリの名前を 1〜20 文字で入れてください。")
        if any(c["ja"] == ja and c["id"] != skip for c in merged):
            raise UIError(f"「{ja}」というカテゴリがもうあります。")
        return ja

    if op == "add":
        cat = find_cat()
        have = {t["tag"].lower() for t in cat["tags"]}
        new = []
        for t in state.get("tags") or []:
            item = _tag_item(t if isinstance(t, dict) else {"tag": t}, cat.get("zone") or "")
            if item["tag"].lower() in have:
                out["skipped"] += 1
                continue
            have.add(item["tag"].lower())
            new.append(item)
        if not new:
            raise UIError("足すタグがありません(同じタグがもうあるか、空です)。")
        mine["add"].setdefault(cid, []).extend(new)
        out["added"] = len(new)
    elif op == "edit":
        cat = find_cat()
        key = str(state.get("key") or "")
        row = next((t for t in cat["tags"] if t["key"] == key), None)
        if not row:
            raise UIError("タグが見つかりません。")
        item = _tag_item(state, cat.get("zone") or "")
        if any(t["tag"].lower() == item["tag"].lower() and t["key"] != key for t in cat["tags"]):
            raise UIError(f"「{item['tag']}」はこのカテゴリにもうあります。")
        if row["src"] == "mine":
            lst = mine["add"][cid]
            lst[next(i for i, t in enumerate(lst) if t["tag"] == key)] = item
        else:
            orig = next(t for t in builtin[cid]["tags"] if t["tag"] == key)
            same = item == {k: v for k, v in orig.items() if k in ("ja", "tag", "w", "neg") and not (k == "w" and v == 1) and not (k == "neg" and not v)}
            if same:
                mine["edit"].pop(f"{cid}/{key}", None)
            else:
                mine["edit"][f"{cid}/{key}"] = item
    elif op == "delete":
        cat = find_cat()
        key = str(state.get("key") or "")
        row = next((t for t in cat["tags"] if t["key"] == key), None)
        if not row:
            raise UIError("タグが見つかりません。")
        if row["src"] == "mine":
            mine["add"][cid] = [t for t in mine["add"][cid] if t["tag"] != key]
        elif row.get("edited"):
            mine["edit"].pop(f"{cid}/{key}")          # 直した組み込みのタグは、元に戻る
        else:
            mine["hidden"].append(f"{cid}/{key}")
    elif op == "restore":
        key = f"{cid}/{state.get('key') or ''}"
        mine["hidden"] = [x for x in mine["hidden"] if x != key]
    elif op == "cat_add":
        ja = check_name(state.get("ja"))
        ids = {c["id"] for c in mine["categories"]} | set(builtin)
        n = 1
        while f"my{n}" in ids:
            n += 1
        mine["categories"].append({"id": f"my{n}", "ja": ja, "zone": "negative" if state.get("zone") == "negative" else ""})
        out["id"] = f"my{n}"
    elif op == "cat_rename":
        find_cat()
        ja = check_name(state.get("ja"), skip=cid)
        if cid in builtin:
            if ja == builtin[cid]["ja"]:
                mine["cat_names"].pop(cid, None)
            else:
                mine["cat_names"][cid] = ja
        else:
            next(c for c in mine["categories"] if c["id"] == cid)["ja"] = ja
    elif op == "cat_delete":
        find_cat()
        if cid in builtin:
            mine["hidden_categories"].append(cid)
        else:
            mine["categories"] = [c for c in mine["categories"] if c["id"] != cid]
            mine["add"].pop(cid, None)
    elif op == "cat_restore":
        mine["hidden_categories"] = [x for x in mine["hidden_categories"] if x != cid]
    else:
        raise UIError("わからない操作です。")
    save_my_tags(path, mine)
    return out


# --- 貼り付けた文字をタグ置き場に足す(PC 用ソフトのドラッグ&ドロップから) ----------------------
_HEAD_RE = re.compile(r"^\s*-*\s*(ネガティブ|ネガ|negative(?:\s+prompt)?|ポジティブ|ポジ|positive(?:\s+prompt)?)\s*-*\s*[:：]?\s*-*", re.I)


def split_tag_text(text: str) -> tuple[list[str], list[str]]:
    """貼り付けの文字を (ポジティブ, ネガティブ) のタグの並びに分ける。UI の splitPosNeg と同じ規則:
    「ネガ:」「Negative」の見出しより後ろはネガティブ、「ポジ:」「Positive」で戻る。
    カンマと改行で区切り、(tag:1.2) の形はそのまま残す。``` の行と空は捨てる。"""
    pos: list[str] = []
    neg: list[str] = []
    in_neg = False
    for line in str(text or "").splitlines():
        if line.strip().startswith("```"):
            continue
        m = _HEAD_RE.match(line)
        if m:
            in_neg = m.group(1).lower().startswith(("ネガ", "negative"))
            line = line[m.end():]
        for part in line.split(","):
            part = re.sub(r"\s+", " ", part).strip().strip("'\"`")
            if part and _plain(part):
                (neg if in_neg else pos).append(part)
    return pos, neg


def tag_ja_dict(mine: dict, labels_path: Path | None = None) -> dict[str, str]:
    """タグ(小文字・強さなし) → 日本語の名前。タグ置き場、付属の辞書、自分で付けた名前の順に上書き。"""
    out: dict[str, str] = {}
    for c in merged_categories(load_tags(), mine)["categories"]:
        for t in c["tags"]:
            if t.get("ja") and t["ja"] != t["tag"]:
                out.setdefault(_plain(t["tag"]), t["ja"])
    out.update(load_tag_ja())
    if labels_path:
        out.update({_plain(k): v for k, v in load_my_labels(labels_path).items()})
    return out


def add_tag_text(path: Path, cat: str | None, text: str, new_cat: str | None = None,
                 negative_cat: bool = False, labels_path: Path | None = None, translator=None) -> dict:
    """文字の中のタグを、カテゴリ cat(または新しく作るカテゴリ new_cat)に足す。返事は {added, skipped, cat}。"""
    pos, neg = split_tag_text(text)
    if not pos and not neg:
        raise UIError("タグが見つかりません。")
    if new_cat:
        cat = mytags_op(path, {"op": "cat_add", "ja": new_cat, "zone": "negative" if negative_cat else ""})["id"]
    if not cat:
        raise UIError("足すカテゴリを選んでください。")
    ja = tag_ja_dict(load_my_tags(path), labels_path)
    # 辞書にないタグは、DeepL のキーがあれば日本語の名前を付ける(失敗しても登録は続ける)
    missing = [t for t in pos + neg if not ja.get(_plain(t))]
    if missing:
        try:
            from .translate import Translator
            tr = translator or Translator(root=path.parent)
            if tr.can_deepl():
                for tag, name, src in tr.to_ja(missing):
                    if src in ("dict", "cache", "deepl") and name:
                        ja[_plain(tag)] = name
        except Exception:  # noqa: BLE001
            pass
    def item(raw: str, is_neg: bool) -> dict:
        d = {"tag": raw, "ja": ja.get(_plain(raw), "")[:40]}
        if is_neg:
            d["neg"] = True
        return d
    try:
        res = mytags_op(path, {"op": "add", "cat": cat, "tags": [item(t, False) for t in pos] + [item(t, True) for t in neg]})
    except (UIError, safety.SafetyError):
        if new_cat:   # 作ったばかりの空のカテゴリは残さない
            mytags_op(path, {"op": "cat_delete", "cat": cat})
        raise
    return {**res, "cat": cat}


# --- 体の調整(② のスライダー) -----------------------------------------------------------
# 5本は「符号付きの強さ」: 0 = 指定なし(キャラのまま)、右(+)は right のタグ、左(-)は left のタグを
# 強さ |v|(0.5〜1.5、0.1 刻み)で入れ、反対のタグはネガティブへ。
# pos/neg の各要素: t = タグ、min/max = この強さの間だけ入れる、add = 強さに足す数、fixed = 決まった強さ、
# w(neg のみ)= 強さを付ける。胸の大きさは、種類(breasts 0〜5)と強さ(breasts_w)の2本。
# 安全チェックで止まる語(flat chest など)は使わない。
BODY_W_MIN, BODY_W_MAX, BREASTS_W_DEFAULT = 0.5, 1.5, 1.2
BREAST_KINDS = [
    (0, "指定なし", None, []),
    (1, "小さめ", "small breasts", ["large breasts", "huge breasts", "gigantic breasts"]),
    (2, "ふつう", "medium breasts", ["huge breasts", "gigantic breasts"]),
    (3, "大きめ", "large breasts", ["small breasts", "gigantic breasts"]),
    (4, "とても大きい", "huge breasts", ["small breasts", "medium breasts"]),
    (5, "爆乳", "gigantic breasts", ["small breasts", "medium breasts"]),
]
BODY_SLIDERS = [
    {"id": "spread", "ja": "胸の開き方",
     "left": {"ja": "寄せる", "pos": [{"t": "cleavage"}, {"t": "breasts squeezed together"}],
              "neg": [{"t": "breasts apart"}, {"t": "wide-set breasts"}]},
     "right": {"ja": "開く", "pos": [{"t": "breasts apart"}, {"t": "wide-set breasts", "min": 1.2, "add": -0.1}],
               "neg": [{"t": "cleavage"}, {"t": "breasts squeezed together"}]}},
    {"id": "nipples", "ja": "乳首の大きさ",
     "left": {"ja": "小さい", "pos": [{"t": "small nipples"}],
              "neg": [{"t": "large nipples"}, {"t": "long nipples"}]},
     "right": {"ja": "大きい", "pos": [{"t": "large nipples"}],
               "neg": [{"t": "small nipples"}, {"t": "inverted nipples", "min": 1.2}]}},
    {"id": "thick", "ja": "乳首の太さ",
     "left": {"ja": "細い", "pos": [], "neg": [{"t": "thick nipples", "w": True}]},
     "right": {"ja": "太い", "pos": [{"t": "thick nipples"}], "neg": [{"t": "small nipples"}]}},
    {"id": "inverted", "ja": "陥没乳首",
     "left": {"ja": "出ている", "pos": [], "neg": [{"t": "inverted nipples", "w": True}]},
     "right": {"ja": "陥没", "pos": [{"t": "inverted nipples"}],
               "neg": [{"t": "large nipples"}, {"t": "long nipples"}, {"t": "thick nipples"}, {"t": "erect nipples"}]}},
    {"id": "areolae", "ja": "乳輪の大きさ",
     "left": {"ja": "小さい", "pos": [{"t": "small areolae"}], "neg": [{"t": "large areolae"}]},
     "right": {"ja": "大きい", "pos": [{"t": "large areolae"}], "neg": [{"t": "small areolae"}]}},
    {"id": "puffy", "ja": "乳輪のぷっくり",
     "left": {"ja": "平ら", "pos": [], "neg": [{"t": "puffy nipples", "w": True}]},
     "right": {"ja": "ぷっくり", "pos": [{"t": "puffy nipples"}], "neg": []}},
    {"id": "pubic", "ja": "陰毛の量",
     "left": {"ja": "無毛", "pos": [{"t": "shaved pussy"}], "neg": [{"t": "pubic hair"}, {"t": "female pubic hair"}]},
     "right": {"ja": "生えている", "pos": [{"t": "female pubic hair"}, {"t": "sparse pubic hair", "max": 0.8, "fixed": 1.1},
                                       {"t": "excessive pubic hair", "min": 1.3, "add": -0.1}],
               "neg": [{"t": "shaved pussy"}, {"t": "sparse pubic hair", "min": 1.3}]}},
    {"id": "pubic_area", "ja": "陰毛の範囲",
     "left": {"ja": "上だけ", "pos": [{"t": "trimmed pubic hair"}],
              "neg": [{"t": "hairy pussy", "w": True}, {"t": "pubic hair around labia"}]},
     "right": {"ja": "まわりまで", "pos": [{"t": "hairy pussy"}, {"t": "pubic hair around labia"},
                                       {"t": "pubic hair on vulva", "fixed": 1.1}],
               "neg": [{"t": "trimmed pubic hair"}, {"t": "sparse pubic hair"}, {"t": "landing strip"}, {"t": "shaved pussy"}]}},
    {"id": "labia", "ja": "まんこの形",
     "left": {"ja": "一本線", "pos": [{"t": "cleft of venus"}], "neg": [{"t": "labia", "w": True}]},
     "right": {"ja": "ビラビラ", "pos": [{"t": "labia"}, {"t": "detailed pussy", "fixed": 1.1}],
               "neg": [{"t": "cleft of venus", "w": True}]}},
]


def _wtag(tag: str, w: float) -> str:
    w = round(w, 2)
    return tag if abs(w - 1) < 1e-6 else f"({tag}:{w:g})"


def _in_range(item: dict, w: float) -> bool:
    return item.get("min", 0) - 1e-6 <= w <= item.get("max", 99) + 1e-6


def body_side_tags(side: dict, w: float) -> tuple[list[str], list[str]]:
    """スライダーの片側の規則と強さから、(シーンのタグ, ネガティブのタグ)。"""
    pos = [_wtag(i["t"], i["fixed"] if "fixed" in i else w + i.get("add", 0)) for i in side["pos"] if _in_range(i, w)]
    neg = [_wtag(i["t"], w) if i.get("w") else i["t"] for i in side["neg"] if _in_range(i, w)]
    return pos, neg


def body_sliders_payload() -> dict:
    return {"min": BODY_W_MIN, "max": BODY_W_MAX, "breasts_w": BREASTS_W_DEFAULT,
            "breasts": [{"v": v, "ja": ja, "tag": t, "neg": n} for v, ja, t, n in BREAST_KINDS],
            "sliders": BODY_SLIDERS}


def _body_w(v, name: str) -> float:
    try:
        w = float(v)
    except (TypeError, ValueError):
        raise UIError(f"{name} の値が数字ではありません。")
    if abs(w * 10 - round(w * 10)) > 1e-6 or not BODY_W_MIN - 1e-6 <= w <= BODY_W_MAX + 1e-6:
        raise UIError(f"{name} の強さは {BODY_W_MIN}〜{BODY_W_MAX} の 0.1 刻みにしてください。")
    return round(w, 1)


def body_tags(body) -> tuple[list[str], list[str]]:
    """体の調整の値から、シーンに足すタグとネガティブに足すタグを作る。"""
    pos, neg = [], []
    if not body:
        return pos, neg
    if not isinstance(body, dict):
        raise UIError("体の調整の値が正しくありません。")
    known = {s["id"]: s for s in BODY_SLIDERS}
    for key in body:
        if key not in known and key not in ("breasts", "breasts_w"):
            raise UIError(f"体の調整に '{key}' はありません。")
    kind = body.get("breasts") or 0
    if isinstance(kind, float) and kind.is_integer():
        kind = int(kind)
    if isinstance(kind, bool) or kind not in [k[0] for k in BREAST_KINDS]:
        raise UIError("胸の大きさの値が正しくありません。")
    if kind:
        w = _body_w(body.get("breasts_w", BREASTS_W_DEFAULT), "胸の大きさ")
        _, _, tag, n = BREAST_KINDS[kind]
        pos.append(_wtag(tag, w))
        neg += n
    for s in BODY_SLIDERS:
        v = body.get(s["id"]) or 0
        if not v:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise UIError(f"{s['ja']} の値が数字ではありません。")
        p, n = body_side_tags(s["right"] if v > 0 else s["left"], _body_w(abs(v), s["ja"]))
        pos += p
        neg += n
    return pos, neg


def _add_missing(text: str, tags: list[str]) -> str:
    """欄にない(強さを除いて同じでない)タグだけを後ろに足す。"""
    have = {_plain(t) for t in text.split(",")}
    new = []
    for t in tags:
        if _plain(t) not in have:
            have.add(_plain(t))
            new.append(t)
    return ", ".join(p for p in (text, ", ".join(new)) if p)


def helper_tags(ids, r18: bool) -> tuple[list[str], list[str]]:
    """お助けスイッチ(tags.yaml の helpers)で足す、シーンのタグとネガティブのタグ。"""
    want = {str(i) for i in ids} if isinstance(ids, list) else set()
    pos, neg = [], []
    for h in load_tags().get("helpers", []) or []:
        if str(h.get("id")) not in want or (h.get("r18") and not r18):
            continue
        pos += [t.strip() for t in str(h.get("scene") or "").split(",") if t.strip()]
        neg += [t.strip() for t in str(h.get("negative") or "").split(",") if t.strip()]
    return pos, neg


def tags_payload(presets_path: Path, hidden_path: Path, labels_path: Path,
                 my_tags_path: Path | None = None) -> dict:
    """タグの辞書とセット。組み込みのセットは、隠したものと、同じ名前の自分のセットがあるものを除く。"""
    tags = load_tags()
    mine = load_my_presets(presets_path)
    hidden = load_hidden(hidden_path)
    names = {p["ja"] for p in mine}
    builtin = tags.get("presets", []) or []
    return {**tags, **merged_categories(tags, load_my_tags(my_tags_path)),
            "builtin_categories": [{"id": c["id"], "ja": c["ja"]} for c in tags.get("categories", []) or []],
            "presets": [p for p in builtin if p["ja"] not in hidden and p["ja"] not in names],
            "builtin_presets": [{**p, "hidden": p["ja"] in hidden, "edited": p["ja"] in names} for p in builtin],
            "hidden_presets": hidden, "my_presets": mine, "my_labels": load_my_labels(labels_path),
            "body_sliders": body_sliders_payload(), "tag_ja": load_tag_ja()}


def delete_my_preset(path: Path, name: str) -> list[dict]:
    presets = [p for p in load_my_presets(path) if p["ja"] != name]
    path.write_text(yaml.safe_dump(presets, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return presets


# --- 自分で付けたタグの日本語の名前(illust/my_labels.yaml。git には入れない) -----------------
def load_my_labels(path: Path) -> dict[str, str]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return {str(k): str(v) for k, v in data.items() if v} if isinstance(data, dict) else {}


def save_my_label(path: Path, tag: str, ja: str) -> dict[str, str]:
    tag = _plain(str(tag or ""))
    ja = re.sub(r"\s+", " ", str(ja or "")).strip()
    if not tag or len(tag) > 100:
        raise UIError("タグが空か、長すぎます。")
    if len(ja) > 40:
        raise UIError("日本語の名前は 40 文字までにしてください。")
    labels = load_my_labels(path)
    if ja:
        labels[tag] = ja
    else:
        labels.pop(tag, None)   # 空なら名前を消す
    path.write_text(yaml.safe_dump(labels, allow_unicode=True, sort_keys=True), encoding="utf-8")
    return labels


def rename_my_preset(path: Path, name: str, new: str) -> list[dict]:
    new = str(new or "").strip()
    if not new or len(new) > 40:
        raise UIError("セットの名前を 1〜40 文字で入れてください。")
    presets = load_my_presets(path)
    if not any(p["ja"] == name for p in presets):
        raise UIError(f"セット「{name}」が見つかりません。")
    if new != name and any(p["ja"] == new for p in presets):
        raise UIError(f"「{new}」という名前のセットがもうあります。")
    for p in presets:
        if p["ja"] == name:
            p["ja"] = new
    path.write_text(yaml.safe_dump(presets, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return presets


# --- 出力フォルダの中身(どの服・髪型で描いたか) ---------------------------------------
def rerun_line(text: str) -> str:
    """prompt.txt から「python -m illustgen …」のコマンドを取り出す。前の prompt.txt では、シーンの
    改行がそのまま入って何行にもまたがるので、引用符が閉じるまで次の行をつなげる(改行は空白にする)。"""
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if not ln.startswith("python -m illustgen"):
            continue
        cur = ln
        for nxt in lines[i + 1:] + [None]:
            try:
                shlex.split(cur)
                return cur
            except ValueError:
                if nxt is None:
                    return cur
                cur += " " + nxt
    return ""


def parse_run_command(line: str) -> dict:
    """prompt.txt の「出し直すには」の行から、服装・髪型・シーンを読む。"""
    try:
        a = shlex.split(line)
    except ValueError:
        return {}
    info = {"outfit": "default", "hair": "", "scene": ""}
    for i, k in enumerate(a):
        v = a[i + 1] if i + 1 < len(a) else ""
        if k == "--no-outfit":
            info["outfit"] = "nude"
        elif k == "--outfit-preset" and info["outfit"] != "nude":
            info["outfit"] = v
        elif k == "--outfit" and info["outfit"] == "default":
            info["outfit"] = "custom"
        elif k == "--hairstyle":
            info["hair"] = v
        elif k in ("-s", "--scene"):
            info["scene"] = v
    return info


def outfit_key(mode: str, preset: str = "") -> str:
    return preset if mode == "preset" and preset else (mode if mode in ("nude", "custom") else "default")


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


def _check_yaml(d: Path, text: str) -> str:
    """character.yaml の中身を、書き方・数字・安全チェック・参考画像の有無で確かめる。整えた中身を返す。"""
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
    return text


def save_yaml_text(root: Path, cid: str, text: str) -> dict:
    """書き方と安全チェックを通ったときだけ保存する。前の中身は backups/ に残す。"""
    d = char_dir(root, cid)
    text = _check_yaml(d, text)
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


# --- 新しいキャラを作る・学習画像を入れる ------------------------------------------------
NEW_ID = re.compile(r"^[a-z0-9][a-z0-9_]{0,31}$")
TRAIN_MAX_BYTES = 20 * 1024 * 1024


def template_yaml(cid: str) -> str:
    return f"""name: {cid}
trigger: {cid}_oc
source: original
age: 25
description: (どんなキャラか、日本語でメモ)
appearance: "1girl, solo, adult woman, (mature female:1.2), adult proportions, adult face, (髪の色) hair, (目の色) eyes, slender, medium breasts, smile"
hair: "long hair, bangs"
hairstyles: {{}}
outfit: "(いつもの服のタグ)"
outfits: {{}}
reference_images: []
reference_weight: 0.6
lora: []
style: styles/mystyle
style_strength: 0.8
cfg: 4.0
negative: "(childlike:1.3), (baby face:1.3), petite, (loli:1.3), (text:1.3), (watermark:1.3), speech bubble, oversaturated"
"""


def create_character(root: Path, cid: str, text: str) -> dict:
    cid = str(cid or "").strip()
    if not NEW_ID.match(cid) or cid == "example":
        raise UIError("キャラの名前は、半角の小文字・数字・_ で 1〜32 文字にしてください(例: kagari)。")
    d = root / "characters" / cid
    if d.exists():
        raise UIError(f"characters/{cid} はもうあります。設定を変えるときは「このキャラの設定(YAML)を編集」を使ってください。")
    d.mkdir(parents=True)
    try:
        text = _check_yaml(d, text)
        (d / "character.yaml").write_text(text, encoding="utf-8")
        (d / "train").mkdir()
    except Exception:
        for p in sorted(d.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        d.rmdir()
        raise
    return {"id": cid, "text": text}


def copy_character(root: Path, src: str, cid: str) -> dict:
    """キャラをコピーして、タグ違いのキャラを作る(例: ren → ren_slim)。
    trigger と lora はそのまま(同じ LoRA を使う)。参考画像はコピーし、train/・lora/・backups/ はコピーしない。"""
    s = char_dir(root, str(src or ""))
    cid = str(cid or "").strip()
    if not NEW_ID.match(cid) or cid == "example":
        raise UIError("キャラの名前は、半角の小文字・数字・_ で 1〜32 文字にしてください(例: ren_slim)。")
    d = root / "characters" / cid
    if d.exists():
        raise UIError(f"characters/{cid} はもうあります。別の名前にしてください。")
    text = (s / "character.yaml").read_text(encoding="utf-8")
    if re.search(r"(?m)^name:.*$", text):
        text = re.sub(r"(?m)^name:.*$", lambda _: f"name: {cid}", text, count=1)
    else:
        text = f"name: {cid}\n" + text
    d.mkdir(parents=True)
    try:
        for f in s.iterdir():
            if f.is_file() and f.suffix.lower() in IMAGE_EXTS:
                shutil.copy2(f, d / f.name)
        text = _check_yaml(d, text)
        (d / "character.yaml").write_text(text, encoding="utf-8")
        (d / "train").mkdir()
    except Exception:
        shutil.rmtree(d, ignore_errors=True)
        raise
    return {"id": cid, "text": text}


def style_dir(root: Path, sid: str) -> Path:
    if not SAFE_NAME.match(sid or "") or sid in (".", ".."):
        raise UIError("画風の名前に使えない文字があります。")
    d = root / "styles" / sid
    if not (d / "style.yaml").is_file():
        raise UIError(f"styles/{sid}/style.yaml がありません。")
    return d


def create_style(root: Path, sid: str, source: str, strength=0.8, note: str = "") -> dict:
    """新しい画風を作る(styles/<名前>/style.yaml と train/)。トリガーワードとファイル名は名前と同じ。"""
    sid = str(sid or "").strip()
    if not NEW_ID.match(sid) or sid == "example":
        raise UIError("画風の名前は、半角の小文字・数字・_ で 1〜32 文字にしてください(例: cute)。")
    if source not in lora.STYLE_SOURCES:
        raise UIError("学習画像の出どころを選んでください(自分で描いた・生成した絵 / 作者に許可をもらった絵)。")
    strength = _num(strength, 0.1, 1.5, float, "強さ") or 0.8
    note = " ".join(str(note or "").split())[:200]
    safety.check_prompt(note, "メモ")
    d = root / "styles" / sid
    if d.exists():
        raise UIError(f"styles/{sid} はもうあります。")
    text = yaml.safe_dump({"name": sid, "source": source, "trigger": sid, "strength": strength, "note": note},
                          allow_unicode=True, sort_keys=False)
    d.mkdir(parents=True)
    try:
        (d / "style.yaml").write_text(text, encoding="utf-8")
        lora.check_style(lora.Style.load(d))
        (d / "train").mkdir()
    except Exception:
        for p in sorted(d.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        d.rmdir()
        raise
    return {"id": sid, "text": text}


def _target_dir(root: Path, cid: str, kind: str) -> Path:
    return style_dir(root, cid) if kind == "style" else char_dir(root, cid)


def train_dir(root: Path, cid: str, kind: str = "char") -> Path:
    t = _target_dir(root, cid, kind) / "train"
    t.mkdir(exist_ok=True)
    return t


def list_train(root: Path, cid: str, kind: str = "char") -> list[str]:
    return sorted(p.name for p in train_dir(root, cid, kind).iterdir() if p.suffix.lower() in IMAGE_EXTS)


def add_train_image(root: Path, cid: str, filename: str, data_b64: str, kind: str = "char") -> list[str]:
    """学習画像を 1 枚入れる。画像として開けて、写真らしくない(カメラの EXIF がない)ものだけ受け付ける。"""
    from PIL import Image
    t = train_dir(root, cid, kind)
    try:
        raw = base64.b64decode(str(data_b64 or "").split(",")[-1], validate=True)
    except ValueError:
        raise UIError("画像を読めませんでした。") from None
    if not raw or len(raw) > TRAIN_MAX_BYTES:
        raise UIError("画像が大きすぎます(20MB まで)。")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").lower()
    except Exception:
        raise UIError(f"{filename} は画像として開けませんでした(PNG・JPG・WEBP にしてください)。") from None
    ext = {"png": ".png", "jpeg": ".jpg", "webp": ".webp"}.get(fmt)
    if not ext:
        raise UIError(f"{filename}: PNG・JPG・WEBP の画像にしてください(今は {fmt or '不明'})。")
    stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", Path(str(filename or "image")).stem)[:40].strip("_") or "image"
    out = t / f"{stem}{ext}"
    n = 1
    while out.exists():
        out = t / f"{stem}_{n}{ext}"
        n += 1
    out.write_bytes(raw)
    try:
        safety.check_reference_image(out)
    except safety.SafetyError:
        out.unlink(missing_ok=True)
        raise
    return list_train(root, cid, kind)


def delete_train_image(root: Path, cid: str, name: str, kind: str = "char") -> list[str]:
    t = train_dir(root, cid, kind)
    if name not in list_train(root, cid, kind):
        raise UIError("その画像は見つかりません。")
    (t / name).unlink()
    return list_train(root, cid, kind)


def lora_args(state: dict, root: Path, kind: str) -> list[str]:
    sid = str(state.get("style") or "")
    if sid:   # 画風 LoRA
        d = style_dir(root, sid)
        lora.check_style(lora.Style.load(d))
        if kind == "prep":
            if not list_train(root, sid, "style"):
                raise UIError("学習画像がまだありません。先に画像を入れてください。")
            return ["lora-prep", "--style", f"styles/{sid}"]
        dim = _num(state.get("dim"), 4, 64, int, "dim") or 16
        reso = _num(state.get("resolution"), 512, 1024, int, "解像度") or 1024
        if reso % 64:
            raise UIError("解像度は 64 の倍数にしてください(1024・896・768 など)。")
        if not (d / "lora" / "dataset").is_dir():
            raise UIError("先に「タグ付け」をしてください。")
        return ["lora-train", "--style", f"styles/{sid}", "--dim", str(dim), "--resolution", str(reso)]
    cid = str(state.get("character") or "")
    char_dir(root, cid)
    if kind == "prep":
        if not list_train(root, cid) and not any(d.is_dir() and any(d.iterdir()) for d in train_dir(root, cid).iterdir()):
            raise UIError("学習画像がまだありません。先に画像を入れてください。")
        args = ["lora-prep", "-c", f"characters/{cid}"]
        if state.get("keep_hairstyle", True):
            args.append("--keep-hairstyle")
        return args
    dim = _num(state.get("dim"), 4, 64, int, "dim") or 16
    reso = _num(state.get("resolution"), 512, 1024, int, "解像度") or 1024
    if reso % 64:
        raise UIError("解像度は 64 の倍数にしてください(1024・896・768 など)。")
    if not (char_dir(root, cid) / "lora" / "dataset").is_dir():
        raise UIError("先に「タグ付け」をしてください。")
    return ["lora-train", "-c", f"characters/{cid}", "--dim", str(dim), "--resolution", str(reso)]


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


def _outfit_off(v) -> set[str]:
    """服のタグのうち、外すもの(小文字・強さなし)。"""
    if not v:
        return set()
    if not isinstance(v, list) or len(v) > 50 or not all(isinstance(t, str) and 0 < len(t) <= 100 for t in v):
        raise UIError("外す服のタグの指定がおかしいです(1つ 100 文字まで、50 個まで)。")
    return {_plain(t) for t in v}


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
    body_pos, body_neg = body_tags(state.get("body"))
    scene = _add_missing(scene, body_pos)
    help_pos, help_neg = helper_tags(state.get("helpers"), state.get("rating", "r18") == "r18")
    scene = _add_missing(scene, help_pos)
    safety.check_prompt(scene, "シーン")
    args = ["generate", "-c", f"characters/{cid}"]
    if state.get("rating", "r18") == "r18":
        args += ["-r", "r18"]
    count = _num(state.get("count"), 1, 500, int, "枚数")
    if count:
        args += ["-n", str(count)]

    mode = state.get("outfit_mode", "default")
    off_tags = _outfit_off(state.get("outfit_off")) if main and mode in ("default", "preset") else set()
    removed: list[str] = []
    if off_tags:
        # 服のタグを1つずつ外す(小物など)。外すものがあれば、残りを --outfit で渡す
        base = str(char.get("outfit") or "") if mode == "default" else \
            str((char.get("outfits") or {}).get(str(state.get("outfit_preset") or ""), ""))
        tags = [t.strip() for t in base.split(",") if t.strip()]
        removed = [t for t in tags if _plain(t) in off_tags]
        if removed:
            rest = ", ".join(t for t in tags if _plain(t) not in off_tags)
            if rest:
                safety.check_prompt(rest, "服装")
                args += ["--outfit", rest]
            else:
                args.append("--no-outfit")
    if removed:
        pass   # 上で --outfit / --no-outfit を入れた
    elif mode == "nude":
        args.append("--no-outfit")
    elif mode == "custom":
        outfit = join_tags(state.get("outfit"))
        if outfit:
            safety.check_prompt(outfit, "服装")
            args += ["--outfit", outfit]
    elif mode == "preset":
        # character.yaml の outfits から選ぶ。続けて描くほかのキャラにその服がなければ、いつもの服で描く
        preset = str(state.get("outfit_preset") or "")
        if preset in (char.get("outfits") or {}):
            args += ["--outfit-preset", preset]
        elif main:
            raise UIError(f"服装 '{preset}' は {cid} の outfits にありません。")
        else:
            mode = "default"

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
    in_scene = {_plain(t) for t in scene.split(",")}   # シーンに自分で入れたタグは、ネガティブに入れない
    negative = _add_missing(join_tags(state.get("negative")), [t for t in body_neg if _plain(t) not in in_scene])
    negative = _add_missing(negative, [_plain(t) for t in removed if _plain(t) not in in_scene])   # 外した小物が出ないように
    negative = _add_missing(negative, [t for t in help_neg if _plain(t) not in in_scene])
    if state.get("avoid_own_outfit", True) and mode in ("nude", "custom", "preset") and char.get("outfit"):
        # 服を替えたときは、そのキャラの普段の服が混ざらないようにネガティブに入れる
        worn = join_tags(state.get("outfit")) if mode == "custom" else \
            str((char.get("outfits") or {}).get(state.get("outfit_preset"), "")) if mode == "preset" else ""
        # 着る服・シーンに入れたタグ・キャラの髪(選んだ髪型)・appearance のタグは入れない
        hair_tags = (char.get("hairstyle_tags") or {}).get(hair, "") if hair else str(char.get("hair") or "")
        # トリガーワード(服のタグに書いたものも)はネガティブに入れない。入れると LoRA が効かなくなる
        keep = {_plain(t) for t in ",".join((worn, hair_tags, str(char.get("appearance") or ""))).split(",")} | in_scene
        keep |= {_plain(t) for t in char.get("triggers") or []}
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


COMPARE_MAX = 40


def build_compare_runs(state: dict, root: Path = ROOT) -> list[tuple[str, list[str]]]:
    """エポック(LoRA ファイル)× 強さ を、同じシードで 1 組ずつ描く。"""
    cmp = state.get("compare") or {}
    names = [str(n) for n in (cmp.get("loras") or []) if str(n).strip()]
    if not names:
        raise UIError("比べる LoRA を 1 つ以上選んでください。")
    have = set(list_loras(root.parent / "ComfyUI" / "models" / "loras"))
    for n in names:
        if not SAFE_NAME.match(n) or (have and n not in have):
            raise UIError(f"LoRA '{n}' が ComfyUI/models/loras にありません。")
    strengths = []
    for t in str(cmp.get("strengths") or "0.8").replace("、", ",").split(","):
        if t.strip():
            strengths.append(_num(t.strip(), 0, 2, float, "LoRA の強さ"))
    if not strengths:
        raise UIError("強さを 1 つ以上入れてください(例: 0.7, 0.8, 0.9)。")
    if len(names) * len(strengths) > COMPARE_MAX:
        raise UIError(f"組み合わせが多すぎます({len(names) * len(strengths)} 通り)。{COMPARE_MAX} 通りまでにしてください。")
    seed = _num(state.get("seed"), 0, 2**32 - 1, int, "シード")
    if seed is None:
        seed = int.from_bytes(os.urandom(4), "big")   # 全部の組み合わせで同じシードを使う
    chars = {c["id"]: c for c in list_characters(root)}
    runs = []
    for n in names:
        for st in strengths:
            sub = {**state, "lora": n, "lora_strength": st, "seed": seed, "name": f"比較_{n}_{st:g}"}
            runs.append((f"{n} × {st:g}", build_args(sub, root, chars=chars)))
    return runs


def build_runs(state: dict, root: Path = ROOT) -> list[tuple[str, list[str]]]:
    """メインのキャラ＋「続けて描く」キャラを、繰り返し回数ぶん並べる。比較のときは build_compare_runs。"""
    if state.get("compare"):
        return build_compare_runs(state, root)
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
        self.groups: list[dict] = []
        self.status = "running"
        self.returncode = None
        self.step = 0
        self.failed = 0
        self.total = sum(self._count(argv) for _, argv in runs)   # 全部で描く枚数
        self.started = time.time()
        self.cwd = cwd
        self.proc = None
        self._stop = threading.Event()
        self.on_done = None   # 終わったときに呼ぶ(予約の次を始める)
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
        self.groups = []
        for i, (label, argv) in enumerate(self.runs):
            self.groups.append({"label": label, "images": []})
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
                    self.groups[-1]["images"].append(m.group(1).strip())
                m = re.search(r"フォルダ:\s*(.+)$", line)
                if m:
                    self.folders.append(m.group(1).strip())
            self.returncode = self.proc.wait()
            if self.returncode != 0 and not self._stop.is_set():
                self.failed += 1   # 1 人が失敗しても、次のキャラは続ける
        if self.status == "running":
            self.status = "done" if self.failed == 0 else "error"
        if self.on_done:
            self.on_done()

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
                "folder": folders[-1] if folders else "", "folders": folders,
                "groups": [{"label": g["label"], "images": [r for r in map(rel, g["images"]) if r]}
                           for g in getattr(self, "groups", [])]}


# --- サーバー -----------------------------------------------------------------------
class App:
    def __init__(self, root: Path = ROOT, config: str | None = None, python: str = sys.executable,
                 out_dir: Path | None = None):
        self.root = root
        self.config = config
        self.python = python
        self.out_root = out_dir or (root / "outputs")
        self.presets_path = root / "my_presets.yaml"
        self.samples_path = root / "ui_samples.yaml"
        self.labels_path = root / "my_labels.yaml"
        self.hidden_path = root / "hidden_presets.yaml"
        self.mytags_path = root / "my_tags.yaml"
        self._info_cache: dict[str, tuple[float, dict]] = {}
        self.jobs: dict[str, Job] = {}
        self.queue: list[dict] = []   # 予約(生成中に押した生成)。{id, label, runs}
        self.lock = threading.Lock()

    def tags(self) -> dict:
        return tags_payload(self.presets_path, self.hidden_path, self.labels_path, self.mytags_path)

    def latest(self) -> Job | None:
        return max(self.jobs.values(), key=lambda j: j.started, default=None)

    def running(self) -> Job | None:
        return next((j for j in self.jobs.values() if j.status == "running"), None)

    def _start(self, runs) -> Job:
        base = [self.python, "-m", "illustgen"] + (["--config", self.config] if self.config else [])
        job = Job([(label, base + args) for label, args in runs], self.root)
        job.on_done = self._next
        self.jobs[job.id] = job
        return job

    def start(self, runs) -> Job:
        with self.lock:
            if self.running():
                raise UIError("いま生成中です。終わるか「止める」を押してから、もう一度押してください。")
            if runs and isinstance(runs[0], str):   # 引数 1 組だけ渡されたとき
                runs = [("", runs)]
            return self._start(runs)

    QUEUE_MAX = 20

    def start_or_queue(self, runs, label: str = "") -> tuple[Job | None, int]:
        """生成を始める。生成中なら予約に入れる。(始めたジョブ, 予約の何番目か) を返す。"""
        with self.lock:
            if not self.running():
                return self._start(runs), 0
            if len(self.queue) >= self.QUEUE_MAX:
                raise UIError(f"予約は {self.QUEUE_MAX} 個までです。終わるのを待つか、予約を消してください。")
            self.queue.append({"id": uuid.uuid4().hex[:12], "label": label, "runs": runs})
            return None, len(self.queue)

    def _next(self):
        """生成が終わったら、予約の先頭を始める。"""
        with self.lock:
            if self.queue and not self.running():
                self._start(self.queue.pop(0)["runs"])

    def queue_info(self) -> list[dict]:
        return [{"id": q["id"], "label": q["label"], "runs": len(q["runs"])} for q in self.queue]

    def queue_remove(self, qid: str | None = None) -> list[dict]:
        with self.lock:
            self.queue = [q for q in self.queue if qid is not None and q["id"] != qid]
        return self.queue_info()

    def run_command(self, rel: str) -> dict:
        """その絵を描いたコマンド(フォルダの prompt.txt から)と、その絵の seed。"""
        f = self.out_file(rel)
        if not f or f.suffix.lower() not in IMAGE_EXTS:
            raise UIError("出力フォルダの中の画像を選んでください。")
        try:
            line = rerun_line((f.parent / "prompt.txt").read_text(encoding="utf-8", errors="replace"))
        except OSError:
            line = ""
        if not line:
            raise UIError("この絵のコマンドが見つかりません(prompt.txt がありません)。")
        m = re.match(r"(\d+)_\d+$", f.stem)
        return {"command": line, "seed": m.group(1) if m else ""}

    def recent(self, cid: str, limit: int = 8) -> list[dict]:
        if not SAFE_NAME.match(cid or ""):
            return []
        base = self.out_root / cid
        if not base.is_dir():
            return []
        out = []
        for d in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)[:limit]:
            imgs = sorted(p for p in d.iterdir() if p.suffix.lower() in IMAGE_EXTS | VIDEO_EXTS | ANIM_EXTS)
            out.append({"folder": d.relative_to(self.out_root).as_posix(),
                        "images": [p.relative_to(self.out_root).as_posix() for p in imgs]})
        return out

    def run_info(self, folder: Path) -> dict:
        """出力フォルダを描いたときの服装・髪型・シーン。prompt.txt の更新時刻でキャッシュする。"""
        note = folder / "prompt.txt"
        try:
            mtime = note.stat().st_mtime
        except OSError:
            return {"outfit": "default", "hair": "", "scene": ""}
        key = str(folder)
        hit = self._info_cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        line = rerun_line(note.read_text(encoding="utf-8", errors="replace"))
        info = parse_run_command(line) or {"outfit": "default", "hair": "", "scene": ""}
        self._info_cache[key] = (mtime, info)
        return info

    def _run_dirs(self, cid: str) -> list[Path]:
        base = self.out_root / cid
        if not SAFE_NAME.match(cid or "") or not base.is_dir():
            return []
        return sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)

    def _images(self, d: Path) -> list[str]:
        return [p.relative_to(self.out_root).as_posix()
                for p in sorted(d.iterdir()) if p.suffix.lower() in IMAGE_EXTS]

    # 見本(★): {"キャラ/服装/髪型": [画像のパス, ...]}
    def load_samples(self) -> dict[str, list[str]]:
        try:
            data = yaml.safe_load(self.samples_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return {}
        return {str(k): [str(x) for x in v] for k, v in data.items() if isinstance(v, list)} if isinstance(data, dict) else {}

    def sample_key_for(self, rel: str) -> str:
        f = self.out_file(rel)
        if not f or f.suffix.lower() not in IMAGE_EXTS:
            raise UIError("出力フォルダの中の画像だけを見本にできます。")
        parts = f.resolve().relative_to(self.out_root.resolve()).parts
        if len(parts) < 3 or not SAFE_NAME.match(parts[0]):
            raise UIError("キャラのフォルダの中の画像だけを見本にできます。")
        info = self.run_info(f.parent)
        return f"{parts[0]}/{info['outfit']}/{info['hair']}"

    def set_sample(self, rel: str, on: bool) -> dict[str, list[str]]:
        rel = Path(unquote(str(rel or ""))).as_posix()
        key = self.sample_key_for(rel)
        with self.lock:
            samples = self.load_samples()
            items = [x for x in samples.get(key, []) if x != rel]
            if on:
                items.insert(0, rel)
            if items:
                samples[key] = items[:40]
            else:
                samples.pop(key, None)
            self.samples_path.write_text(yaml.safe_dump(samples, allow_unicode=True, sort_keys=True), encoding="utf-8")
        return samples

    def gallery(self, cid: str, outfit: str, hair: str, limit: int = 24) -> dict:
        """選んだキャラ・服装・髪型で描いた絵。見本(★)と、同じ組み合わせの過去の絵(新しい順)。"""
        key = f"{cid}/{outfit}/{hair}"
        samples = [x for x in self.load_samples().get(key, []) if self.out_file(x)]
        matches = []
        for d in self._run_dirs(cid):
            info = self.run_info(d)
            if info["outfit"] != outfit or info["hair"] != hair:
                continue
            for rel in self._images(d):
                if rel not in samples:
                    matches.append(rel)
                if len(matches) >= limit:
                    return {"key": key, "samples": samples, "matches": matches}
        return {"key": key, "samples": samples, "matches": matches}

    def thumbs(self, ids: list[str]) -> dict[str, str]:
        """キャラ一覧のカードに出す絵。見本があれば見本、なければ最新の絵。"""
        samples = self.load_samples()
        out = {}
        for cid in ids:
            pick = next((x for k in sorted(samples) if k.startswith(cid + "/") for x in samples[k] if self.out_file(x)), "")
            if not pick:
                for d in self._run_dirs(cid):
                    imgs = self._images(d)
                    if imgs:
                        pick = imgs[0]
                        break
            if pick:
                out[cid] = pick
        return out

    def out_file(self, rel: str) -> Path | None:
        p = (self.out_root / unquote(rel)).resolve()
        try:
            p.relative_to(self.out_root.resolve())
        except ValueError:
            return None
        return p if p.is_file() and p.suffix.lower() in IMAGE_EXTS | VIDEO_EXTS | ANIM_EXTS | {".txt"} else None

    def video_run(self, state: dict) -> tuple[str, list[str]]:
        """「動画にする」の引数。絵は出力フォルダの中のものだけ。"""
        rel = str(state.get("rel") or "")
        f = self.out_file(rel)
        if not f or f.suffix.lower() not in IMAGE_EXTS:
            raise UIError("出力フォルダの中の絵を選んでください。")
        motion = " ".join(str(state.get("motion") or "").split())
        if not motion:
            raise UIError("動きを選ぶか、書いてください。")
        safety.check_prompt(motion, "motion")
        seconds = _num(state.get("seconds"), 1, 8, float, "秒数") or 3
        return (f"動画: {f.parent.name}/{f.name}",
                ["video", "-i", str(f), "-m", motion, "--seconds", f"{seconds:g}"] + (["--gif"] if state.get("gif") else []))

    def gif_run(self, state: dict) -> tuple[str, list[str]]:
        """「GIF にする」の引数。動画は出力フォルダの中のものだけ。"""
        f = self.out_file(str(state.get("rel") or ""))
        if not f or f.suffix.lower() not in VIDEO_EXTS:
            raise UIError("出力フォルダの中の動画を選んでください。")
        return f"GIF: {f.parent.name}/{f.name}", ["gif", "-i", str(f)]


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

        def _send_range(self, f: Path, ctype: str):
            data = f.read_bytes()
            size = len(data)
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
            if not m or (not m.group(1) and not m.group(2)):
                self.send_response(200)
                start, end = 0, size - 1
            else:
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:   # bytes=-N(最後の N バイト)
                    start, end = max(0, size - int(m.group(2))), size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            body = data[start:end + 1]
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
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
            if path in APP_FILES:   # ホーム画面アプリ用(manifest とアイコン)
                return self._send(200, (UI_DIR / path.lstrip("/")).read_bytes(), APP_FILES[path])
            if path == "/api/meta":
                chars = list_characters(app.root)
                return self._json({"characters": chars, "styles": list_styles(app.root, app.root.parent / "ComfyUI" / "models" / "loras"),
                                   "loras": list_loras(app.root.parent / "ComfyUI" / "models" / "loras"),
                                   "thumbs": app.thumbs([c["id"] for c in chars]),
                                   "samples": sorted({x for v in app.load_samples().values() for x in v})})
            if path == "/api/gallery":
                q = parse_qs(url.query)
                return self._json(app.gallery(q.get("char", [""])[0], q.get("outfit", ["default"])[0] or "default",
                                              q.get("hair", [""])[0]))
            if path == "/api/tags":
                return self._json(app.tags())
            if path == "/api/character/template":
                cid = parse_qs(url.query).get("char", ["newchar"])[0]
                return self._json({"text": template_yaml(cid if NEW_ID.match(cid or "") else "newchar")})
            if path == "/api/train":
                try:
                    q = parse_qs(url.query)
                    if q.get("style"):
                        return self._json({"images": list_train(app.root, q["style"][0], "style")})
                    return self._json({"images": list_train(app.root, q.get("char", [""])[0])})
                except UIError as e:
                    return self._error(str(e))
            m = re.fullmatch(r"/train(-style)?/([A-Za-z0-9_.\-]+)/([^/]+)", path)
            if m:
                try:
                    kind, cid, name = ("style" if m.group(1) else "char"), m.group(2), unquote(m.group(3))
                    if name not in list_train(app.root, cid, kind):
                        raise UIError("ない")
                    f = train_dir(app.root, cid, kind) / name
                except UIError:
                    return self._error("ファイルが見つかりません。", 404)
                return self._send(200, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            if path == "/api/yaml":
                try:
                    return self._json(read_yaml_text(app.root, parse_qs(url.query).get("char", [""])[0]))
                except UIError as e:
                    return self._error(str(e))
            if path == "/api/queue":
                return self._json({"queue": app.queue_info()})
            if path == "/api/run_command":
                try:
                    return self._json(app.run_command(parse_qs(url.query).get("rel", [""])[0]))
                except UIError as e:
                    return self._error(str(e))
            if path == "/api/recent":
                cid = parse_qs(url.query).get("char", [""])[0]
                return self._json({"runs": app.recent(cid)})
            if path == "/api/job/current":   # 画面を開き直したとき・別の機器から開いたとき用
                job = app.latest()
                return self._json({**job.info(app.out_root), "queue": app.queue_info()} if job else {})
            m = re.fullmatch(r"/api/job/([0-9a-f]+)", path)
            if m:
                job = app.jobs.get(m.group(1))
                return self._json({**job.info(app.out_root), "queue": app.queue_info()}) if job else self._error("ジョブが見つかりません。", 404)
            if path.startswith("/out/"):
                f = app.out_file(path[len("/out/"):])
                if not f:
                    return self._error("ファイルが見つかりません。", 404)
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                if ctype.startswith("text/"):
                    ctype += "; charset=utf-8"
                if f.suffix.lower() in VIDEO_EXTS:   # iPhone の Safari は、一部ずつ読めないと動画を再生しない
                    return self._send_range(f, ctype)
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
                limit = 30_000_000 if urlparse(self.path).path == "/api/train/upload" else 1_000_000
                if n > limit:
                    return self._error("送る内容が大きすぎます。", 413)
                state = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._error("送られた内容を読めません。")
            path = urlparse(self.path).path
            if path in ("/api/character/create", "/api/character/copy", "/api/style/create", "/api/train/upload",
                        "/api/train/delete", "/api/lora/prep", "/api/lora/train"):
                try:
                    with app.lock:
                        if path == "/api/character/create":
                            return self._json(create_character(app.root, state.get("id"), state.get("text")))
                        if path == "/api/character/copy":
                            return self._json(copy_character(app.root, state.get("from"), state.get("id")))
                        if path == "/api/style/create":
                            return self._json(create_style(app.root, state.get("id"), state.get("source"),
                                                           state.get("strength"), state.get("note")))
                        kind = "style" if state.get("style") else "char"
                        cid = str(state.get("style") or state.get("character") or "")
                        if path == "/api/train/upload":
                            return self._json({"images": add_train_image(app.root, cid, state.get("name"), state.get("data"), kind)})
                        if path == "/api/train/delete":
                            return self._json({"images": delete_train_image(app.root, cid, str(state.get("name") or ""), kind)})
                    args = lora_args(state, app.root, "prep" if path == "/api/lora/prep" else "train")
                    job = app.start([("タグ付け" if path == "/api/lora/prep" else "学習", args)])
                    return self._json({"id": job.id, "command": command_text(args)})
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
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
            if path == "/api/labels":
                try:
                    with app.lock:
                        labels = save_my_label(app.labels_path, state.get("tag"), state.get("ja"))
                except UIError as e:
                    return self._error(str(e))
                return self._json({"my_labels": labels})
            if path == "/api/mytags":
                try:
                    with app.lock:
                        out = mytags_op(app.mytags_path, state)
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
                return self._json({**app.tags(), **out})
            if path == "/api/samples":
                try:
                    samples = app.set_sample(state.get("image"), bool(state.get("on")))
                except UIError as e:
                    return self._error(str(e))
                return self._json({"samples": sorted({x for v in samples.values() for x in v})})
            if path in ("/api/presets", "/api/presets/delete", "/api/presets/rename", "/api/presets/restore"):
                try:
                    with app.lock:
                        builtins = {p["ja"] for p in load_tags().get("presets", []) or []}
                        name = str(state.get("ja") or "").strip()
                        if path == "/api/presets":
                            save_my_preset(app.presets_path, state, builtins)
                            old = str(state.get("old") or "").strip()
                            if old in builtins and old != name:   # 組み込みのセットを、名前を変えて直した
                                set_hidden(app.hidden_path, old, True)
                        elif path == "/api/presets/rename":
                            to = str(state.get("to") or "").strip()
                            if to in builtins and to != name:
                                raise UIError(f"「{to}」は組み込みのセットの名前です。別の名前にしてください。")
                            rename_my_preset(app.presets_path, name, to)
                        elif path == "/api/presets/restore":
                            set_hidden(app.hidden_path, name, False)
                        elif any(p["ja"] == name for p in load_my_presets(app.presets_path)):
                            delete_my_preset(app.presets_path, name)   # 直した組み込みのセットなら、元に戻る
                        elif name in builtins:
                            set_hidden(app.hidden_path, name, True)
                        else:
                            raise UIError(f"セット「{name}」が見つかりません。")
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
                return self._json(app.tags())
            m = re.fullmatch(r"/api/job/([0-9a-f]+)/stop", path)
            if m:
                job = app.jobs.get(m.group(1))
                if job:
                    job.stop()
                return self._json({"ok": True})
            if path in ("/api/queue/remove", "/api/queue/clear"):
                return self._json({"queue": app.queue_remove(str(state.get("id") or "") if path.endswith("remove") else None)})
            if path in ("/api/video", "/api/gif"):
                try:
                    label, args = (app.video_run if path == "/api/video" else app.gif_run)(state)
                    job, position = app.start_or_queue([(label, args)], label)
                except UIError as e:
                    return self._error(str(e))
                except safety.SafetyError as e:
                    return self._error(f"[安全チェック] {e}")
                if job is None:
                    return self._json({"queued": True, "position": position, "queue": app.queue_info()})
                return self._json({"id": job.id, "command": command_text(args)})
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
            label = str(state.get("name") or "").strip() or join_tags(state.get("scene"))[:40]
            try:
                job, position = app.start_or_queue(runs, f"{state.get('character') or ''}: {label}")
            except UIError as e:
                return self._error(str(e), 409)
            if job is None:
                return self._json({"queued": True, "position": position, "queue": app.queue_info(), "runs": len(runs)})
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
    local = host in ("127.0.0.1", "localhost", "::1")
    name = socket.gethostname().split(".")[0].lower()
    if allowed is not None and not local and name:
        allowed.add(name)   # Tailscale の MagicDNS の名前(例: desktop-xxxx)でも開けるようにする
    httpd = ThreadingHTTPServer((host, port), make_handler(app, allowed))
    shown = "localhost" if local else host
    also = f"\n  (スマホのホーム画面アプリには  http://{name}:{port}  でも登録できます)" if name and not local else ""
    print(f"画面を開く: http://{shown}:{port}{also}\n止めるときは Ctrl + C")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        job = app.running()
        if job:
            job.stop()
        httpd.server_close()
