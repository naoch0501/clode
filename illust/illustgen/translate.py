"""タグの翻訳(PC 用ソフトから使う)。まず辞書、なければ DeepL。

- 辞書: タグ置き場のタグの名前、付属の ui/tag_ja.yaml、自分で付けた名前 my_labels.yaml(ui.tag_ja_dict)。
  日本語 → 英語は、これを逆に引く。
- DeepL のキー: 環境変数 DEEPL_API_KEY、なければ illust/deepl_key.txt。:fx で終わるキーは無料版の API。
- DeepL の結果は illust/translate_cache.yaml に覚えて、同じ言葉で何度も呼ばない。
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

import yaml

ROOT = Path(__file__).resolve().parent.parent
JA_RE = re.compile(r"[぀-ヿ㐀-鿿ｦ-ﾟ々]")
_WEIGHT_RE = re.compile(r"^\(\s*(.+?)\s*(?::\s*([0-9.]+))?\s*\)$")
_SEP_RE = re.compile(r"[、,，・]")

# DeepL の呼び出し: (言葉の並び, 元の言語, 訳す言語) -> 訳の並び
DeepLFunc = Callable[[list, str, str], list]


def has_ja(s: str) -> bool:
    return bool(JA_RE.search(s or ""))


def tagify(s: str) -> str:
    """DeepL の英訳をタグの形にそろえる: 小文字、最後の . を消す、先頭の a / an / the を消す。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip().strip("\"'").rstrip(".!。").strip().lower()
    s = re.sub(r"^(a|an|the) ", "", s)
    return s.replace(",", "")


def _split_weight(part: str) -> tuple[str, str | None, bool]:
    """'(照れた顔:1.2)' → ('照れた顔', '1.2', True)。括弧がなければ (part, None, False)。"""
    m = _WEIGHT_RE.match(part.strip())
    if m:
        return m.group(1), m.group(2), True
    return part.strip(), None, False


def _wrap(tag: str, w: str | None, paren: bool) -> str:
    if w:
        return f"({tag}:{w})"
    return f"({tag})" if paren else tag


