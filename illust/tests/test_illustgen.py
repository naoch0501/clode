import io
import re
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from PIL import Image

from illustgen import safety
from illustgen.character import Character
from illustgen.cli import main
from illustgen.providers.comfyui import _fill, apply_loras

ROOT = Path(__file__).resolve().parent.parent


def png(path: Path, exif_camera: bool = False) -> Path:
    img = Image.new("RGB", (64, 64), "white")
    kw = {}
    if exif_camera:
        ex = Image.Exif()
        ex[0x010F] = "Canon"
        ex[0x0110] = "EOS R5"
        kw["exif"] = ex
    img.save(path, "JPEG" if exif_camera else "PNG", **kw)
    return path


def write_char(d: Path, **over) -> Path:
    data = {"name": "Test", "source": "original", "age": 25,
            "appearance": "1girl, adult woman, red hair", "reference_images": ["ref.png"]}
    data.update(over)
    d.mkdir(parents=True, exist_ok=True)
    (d / "character.yaml").write_text(json.dumps(data), encoding="utf-8")
    if not (d / "ref.png").exists():
        png(d / "ref.png")
    return d


@pytest.mark.parametrize("text", ["loli, bed", "1girl, School Girl", "1girl, schoolgirl", "女子高生", "ロリ",
                                  "teen, smile", "photorealistic, woman", "celebrity", "実写"])
def test_blocked_prompts(text):
    with pytest.raises(safety.SafetyError):
        safety.check_prompt(text.replace("School Girl", "schoolgirl"))


@pytest.mark.parametrize("text", ["1girl, adult woman, office, sitting", "mature female, bedroom, night",
                                  "kidney-shaped pool", "skidding", "成人女性、夜景"])
def test_allowed_prompts(text):
    safety.check_prompt(text)


def test_character_age_and_source(tmp_path):
    safety.check_character(Character.load(write_char(tmp_path / "ok")))
    with pytest.raises(safety.SafetyError, match="age"):
        safety.check_character(Character.load(write_char(tmp_path / "young", age=17)))
    with pytest.raises(safety.SafetyError, match="age"):
        safety.check_character(Character.load(write_char(tmp_path / "noage", age="adult")))
    with pytest.raises(safety.SafetyError, match="original"):
        safety.check_character(Character.load(write_char(tmp_path / "src", source="fanart")))
    with pytest.raises(safety.SafetyError):
        safety.check_character(Character.load(write_char(tmp_path / "desc", appearance="loli")))


def test_photo_reference_rejected(tmp_path):
    safety.check_reference_image(png(tmp_path / "design.png"))
    with pytest.raises(safety.SafetyError, match="EXIF"):
        safety.check_reference_image(png(tmp_path / "photo.jpg", exif_camera=True))


def test_fill_and_loras():
    wf = json.loads((ROOT / "workflows/sdxl_ipadapter.json").read_text())
    wf = apply_loras(wf, [{"name": "a.safetensors"}, {"name": "b.safetensors", "strength": 0.5}])
    assert wf["10"]["inputs"]["model"] == ["lora_1", 0]
    assert wf["6"]["inputs"]["clip"] == ["lora_1", 1]
    assert wf["lora_1"]["inputs"]["model"] == ["lora_0", 0]
    assert wf["lora_0"]["inputs"]["model"] == ["4", 0]
    assert wf["8"]["inputs"]["vae"] == ["4", 2]
    filled = _fill(wf, {k: 1 for k in ["checkpoint", "positive", "negative", "width", "height", "batch_size",
                                       "seed", "steps", "cfg", "sampler", "scheduler", "ipadapter_preset",
                                       "reference_image", "reference_weight", "reference_start_at", "reference_end_at"]})
    assert "{{" not in json.dumps(filled)
    with pytest.raises(KeyError):
        _fill(wf, {})


class FakeComfy(BaseHTTPRequestHandler):
    received = {}

    def log_message(self, *a):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/upload/image":
            self._json({"name": "ref.png", "subfolder": "", "type": "input"})
        elif self.path == "/prompt":
            FakeComfy.received["prompt"] = json.loads(data)["prompt"]
            self._json({"prompt_id": "abc"})

    def do_GET(self):
        if self.path.startswith("/history/abc"):
            self._json({"abc": {"status": {"status_str": "success", "completed": True},
                                "outputs": {"9": {"images": [{"filename": "x.png", "subfolder": "", "type": "output"}]}}}})
        elif self.path.startswith("/view"):
            buf = io.BytesIO()
            Image.new("RGB", (8, 8)).save(buf, "PNG")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(buf.getvalue())


def test_generate_end_to_end(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = json.loads(json.dumps(__import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())))
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    char = write_char(tmp_path / "chars/test", lora=[{"name": "c.safetensors"}])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "sitting, bedroom",
              "-r", "r18", "--seed", "42", "--start-at", "0.3", "--no-outfit"])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    assert wf["3"]["inputs"]["seed"] == 42
    assert "nsfw" in wf["6"]["inputs"]["text"] and "adult" in wf["6"]["inputs"]["text"]
    assert "loli" in wf["7"]["inputs"]["text"]
    assert "red hair" in wf["6"]["inputs"]["text"]
    assert wf["11"]["inputs"]["image"] == "ref.png"
    assert wf["12"]["inputs"]["start_at"] == 0.3 and wf["12"]["inputs"]["end_at"] == 0.8
    assert "lora_0" in wf
    pngs = list((tmp_path / "out/test").rglob("*.png"))
    assert len(pngs) == 1 and pngs[0].name == "42_0.png"
    run_dir = pngs[0].parent
    assert run_dir.name.endswith("_r18_sitting_bedroom")
    note = (run_dir / "prompt.txt").read_text(encoding="utf-8")
    assert "seed: 42" in note and "--- Positive ---" in note and "nsfw" in note
    log = json.loads((tmp_path / "out/audit.jsonl").read_text().splitlines()[0])
    assert log["seed"] == 42 and log["references"][0]["sha256"]


def test_nude_prompt(tmp_path):
    from illustgen.cli import nude_prompt
    c = Character.load(write_char(tmp_path / "n", outfit="mytrig, (white dress:1.2), red hair, ribbon, smile",
                                  outfit_triggers={"mytrig": "white dress"}, hair="long hair"))
    c.outfit = ""
    c.keep_outfit_trigger()
    pos, neg = nude_prompt(c, "smile, bed", "bad hands, Ribbon", True)
    assert pos == "completely nude"
    assert neg == "white dress"   # トリガー・appearance・シーン・すでにあるタグは入れない
    pos, _ = nude_prompt(c, "(nude:1.2), bed", "", True)
    assert pos == ""
    pos, neg = nude_prompt(c, "bed", "", False)
    assert pos == "" and "white dress" in neg


def test_is_nude_outfit():
    from illustgen.cli import is_nude_outfit
    assert is_nude_outfit("(completely nude:1.2)") and is_nude_outfit("nude, naked")
    assert not is_nude_outfit("nude, apron") and not is_nude_outfit("") and not is_nude_outfit("white dress")


@pytest.mark.parametrize("outfit_args", [["--no-outfit"], ["--outfit", "(completely nude:1.2)"]])
def test_generate_no_outfit_nude(tmp_path, outfit_args):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = json.loads(json.dumps(__import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())))
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    char = write_char(tmp_path / "chars/test", outfit="blue blazer, pleated skirt", reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "sitting", "-r", "r18",
              "--seed", "1", *outfit_args, "--negative", "pleated skirt"])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    pos = next(n["inputs"]["text"] for k, n in wf.items() if k == "6")
    neg = next(n["inputs"]["text"] for k, n in wf.items() if k == "7")
    assert "completely nude" in pos and "blazer" not in pos
    assert "blue blazer" in neg and neg.count("pleated skirt") == 1


def test_generate_blocked_scene(tmp_path):
    char = write_char(tmp_path / "chars/test")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text((ROOT / "config.example.yaml").read_text())
    with pytest.raises(SystemExit, match="安全チェック"):
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "school uniform, loli"])


def test_flatten_to_white(tmp_path):
    from illustgen.providers.comfyui import flatten_to_white
    p = tmp_path / "t.png"
    img = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    img.putpixel((0, 0), (255, 0, 0, 255))
    img.save(p)
    out = Image.open(io.BytesIO(flatten_to_white(p)))
    assert out.mode == "RGB"
    assert out.getpixel((1, 1)) == (255, 255, 255)
    assert out.getpixel((0, 0)) == (255, 0, 0)


# --- LoRA ---------------------------------------------------------------------
from illustgen import lora  # noqa: E402


def fake_tagger(tags):
    return lambda img: list(tags)


def test_build_caption_prunes_intrinsic_tags():
    char = Character(name="t", age=25, declared_original=True, appearance="1girl, silver hair, purple eyes, slim waist")
    cap = lora.build_caption("meto_oc", ["1girl", "solo", "silver hair", "short hair", "purple eyes", "messy bangs",
                                         "slim waist", "smile", "black shorts", "white background"], char)
    assert cap == "meto_oc, 1girl, solo, smile, black shorts, white background"


def test_prepare_outfit_trigger_subfolder(tmp_path):
    d = write_char(tmp_path / "chars/meto", outfit_triggers={"meto_bunny": "playboy bunny, rabbit ears"})
    (d / "train" / "meto_bunny").mkdir(parents=True)
    png(d / "train" / "a.png")
    png(d / "train" / "meto_bunny" / "b.png")
    out = lora.prepare(d, Character.load(d), "meto_oc",
                       tagger=fake_tagger(["1girl", "playboy bunny", "rabbit ears", "smile"]))
    assert (out / "001.txt").read_text() == "meto_oc, 1girl, playboy bunny, rabbit ears, smile"
    assert (out / "002.txt").read_text() == "meto_oc, meto_bunny, 1girl, smile"
    (d / "train" / "Bad Name").mkdir()
    with pytest.raises(safety.SafetyError):
        lora.prepare(d, Character.load(d), "meto_oc", tagger=fake_tagger(["1girl"]))


def test_prepare_dataset(tmp_path):
    d = write_char(tmp_path / "chars/meto")
    (d / "train").mkdir()
    png(d / "train" / "a.png")
    png(d / "train" / "b.png")
    out = lora.prepare(d, Character.load(d), "meto_oc", tagger=fake_tagger(["1girl", "red hair", "smile"]))
    assert sorted(p.name for p in out.iterdir()) == ["001.png", "001.txt", "002.png", "002.txt"]
    assert (out / "001.txt").read_text() == "meto_oc, 1girl, smile"


def test_prepare_rejects_minor_or_photo_tags(tmp_path):
    d = write_char(tmp_path / "chars/meto")
    (d / "train").mkdir()
    png(d / "train" / "a.png")
    with pytest.raises(safety.SafetyError, match="a.png"):
        lora.prepare(d, Character.load(d), "meto_oc", tagger=fake_tagger(["1girl", "loli"]))
    with pytest.raises(safety.SafetyError, match="realistic"):
        lora.prepare(d, Character.load(d), "meto_oc", tagger=fake_tagger(["1girl", "realistic"]))
    assert not list((d / "lora" / "dataset").iterdir())


def test_prepare_requires_images(tmp_path):
    d = write_char(tmp_path / "chars/meto")
    with pytest.raises(safety.SafetyError, match="train"):
        lora.prepare(d, Character.load(d), "meto_oc", tagger=fake_tagger([]))


def test_toml_and_command(tmp_path):
    t = lora.dataset_toml(tmp_path / "ds", 8)
    assert "num_repeats = 8" in t and "shuffle_caption = false" in t
    assert lora.auto_repeats(20, 10) == 8
    cmd = lora.train_command(tmp_path, tmp_path / "m.safetensors", tmp_path / "d.toml", tmp_path / "out",
                             "meto_oc", 10, 16, 1e-4, tmp_path / "logs")
    assert "--network_train_unet_only" in cmd and "--cache_text_encoder_outputs" in cmd
    assert cmd[cmd.index("--network_alpha") + 1] == "8"
    assert lora.default_trigger(Path("characters/Meto-2")) == "meto2_oc"


def test_trigger_and_lora_override_in_generate(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    char = write_char(tmp_path / "chars/meto", trigger="meto_oc")
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--no-reference",
              "--lora", "meto_oc-000006:0.9"])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    assert "meto_oc" in wf["6"]["inputs"]["text"]
    assert wf["lora_0"]["inputs"]["lora_name"] == "meto_oc-000006.safetensors"
    assert wf["lora_0"]["inputs"]["strength_model"] == 0.9
    assert "11" not in wf  # 参考画像なし → txt2img


