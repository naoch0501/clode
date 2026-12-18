"""描いた絵を動画にする（Wan 2.2 TI2V 5B を ComfyUI で動かす）。"""
from __future__ import annotations

import random
import shlex
import time
from pathlib import Path

from PIL import Image

from . import safety

# config.yaml に video: の欄がないときの値
DEFAULTS = {
    "workflow": "workflows/wan22_i2v.json",
    "model": "wan2.2_ti2v_5B_fp16.safetensors",
    "vae": "wan2.2_vae.safetensors",
    "text_encoder": "umt5_xxl_fp8_e4m3fn_scaled.safetensors",
    "fps": 24,
    "steps": 20,
    "cfg": 5.0,
    "shift": 8.0,
    "long_side": 832,
    "timeout": 3600,
    "positive": "adult woman, anime illustration, smooth motion, consistent character",
    "negative": ("blurry, low quality, worst quality, static, still image, distorted face, deformed hands, "
                 "extra limbs, extra fingers, flickering, morphing, jpeg artifacts, text, watermark, "
                 "crying, tears, scared, fear"),
}


def settings(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("video") or {})}


def video_size(width: int, height: int, long_side: int = 832) -> tuple[int, int]:
    """元の絵の縦横比のまま、長い辺を long_side にして、32 の倍数にそろえる。"""
    scale = long_side / max(width, height)
    def r32(v: float) -> int:
        return max(32, int(round(v * scale / 32)) * 32)
    return r32(width), r32(height)


def frame_count(seconds: float, fps: int = 24) -> int:
    """Wan は「4 の倍数 + 1」コマ。"""
    n = max(1, round(seconds * fps / 4))
    return n * 4 + 1


def source_rating(image: Path) -> str:
    """元の絵のフォルダの prompt.txt に -r r18 があれば r18。"""
    from .ui import rerun_line
    try:
        line = rerun_line((image.parent / "prompt.txt").read_text(encoding="utf-8", errors="replace"))
        args = shlex.split(line)
    except (OSError, ValueError):
        return "general"
    for i, a in enumerate(args[:-1]):
        if a in ("-r", "--rating"):
            return args[i + 1]
    return "general"


def build_prompts(motion: str, s: dict, rating: str) -> tuple[str, str]:
    pos = ", ".join(p for p in (safety.FORCED_POSITIVE, s["positive"], "nsfw" if rating == "r18" else "", motion) if p)
    neg = ", ".join(p for p in (safety.FORCED_NEGATIVE, s["negative"], "nsfw, nude" if rating != "r18" else "") if p)
    return pos, neg


def out_name(image: Path, seed: int) -> Path:
    return image.parent / f"{image.stem}_video_{seed}.mp4"


def cmd_video(args, cfg, make_provider, rerun) -> None:
    image = Path(args.image).resolve()
    if not image.is_file():
        raise FileNotFoundError(2, "絵が見つかりません", str(image))
    safety.check_reference_image(image)
    motion = " ".join(args.motion.split())
    if not motion:
        raise SystemExit("-m に動きを書いてください（英語の文。例: she smiles and waves her hand）。")
    safety.check_prompt(motion, "motion")
    if not 1 <= args.seconds <= 8:
        raise SystemExit("--seconds は 1〜8 にしてください（おすすめは 3）。")

    s = settings(cfg)
    rating = args.rating or source_rating(image)
    with Image.open(image) as im:
        width, height = video_size(*im.size, int(s["long_side"]))
    length = frame_count(args.seconds, int(s["fps"]))
    seed = args.seed if args.seed is not None else random.randint(0, 2**31 - 1)
    positive, negative = build_prompts(motion, s, rating)

    provider = make_provider({**cfg, "comfyui": {**cfg.get("comfyui", {}),
                                                 "timeout": max(int(cfg.get("comfyui", {}).get("timeout", 600)),
                                                                int(s["timeout"]))}})
    try:   # 画像用のモデルを VRAM から出して、動画のモデルの場所を空ける
        provider.session.post(f"{provider.url}/free", json={"unload_models": True, "free_memory": True}, timeout=10)
    except Exception:  # noqa: BLE001
        pass

    wf_path = Path(s["workflow"])
    if not wf_path.is_absolute():
        wf_path = Path(__file__).resolve().parent.parent / wf_path
    values = {"video_model": s["model"], "video_vae": s["vae"], "text_encoder": s["text_encoder"],
              "shift": float(s["shift"]), "width": width, "height": height, "length": length,
              "fps": float(s["fps"]), "seed": seed, "steps": args.steps or int(s["steps"]),
              "cfg": args.cfg if args.cfg is not None else float(s["cfg"]),
              "positive": positive, "negative": negative, "start_image": provider.upload(image)}
    print(f"[1/1] 動画を作っています: {width}×{height}、{length} コマ（約 {args.seconds:g} 秒）、seed {seed}")
    print("  初めての 1 本は、モデルの読み込みで特に時間がかかります。")
    t0 = time.time()
    outs = provider.generate(wf_path, values, [])
    videos = [b for b in outs if _is_video(b)] or outs
    if not videos:
        raise SystemExit("ComfyUI から動画が返ってきませんでした。ComfyUI の画面のエラーを確認してください。")
    path = out_name(image, seed)
    path.write_bytes(videos[0])
    argv = ["video", "-i", str(args.image), "-m", motion, "--seconds", f"{args.seconds:g}", "--seed", str(seed)]
    with (image.parent / "video.txt").open("a", encoding="utf-8") as f:
        f.write(f"{path.name}\n{rerun(argv)}\n\n")
    print(f"保存: {path}  （{time.time() - t0:.0f} 秒）")
    print(f"\nフォルダ: {path.parent}")


def _is_video(data: bytes) -> bool:
    return data[4:8] == b"ftyp" or data[:4] == b"\x1aE\xdf\xa3"   # mp4 / webm

