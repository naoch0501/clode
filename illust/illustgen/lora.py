"""キャラクター LoRA の学習データ準備と学習（kohya-ss/sd-scripts）。

  characters/<名前>/train/        ← 学習に使う画像を置く（15〜30 枚目安）
  characters/<名前>/lora/dataset/ ← lora-prep が作る（画像 + .txt キャプション）
  ComfyUI/models/loras/<trigger>.safetensors ← lora-train の出力
"""
from __future__ import annotations

import csv
import re
from dataclasses import dataclass
import shlex
import subprocess
import sys
from pathlib import Path

import yaml
from PIL import Image

from . import safety
from .character import Character, load_yaml

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
TAGGER_REPO = "SmilingWolf/wd-vit-tagger-v3"
GENERAL_THRESHOLD = 0.35
KEEP_UNDERSCORE = {"^_^", ">_<", "o_o", "0_0", "u_u", "x_x", "=_=", ";_;", "+_+", "._.", "-_-", "<o>_<o>"}
# キャラ固有の特徴（トリガーワードに覚えさせるため、キャプションから外す）
INTRINSIC_PATTERNS = [
    r".* hair$", r".* eyes$", r"^hair .*", r".*bangs$", r"^sidelocks$", r"^ahoge$",
    r".* pupils$", r"^eyelashes$", r"^gradient eyes$",
]
# 髪型（長さ・形）のタグ。--keep-hairstyle のときは消さずに残し、あとから髪型を変えられるようにする
HAIRSTYLE_PATTERNS = [
    r"(very )?(short|medium|long|very long|absurdly long) hair", r".*(cut|bob)$", r".*ponytail.*", r".*twintails.*",
    r".*braid.*", r".*bun.*", r".*drill.*", r"(straight|wavy|curly|messy|layered|flipped|spiked) hair",
    r".*bangs$", r"^sidelocks$", r"hair (over|between) .*", r"hair (up|down)", r"half updo", r"updo",
]
GENERIC_KEEP = {"1girl", "1boy", "solo", "adult woman", "adult man", "mature female", "mature male"}


def default_trigger(char_dir: Path) -> str:
    base = re.sub(r"[^a-z0-9]", "", char_dir.name.lower()) or "char"
    return f"{base}_oc"


# --- 画像 ----------------------------------------------------------------------
def to_rgb_white(img: Image.Image) -> Image.Image:
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        out = Image.new("RGB", rgba.size, (255, 255, 255))
        out.paste(rgba, mask=rgba.split()[3])
        return out
    return img.convert("RGB")


def list_images(d: Path) -> list[Path]:
    return sorted(p for p in d.iterdir() if p.suffix.lower() in IMAGE_EXTS)


# --- タグ付け ----------------------------------------------------------------------
class WDTagger:
    """WD14 tagger (ONNX)。初回に Hugging Face からモデル (約 400MB) を取得する。"""

    def __init__(self, repo: str = TAGGER_REPO):
        try:
            import numpy as np
            import onnxruntime as ort
            from huggingface_hub import hf_hub_download
        except ImportError:
            sys.exit("自動タグ付けの部品がありません:  uv pip install -r requirements-lora.txt")
        self.np = np
        model = hf_hub_download(repo, "model.onnx")
        tags_csv = hf_hub_download(repo, "selected_tags.csv")
        self.session = ort.InferenceSession(model, providers=["CPUExecutionProvider"])
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.size = int(inp.shape[1])
        with open(tags_csv, newline="", encoding="utf-8") as f:
            self.tags = [(row["name"], int(row["category"])) for row in csv.DictReader(f)]

    def __call__(self, img: Image.Image) -> list[str]:
        np = self.np
        img = to_rgb_white(img)
        side = max(img.size)
        square = Image.new("RGB", (side, side), (255, 255, 255))
        square.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
        square = square.resize((self.size, self.size), Image.BICUBIC)
        arr = np.asarray(square, dtype=np.float32)[:, :, ::-1]  # RGB -> BGR
        probs = self.session.run(None, {self.input_name: arr[None, ...]})[0][0]
        found = [(name, p) for (name, cat), p in zip(self.tags, probs) if cat == 0 and p >= GENERAL_THRESHOLD]
        found.sort(key=lambda x: -x[1])
        return [n if n in KEEP_UNDERSCORE else n.replace("_", " ") for n, _ in found]


def split_tags(text: str) -> set[str]:
    return {t.strip().lower() for t in str(text or "").split(",") if t.strip()}


