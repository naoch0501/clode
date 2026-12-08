from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigFileError(Exception):
    pass


def load_yaml(path: Path) -> dict:
    """YAML を読む。書き方の誤りは、行番号つきの日本語のメッセージにする。"""
    text = path.read_text(encoding="utf-8")
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = ""
        if mark is not None:
            lines = text.splitlines()
            start = max(0, mark.line - 1)  # YAML は誤りの次の行で気づくことがあるので、直前の行も出す
            for n in range(start, min(mark.line + 1, len(lines))):
                where += f"\n  {n + 1} 行目: {lines[n][:120]}"
            where += "\n  （このあたりを確認してください）"
        raise ConfigFileError(
            f"{path} の書き方に誤りがあります。{where}\n"
            "よくある原因:\n"
            "  ・「項目名:」のコロンのあとに半角スペースがない（例: reference_images:[] → reference_images: []）\n"
            "  ・2つの行が1行につながっている（\"…\"outfit: のように、閉じた \" のすぐ後ろに次の項目がある）\n"
            "  ・lora: の下の行の字下げ（先頭の半角スペース 2 つ）がずれている\n"
            "  ・\" で始めた値を \" で閉じていない"
        ) from None
    if not isinstance(data, dict):
        raise ConfigFileError(f"{path} の書き方に誤りがあります（「項目名: 値」の形になっていません）。")
    return data


@dataclass
class Character:
    name: str
    age: int | None
    declared_original: bool
    description: str = ""
    appearance: str = ""
    outfit: str = ""
    lora: list[dict] = field(default_factory=list)
    reference_images: list[Path] = field(default_factory=list)
    reference_weight: float = 0.7
    trigger: str = ""
    style: str = ""                    # 既定で重ねる画風（例: styles/mystyle）
    style_strength: float | None = None  # その画風の強さ（style.yaml より優先）
    cfg: float | None = None             # このキャラの CFG（config.yaml より優先）
    negative: str = ""                   # このキャラだけに毎回入れるネガティブ
    hair: str = ""                       # 基本の髪型（appearance とは別に書ける）
    hairstyles: dict = field(default_factory=dict)  # 切り替え用の髪型 {名前: タグ}
    outfits: dict = field(default_factory=dict)  # 切り替え用の服装 {名前: タグ}
    outfit_triggers: dict = field(default_factory=dict)  # 服のトリガーワード {トリガー: 学習で外すタグ}
    default_outfit: str = ""             # YAML の普段の服(服を置きかえる前)

    @classmethod
    def load(cls, path: str | Path) -> "Character":
        path = Path(path)
        if path.is_dir():
            path = path / "character.yaml"
        data = load_yaml(path)
        base = path.parent
        for key in ("reference_weight", "style_strength", "cfg"):
            if data.get(key) is not None:
                try:
                    float(data[key])
                except (TypeError, ValueError):
                    raise ConfigFileError(
                        f"{path} の {key} は数字にしてください（今の値: {str(data[key])[:60]}）。\n"
                        "  前の中身が残ったまま貼り付けて、行がつながっていないか確認してください。") from None
        for entry in data.get("lora") or []:
            try:
                float(entry.get("strength", 0.8))
            except (TypeError, ValueError, AttributeError):
                raise ConfigFileError(f"{path} の lora の strength は数字にしてください。") from None
            name = str(entry.get("name") or "")
            if name and not name.endswith(".safetensors"):
                entry["name"] = name + ".safetensors"  # 拡張子を省いて書いても使えるようにする
        refs = [(base / p).resolve() for p in data.get("reference_images", [])]
        age = data.get("age")
        return cls(
            name=str(data.get("name", base.name)),
            age=age if isinstance(age, int) else None,
            declared_original=data.get("source") == "original",
            description=data.get("description", ""),
            appearance=data.get("appearance", ""),
            outfit=data.get("outfit", ""),
            lora=data.get("lora", []) or [],
            reference_images=refs,
            reference_weight=float(data.get("reference_weight", 0.7)),
            trigger=str(data.get("trigger") or ""),
            style=str(data.get("style") or ""),
            style_strength=float(data["style_strength"]) if data.get("style_strength") is not None else None,
            cfg=float(data["cfg"]) if data.get("cfg") is not None else None,
            negative=str(data.get("negative") or ""),
            hair=str(data.get("hair") or ""),
            hairstyles={str(k): str(v) for k, v in (data.get("hairstyles") or {}).items()},
            outfits={str(k): str(v or "") for k, v in (data.get("outfits") or {}).items()},
            outfit_triggers={str(k): str(v or "") for k, v in (data.get("outfit_triggers") or {}).items()},
            default_outfit=str(data.get("outfit") or ""),
        )

    def use_hairstyle(self, name: str) -> None:
        if name not in self.hairstyles:
            names = ", ".join(self.hairstyles) or "（character.yaml に hairstyles がありません）"
            raise ConfigFileError(f"髪型 '{name}' がありません。使える髪型: {names}")
        self.hair = self.hairstyles[name]

    def use_outfit(self, name: str) -> None:
        if name not in self.outfits:
            names = ", ".join(self.outfits) or "（character.yaml に outfits がありません）"
            raise ConfigFileError(f"服装 '{name}' がありません。使える服装: {names}")
        self.outfit = self.outfits[name]

    def keep_outfit_trigger(self) -> None:
        """服のタグにトリガーを書くキャラ(trigger が空で outfit_triggers がある)で、服を指定・全裸に
        置きかえたとき、普段の服のトリガーを残す(消えると LoRA がキャラを呼べない)。"""
        if self.trigger or not self.outfit_triggers:
            return
        def found(text):
            tags = [t.strip().strip("()").split(":")[0].strip().lower() for t in text.split(",")]
            return [k for k in self.outfit_triggers if k.lower() in tags]
        if found(self.outfit):
            return
        base = found(self.default_outfit)
        if base:
            self.trigger = base[0]

    def prompt_fragment(self) -> str:
        own = self.trigger and any(not e.get("trigger") for e in self.lora)
        triggers = [self.trigger] if own else []
        triggers += [str(e["trigger"]) for e in self.lora if e.get("trigger")]
        return ", ".join(p for p in (*triggers, self.hair, self.appearance, self.outfit) if p)