class Translator:
    def __init__(self, root: Path = ROOT, deepl: DeepLFunc | None = None):
        self.root = Path(root)
        self.cache_path = self.root / "translate_cache.yaml"
        self.notes: list[str] = []
        self._deepl = deepl
        self._cache: dict | None = None
        self._dirty = False
        self._ja: dict[str, str] | None = None
        self._en: dict[str, str] | None = None

    # --- キーと DeepL -------------------------------------------------------------
    def key(self) -> str:
        k = os.environ.get("DEEPL_API_KEY", "").strip()
        if not k:
            try:
                k = (self.root / "deepl_key.txt").read_text(encoding="utf-8").strip()
            except OSError:
                k = ""
        return k

    def can_deepl(self) -> bool:
        return self._deepl is not None or bool(self.key())

    def _call_deepl(self, texts: list[str], source: str, target: str) -> list[str] | None:
        if not texts:
            return []
        if self._deepl is None and not self.key():
            self.notes.append("DeepL のキーがないので、辞書にない言葉は訳せませんでした(PC 用ソフトの「DeepL キー」で入れられます)。")
            return None
        try:
            out = (self._deepl or self._deepl_http)(texts, source, target)
            if len(out) != len(texts):
                raise ValueError("訳の数が合いません")
            return [str(x) for x in out]
        except Exception as e:  # noqa: BLE001 - 失敗しても辞書の結果は返す
            self.notes.append(f"DeepL で訳せませんでした: {e}")
            return None

    def _deepl_http(self, texts: list[str], source: str, target: str) -> list[str]:
        key = self.key()
        host = "https://api-free.deepl.com" if key.endswith(":fx") else "https://api.deepl.com"
        body = urllib.parse.urlencode([("text", t) for t in texts]
                                      + [("source_lang", source), ("target_lang", target)]).encode()
        req = urllib.request.Request(host + "/v2/translate", data=body, headers={
            "Authorization": "DeepL-Auth-Key " + key, "Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [t["text"] for t in data["translations"]]

    # --- 辞書とキャッシュ -----------------------------------------------------------
    def ja_dict(self) -> dict[str, str]:
        """タグ(小文字・強さなし) → 日本語"""
        if self._ja is None:
            from . import ui
            self._ja = ui.tag_ja_dict(ui.load_my_tags(self.root / "my_tags.yaml"), self.root / "my_labels.yaml")
        return self._ja

    def en_dict(self) -> dict[str, str]:
        """日本語(空白なし) → タグ。同じ日本語が何個もあるときは最初のもの。"""
        if self._en is None:
            self._en = {}
            for tag, ja in self.ja_dict().items():
                self._en.setdefault(re.sub(r"\s+", "", ja), tag)
        return self._en

    def cache(self) -> dict:
        if self._cache is None:
            try:
                data = yaml.safe_load(self.cache_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                data = {}
            self._cache = {"en": dict(data.get("en") or {}), "ja": dict(data.get("ja") or {})}
        return self._cache

    def save(self) -> None:
        if self._dirty:
            self.cache_path.write_text(yaml.safe_dump(self.cache(), allow_unicode=True, sort_keys=True), encoding="utf-8")
            self._dirty = False

    def _lookup(self, words: list[str], direction: str) -> dict[str, tuple[str, str]]:
        """言葉 → (訳, どこから)。direction は 'en'(日本語 → 英語)か 'ja'(英語 → 日本語)。"""
        from . import ui
        out: dict[str, tuple[str, str]] = {}
        miss: list[str] = []
        cache = self.cache()[direction]
        for w in dict.fromkeys(words):
            if direction == "en":
                hit = self.en_dict().get(re.sub(r"\s+", "", w))
            else:
                hit = self.ja_dict().get(ui._plain(w))
            if hit:
                out[w] = (hit, "dict")
            elif w in cache:
                out[w] = (cache[w], "cache")
            else:
                miss.append(w)
        if miss:
            res = self._call_deepl(miss, "JA", "EN-US") if direction == "en" else self._call_deepl(miss, "EN", "JA")
            for w, t in zip(miss, res or []):
                t = tagify(t) if direction == "en" else re.sub(r"\s+", " ", t).strip().rstrip("。")
                if t:
                    out[w] = (t, "deepl")
                    cache[w] = t
                    self._dirty = True
            for w in miss:
                out.setdefault(w, (w, "none"))
        return out

    # --- 日本語 → 英語 --------------------------------------------------------------
    def to_en(self, text: str) -> tuple[str, list[tuple[str, str, str]]]:
        """文字の中の日本語の部分を、英語のタグに変える。返事は (結果の文字, [(元, 訳, どこから)])。
        英語の部分、強さ、「ネガ:」の見出し、行の分け方はそのまま。"""
        from . import ui
        lines = []
        words: list[str] = []
        for line in str(text or "").split("\n"):
            m = ui._HEAD_RE.match(line)
            head, rest = (line[:m.end()], line[m.end():]) if m else ("", line)
            indent = re.match(r"\s*", rest).group(0) if not head else ""
            parts = []
            for raw in _SEP_RE.split(rest):
                if not raw.strip():
                    continue
                word, w, paren = _split_weight(raw)
                parts.append((raw.strip(), word, w, paren))
                if has_ja(word):
                    words.append(word)
            trailing = bool(re.search(r"[、,，・]\s*$", rest)) and bool(parts)
            lines.append((head, indent, parts, trailing))
        found = self._lookup(words, "en") if words else {}
        out_lines, rows = [], []
        for head, indent, parts, trailing in lines:
            items = []
            for raw, word, w, paren in parts:
                if has_ja(word):
                    tag, src = found.get(word, (word, "none"))
                    rows.append((word, tag, src))
                    items.append(_wrap(tag, w, paren))
                else:
                    items.append(raw)
            out_lines.append(head + indent + ", ".join(items) + ("," if trailing else ""))
        self.save()
        return "\n".join(out_lines), rows

    # --- 英語 → 日本語 --------------------------------------------------------------
    def to_ja(self, tags: list[str]) -> list[tuple[str, str, str]]:
        """タグ(強さ付きでもよい)の日本語の意味。返事は [(タグ, 日本語, どこから)]。"""
        plain = {}
        for t in tags:
            word, _w, _p = _split_weight(t)
            plain[t] = word
        need = [w for w in dict.fromkeys(plain.values()) if w and not has_ja(w)]
        found = self._lookup(need, "ja") if need else {}
        rows = []
        for t, word in plain.items():
            if has_ja(word):
                rows.append((t, word, "ja"))
            else:
                ja, src = found.get(word, (word, "none"))
                rows.append((t, ja, src))
        self.save()
        return rows