def build_caption(trigger: str, tags: list[str], char: Character, keep_hairstyle: bool = False,
                  outfit_trigger: str = "") -> str:
    """outfit_trigger を付けると、その服のトリガーワードを足し、character.yaml の
    outfit_triggers に書いた「服の特徴のタグ」を外す（外したタグの分をトリガーワードが覚える）。"""
    own = split_tags(f"{char.appearance or ''},{char.hair or ''}") - GENERIC_KEEP
    if outfit_trigger:
        own |= split_tags(char.outfit_triggers.get(outfit_trigger, ""))
    kept = []
    for t in tags:
        tl = t.lower()
        if keep_hairstyle and any(re.fullmatch(p, tl) for p in HAIRSTYLE_PATTERNS):
            kept.append(t)
            continue
        if tl in own or any(re.fullmatch(p, tl) for p in INTRINSIC_PATTERNS):
            continue
        kept.append(t)
    return ", ".join([trigger, *([outfit_trigger] if outfit_trigger else []), *kept])


@dataclass
class Style:
    name: str
    declared_source: str
    trigger: str = ""
    strength: float = 0.7
    note: str = ""

    @classmethod
    def load(cls, path: str | Path) -> "Style":
        path = Path(path)
        if path.is_dir():
            path = path / "style.yaml"
        if not path.exists():
            raise safety.SafetyError(f"{path} がありません。styles/example/style.yaml をコピーして作ってください。")
        data = load_yaml(path)
        return cls(
            name=str(data.get("name", path.parent.name)),
            declared_source=str(data.get("source", "")),
            trigger=str(data.get("trigger") or ""),
            strength=float(data.get("strength", 0.7)),
            note=str(data.get("note", "")),
        )


STYLE_SOURCES = {"own", "permitted"}


def check_style(style: Style) -> None:
    if style.declared_source not in STYLE_SOURCES:
        raise safety.SafetyError(
            f"画風 '{style.name}': source に own（自分で描いた／自分で生成した画像）または "
            "permitted（学習に使う許可を得た画像）を書いてください。"
            "他人の絵を許可なく集めて、その人の画風をまねる LoRA は作れません。"
        )
    for field in ("name", "trigger", "note"):
        safety.check_prompt(getattr(style, field) or "", f"画風 '{style.name}' の {field}")


def default_style_trigger(style_dir: Path) -> str:
    base = re.sub(r"[^a-z0-9]", "", style_dir.name.lower()) or "my"
    return f"{base}_style"


OUTFIT_TRIGGER_RE = re.compile(r"^[a-z0-9][a-z0-9_]{1,40}$")


def train_images(src: Path, subfolders: bool = False) -> list[tuple[Path, str]]:
    """train/ の画像と、そのサブフォルダ名（服のトリガーワード）の組。サブフォルダは 1 段だけ見る。"""
    if not src.is_dir():
        return []
    items = [(p, "") for p in list_images(src)]
    if subfolders:
        for sub in sorted(d for d in src.iterdir() if d.is_dir() and not d.name.startswith(".")):
            if not OUTFIT_TRIGGER_RE.fullmatch(sub.name):
                raise safety.SafetyError(
                    f"train/{sub.name}/ のフォルダ名は、服のトリガーワードになります。"
                    "半角の小文字・数字・_ だけで付けてください（例: kagari_trenca）。")
            items += [(p, sub.name) for p in list_images(sub)]
    return items


def _prepare(base_dir: Path, caption, tagger, hint: str, subfolders: bool = False) -> Path:
    src = base_dir / "train"
    items = train_images(src, subfolders)
    if not items:
        raise safety.SafetyError(f"{src}/ に学習用の画像を置いてください（{hint}）。")
    for p, _ in items:
        safety.check_reference_image(p)

    tagger = tagger or WDTagger()
    out = base_dir / "lora" / "dataset"
    out.mkdir(parents=True, exist_ok=True)
    for old in out.iterdir():
        old.unlink()

    problems = []
    for i, (p, sub) in enumerate(items, 1):
        with Image.open(p) as img:
            rgb = to_rgb_white(img)
        tags = tagger(rgb)
        hits = safety._find_terms(", ".join(tags))
        if hits:
            problems.append(f"{p.name}: {', '.join(sorted(set(hits)))}")
            continue
        stem = f"{i:03d}"
        rgb.save(out / f"{stem}.png")
        text = caption(tags, sub)
        (out / f"{stem}.txt").write_text(text, encoding="utf-8")
        print(f"  {sub + '/' if sub else ''}{p.name} → {stem}.txt: {text[:120]}")
    if problems:
        for f in out.iterdir():
            f.unlink()
        raise safety.SafetyError(
            "次の画像は、未成年または実写と判定されるタグが付いたため使えません。取り除いてやり直してください:\n  "
            + "\n  ".join(problems)
        )
    return out