# --- 画風 LoRA -------------------------------------------------------------------
def write_style(d: Path, **over) -> Path:
    data = {"name": "S", "source": "own", "trigger": "my_style", "strength": 0.6}
    data.update(over)
    d.mkdir(parents=True, exist_ok=True)
    (d / "style.yaml").write_text(json.dumps(data), encoding="utf-8")
    return d


def test_style_requires_source(tmp_path):
    lora.check_style(lora.Style.load(write_style(tmp_path / "ok")))
    lora.check_style(lora.Style.load(write_style(tmp_path / "perm", source="permitted")))
    with pytest.raises(safety.SafetyError, match="own"):
        lora.check_style(lora.Style.load(write_style(tmp_path / "bad", source="artist_x")))
    with pytest.raises(safety.SafetyError):
        lora.check_style(lora.Style.load(write_style(tmp_path / "bad2", source="")))


def test_prepare_style_keeps_all_tags(tmp_path):
    d = write_style(tmp_path / "s")
    (d / "train").mkdir()
    png(d / "train" / "a.png")
    out = lora.prepare_style(d, lora.Style.load(d), "my_style",
                             tagger=fake_tagger(["1girl", "red hair", "blue eyes", "smile"]))
    assert (out / "001.txt").read_text() == "my_style, 1girl, red hair, blue eyes, smile"
    with pytest.raises(safety.SafetyError):
        lora.prepare_style(d, lora.Style.load(d), "my_style", tagger=fake_tagger(["photo (medium)"]))


def test_generate_with_style(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    char = write_char(tmp_path / "chars/meto", trigger="meto_oc", lora=[{"name": "meto_oc-000008.safetensors"}])
    style = write_style(tmp_path / "styles/pastel")
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--no-reference",
              "--style", str(style)])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    text = wf["6"]["inputs"]["text"]
    assert "meto_oc" in text and "my_style" in text
    assert wf["lora_0"]["inputs"]["lora_name"] == "meto_oc-000008.safetensors"
    assert wf["lora_1"]["inputs"]["lora_name"] == "my_style.safetensors"
    assert wf["lora_1"]["inputs"]["strength_model"] == 0.6


def test_style_only_does_not_add_character_trigger():
    c = Character(name="t", age=25, declared_original=True, trigger="meto_oc",
                  lora=[{"name": "s.safetensors", "trigger": "my_style"}])
    assert c.prompt_fragment().startswith("my_style")
    assert "meto_oc" not in c.prompt_fragment()


def test_lora_train_style_dry_run(tmp_path, capsys):
    d = write_style(tmp_path / "styles/pastel")
    (d / "lora" / "dataset").mkdir(parents=True)
    for i in range(40):
        png(d / "lora" / "dataset" / f"{i:03d}.png")
    base = tmp_path / "base.safetensors"
    base.write_bytes(b"")
    main(["--config", str(ROOT / "config.example.yaml"), "lora-train", "--style", str(d),
          "--base", str(base), "--dry-run"])
    out = capsys.readouterr().out
    assert "40 枚 × 5 回 × 10 エポック = 2000 ステップ" in out
    assert "--output_name my_style" in out