def prepare(char_dir: Path, char: Character, trigger: str, tagger=None, keep_hairstyle: bool = False) -> Path:
    """キャラクター LoRA 用。キャラ固有の特徴タグは外してトリガーワードに覚えさせる。
    keep_hairstyle=True なら髪型（長さ・形）のタグは残し、髪型をあとから変えられるようにする。"""
    safety.check_character(char)
    return _prepare(char_dir, lambda tags, sub: build_caption(trigger, tags, char, keep_hairstyle, sub), tagger,
                    "15〜30 枚が目安", subfolders=True)


def prepare_style(style_dir: Path, style: Style, trigger: str, tagger=None) -> Path:
    """画風 LoRA 用。内容のタグはすべて残し、トリガーワードには絵柄だけを覚えさせる。"""
    check_style(style)
    return _prepare(style_dir, lambda tags, sub: ", ".join([trigger, *tags]), tagger, "同じ絵柄の画像を 30〜100 枚")


# --- 学習 ----------------------------------------------------------------------
def dataset_toml(image_dir: Path, repeats: int, resolution: int = 1024) -> str:
    """resolution を下げると、学習で使う VRAM が減る（768〜1024 が目安）。"""
    min_reso = max(256, (resolution // 2) // 64 * 64)
    max_reso = min(1536, int(resolution * 1.5) // 64 * 64)
    return f'''[general]
caption_extension = ".txt"
shuffle_caption = false
keep_tokens = 1

[[datasets]]
resolution = {resolution}
batch_size = 1
enable_bucket = true
min_bucket_reso = {min_reso}
max_bucket_reso = {max_reso}
bucket_reso_steps = 64

  [[datasets.subsets]]
  image_dir = "{image_dir.as_posix()}"
  num_repeats = {repeats}
'''


def auto_repeats(n_images: int, epochs: int, target_steps: int = 1600) -> int:
    return max(1, round(target_steps / max(1, n_images * epochs)))


def train_command(repo_root: Path, base_model: Path, toml_path: Path, out_dir: Path, name: str,
                  epochs: int, dim: int, lr: float, log_dir: Path) -> list[str]:
    venv = repo_root / "venv-train"
    script = repo_root / "sd-scripts" / "sdxl_train_network.py"
    return [
        str(venv / "bin" / "accelerate"), "launch",
        "--num_processes", "1", "--num_machines", "1", "--mixed_precision", "bf16",
        "--dynamo_backend", "no", "--num_cpu_threads_per_process", "1",
        str(script),
        "--pretrained_model_name_or_path", str(base_model),
        "--dataset_config", str(toml_path),
        "--output_dir", str(out_dir), "--output_name", name, "--save_model_as", "safetensors",
        "--network_module", "networks.lora", "--network_dim", str(dim), "--network_alpha", str(max(1, dim // 2)),
        "--network_train_unet_only",
        "--learning_rate", str(lr), "--unet_lr", str(lr),
        "--optimizer_type", "AdamW", "--lr_scheduler", "cosine",
        "--max_train_epochs", str(epochs), "--save_every_n_epochs", "2",
        "--mixed_precision", "bf16", "--save_precision", "fp16",
        "--gradient_checkpointing", "--sdpa",
        "--cache_latents", "--cache_latents_to_disk", "--cache_text_encoder_outputs",
        "--no_half_vae", "--min_snr_gamma", "5",
        "--seed", "42", "--max_data_loader_n_workers", "0",
        "--logging_dir", str(log_dir),
    ]


def run_training(repo_root: Path, cmd: list[str]) -> int:
    for need in (repo_root / "venv-train" / "bin" / "accelerate", repo_root / "sd-scripts"):
        if not need.exists():
            sys.exit(f"{need} がありません。先に  bash scripts/04_install_lora_trainer.sh  を実行してください。")
    # ROCm on WSL の環境変数を env.sh から読み込んだうえで実行する
    shell = (
        f"export VENV_DIR={shlex.quote(str(repo_root / 'venv-train'))}; "
        f"source {shlex.quote(str(repo_root / 'scripts' / 'env.sh'))}; "
        "export TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL=1 MIOPEN_FIND_MODE=FAST; "
        f"cd {shlex.quote(str(repo_root / 'sd-scripts'))} && exec " + " ".join(shlex.quote(c) for c in cmd)
    )
    return subprocess.call(["bash", "-c", shell])