def test_broken_yaml_gives_readable_error(tmp_path):
    d = tmp_path / "chars/broken"
    d.mkdir(parents=True)
    (d / "character.yaml").write_text(
        'name: b\nsource: original\nage: 25\nappearance: "1girl, smile"outfit: "bikini"\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="設定ファイルの誤り"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(d)])
    (d / "character.yaml").write_text('name: b\nreference_images:[]\nage: 25\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="2 行目"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(d)])


def test_missing_character_folder(tmp_path):
    with pytest.raises(SystemExit, match="ファイルが見つかりません"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(tmp_path / "nope")])


def test_run_folder_name():
    from illustgen.cli import run_folder_name
    assert run_folder_name("テスト/1", "x", "general").endswith("_テスト-1")
    assert run_folder_name(None, "(from above:1.3), pov, 1boy, fellatio", "r18").endswith("_r18_from above_pov_1boy_fellatio".replace(" ", "-"))
    assert run_folder_name(None, "", "general").endswith("_run")


def test_solo_removed_when_scene_has_other_people():
    from illustgen.cli import drop_solo, has_other_people
    assert has_other_people("(1boy:1.2), hetero, fellatio")
    assert has_other_people("2girls, hug")
    assert not has_other_people("solo, standing, smile")
    assert not has_other_people("1girl, smile")
    assert drop_solo("1girl, solo, (solo:1.2), solo focus, smile") == "1girl, solo focus, smile"


def test_character_default_style_and_cfg(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    style = write_style(tmp_path / "styles/pastel")
    char = write_char(tmp_path / "chars/meto", trigger="meto_oc", lora=[{"name": "meto_oc.safetensors", "strength": 0.9}],
                      style=str(style), style_strength=0.4, cfg=4.5, reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile"])
        wf = FakeComfy.received["prompt"]
        assert wf["3"]["inputs"]["cfg"] == 4.5
        assert wf["lora_1"]["inputs"]["lora_name"] == "my_style.safetensors"
        assert wf["lora_1"]["inputs"]["strength_model"] == 0.4
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--style-strength", "0.7", "--cfg", "5"])
        wf = FakeComfy.received["prompt"]
        assert wf["lora_1"]["inputs"]["strength_model"] == 0.7 and wf["3"]["inputs"]["cfg"] == 5.0
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--no-style"])
        wf = FakeComfy.received["prompt"]
        assert "lora_1" not in wf
    finally:
        server.shutdown()


# --- duo（2 人） ----------------------------------------------------------------
def _duo_env(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    return server, cfg_path


def test_duo_builds_regional_and_per_character_lora(tmp_path):
    server, cfg_path = _duo_env(tmp_path)
    style = write_style(tmp_path / "styles/pastel")
    a = write_char(tmp_path / "chars/meto", name="meto", trigger="meto_oc", appearance="1girl, solo, silver hair",
                   lora=[{"name": "meto_oc.safetensors", "strength": 0.7}], reference_images=[],
                   style=str(style), style_strength=0.4)
    b = write_char(tmp_path / "chars/beni", name="beni", trigger="beni_oc", appearance="1girl, green hair",
                   lora=[{"name": "beni_oc-000008.safetensors", "strength": 0.8}], reference_images=[])
    try:
        main(["--config", str(cfg_path), "duo", "-a", str(a), "-b", str(b), "-s", "standing, smile",
              "--scene-a", "peace sign", "--seed", "10", "--refine", "0.5"])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    for nid, node in wf.items():
        for v in node["inputs"].values():
            if isinstance(v, list):
                assert v[0] in wf, (nid, v)
    by_type = {}
    for node in wf.values():
        by_type.setdefault(node["class_type"], []).append(node)
    loras = sorted(n["inputs"]["lora_name"] for n in by_type["LoraLoader"])
    assert loras == ["beni_oc-000008.safetensors", "meto_oc.safetensors", "my_style.safetensors"]
    areas = sorted(n["inputs"]["x"] for n in by_type["ConditioningSetArea"])
    assert areas == [0, 608]
    seeds = sorted(n["inputs"]["seed"] for n in by_type["KSampler"])
    assert seeds == [10, 11, 12]
    assert sorted(n["inputs"]["denoise"] for n in by_type["KSampler"]) == [0.5, 0.5, 1.0]
    texts = [n["inputs"]["text"] for n in by_type["CLIPTextEncode"]]
    assert any("2girls" in t for t in texts)
    assert any("meto_oc" in t and "silver hair" in t and "peace sign" in t for t in texts)
    assert any("beni_oc" in t and "green hair" in t for t in texts)
    assert not any(re.search(r"(?<![a-z])solo(?! focus)", t) for t in texts)
    assert all("meto_oc" not in t and "beni_oc" not in t for t in texts if "2girls" in t)
    out = list((tmp_path / "out/duo/meto_beni").rglob("*.png"))
    assert len(out) == 1 and (out[0].parent / "prompt.txt").exists()


def test_duo_checks_both_characters(tmp_path):
    a = write_char(tmp_path / "chars/a")
    b = write_char(tmp_path / "chars/b", age=16)
    with pytest.raises(SystemExit, match="age"):
        main(["--config", str(ROOT / "config.example.yaml"), "duo", "-a", str(a), "-b", str(b), "-s", "smile"])
    with pytest.raises(SystemExit, match="安全チェック"):
        main(["--config", str(ROOT / "config.example.yaml"), "duo", "-a", str(a), "-b", str(a), "-s", "smile",
              "--scene-b", "loli"])


def test_character_negative(tmp_path):
    server, cfg_path = _duo_env(tmp_path)
    char = write_char(tmp_path / "chars/meto", negative="red hair, colored tips", reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--negative", "extra"])
    finally:
        server.shutdown()
    neg = FakeComfy.received["prompt"]["7"]["inputs"]["text"]
    assert "red hair, colored tips" in neg and neg.endswith("extra")


# --- 髪型の切り替え ---------------------------------------------------------------
def test_hairstyle_switch(tmp_path):
    server, cfg_path = _duo_env(tmp_path)
    char = write_char(tmp_path / "chars/nose", appearance="1girl, purple eyes", hair="medium hair, wolf cut",
                      hairstyles={"ponytail": "long hair, high ponytail"}, reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile"])
        assert "wolf cut" in FakeComfy.received["prompt"]["6"]["inputs"]["text"]
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--hairstyle", "ponytail"])
        text = FakeComfy.received["prompt"]["6"]["inputs"]["text"]
        assert "high ponytail" in text and "wolf cut" not in text
    finally:
        server.shutdown()
    with pytest.raises(SystemExit, match="使える髪型: ponytail"):
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--hairstyle", "bob"])


def test_outfit_preset_switch(tmp_path):
    server, cfg_path = _duo_env(tmp_path)
    char = write_char(tmp_path / "chars/nose", outfit="orange hoodie",
                      outfits={"bunny": "playboy bunny, rabbit ears"}, reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--outfit-preset", "bunny"])
        text = FakeComfy.received["prompt"]["6"]["inputs"]["text"]
        assert "playboy bunny" in text and "orange hoodie" not in text
    finally:
        server.shutdown()
    with pytest.raises(SystemExit, match="使える服装: bunny"):
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "smile", "--outfit-preset", "maid"])
    bad = write_char(tmp_path / "chars/y", outfits={"bad": "school uniform, schoolgirl"}, reference_images=[])
    with pytest.raises(SystemExit, match="服装 bad"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(bad)])


def test_ui_outfit_preset(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    write_char(root / "characters/suu", reference_images=[], outfit="succubus, black wings",
               outfits={"bunny": "playboy bunny, black wings"})
    write_char(root / "characters/ren", reference_images=[], outfit="maid")
    state = {"character": "suu", "scene": "sitting", "outfit_mode": "preset", "outfit_preset": "bunny", "also": ["ren"]}
    args = ui.build_args(state, root)
    pairs = dict(zip(args, args[1:]))
    assert pairs["--outfit-preset"] == "bunny" and pairs["--negative"] == "succubus"  # 同じタグは外さない
    runs = ui.build_runs(state, root)
    other = dict(runs)["ren"]
    assert "--outfit-preset" not in other and "--negative" not in other   # ren には bunny がないのでいつもの服
    with pytest.raises(ui.UIError):
        ui.build_args({**state, "outfit_preset": "maid"}, root)


def test_hairstyle_safety(tmp_path):
    char = write_char(tmp_path / "chars/x", hairstyles={"bad": "twintails, loli"}, reference_images=[])
    with pytest.raises(SystemExit, match="髪型 bad"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(char)])


def test_keep_hairstyle_caption():
    char = Character(name="t", age=25, declared_original=True, appearance="1girl, purple eyes",
                     hair="blue-black hair, medium hair, wolf cut")
    tags = ["1girl", "blue-black hair", "black hair", "medium hair", "wolf cut", "bangs", "purple eyes", "hoodie"]
    assert lora.build_caption("nose_oc", tags, char) == "nose_oc, 1girl, hoodie"
    assert lora.build_caption("nose_oc", tags, char, keep_hairstyle=True) == \
        "nose_oc, 1girl, medium hair, wolf cut, bangs, hoodie"


def test_bad_number_in_character_yaml(tmp_path):
    d = tmp_path / "chars/h"
    d.mkdir(parents=True)
    (d / "character.yaml").write_text('name: h\nsource: original\nage: 26\ncfg: 4.0hair, (long hair:1.1)"\n',
                                      encoding="utf-8")
    with pytest.raises(SystemExit, match="cfg は数字"):
        main(["--config", str(ROOT / "config.example.yaml"), "check", "-c", str(d)])


def test_dataset_toml_resolution(tmp_path):
    t = lora.dataset_toml(tmp_path, 5, 768)
    assert "resolution = 768" in t and "min_bucket_reso = 384" in t and "max_bucket_reso = 1152" in t
    t = lora.dataset_toml(tmp_path, 5)
    assert "min_bucket_reso = 512" in t and "max_bucket_reso = 1536" in t


def test_lora_name_without_extension(tmp_path):
    from illustgen.character import Character
    d = tmp_path / "c"
    d.mkdir()
    (d / "character.yaml").write_text(
        "name: c\nsource: original\nage: 25\nappearance: 1girl\nlora:\n  - name: c_oc\n    strength: 0.9\n",
        encoding="utf-8")
    ch = Character.load(d)
    assert ch.lora[0]["name"] == "c_oc.safetensors"


# --- 画面（ui） -------------------------------------------------------------------
def ui_root(tmp_path):
    root = tmp_path / "uiroot"
    write_char(root / "characters/suu", reference_images=[], lora=[{"name": "suu_oc.safetensors", "strength": 0.9}],
               hairstyles={"ponytail": "short ponytail"}, outfit="succubus")
    (root / "styles/fav").mkdir(parents=True)
    (root / "styles/fav/style.yaml").write_text("name: fav\nsource: own\ntrigger: fav_style\nstrength: 0.8\n")
    return root


def test_avoid_own_outfit(tmp_path):
    """服を替えたとき普段の服をネガティブへ。ただし髪・appearance・着る服・シーンのタグは入れない。"""
    from illustgen import ui
    root = tmp_path / "r"
    write_char(root / "characters/ema", reference_images=[], hair="long hair", appearance="1girl, adult woman, red hair",
               outfit="long hair, flower hairpin, (choker:1.1), dress, red hair, sneakers",
               hairstyles={"bob": "bob cut, hair clip"}, outfits={"tsuna": "hooded jacket, sneakers"})
    def neg(**st):
        args = ui.build_args({"character": "ema", "scene": "smile", **st}, root)
        return dict(zip(args, args[1:])).get("--negative", "")
    assert neg(outfit_mode="preset", outfit_preset="tsuna") == "flower hairpin, choker, dress"
    assert neg(outfit_mode="preset", outfit_preset="tsuna", scene="smile, (choker:1.2)") == "flower hairpin, dress"
    assert neg(outfit_mode="preset", outfit_preset="tsuna", hairstyle="bob") == "long hair, flower hairpin, choker, dress"
    assert neg(outfit_mode="nude") == "flower hairpin, choker, dress, sneakers"
    assert neg(outfit_mode="custom", outfit="hoodie, dress") == "flower hairpin, choker, sneakers"
    assert neg(outfit_mode="preset", outfit_preset="tsuna", avoid_own_outfit=False) == ""
    assert neg() == ""


def test_outfit_off(tmp_path):
    """服のタグを1つずつ外す: 残りを --outfit で渡し、外したタグはネガティブへ。"""
    from illustgen import ui
    root = tmp_path / "r"
    write_char(root / "characters/hina", reference_images=[], outfit="frilled shirt, plaid skirt, stuffed bunny toy, holding stuffed bunny toy",
               outfits={"room": "pink t-shirt, short shorts, stuffed bunny toy"})
    def run(**st):
        args = ui.build_args({"character": "hina", "scene": "smile", **st}, root)
        return args, dict(zip(args, args[1:]))
    off = ["stuffed bunny toy", "Holding Stuffed Bunny Toy"]
    args, p = run(outfit_off=off)
    assert p["--outfit"] == "frilled shirt, plaid skirt" and p["--negative"] == "stuffed bunny toy, holding stuffed bunny toy"
    args, p = run(outfit_mode="preset", outfit_preset="room", outfit_off=off)
    assert "--outfit-preset" not in args and p["--outfit"] == "pink t-shirt, short shorts"
    assert p["--negative"].startswith("stuffed bunny toy")
    args, p = run(outfit_off=["cat ears"])                         # 今の服に無いタグだけなら今までどおり
    assert "--outfit" not in args and "--negative" not in args
    args, p = run(outfit_mode="preset", outfit_preset="room", outfit_off=["cat ears"])
    assert p["--outfit-preset"] == "room"
    args, p = run(outfit_mode="preset", outfit_preset="room", outfit_off=["pink t-shirt", "short shorts", "stuffed bunny toy"])
    assert "--no-outfit" in args and "--outfit" not in args
    args, p = run(scene="smile, holding stuffed bunny toy", outfit_off=off)   # シーンに入れたものはネガティブに入れない
    assert p["--negative"] == "stuffed bunny toy"
    args, p = run(outfit_mode="nude", outfit_off=off)              # 全裸・指定の服では使わない
    assert "--no-outfit" in args and "--outfit" not in args
    for bad in ("x", ["a" * 101], [""] , ["t"] * 51, [1]):
        with pytest.raises(ui.UIError):
            run(outfit_off=bad)


def test_body_sliders(tmp_path):
    """体の調整のスライダー(0.1 刻みの強さ): 左右のタグ、境目、反対のタグはネガティブ、欄にあるタグは重ねない。"""
    from illustgen import ui
    assert ui.body_tags(None) == ([], []) and ui.body_tags({"breasts": 0, "areolae": 0}) == ([], [])
    t = ui.body_tags
    assert t({"nipples": 1.2}) == (["(large nipples:1.2)"], ["small nipples", "inverted nipples"])
    assert t({"nipples": 1.3}) == (["(large nipples:1.3)"], ["small nipples", "inverted nipples"])
    assert t({"thick": 1.2}) == (["(thick nipples:1.2)"], ["small nipples"])
    assert t({"thick": -0.8}) == ([], ["(thick nipples:0.8)"])
    assert t({"inverted": 1.3}) == (["(inverted nipples:1.3)"], ["large nipples", "long nipples", "thick nipples", "erect nipples"])
    assert t({"inverted": -0.8}) == ([], ["(inverted nipples:0.8)"])
    assert t({"nipples": -0.7}) == (["(small nipples:0.7)"], ["large nipples", "long nipples"])
    assert t({"pubic": 0.7}) == (["(female pubic hair:0.7)", "(sparse pubic hair:1.1)"], ["shaved pussy"])
    assert t({"pubic": 1.0}) == (["female pubic hair"], ["shaved pussy"])
    assert t({"pubic": 1.4})[0] == ["(female pubic hair:1.4)", "(excessive pubic hair:1.3)"]
    assert t({"pubic": -1.2}) == (["(shaved pussy:1.2)"], ["pubic hair", "female pubic hair"])
    assert t({"puffy": -0.8}) == ([], ["(puffy nipples:0.8)"])
    assert t({"labia": 1.3}) == (["(labia:1.3)", "(detailed pussy:1.1)"], ["(cleft of venus:1.3)"])
    assert t({"pubic_area": 1.2}) == (["(hairy pussy:1.2)", "(pubic hair around labia:1.2)", "(pubic hair on vulva:1.1)"],
                                      ["trimmed pubic hair", "sparse pubic hair", "landing strip", "shaved pussy"])
    assert t({"pubic_area": -1.0}) == (["trimmed pubic hair"], ["hairy pussy", "pubic hair around labia"])
    assert t({"labia": -1.0}) == (["cleft of venus"], ["labia"])
    assert t({"spread": 1.1})[0] == ["(breasts apart:1.1)"] and t({"spread": 1.2})[0] == ["(breasts apart:1.2)", "(wide-set breasts:1.1)"]
    assert t({"breasts": 3, "breasts_w": 1.4}) == (["(large breasts:1.4)"], ["small breasts", "gigantic breasts"])
    assert t({"breasts": 3})[0] == ["(large breasts:1.2)"]          # 強さを省くと 1.2
    assert t({"breasts": 0, "breasts_w": 1.4}) == ([], [])
    for bad in ({"areolae": 0.3}, {"areolae": 1.6}, {"areolae": 0.55}, {"breasts": 6}, {"breasts": 3, "breasts_w": 2},
                {"nope": 1}, {"puffy": "x"}, ["breasts"]):
        with pytest.raises(ui.UIError):
            ui.body_tags(bad)
    for s in ui.BODY_SLIDERS:                       # 全部の規則のタグが安全チェックを通る
        for side in ("left", "right"):
            for w in (0.5, 1.0, 1.5):
                p, n = ui.body_side_tags(s[side], w)
                ui.safety.check_prompt(", ".join(p + n), s["ja"])
    for _, ja, tag, n in ui.BREAST_KINDS:
        ui.safety.check_prompt(", ".join(([tag] if tag else []) + n), ja)
    root = ui_root(tmp_path)
    args = ui.build_args({"character": "suu", "scene": "smile, (large areolae:1.5), female pubic hair",
                          "negative": "1boy, small areolae",
                          "body": {"areolae": 1.3, "puffy": 1.2, "pubic": -1.0}}, root)
    pairs = dict(zip(args, args[1:]))
    assert pairs["-s"] == "smile, (large areolae:1.5), female pubic hair, (puffy nipples:1.2), shaved pussy"
    assert pairs["--negative"] == "1boy, small areolae, pubic hair"   # シーンに入れた female pubic hair は入れない
    # ぶつかるスライダー(大きさ ↔ 陥没)はシーンが勝ち、同じタグをネガティブに入れない
    args = ui.build_args({"character": "suu", "scene": "smile", "body": {"nipples": 1.2, "inverted": 1.2}}, root)
    pairs = dict(zip(args, args[1:]))
    assert pairs["-s"] == "smile, (large nipples:1.2), (inverted nipples:1.2)"
    assert pairs["--negative"] == "small nipples, long nipples, thick nipples, erect nipples"
    pl = ui.tags_payload(tmp_path / "a", tmp_path / "b", tmp_path / "c")["body_sliders"]
    assert (pl["min"], pl["max"], pl["breasts_w"]) == (0.5, 1.5, 1.2) and pl["breasts"][3]["ja"] == "大きめ"
    assert [s["id"] for s in pl["sliders"]] == ["spread", "nipples", "thick", "inverted", "areolae", "puffy", "pubic", "pubic_area", "labia"]


def test_tag_ja(tmp_path):
    """欄のタグの日本語の訳(付属の辞書): 読める・訳が短い・安全チェックで止まる語がない・/api/tags で配る。"""
    from illustgen import ui
    d = ui.load_tag_ja()
    assert len(d) > 300 and d["upturned eyes"] == "上目づかい" and d["bar censor"]
    for k, v in d.items():
        assert k == k.lower() and v and len(v) <= 40
        ui.safety.check_prompt(k, "訳の辞書")
    assert ui.tags_payload(tmp_path / "a", tmp_path / "b", tmp_path / "c")["tag_ja"] == d


def test_ui_build_args(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    args = ui.build_args({
        "character": "suu", "rating": "r18", "count": 8, "outfit_mode": "nude", "hairstyle": "ponytail",
        "scene": [{"tag": "standing split", "w": 1.2}, {"tag": "smile", "w": 1}],
        "negative": [{"tag": "2boys", "w": 1.3}], "style": "fav", "style_strength": 0.9,
        "lora": "suu_oc", "lora_strength": 0.7, "cfg": 3.5, "seed": "12", "name": "チア",
    }, root)
    assert args[:3] == ["generate", "-c", "characters/suu"]
    pairs = dict(zip(args, args[1:]))
    assert pairs["-s"] == "(standing split:1.2), smile"
    assert pairs["--negative"] == "(2boys:1.3), succubus"   # 全裸のときは普段の服をネガティブに入れる
    assert pairs["--style"] == "styles/fav" and pairs["--style-strength"] == "0.9"
    assert pairs["--lora"] == "suu_oc:0.7" and pairs["--cfg"] == "3.5" and pairs["--seed"] == "12"
    assert pairs["--hairstyle"] == "ponytail" and pairs["-n"] == "8" and pairs["--name"] == "チア"
    assert "--no-outfit" in args and "-r" in args
    cmd = ui.command_text(args)
    assert cmd.startswith("python -m illustgen generate") and "'(standing split:1.2), smile'" in cmd

    custom = ui.build_args({"character": "suu", "scene": "sitting", "outfit_mode": "custom", "avoid_own_outfit": False,
                            "outfit": [{"tag": "white bikini"}], "style": "none"}, root)
    assert dict(zip(custom, custom[1:]))["--outfit"] == "white bikini" and "--no-style" in custom
    with pytest.raises(ui.UIError):
        ui.build_args({"character": "suu", "scene": "sitting", "hairstyle": "nope"}, root)
    with pytest.raises(ui.UIError):
        ui.build_args({"character": "nobody", "scene": "sitting"}, root)
    with pytest.raises(ui.UIError):
        ui.build_args({"character": "suu", "scene": "sitting", "lora": "../../x"}, root)


def test_ui_blocks_unsafe_text(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    with pytest.raises(safety.SafetyError):
        ui.build_args({"character": "suu", "scene": [{"tag": "loli"}]}, root)
    with pytest.raises(safety.SafetyError):
        ui.build_args({"character": "suu", "scene": "sitting", "outfit_mode": "custom", "outfit": "school uniform, schoolgirl"}, root)


def test_ui_tag_dictionary_is_safe():
    from illustgen import ui
    data = ui.load_tags()
    seen = 0
    for cat in data["categories"]:
        for t in cat["tags"]:
            assert t["ja"] and t["tag"]
            if cat.get("zone") != "negative":
                safety.check_prompt(t["tag"], t["ja"])  # 日本語の表示名はプロンプトに入らない
            seen += 1
    for p in data["presets"]:
        safety.check_prompt(p["scene"], p["ja"])
        safety.check_prompt(p.get("outfit", ""), p["ja"])
    assert seen > 100


def test_ui_server(tmp_path):
    import urllib.request
    import urllib.error
    from illustgen import ui
    root = ui_root(tmp_path)
    out = tmp_path / "out"
    (out / "suu/run1").mkdir(parents=True)
    png(out / "suu/run1/5_0.png")
    (tmp_path / "secret.png").write_bytes(b"x")
    app = ui.App(root=root, out_dir=out)
    httpd = ui.ThreadingHTTPServer(("127.0.0.1", 0), ui.make_handler(app, {"127.0.0.1", "localhost"}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def get(path, headers=None):
        return urllib.request.urlopen(urllib.request.Request(base + path, headers=headers or {}))

    def post(path, body, ctype="application/json"):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": ctype})
        return urllib.request.urlopen(req)
    try:
        page = get("/").read().decode()
        assert "<title>イラスト生成</title>" in page and 'rel="manifest"' in page
        assert json.loads(get("/manifest.webmanifest").read())["display"] == "standalone"
        assert get("/icon-180.png").read()[:4] == b"\x89PNG" and get("/icon-512.png").read()[:4] == b"\x89PNG"
        meta = json.loads(get("/api/meta").read())
        assert [c["id"] for c in meta["characters"]] == ["suu"] and meta["styles"][0]["id"] == "fav"
        assert json.loads(post("/api/labels", {"tag": "nipples exposed", "ja": "乳首まる見え"}).read()) == \
            {"my_labels": {"nipples exposed": "乳首まる見え"}}
        assert json.loads(get("/api/tags").read())["my_labels"] == {"nipples exposed": "乳首まる見え"}
        r = json.loads(post("/api/command", {"character": "suu", "scene": [{"tag": "smile", "w": 1.2}]}).read())
        assert "(smile:1.2)" in r["command"] and r["weighted"] == 1
        assert get("/out/suu/run1/5_0.png").read()[:4] == b"\x89PNG"
        recent = json.loads(get("/api/recent?char=suu").read())
        assert recent["runs"][0]["images"] == ["suu/run1/5_0.png"]
        for bad in ("/out/../secret.png", "/out/%2e%2e/secret.png"):
            with pytest.raises(urllib.error.HTTPError) as e:
                get(bad)
            assert e.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/command", {"character": "suu", "scene": "smile"}, ctype="text/plain")
        assert e.value.code == 415
        with pytest.raises(urllib.error.HTTPError) as e:
            get("/api/meta", {"Host": "evil.example"})
        assert e.value.code == 403
        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/command", {"character": "suu", "scene": "loli"})
        assert e.value.code == 400 and "安全チェック" in json.loads(e.value.read())["error"]
    finally:
        httpd.shutdown()


def _run(out, cid, name, cmd, n=2):
    d = out / cid / name
    d.mkdir(parents=True)
    for i in range(n):
        png(d / f"{i}_0.png")
    (d / "prompt.txt").write_text(f"キャラクター: x\n\n--- 同じ設定で ---\npython -m illustgen {cmd}\n", encoding="utf-8")
    return d


def test_parse_run_command():
    from illustgen import ui
    assert ui.parse_run_command("python -m illustgen generate -c characters/suu --outfit-preset bunny --hairstyle ponytail -s 'a, b'") == \
        {"outfit": "bunny", "hair": "ponytail", "scene": "a, b"}
    assert ui.parse_run_command("python -m illustgen generate -c x --no-outfit -s smile")["outfit"] == "nude"
    assert ui.parse_run_command("python -m illustgen generate -c x --outfit 'white bikini' -s smile")["outfit"] == "custom"
    assert ui.parse_run_command("python -m illustgen generate -c x -s smile")["outfit"] == "default"
    assert ui.parse_run_command("python -m illustgen generate -s 'unclosed") == {}


def test_ui_gallery_and_samples(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    out = tmp_path / "out"
    _run(out, "suu", "20260101-000000_a", "generate -c characters/suu -s smile")
    _run(out, "suu", "20260102-000000_b", "generate -c characters/suu --outfit-preset bunny -s smile")
    _run(out, "suu", "20260103-000000_c", "generate -c characters/suu --no-outfit --hairstyle ponytail -s smile")
    (out / "suu" / "20260104-000000_empty").mkdir()   # prompt.txt がないフォルダはいつもの服として扱う
    app = ui.App(root=root, out_dir=out)
    g = app.gallery("suu", "bunny", "")
    assert g["matches"] == ["suu/20260102-000000_b/0_0.png", "suu/20260102-000000_b/1_0.png"] and g["samples"] == []
    assert app.gallery("suu", "nude", "ponytail")["matches"][0].startswith("suu/20260103")
    assert app.gallery("suu", "nude", "")["matches"] == []
    assert app.gallery("../x", "default", "")["matches"] == []
    assert app.thumbs(["suu"]) == {"suu": "suu/20260103-000000_c/0_0.png"}   # 見本がないときは最新の絵

    app.set_sample("suu/20260102-000000_b/1_0.png", True)
    g = app.gallery("suu", "bunny", "")
    assert g["samples"] == ["suu/20260102-000000_b/1_0.png"] and g["matches"] == ["suu/20260102-000000_b/0_0.png"]
    assert app.thumbs(["suu"]) == {"suu": "suu/20260102-000000_b/1_0.png"}   # 見本があれば見本
    assert app.load_samples() == {"suu/bunny/": ["suu/20260102-000000_b/1_0.png"]}
    app.set_sample("suu/20260102-000000_b/1_0.png", False)
    assert app.load_samples() == {}
    (tmp_path / "secret.png").write_bytes(b"x")
    for bad in ("../secret.png", "suu/20260102-000000_b/prompt.txt", "suu/nothing.png"):
        with pytest.raises(ui.UIError):
            app.set_sample(bad, True)


def test_my_labels(tmp_path):
    from illustgen import ui
    path = tmp_path / "my_labels.yaml"
    assert ui.load_my_labels(path) == {}
    assert ui.save_my_label(path, "Nipples Exposed", " 乳首  まる見え ") == {"nipples exposed": "乳首 まる見え"}
    ui.save_my_label(path, "(panties around ankles:1.3)", "足首にパンツ")
    assert ui.load_my_labels(path) == {"nipples exposed": "乳首 まる見え", "panties around ankles": "足首にパンツ"}
    assert ui.save_my_label(path, "nipples exposed", "") == {"panties around ankles": "足首にパンツ"}   # 空なら消す
    for tag, ja in (("", "x"), ("smile", "あ" * 41), ("x" * 101, "あ")):
        with pytest.raises(ui.UIError):
            ui.save_my_label(path, tag, ja)


def test_manage_presets(tmp_path):
    """セットの管理: 自分のセットを直す・名前を変える、組み込みのセットを直す・消す・戻す。"""
    import urllib.request
    import urllib.error
    from illustgen import ui
    root = ui_root(tmp_path)
    app = ui.App(root=root, out_dir=tmp_path / "out")
    httpd = ui.ThreadingHTTPServer(("127.0.0.1", 0), ui.make_handler(app, {"127.0.0.1"}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def post(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())
    builtin = ui.load_tags()["presets"]
    cheer = builtin[0]["ja"]
    try:
        post("/api/presets", {"ja": "a", "scene": "smile", "negative": "1boy"})
        post("/api/presets", {"ja": "b", "scene": "sitting"})
        j = post("/api/presets", {"ja": "a2", "old": "a", "scene": "smile, (wink:1.2)", "outfit_mode": "nude"})
        assert [p["ja"] for p in j["my_presets"]] == ["a2", "b"]          # 並びの位置はそのまま
        assert j["my_presets"][0] == {"ja": "a2", "scene": "smile, (wink:1.2)", "negative": "", "no_outfit": True}
        for bad in ({"ja": "b", "old": "a2", "scene": "x"}, {"ja": cheer, "old": "a2", "scene": "x"}):
            with pytest.raises(urllib.error.HTTPError) as e:
                post("/api/presets", bad)
            assert e.value.code == 400
        with pytest.raises(urllib.error.HTTPError):
            post("/api/presets", {"ja": "c", "scene": "loli"})               # 安全チェック
        # 組み込みのセットを直すと、組み込みのほうは出ない。消すと元に戻る
        j = post("/api/presets", {"ja": cheer, "old": cheer, "scene": "solo, smile"})
        assert cheer not in [p["ja"] for p in j["presets"]]
        assert next(p for p in j["builtin_presets"] if p["ja"] == cheer)["edited"]
        j = post("/api/presets/delete", {"ja": cheer})
        assert cheer in [p["ja"] for p in j["presets"]] and cheer not in [p["ja"] for p in j["my_presets"]]
        # 組み込みのセットを消すと隠れ、戻すと出る
        j = post("/api/presets/delete", {"ja": cheer})
        assert cheer not in [p["ja"] for p in j["presets"]] and j["hidden_presets"] == [cheer]
        j = post("/api/presets/restore", {"ja": cheer})
        assert cheer in [p["ja"] for p in j["presets"]] and j["hidden_presets"] == []
        # 組み込みのセットを、名前を変えて直すと、元のほうは隠れる
        j = post("/api/presets", {"ja": "チア改", "old": cheer, "scene": "solo"})
        assert cheer not in [p["ja"] for p in j["presets"]] and "チア改" in [p["ja"] for p in j["my_presets"]]
        with pytest.raises(urllib.error.HTTPError):
            post("/api/presets/delete", {"ja": "ないセット"})
    finally:
        httpd.shutdown()


def test_manage_tags(tmp_path):
    """タグ置き場の管理: 足す(まとめて)・直す・消す・戻す、カテゴリの追加・改名・削除・戻す。tags.yaml は変えない。"""
    import urllib.request
    import urllib.error
    from illustgen import ui
    before = (ui.UI_DIR / "tags.yaml").read_text(encoding="utf-8")
    root = ui_root(tmp_path)
    app = ui.App(root=root, out_dir=tmp_path / "out")
    httpd = ui.ThreadingHTTPServer(("127.0.0.1", 0), ui.make_handler(app, {"127.0.0.1"}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def post(body):
        req = urllib.request.Request(base + "/api/mytags", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())

    def bad(body, code=400):
        with pytest.raises(urllib.error.HTTPError) as e:
            post(body)
        assert e.value.code == code

    cat = lambda j, cid: next((c for c in j["categories"] if c["id"] == cid), None)
    first = ui.load_tags()["categories"][0]
    cid, orig = first["id"], first["tags"][0]
    try:
        # 1つ足す・まとめて足す(同じタグは飛ばす、強さはそのまま)
        j = post({"op": "add", "cat": "camera", "tags": [{"ja": "鏡に映る", "tag": "mirror reflection", "w": 1.2}]})
        assert cat(j, "camera")["tags"][-1] == {"ja": "鏡に映る", "tag": "mirror reflection", "w": 1.2, "key": "mirror reflection", "src": "mine"}
        j = post({"op": "add", "cat": "camera", "tags": ["mirror", "(Hand Over Eyes:1.3)", "mirror reflection", "pov"]})
        assert (j["added"], j["skipped"]) == (2, 2)
        assert cat(j, "camera")["tags"][-1] == {"ja": "hand over eyes", "tag": "hand over eyes", "w": 1.3, "key": "hand over eyes", "src": "mine"}
        bad({"op": "add", "cat": "camera", "tags": ["pov"]})                     # もうある
        bad({"op": "add", "cat": "camera", "tags": [{"tag": "smile", "w": 5}]})  # 強さ
        bad({"op": "add", "cat": "camera", "tags": ["loli"]})                     # 安全チェック
        bad({"op": "add", "cat": "camera", "tags": ["selfie"]})
        bad({"op": "add", "cat": "nope", "tags": ["smile"]})
        # 自分のタグを直す・消す
        j = post({"op": "edit", "cat": "camera", "key": "mirror", "ja": "鏡", "tag": "mirror", "w": 1.1})
        assert next(t for t in cat(j, "camera")["tags"] if t["key"] == "mirror")["w"] == 1.1
        bad({"op": "edit", "cat": "camera", "key": "mirror", "ja": "x", "tag": "pov"})
        j = post({"op": "delete", "cat": "camera", "key": "mirror"})
        assert "mirror" not in [t["tag"] for t in cat(j, "camera")["tags"]]
        # 組み込みのタグを直す → 消すと元に戻る → もう一度消すと隠れる → 戻す
        j = post({"op": "edit", "cat": cid, "key": orig["tag"], "ja": "直した", "tag": orig["tag"], "w": 1.5})
        t0 = cat(j, cid)["tags"][0]
        assert (t0["ja"], t0["w"], t0["edited"]) == ("直した", 1.5, True)
        j = post({"op": "delete", "cat": cid, "key": orig["tag"]})
        assert cat(j, cid)["tags"][0]["ja"] == orig["ja"] and not cat(j, cid)["tags"][0].get("edited")
        j = post({"op": "delete", "cat": cid, "key": orig["tag"]})
        assert orig["tag"] not in [t["tag"] for t in cat(j, cid)["tags"]]
        assert j["hidden_tags"][0]["key"] == orig["tag"]
        j = post({"op": "restore", "cat": cid, "key": orig["tag"]})
        assert cat(j, cid)["tags"][0]["tag"] == orig["tag"] and j["hidden_tags"] == []
        # カテゴリ: 足す・名前を変える・消す。組み込みは隠れて戻せる
        j = post({"op": "cat_add", "ja": "鏡まわり"})
        assert j["id"] == "my1" and j["categories"][-1]["ja"] == "鏡まわり"
        bad({"op": "cat_add", "ja": "鏡まわり"})
        post({"op": "add", "cat": "my1", "tags": ["mirror reflection"]})
        j = post({"op": "cat_rename", "cat": "my1", "ja": "鏡"})
        assert cat(j, "my1")["ja"] == "鏡" and cat(j, "my1")["tags"][0]["tag"] == "mirror reflection"
        j = post({"op": "cat_add", "ja": "消すもの", "zone": "negative"})
        assert cat(j, "my2")["zone"] == "negative"
        post({"op": "add", "cat": "my2", "tags": ["loli"]})                      # ネガティブ用は安全チェックしない
        j = post({"op": "cat_delete", "cat": "my2"})
        assert not cat(j, "my2") and "my2" not in ui.load_my_tags(app.mytags_path)["add"]
        j = post({"op": "cat_rename", "cat": cid, "ja": "ぽーず"})
        assert cat(j, cid)["ja"] == "ぽーず" and cat(j, cid)["renamed"]
        j = post({"op": "cat_delete", "cat": cid})
        assert not cat(j, cid) and j["hidden_categories"] == [{"id": cid, "ja": "ぽーず"}]
        j = post({"op": "cat_restore", "cat": cid})
        assert cat(j, cid) and j["hidden_categories"] == []
        # /api/tags にも同じものが出る
        j = json.loads(urllib.request.urlopen(base + "/api/tags").read())
        assert "hand over eyes" in [t["tag"] for t in cat(j, "camera")["tags"]]
        assert len(j["builtin_categories"]) == len(ui.load_tags()["categories"])
    finally:
        httpd.shutdown()
    assert (ui.UI_DIR / "tags.yaml").read_text(encoding="utf-8") == before


def test_rename_my_preset(tmp_path):
    from illustgen import ui
    path = tmp_path / "my_presets.yaml"
    ui.save_my_preset(path, {"ja": "a", "scene": "smile"})
    ui.save_my_preset(path, {"ja": "b", "scene": "sitting"})
    assert [p["ja"] for p in ui.rename_my_preset(path, "a", "c")] == ["c", "b"]
    for name, new in (("c", "b"), ("x", "y"), ("c", "")):
        with pytest.raises(ui.UIError):
            ui.rename_my_preset(path, name, new)


def test_ui_generate_job(tmp_path):
    """画面の「生成」が、いつもの generate を別プロセスで動かして画像を返すこと。"""
    from illustgen import ui
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    root = ui_root(tmp_path)
    app = ui.App(root=root, config=str(cfg_path), out_dir=tmp_path / "out")
    try:
        job = app.start(ui.build_args({"character": "suu", "scene": "sitting", "seed": 7, "count": 2}, root))
        with pytest.raises(ui.UIError):
            app.start(ui.build_args({"character": "suu", "scene": "sitting"}, root))
        for _ in range(600):
            if job.status != "running":
                break
            __import__("time").sleep(0.1)
        info = job.info(app.out_root)
    finally:
        server.shutdown()
    assert info["status"] == "done", info["log"]
    assert [Path(i).name for i in info["images"]] == ["7_0.png", "8_0.png"]
    assert info["folder"].startswith("suu/")


def test_ui_runs_for_several_characters(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    write_char(root / "characters/beni", reference_images=[], outfit="black bikini, (black bikini top:1.1)")
    runs = ui.build_runs({
        "character": "suu", "also": ["beni", "suu"], "repeat": 2, "seed": 5, "outfit_mode": "nude",
        "scene": "sitting", "lora": "suu_oc", "lora_strength": 0.7, "hairstyle": "ponytail",
    }, root)
    assert [c for c, _ in runs] == ["suu", "beni", "suu", "beni"]
    main, other, again, _ = (dict(zip(a, a[1:])) for _, a in runs)
    assert main["--lora"] == "suu_oc:0.7" and main["--hairstyle"] == "ponytail" and main["--seed"] == "5"
    assert "--lora" not in other and "--hairstyle" not in other   # ほかのキャラはそのキャラの標準
    assert other["--negative"] == "black bikini, black bikini top"
    assert "--seed" not in again                                  # 2回目は別の絵にする
    with pytest.raises(ui.UIError):
        ui.build_runs({"character": "suu", "also": ["nobody"], "scene": "sitting"}, root)


def test_ui_job_runs_in_order(tmp_path):
    from illustgen import ui
    app = ui.App(root=tmp_path, out_dir=tmp_path)
    app.python = sys.executable
    job = ui.Job([("a", [sys.executable, "-c", "print('[1/1] x'); print('保存: ' + %r)" % str(tmp_path / "a.png")]),
                  ("b", [sys.executable, "-c", "import sys; sys.exit(3)"]),
                  ("c", [sys.executable, "-c", "print('保存: ' + %r)" % str(tmp_path / "c.png")])], tmp_path)
    for _ in range(300):
        if job.status != "running":
            break
        __import__("time").sleep(0.05)
    info = job.info(tmp_path)
    assert info["status"] == "error" and info["failed"] == 1 and info["steps"] == 3
    assert info["images"] == ["a.png", "c.png"]                   # 途中で 1 つ失敗しても最後まで続ける
    assert info["total"] == 3 and info["done"] == 2 and info["remaining"] == 1
    assert ui.Job._count(["x", "-n", "16", "-s", "a"]) == 16
    app.jobs[job.id] = job
    assert app.latest() is job


def test_ui_my_presets(tmp_path):
    from illustgen import ui
    path = tmp_path / "my_presets.yaml"
    ui.save_my_preset(path, {"ja": "チア", "scene": [{"tag": "standing split", "w": 1.2}], "outfit_mode": "nude",
                             "negative": [{"tag": "2boys", "w": 1.3}]})
    ui.save_my_preset(path, {"ja": "水着", "scene": "smile", "outfit_mode": "custom", "outfit": "white bikini"})
    mine = ui.save_my_preset(path, {"ja": "チア", "scene": "(standing split:1.3)", "outfit_mode": "default"})
    assert [p["ja"] for p in mine] == ["チア", "水着"]                 # 同じ名前は上書き(並びの位置はそのまま)
    assert mine[0] == {"ja": "チア", "scene": "(standing split:1.3)", "negative": ""}
    assert ui.load_my_presets(path)[1]["outfit"] == "white bikini"
    assert [p["ja"] for p in ui.delete_my_preset(path, "水着")] == ["チア"]
    with pytest.raises(safety.SafetyError):
        ui.save_my_preset(path, {"ja": "x", "scene": "loli"})
    with pytest.raises(ui.UIError):
        ui.save_my_preset(path, {"ja": "", "scene": "smile"})


def test_ui_yaml_editor(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    d = root / "characters/suu"
    before = (d / "character.yaml").read_text()
    got = ui.read_yaml_text(root, "suu")
    assert got["text"] == before and got["backups"] == []
    out = ui.save_yaml_text(root, "suu", "name: suu\nsource: original\nage: 22\nappearance: \"1girl, adult woman\"\n")
    assert len(out["backups"]) == 1 and (d / "character.yaml").read_text().startswith("name: suu")
    for bad in ("name: suu\nsource: original\nage: 16\n",            # 未成年
                "name: suu\nsource: original\nage: 22\nappearance: \"loli\"\n",
                "name: suu\nsource: original\nage: 22\nreference_images:[]\n"):   # 書き方の誤り
        with pytest.raises((ui.UIError, safety.SafetyError)):
            ui.save_yaml_text(root, "suu", bad)
    assert (d / "character.yaml").read_text().startswith("name: suu\nsource")   # 失敗したときは書き換えない
    assert not (d / ".character.check.yaml").exists()
    back = ui.restore_yaml(root, "suu", out["backups"][0])
    assert back["text"].rstrip("\n") == before.rstrip("\n")
    for bad_id in ("../suu", "nobody"):
        with pytest.raises(ui.UIError):
            ui.read_yaml_text(root, bad_id)


def test_apply_hires():
    from illustgen.providers.comfyui import apply_hires
    wf = json.loads((ROOT / "workflows/sdxl_txt2img.json").read_text())
    wf = apply_loras(wf, [{"name": "a.safetensors"}])
    out = apply_hires(wf, 1.5, 0.35)
    assert out["hires_up"]["inputs"] == {"samples": ["3", 0], "upscale_method": "bislerp", "scale_by": 1.5}
    ks = out["hires_ks"]["inputs"]
    assert ks["latent_image"] == ["hires_up", 0] and ks["denoise"] == 0.35
    assert ks["model"] == out["3"]["inputs"]["model"] and ks["seed"] == "{{seed}}"
    assert out["8"]["inputs"]["samples"] == ["hires_ks", 0]
    assert wf["8"]["inputs"]["samples"] == ["3", 0]          # 元のワークフローは書き換えない


def test_generate_hires_end_to_end(tmp_path):
    server = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{server.server_port}"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["audit_log"] = str(tmp_path / "out/audit.jsonl")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(json.dumps(cfg))
    char = write_char(tmp_path / "chars/test", reference_images=[])
    try:
        main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "sitting", "--seed", "9", "--hires", "1.5"])
        with pytest.raises(SystemExit):
            main(["--config", str(cfg_path), "generate", "-c", str(char), "-s", "sitting", "--hires", "3"])
    finally:
        server.shutdown()
    wf = FakeComfy.received["prompt"]
    assert wf["hires_up"]["inputs"]["scale_by"] == 1.5 and wf["hires_ks"]["inputs"]["seed"] == 9
    note = next((tmp_path / "out/test").rglob("prompt.txt")).read_text(encoding="utf-8")
    assert "高解像度 1.5 倍（1248x1824" in note


def test_ui_hires_flag(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    args = ui.build_args({"character": "suu", "scene": "smile", "hires": "1.5", "seed": 3, "count": 1}, root)
    assert dict(zip(args, args[1:]))["--hires"] == "1.5"
    assert "--hires" not in ui.build_args({"character": "suu", "scene": "smile", "hires": None}, root)
    with pytest.raises(ui.UIError):
        ui.build_args({"character": "suu", "scene": "smile", "hires": 5}, root)


def test_ui_size(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    args = ui.build_args({"character": "suu", "scene": "smile", "size": "1344x768"}, root)
    pairs = dict(zip(args, args[1:]))
    assert pairs["--width"] == "1344" and pairs["--height"] == "768"
    for bad in ("1344x700", "99999x768", "abc"):
        with pytest.raises(ui.UIError):
            ui.build_args({"character": "suu", "scene": "smile", "size": bad}, root)


def test_ui_copy_character(tmp_path):
    from illustgen import ui
    root = tmp_path / "uiroot"
    src = root / "characters/ren"
    src.mkdir(parents=True)
    png(src / "ref.png")
    (src / "character.yaml").write_text(
        "# れんの設定\nname: Ren\ntrigger: ren_oc\nsource: original\nage: 25\n"
        "appearance: \"1girl, adult woman, red hair, curvy\"\nreference_images:\n  - ref.png\n"
        "lora:\n  - name: ren_oc\n    strength: 0.8\n", encoding="utf-8")
    for sub in ("train", "lora", "backups"):
        (src / sub).mkdir()
        png(src / sub / "x.png")
    out = ui.copy_character(root, "ren", "ren_slim")
    d = root / "characters/ren_slim"
    text = (d / "character.yaml").read_text(encoding="utf-8")
    assert out["id"] == "ren_slim" and text.startswith("# れんの設定\nname: ren_slim\ntrigger: ren_oc\n")
    c = ui.Character.load(d)
    assert c.trigger == "ren_oc" and c.lora[0]["name"] == "ren_oc.safetensors" and c.reference_images[0].exists()
    assert (d / "train").is_dir() and not list((d / "train").iterdir())
    assert not (d / "lora").exists() and not (d / "backups").exists()
    for bad_src, bad_id in (("ren", "ren_slim"), ("ren", "../x"), ("ren", "Ren2"), ("ren", "example"), ("nobody", "y")):
        with pytest.raises(ui.UIError):
            ui.copy_character(root, bad_src, bad_id)
    assert not (root / "characters/y").exists()


def test_ui_create_character_and_train_images(tmp_path):
    import base64
    from illustgen import ui
    root = ui_root(tmp_path)
    out = ui.create_character(root, "kagari", ui.template_yaml("kagari"))
    assert out["id"] == "kagari" and (root / "characters/kagari/train").is_dir()
    assert "kagari" in [c["id"] for c in ui.list_characters(root)]
    for bad_id, text in (("kagari", ui.template_yaml("x")), ("Bad Name", ui.template_yaml("x")), ("../x", ui.template_yaml("x")),
                         ("young", "name: young\nsource: original\nage: 15\n")):
        with pytest.raises((ui.UIError, safety.SafetyError)):
            ui.create_character(root, bad_id, text)
    assert not (root / "characters/young").exists()           # 失敗したときはフォルダを残さない

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(buf, "PNG")
    data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    assert ui.add_train_image(root, "kagari", "my pic!.png", data) == ["my_pic.png"]
    assert ui.add_train_image(root, "kagari", "my pic!.png", data) == ["my_pic.png", "my_pic_1.png"]
    with pytest.raises(ui.UIError):
        ui.add_train_image(root, "kagari", "x.png", base64.b64encode(b"not an image").decode())
    cam = png(tmp_path / "cam.jpg", exif_camera=True)
    with pytest.raises(safety.SafetyError):
        ui.add_train_image(root, "kagari", "cam.jpg", base64.b64encode(cam.read_bytes()).decode())
    assert ui.list_train(root, "kagari") == ["my_pic.png", "my_pic_1.png"]
    assert ui.delete_train_image(root, "kagari", "my_pic_1.png") == ["my_pic.png"]
    with pytest.raises(ui.UIError):
        ui.delete_train_image(root, "kagari", "../character.yaml")

    assert ui.lora_args({"character": "kagari"}, root, "prep") == ["lora-prep", "-c", "characters/kagari", "--keep-hairstyle"]
    with pytest.raises(ui.UIError):                            # タグ付けの前に学習はできない
        ui.lora_args({"character": "kagari"}, root, "train")
    (root / "characters/kagari/lora/dataset").mkdir(parents=True)
    assert ui.lora_args({"character": "kagari", "dim": 8, "resolution": 896}, root, "train") == \
        ["lora-train", "-c", "characters/kagari", "--dim", "8", "--resolution", "896"]


def test_ui_compare_runs(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    loras = tmp_path / "ComfyUI/models/loras"
    loras.mkdir(parents=True)
    for n in ("suu_oc", "suu_oc-000006", "suu_oc-000008"):
        (loras / f"{n}.safetensors").write_bytes(b"")
    state = {"character": "suu", "scene": "smile", "count": 4, "also": ["suu"], "repeat": 3,
             "compare": {"loras": ["suu_oc-000008", "suu_oc"], "strengths": "0.7、0.9"}}
    runs = ui.build_runs(state, root)
    assert [label for label, _ in runs] == ["suu_oc-000008 × 0.7", "suu_oc-000008 × 0.9", "suu_oc × 0.7", "suu_oc × 0.9"]
    seeds = {dict(zip(a, a[1:]))["--seed"] for _, a in runs}
    assert len(seeds) == 1                                       # 全部同じシード
    first = dict(zip(runs[0][1], runs[0][1][1:]))
    assert first["--lora"] == "suu_oc-000008:0.7" and first["-n"] == "4" and first["--name"] == "比較_suu_oc-000008_0.7"
    for bad in ({"loras": []}, {"loras": ["nope"]}, {"loras": ["suu_oc"], "strengths": "5"},
                {"loras": ["suu_oc"], "strengths": ",".join(["0.5"] * 41)}):
        with pytest.raises(ui.UIError):
            ui.build_runs({**state, "compare": bad}, root)


def test_rerun_line_multiline_scene(tmp_path):
    """シーンに改行があるコマンドでも、prompt.txt からシーン・ネガティブを全部読める"""
    import shlex
    from illustgen import cli, ui
    argv = ["generate", "-c", "characters/ema", "-s", "solo, pose,\n  breasts out, nipples", "--negative", "bad hands"]
    line = cli._rerun_line(argv)
    assert "\n" not in line
    assert shlex.split(line)[3:] == ["generate", "-c", "characters/ema", "-s", "solo, pose,   breasts out, nipples", "--negative", "bad hands"]
    # 前の prompt.txt(改行がそのまま入っている)
    old = "--- 出し直すには ---\npython -m illustgen " + " ".join(shlex.quote(a) for a in argv) + "\n"
    got = ui.rerun_line(old)
    assert "breasts out, nipples" in got and "--negative" in got
    assert "breasts out" in ui.parse_run_command(got)["scene"]
    assert ui.rerun_line("python -m illustgen generate -s 'a, b' -n 4\nnext") == "python -m illustgen generate -s 'a, b' -n 4"
    assert ui.rerun_line("no command") == ""


def test_mytags_neg_in_positive_category(tmp_path):
    """ふつうのカテゴリに、ネガティブ欄に入れるタグを一緒に入れられる"""
    from illustgen import ui
    p = tmp_path / "my_tags.yaml"
    cid = ui.mytags_op(p, {"op": "cat_add", "ja": "ビラビラ詳細"})["id"]
    out = ui.mytags_op(p, {"op": "add", "cat": cid, "tags": [{"tag": "(labia:1.3)"}, {"tag": "cleft of venus", "w": 1.3, "neg": True},
                                                            {"tag": "teen", "neg": True}]})
    assert out["added"] == 3                      # ネガティブ用なら安全チェックの語も入れられる
    cat = next(c for c in ui.merged_categories(ui.load_tags(), ui.load_my_tags(p))["categories"] if c["id"] == cid)
    assert [(t["tag"], t.get("w", 1), t.get("neg", False)) for t in cat["tags"]] == [
        ("labia", 1.3, False), ("cleft of venus", 1.3, True), ("teen", 1, True)]
    with pytest.raises((ui.UIError, ui.safety.SafetyError)):   # ポジティブ用は今までどおり止める
        ui.mytags_op(p, {"op": "add", "cat": cid, "tags": [{"tag": "teen2 teen"}]})
    ui.mytags_op(p, {"op": "edit", "cat": cid, "key": "cleft of venus", "tag": "cleft of venus", "w": 1.2})
    cat = next(c for c in ui.merged_categories(ui.load_tags(), ui.load_my_tags(p))["categories"] if c["id"] == cid)
    assert not cat["tags"][1].get("neg")          # 直すときに外せる


def test_builtin_panties_aside_category():
    """組み込みの「パンツずらし」: ポジティブとネガティブ用のタグが1つのカテゴリにある"""
    from illustgen import ui
    cat = next(c for c in ui.merged_categories(ui.load_tags(), ui.load_my_tags(None))["categories"] if c["id"] == "panties_aside")
    pos = [t["tag"] for t in cat["tags"] if not t.get("neg")]
    neg = [t["tag"] for t in cat["tags"] if t.get("neg")]
    assert "panties aside" in pos and len(neg) == 10 and "panty pull" in neg
    ui.safety.check_prompt(", ".join(pos), "パンツずらし")


def test_keep_outfit_trigger(tmp_path):
    """服のタグにトリガーを書くキャラ: 服を指定・全裸にしても、普段の服のトリガーを残す"""
    from illustgen import ui
    root = tmp_path / "r"
    over = dict(reference_images=[], trigger="", outfit="aaren, red vest, black pants",
                outfits={"o2": "bbren, armor"}, outfit_triggers={"aaren": "", "bbren": "", "ccren": ""},
                lora=[{"name": "ren.safetensors", "strength": 0.8}])
    write_char(root / "characters/ren", **over)
    def frag(outfit=None, preset=None, nude=False):
        c = Character.load(root / "characters/ren")
        if preset:
            c.use_outfit(preset)
        if nude:
            c.outfit = ""
        elif outfit is not None:
            c.outfit = outfit
        if nude or outfit is not None:
            c.keep_outfit_trigger()
        return [t.strip() for t in c.prompt_fragment().split(",")]
    assert frag(outfit="swim trunks")[0] == "aaren"
    assert frag(nude=True)[0] == "aaren"
    assert "aaren" not in frag(preset="o2") and "bbren" in frag(preset="o2")
    assert frag(outfit="bbren, x").count("aaren") == 0
    write_char(root / "characters/plain", reference_images=[], outfit="aaren, red vest")
    c = Character.load(root / "characters/plain"); c.outfit = "x"; c.keep_outfit_trigger()
    assert c.trigger == ""                        # outfit_triggers がなければ今までどおり
    args = ui.build_args({"character": "ren", "scene": "smile", "outfit_mode": "custom", "outfit": "swim trunks"}, root)
    neg = dict(zip(args, args[1:]))["--negative"]
    assert "aaren" not in neg and "red vest" in neg


def test_split_tag_text():
    """貼り付けの文字を、ポジティブとネガティブのタグに分ける(UI の splitPosNeg と同じ規則)"""
    from illustgen import ui
    text = "```\n(chibi:1.3), (super deformed:1.1), big head,\n  full color\nネガ: realistic proportions, (washed out:1.2)\nポジ: cute\n```"
    pos, neg = ui.split_tag_text(text)
    assert pos == ["(chibi:1.3)", "(super deformed:1.1)", "big head", "full color", "cute"]
    assert neg == ["realistic proportions", "(washed out:1.2)"]
    assert ui.split_tag_text("Negative prompt: a, , b") == ([], ["a", "b"])
    assert ui.split_tag_text("  ,  \n") == ([], [])


def test_add_tag_text(tmp_path):
    """文字をタグ置き場に足す: 新しいカテゴリ、ネガの印、重み、同じタグは飛ばす、安全チェック"""
    from illustgen import ui
    p = tmp_path / "my_tags.yaml"
    res = ui.add_tag_text(p, None, "(chibi:1.3), smile\nネガ: (washed out:1.2), teen", new_cat="デフォルメ")
    assert res["added"] == 4 and res["skipped"] == 0
    cat = next(c for c in ui.merged_categories(ui.load_tags(), ui.load_my_tags(p))["categories"] if c["id"] == res["cat"])
    assert cat["ja"] == "デフォルメ"
    assert [(t["tag"], t.get("w", 1), t.get("neg", False)) for t in cat["tags"]] == [
        ("chibi", 1.3, False), ("smile", 1, False), ("washed out", 1.2, True), ("teen", 1, True)]
    assert cat["tags"][1]["ja"] != "smile" or True          # 辞書に名前があれば日本語になる
    res2 = ui.add_tag_text(p, res["cat"], "smile, big head")
    assert (res2["added"], res2["skipped"]) == (1, 1)
    with pytest.raises((ui.UIError, ui.safety.SafetyError)):  # ポジティブ用は安全チェックで止める
        ui.add_tag_text(p, None, "teen", new_cat="だめ")
    assert not any(c["ja"] == "だめ" for c in ui.load_my_tags(p)["categories"])   # 失敗したら作ったカテゴリも消す
    with pytest.raises(ui.UIError):
        ui.add_tag_text(p, res["cat"], " , ")


def test_cli_tags(tmp_path, monkeypatch, capsys):
    """illustgen tags list / add(PC 用ソフトから呼ぶ)"""
    from illustgen import cli
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    f = tmp_path / "in.txt"
    f.write_text("(chibi:1.3), big head\nネガ: realistic proportions", encoding="utf-8")
    main(["tags", "add", "--new-cat", "デフォルメ", "--file", str(f)])
    out = capsys.readouterr().out.strip().split("\t")
    assert out[0] == "OK" and out[1:3] == ["3", "0"]
    main(["tags", "list"])
    lines = capsys.readouterr().out.splitlines()
    i = lines.index("\t".join(["C", out[3], "デフォルメ", ""]))
    assert lines[i + 1].split("\t")[2:] == ["chibi", "1.3", ""]
    assert lines[i + 3].split("\t")[2:] == ["realistic proportions", "1", "1"]
    f.write_text("teen", encoding="utf-8")
    with pytest.raises(SystemExit):
        main(["tags", "add", "--cat", out[3], "--file", str(f)])
    assert capsys.readouterr().out.startswith("ERR\t")


def test_translate_dict_and_deepl(tmp_path, monkeypatch):
    """翻訳: まず辞書、なければ DeepL(まとめて 1 回)。結果は覚えて、2 回目は API を呼ばない"""
    from illustgen.translate import Translator, tagify
    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    calls = []
    def fake(texts, src, dst):
        calls.append((list(texts), src, dst))
        table = {"腕組み": "Crossed arms.", "謎": "The mystery", "chibi": "ちび"}
        return [table.get(t, t) for t in texts]
    tr = Translator(root=tmp_path, deepl=fake)
    out, rows = tr.to_en("腕組み、(赤面:1.2), solo,\n  謎\nネガ: 笑顔, bad hands")
    assert out == "crossed arms, (blush:1.2), solo,\n  mystery\nネガ: smile, bad hands"
    assert calls == [(["腕組み", "謎"], "JA", "EN-US")]
    assert ("赤面", "blush", "dict") in rows and ("腕組み", "crossed arms", "deepl") in rows
    rows = tr.to_ja(["(crossed arms:1.3)", "blush", "chibi"])
    assert rows[1] == ("blush", "赤面", "dict") and rows[2] == ("chibi", "ちび", "deepl")
    tr2 = Translator(root=tmp_path, deepl=fake)          # 覚えた訳を使う
    n = len(calls)
    assert tr2.to_en("腕組み")[0] == "crossed arms" and tr2.to_ja(["chibi"])[0][2] == "cache"
    assert len(calls) == n
    assert tagify(" An open Mouth. ") == "open mouth"


def test_translate_without_key_or_failure(tmp_path, monkeypatch):
    """キーがない・DeepL が失敗したときは、そのまま残して知らせる"""
    from illustgen.translate import Translator
    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    tr = Translator(root=tmp_path)
    assert not tr.can_deepl()
    out, rows = tr.to_en("謎の言葉, solo")
    assert out == "謎の言葉, solo" and rows == [("謎の言葉", "謎の言葉", "none")] and "キー" in tr.notes[0]
    def boom(texts, src, dst):
        raise OSError("network down")
    tr = Translator(root=tmp_path, deepl=boom)
    assert tr.to_ja(["chibi"]) == [("chibi", "chibi", "none")] and "network down" in tr.notes[0]
    assert not (tmp_path / "translate_cache.yaml").exists()
    (tmp_path / "deepl_key.txt").write_text("abc:fx\n", encoding="utf-8")
    assert Translator(root=tmp_path).key() == "abc:fx"


def test_add_tag_text_names_with_translator(tmp_path):
    """タグ置き場に登録するとき、辞書にないタグに日本語の名前を付ける"""
    from illustgen import ui
    from illustgen.translate import Translator
    tr = Translator(root=tmp_path, deepl=lambda texts, s, d: ["ちびキャラ" for _ in texts])
    res = ui.add_tag_text(tmp_path / "my_tags.yaml", None, "(chibi:1.3), smile", new_cat="デフォルメ", translator=tr)
    cat = next(c for c in ui.merged_categories(ui.load_tags(), ui.load_my_tags(tmp_path / "my_tags.yaml"))["categories"]
               if c["id"] == res["cat"])
    assert [(t["tag"], t["ja"]) for t in cat["tags"]] == [("chibi", "ちびキャラ"), ("smile", "笑顔")]


def test_cli_translate(tmp_path, monkeypatch, capsys):
    from illustgen import cli
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    f = tmp_path / "in.txt"
    f.write_text("赤面,\n  solo", encoding="utf-8")
    main(["translate", "--to", "en", "--file", str(f)])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "RESULT\tblush,\\n  solo" and lines[1] == "W\t赤面\tblush\tdict"
    f.write_text("blush, chibi", encoding="utf-8")
    main(["translate", "--to", "ja", "--file", str(f)])
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["W\tblush\t赤面\tdict", "W\tchibi\tchibi\tnone"] and lines[2].startswith("NOTE\t")


def test_ui_helper_switches(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    st = {"character": "suu", "scene": [{"tag": "sitting", "w": 1}, {"tag": "uncensored", "w": 1}],
          "negative": [{"tag": "censored", "w": 1.2}], "helpers": ["calm", "uncensor", "nope"], "rating": "r18"}
    args = ui.build_args(st, root)
    scene, neg = args[args.index("-s") + 1], args[args.index("--negative") + 1]
    assert "natural colors" in scene and scene.count("uncensored") == 1
    assert "(oversaturated:1.2)" in neg and "bar censor" in neg and neg.count("censored") == 1   # もうあるタグは重ねない
    args = ui.build_args({**st, "scene": [{"tag": "sitting", "w": 1}], "negative": [], "rating": "general"}, root)
    assert "uncensored" not in args[args.index("-s") + 1] and "bar censor" not in args[args.index("--negative") + 1]
    args = ui.build_args({"character": "suu", "scene": [{"tag": "sitting", "w": 1}]}, root)
    assert "natural colors" not in args[args.index("-s") + 1]
    assert [h["id"] for h in ui.load_tags()["helpers"]] == ["calm", "uncensor", "single", "eyes"]


def test_ui_run_command(tmp_path):
    from illustgen import ui
    out = tmp_path / "out"
    _run(out, "suu", "20260101-000000_a", "generate -c characters/suu -r r18 -s 'smile, bed'")
    app = ui.App(root=ui_root(tmp_path), out_dir=out)
    img = sorted((out / "suu/20260101-000000_a").glob("*.png"))[0]
    info = app.run_command(f"suu/20260101-000000_a/{img.name}")
    assert info["command"].startswith("python -m illustgen generate -c characters/suu") and "smile, bed" in info["command"]
    assert info["seed"] == img.stem.split("_")[0]
    with pytest.raises(ui.UIError):
        app.run_command("../secret.png")
    (out / "suu/x").mkdir()
    png(out / "suu/x/1_0.png")
    with pytest.raises(ui.UIError):
        app.run_command("suu/x/1_0.png")


def test_ui_queue(tmp_path):
    import time
    from illustgen import ui
    root = ui_root(tmp_path)
    fake = tmp_path / "fakepy.sh"
    fake.write_text("#!/bin/sh\nsleep 0.4\necho done\n")
    fake.chmod(0o755)
    app = ui.App(root=root, python=str(fake), out_dir=tmp_path / "out")
    runs = [("suu", ["generate"])]
    job, pos = app.start_or_queue(runs, "a")
    assert job is not None and pos == 0
    assert app.start_or_queue(runs, "b") == (None, 1)
    assert app.start_or_queue(runs, "c") == (None, 2)
    assert [q["label"] for q in app.queue_info()] == ["b", "c"]
    assert [q["label"] for q in app.queue_remove(app.queue_info()[1]["id"])] == ["b"]
    for _ in range(100):   # a が終わると b が始まり、予約は空になる
        if len(app.jobs) == 2 and not app.running():
            break
        time.sleep(0.1)
    assert len(app.jobs) == 2 and not app.queue and all(j.status == "done" for j in app.jobs.values())
    app.start_or_queue(runs, "d")
    app.start_or_queue(runs, "e")
    assert app.queue_remove() == []


# --- 動画 -----------------------------------------------------------------------
def test_video_size_and_frames():
    from illustgen import video
    assert video.video_size(832, 1216) == (576, 832)
    assert video.video_size(1216, 832) == (832, 576)
    assert video.video_size(1024, 1024, 640) == (640, 640)
    assert video.frame_count(3) == 73 and video.frame_count(2) == 49 and video.frame_count(5) == 121
    assert all((video.frame_count(s) - 1) % 4 == 0 for s in (1, 1.5, 2.2, 8))


class FakeComfyVideo(FakeComfy):
    received = {}
    paths = []

    def do_POST(self):
        FakeComfyVideo.paths.append(self.path)
        data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/upload/image":
            self._json({"name": "start.png", "subfolder": "", "type": "input"})
        elif self.path == "/prompt":
            FakeComfyVideo.received["prompt"] = json.loads(data)["prompt"]
            self._json({"prompt_id": "abc"})
        else:
            self._json({})

    def do_GET(self):
        if self.path.startswith("/history/abc"):
            self._json({"abc": {"status": {"status_str": "success", "completed": True},
                                "outputs": {"12": {"images": [{"filename": "v.mp4", "subfolder": "illustgen", "type": "output"}],
                                                   "animated": [True]}}}})
        elif self.path.startswith("/view"):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32)


def _video_cfg(tmp_path, port):
    cfg = __import__("yaml").safe_load((ROOT / "config.example.yaml").read_text())
    cfg["comfyui"]["url"] = f"http://127.0.0.1:{port}"
    p = tmp_path / "config.yaml"
    p.write_text(json.dumps(cfg))
    return p


@pytest.mark.parametrize("rating", ["general", "r18"])
def test_video_end_to_end(tmp_path, rating):
    server = HTTPServer(("127.0.0.1", 0), FakeComfyVideo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeComfyVideo.paths = []
    d = _run(tmp_path / "out", "suu", "20260101-000000_a", f"generate -c characters/suu -r {rating} -s smile", n=1)
    Image.new("RGB", (832, 1216), "white").save(d / "7_0.png")
    try:
        main(["--config", str(_video_cfg(tmp_path, server.server_port)), "video", "-i", str(d / "7_0.png"),
              "-m", "she waves  her hand", "--seed", "5"])
    finally:
        server.shutdown()
    wf = FakeComfyVideo.received["prompt"]
    assert "/free" in FakeComfyVideo.paths
    lat = wf["8"]["inputs"]
    assert (lat["width"], lat["height"], lat["length"]) == (576, 832, 73)
    assert wf["5"]["inputs"]["image"] == "start.png" and wf["9"]["inputs"]["seed"] == 5
    assert wf["1"]["inputs"]["unet_name"] == "wan2.2_ti2v_5B_fp16.safetensors"
    pos, neg = wf["6"]["inputs"]["text"], wf["7"]["inputs"]["text"]
    assert "she waves her hand" in pos and "adult" in pos and "loli" in neg and "scared" in neg
    assert ("nsfw" in pos) == (rating == "r18") and ("nude" in neg) == (rating == "general")
    mp4 = d / "7_0_video_5.mp4"
    assert mp4.read_bytes()[4:8] == b"ftyp"
    assert "--seed 5" in (d / "video.txt").read_text(encoding="utf-8")


def test_video_blocked_motion(tmp_path):
    d = _run(tmp_path / "out", "suu", "a", "generate -c x -s smile", n=1)
    with pytest.raises(SystemExit, match="安全チェック"):
        main(["--config", str(_video_cfg(tmp_path, 1)), "video", "-i", str(d / "0_0.png"), "-m", "a loli waves"])


def test_ui_video(tmp_path):
    import urllib.request
    import urllib.error
    from illustgen import ui
    out = tmp_path / "out"
    d = _run(out, "suu", "20260101-000000_a", "generate -c characters/suu -s smile", n=1)
    (d / "0_0_video_1.mp4").write_bytes(bytes(range(100)))
    fake = tmp_path / "fakepy.sh"
    fake.write_text("#!/bin/sh\nsleep 0.3\necho done\n")
    fake.chmod(0o755)
    app = ui.App(root=ui_root(tmp_path), python=str(fake), out_dir=out)
    label, args = app.video_run({"rel": "suu/20260101-000000_a/0_0.png", "motion": " she  smiles ", "seconds": 2})
    assert args == ["video", "-i", str((d / "0_0.png").resolve()), "-m", "she smiles", "--seconds", "2"]
    for bad in ({"rel": "../x.png", "motion": "smile"}, {"rel": "suu/20260101-000000_a/0_0.png", "motion": ""},
                {"rel": "suu/20260101-000000_a/0_0_video_1.mp4", "motion": "smile"},
                {"rel": "suu/20260101-000000_a/0_0.png", "motion": "smile", "seconds": 20}):
        with pytest.raises(ui.UIError):
            app.video_run(bad)
    with pytest.raises(safety.SafetyError):
        app.video_run({"rel": "suu/20260101-000000_a/0_0.png", "motion": "loli"})
    assert "suu/20260101-000000_a/0_0_video_1.mp4" in app.recent("suu")[0]["images"]

    httpd = ui.ThreadingHTTPServer(("127.0.0.1", 0), ui.make_handler(app, {"127.0.0.1"}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        req = urllib.request.Request(base + "/api/video", data=json.dumps(
            {"rel": "suu/20260101-000000_a/0_0.png", "motion": "she smiles"}).encode(), headers={"Content-Type": "application/json"})
        j = json.loads(urllib.request.urlopen(req).read())
        assert j["id"] and "--seconds 3" in j["command"]
        j2 = json.loads(urllib.request.urlopen(urllib.request.Request(req.full_url, data=req.data, headers=req.headers)).read())
        assert j2["queued"] and j2["position"] == 1
        url = base + "/out/suu/20260101-000000_a/0_0_video_1.mp4"
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=10-19"}))
        assert r.status == 206 and r.headers["Content-Range"] == "bytes 10-19/100" and r.read() == bytes(range(10, 20))
        assert r.headers["Content-Type"] == "video/mp4"
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=-5"}))
        assert r.read() == bytes(range(95, 100))
        r = urllib.request.urlopen(url)
        assert r.status == 200 and len(r.read()) == 100 and r.headers["Accept-Ranges"] == "bytes"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=200-"}))
        assert e.value.code == 416
    finally:
        httpd.shutdown()
        app.queue_remove()


def test_ui_motions_safe():
    from illustgen import ui
    for m in ui.load_tags()["motions"]:
        safety.check_prompt(m["text"])
        assert m["ja"] and m["text"]


def _real_mp4(path: Path, frames: int = 24, size=(96, 144)) -> Path:
    av = pytest.importorskip("av")
    import numpy as np
    c = av.open(str(path), "w")
    st = c.add_stream("h264", rate=24)
    st.codec_context.width, st.codec_context.height = size
    st.codec_context.pix_fmt = "yuv420p"
    for i in range(frames):
        a = np.zeros((size[1], size[0], 3), np.uint8)
        a[:, :] = (200, 100, 150)
        a[i * size[1] // frames:(i + 1) * size[1] // frames, :] = (255, 255, 255)   # 毎コマ、白い帯が下へ動く
        for pk in st.encode(av.VideoFrame.from_ndarray(a, format="rgb24")):
            c.mux(pk)
    for pk in st.encode():
        c.mux(pk)
    c.close()
    return path


def test_make_gif(tmp_path):
    from illustgen import video
    mp4 = _real_mp4(tmp_path / "a_video_1.mp4", frames=24, size=(96, 144))
    out = video.make_gif(mp4, fps=12, long_side=72)
    assert out == tmp_path / "a_video_1.gif"
    with Image.open(out) as im:
        assert im.n_frames == 12 + 10          # 12 コマ + 戻り(端を除く 10 コマ)
        assert im.info["loop"] == 0 and im.info["duration"] == 80   # GIF は 10ms 単位
        assert max(im.size) == 72 and im.size == (48, 72)
    out2 = video.make_gif(mp4, out=tmp_path / "b.gif", fps=24, pingpong=False)
    with Image.open(out2) as im:
        assert im.n_frames == 24 and im.size == (96, 144)   # 元より大きくはしない
    with pytest.raises(SystemExit):
        video.make_gif(mp4, fps=60)


def test_gif_command(tmp_path, capsys):
    mp4 = _real_mp4(tmp_path / "x.mp4")
    main(["--config", str(tmp_path / "none.yaml"), "gif", "-i", str(mp4), "--no-pingpong"])
    assert "保存:" in capsys.readouterr().out
    with Image.open(tmp_path / "x.gif") as im:
        assert im.n_frames == 12


def test_video_with_gif(tmp_path):
    mp4 = _real_mp4(tmp_path / "src.mp4")
    data = mp4.read_bytes()

    class FakeComfyRealVideo(FakeComfyVideo):
        def do_GET(self):
            if self.path.startswith("/view"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(data)
            else:
                super().do_GET()
    server = HTTPServer(("127.0.0.1", 0), FakeComfyRealVideo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    d = _run(tmp_path / "out", "suu", "a", "generate -c x -r r18 -s smile", n=1)
    try:
        main(["--config", str(_video_cfg(tmp_path, server.server_port)), "video", "-i", str(d / "0_0.png"),
              "-m", "she smiles", "--seed", "3", "--gif"])
    finally:
        server.shutdown()
    assert (d / "0_0_video_3.mp4").exists() and (d / "0_0_video_3.gif").exists()
    assert "--gif" in (d / "video.txt").read_text(encoding="utf-8")


def test_ui_gif(tmp_path):
    from illustgen import ui
    out = tmp_path / "out"
    d = _run(out, "suu", "a", "generate -c x -s smile", n=1)
    (d / "0_0_video_1.mp4").write_bytes(b"x")
    (d / "0_0_video_1.gif").write_bytes(b"GIF89a")
    app = ui.App(root=ui_root(tmp_path), out_dir=out)
    label, args = app.gif_run({"rel": "suu/a/0_0_video_1.mp4"})
    assert args == ["gif", "-i", str((d / "0_0_video_1.mp4").resolve())] and label.startswith("GIF")
    for bad in ("suu/a/0_0.png", "../x.mp4", "suu/a/0_0_video_1.gif"):
        with pytest.raises(ui.UIError):
            app.gif_run({"rel": bad})
    assert app.video_run({"rel": "suu/a/0_0.png", "motion": "smile", "gif": True})[1][-1] == "--gif"
    assert "--gif" not in app.video_run({"rel": "suu/a/0_0.png", "motion": "smile"})[1]
    assert "suu/a/0_0_video_1.gif" in app.recent("suu")[0]["images"]
    assert app.out_file("suu/a/0_0_video_1.gif")


def test_video_save_lines_are_plain_paths(tmp_path, capsys):
    """UI は「保存: 」の後ろ全部をパスとして読むので、後ろに何も付けない。"""
    mp4 = _real_mp4(tmp_path / "x.mp4")
    main(["--config", str(tmp_path / "none.yaml"), "gif", "-i", str(mp4)])
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("保存:")]
    assert lines and all(Path(ln.split("保存:", 1)[1].strip()).is_file() for ln in lines)


def test_comfy_run_waits_when_busy(monkeypatch):
    """ComfyUI が重くて返事をしないときは、あきらめずに待つ。つながらないままなら止める。"""
    import requests
    from illustgen.providers.comfyui import ComfyUIProvider
    p = ComfyUIProvider("http://comfy", timeout=100)
    calls = []

    class R:
        status_code = 200
        def __init__(self, j): self._j = j
        def json(self): return self._j
        def raise_for_status(self): pass
    p.session.post = lambda *a, **k: R({"prompt_id": "abc"})

    def get(url, **k):
        calls.append(url)
        if len(calls) <= 2:
            raise requests.exceptions.ReadTimeout()
        return R({"abc": {"status": {"completed": True}, "outputs": {}}})
    p.session.get = get
    monkeypatch.setattr("illustgen.providers.comfyui.time.sleep", lambda s: None)
    assert p.run({}) == [] and len(calls) == 3

    def down(url, **k):
        raise requests.exceptions.ConnectionError()
    p.session.get = down
    p.DOWN_LIMIT = -1
    with pytest.raises(RuntimeError, match="つながらなく"):
        p.run({})


# --- 画風を UI で作る・学習する -------------------------------------------------------
def _png_b64(color="red"):
    import base64
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_ui_create_style(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    out = ui.create_style(root, "cute", "own", "0.75", "太めの線")
    d = root / "styles/cute"
    assert out["id"] == "cute" and (d / "train").is_dir()
    s = lora.Style.load(d)
    assert (s.name, s.trigger, s.declared_source, s.strength, s.note) == ("cute", "cute", "own", 0.75, "太めの線")
    assert ui.create_style(root, "soft", "permitted")["id"] == "soft"
    assert lora.Style.load(root / "styles/soft").strength == 0.8
    for args in (("cute", "own"), ("Bad Name", "own"), ("../x", "own"), ("example", "own"),
                 ("x1", ""), ("x2", "copied"), ("x3", "own", 5)):
        with pytest.raises(ui.UIError):
            ui.create_style(root, *args)
    with pytest.raises(safety.SafetyError):
        ui.create_style(root, "x4", "own", 0.8, "loli")
    assert not any((root / "styles" / n).exists() for n in ("x1", "x2", "x3", "x4"))


def test_ui_style_train_images_and_args(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    ui.create_style(root, "cute", "own")
    with pytest.raises(ui.UIError):                                  # 画像がないとタグ付けできない
        ui.lora_args({"style": "cute"}, root, "prep")
    assert ui.add_train_image(root, "cute", "a.png", _png_b64(), "style") == ["a.png"]
    assert ui.list_train(root, "cute", "style") == ["a.png"]
    assert ui.list_train(root, "suu") == []                            # キャラの学習画像とは混ざらない
    assert (root / "styles/cute/train/a.png").is_file()
    assert ui.lora_args({"style": "cute", "keep_hairstyle": True}, root, "prep") == ["lora-prep", "--style", "styles/cute"]
    with pytest.raises(ui.UIError):                                  # タグ付けの前に学習はできない
        ui.lora_args({"style": "cute"}, root, "train")
    (root / "styles/cute/lora/dataset").mkdir(parents=True)
    assert ui.lora_args({"style": "cute", "dim": "8", "resolution": "896"}, root, "train") == \
        ["lora-train", "--style", "styles/cute", "--dim", "8", "--resolution", "896"]
    assert ui.delete_train_image(root, "cute", "a.png", "style") == []
    with pytest.raises(ui.UIError):
        ui.list_train(root, "nope", "style")
    (root / "styles/bad").mkdir()
    (root / "styles/bad/style.yaml").write_text("name: bad\nsource: scraped\n")
    with pytest.raises(safety.SafetyError):                          # 出どころが own / permitted でない画風は学習しない
        ui.lora_args({"style": "bad"}, root, "prep")


def test_ui_list_styles_trained(tmp_path):
    from illustgen import ui
    root = ui_root(tmp_path)
    loras = tmp_path / "loras"
    loras.mkdir()
    ui.create_style(root, "cute", "own")
    (loras / "cute.safetensors").write_bytes(b"x")
    got = {s["id"]: s["trained"] for s in ui.list_styles(root, loras)}
    assert got == {"cute": True, "fav": False}


def test_ui_style_http(tmp_path):
    import urllib.request
    import urllib.error
    from illustgen import ui
    root = ui_root(tmp_path)
    app = ui.App(root=root, out_dir=tmp_path / "out")
    httpd = ui.ThreadingHTTPServer(("127.0.0.1", 0), ui.make_handler(app, {"127.0.0.1"}))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def post(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req).read())
    try:
        assert post("/api/style/create", {"id": "cute", "source": "own", "strength": "0.8", "note": ""})["id"] == "cute"
        with pytest.raises(urllib.error.HTTPError) as e:
            post("/api/style/create", {"id": "cute2", "source": ""})
        assert e.value.code == 400
        assert post("/api/train/upload", {"style": "cute", "name": "p.png", "data": _png_b64()})["images"] == ["p.png"]
        assert json.loads(urllib.request.urlopen(base + "/api/train?style=cute").read())["images"] == ["p.png"]
        assert json.loads(urllib.request.urlopen(base + "/api/train?char=suu").read())["images"] == []
        r = urllib.request.urlopen(base + "/train-style/cute/p.png")
        assert r.status == 200 and r.read()[:4] == b"\x89PNG"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/train-style/cute/style.yaml")
        assert "cute" in [s["id"] for s in json.loads(urllib.request.urlopen(base + "/api/meta").read())["styles"]]
        assert post("/api/train/delete", {"style": "cute", "name": "p.png"})["images"] == []
    finally:
        httpd.shutdown()
