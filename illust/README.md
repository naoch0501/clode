# illustgen — キャラクターデザインから成人向けイラストを生成

自作キャラクターのデザイン画(参考画像)を元に、そのキャラクターのイラスト(一般向け / R18)を
外部 GPU 上の **ComfyUI** で生成する CLI です。

```
characters/<名前>/            安全チェック          ComfyUI (自分のPC/RunPod)        outputs/<名前>/
  character.yaml  ─────────►  年齢・語句・写真判定 ─► IP-Adapter(参考画像) + LoRA ─► PNG + audit.jsonl
  design_front.png
```

## 利用ルール(ツール側で強制しています)

| ルール | 仕組み |
|---|---|
| 自作・権利を持つ **架空の** キャラクターのみ | `character.yaml` に `source: original` が必須 |
| **成人のみ** | `age` は 18 以上の数値が必須。プロンプトに常に `adult, mature` を追加し、ネガティブに未成年関連語を常に追加 |
| 未成年を連想させる語は使えない | `ロリ` `JK` `少女` `teen` `schoolgirl` などを含むプロンプトは生成前に停止 (`illustgen/safety.py`) |
| 実在人物の写真は使えない | `photo` `実写` `芸能人` などの語を拒否。カメラの EXIF がある参考画像を拒否 |
| 記録を残す | 全生成のプロンプト・seed・参考画像のハッシュを `outputs/audit.jsonl` に追記 |

自動チェックは完全ではありません。版権キャラクターや、実在人物を描き起こした画像を参考画像に使わないでください。
生成物の公開は、投稿先の規約と法令(日本ではわいせつ物頒布等の規制によるモザイク処理など)に従ってください。

## 1. ComfyUI を用意する

### A. 自分の PC (RX 9070 XT / WSL2) — おすすめ
音声合成用に `scripts/01_install_rocm_wsl.sh` と `02_install_sbv2.sh` を済ませてあれば、
02 の PyTorch を使い回すので、大きなダウンロードは IP-Adapter のモデル(約 3.5GB)だけです。

```bash
cd ~/clode
bash scripts/03_install_comfyui.sh     # ComfyUI + IP-Adapter ノード + モデル。最後に GPU 確認が「OK」と出れば成功
```

画像生成モデル(SDXL 系のアニメ調モデル。Illustrious XL / NoobAI XL 系など)を
`ComfyUI/models/checkpoints/` に置きます。URL が分かっていれば、ダウンロードも同時に行えます:
`CHECKPOINT_URL="https://civitai.com/api/download/models/<ID>" CIVITAI_TOKEN=<キー> bash scripts/03_install_comfyui.sh`

```bash
bash scripts/comfyui.sh          # 起動 → Windows のブラウザで http://localhost:8188
```
`config.yaml` の `comfyui.url` は `http://127.0.0.1:8188` にします。
真っ黒な画像が出る場合は `bash scripts/comfyui.sh --fp32-vae`、VRAM 不足なら `--lowvram` を付けます。

### B. RunPod(GPU を借りる)
手順は [docs/runpod-setup.md](docs/runpod-setup.md) にあります。Pod の URL
`https://<POD_ID>-8188.proxy.runpod.net` を `config.yaml` に書きます。

## 2. セットアップ

```bash
cd illust
uv venv .venv && source .venv/bin/activate     # uv は scripts/02 or 03 で導入済み
uv pip install -r requirements.txt
cp config.example.yaml config.yaml      # url と checkpoint を書き換える
python -m illustgen ping                # GPU 名が表示されれば接続 OK
```

## 3. キャラクターを登録する

`characters/example/` をコピーし、デザイン画を置いて `character.yaml` を書き換えます。

```bash
cp -r characters/example characters/mychar
cp ~/デザイン画/front.png characters/mychar/design_front.png
python -m illustgen check -c characters/mychar
```

- **参考画像**: 正面の全身立ち絵で、背景が無地のものが最もよく効きます。1枚目を使います。
- **appearance / outfit**: 髪色・目の色・服装などをタグで書きます。参考画像だけでは色や細部がぶれるので、タグでも指定してください。
- **LoRA**: 同じキャラクターを安定して出したい場合は、デザイン画と生成画像の良いものを 20〜40 枚集めてキャラ LoRA を学習し、`lora:` に指定するのが最も効果的です。

## 4. 生成する

```bash
# 一般向け
python -m illustgen generate -c characters/mychar -s "standing, smile, city street, night" -n 4

# R18
python -m illustgen generate -c characters/mychar -r r18 -s "lying on bed, bedroom, soft lighting" -n 4

# 参考画像の効き具合を調整(強いと構図まで似る、弱いと特徴が薄れる)
python -m illustgen generate -c characters/mychar -s "sitting, cafe" --weight 0.5 --seed 1234
```

生成するたびに `outputs/<キャラ名>/<日時>_<名前>/` というフォルダができ、画像(`<seed>_0.png`)と
`prompt.txt`(シーン、seed、LoRA、Positive / Negative の全文、同じ設定で出し直すコマンド)が入ります。
フォルダ名は `--name` で決められます(省略時はシーンの先頭のタグから作ります。R18 は先頭に `r18_` が付きます)。

| オプション | 内容 |
|---|---|
| `--name` | 保存フォルダの名前(例: `--name タオル見せつけ`) |
| `-s` | シーン・ポーズ・構図のタグ |
| `-r general / r18` | レーティング。既定は general |
| `-n` | 枚数(seed を 1 ずつ増やす) |
| `--weight` | 参考画像の強さ 0.0〜1.0(既定はキャラ定義の `reference_weight`) |
| `--start-at` / `--end-at` | 参考画像を効かせる区間 0.0〜1.0。色が濁るときは `--start-at 0.3` など |
| `--outfit "..."` / `--no-outfit` | この回だけ服装タグを差し替える / 入れない(`--no-outfit` は、R18 なら `completely nude` を足し、普段の服のタグをネガティブに入れる。general では全裸にならないので注意が出る) |
| `--no-reference` | 参考画像を使わない(LoRA だけで描く) |
| `--width --height --steps --cfg --checkpoint` | 設定ファイルの既定値を上書き |

## 5. キャラクター LoRA を作る(手元の GPU で学習)

参考画像(IP-Adapter)だけでは、キャップの形や髪型などの細部が安定しません。
キャラクターの LoRA を作ると、参考画像なしで同じキャラクターを描けるようになり、服装もタグで切り替えられます。

### 準備(最初の 1 回)
```bash
cd ~/clode
bash scripts/04_install_lora_trainer.sh          # sd-scripts を venv-train/ に入れる(PyTorch は使い回し)
cd illust && source .venv/bin/activate
uv pip install -r requirements-lora.txt           # 自動タグ付けの部品
```

### 学習画像を集める
`characters/<名前>/train/` に、そのキャラクターの画像を **15〜30 枚** 置きます。
- 三面図は 1 体ずつ切り出す(正面・横・後ろを別々の画像に)
- 表情、ポーズ、構図(顔のアップ・上半身・全身)がばらけているほどよい
- 生成した画像のうち、よく似ているものを加えてもよい
- 背景は白か透明が扱いやすい(透明は自動で白にします)
- **実在人物の写真、未成年に見える絵、R18 の絵は入れない**(一般向けのデザイン画でよい)

### 学習データを作る(自動タグ付け)
```bash
python -m illustgen lora-prep -c characters/meto
```
- 各画像にタグを付け、`characters/meto/lora/dataset/` に保存します(初回はタグ付け用モデル約 400MB を取得)。
- 髪・目など **キャラ固有の特徴のタグは外し**、代わりにトリガーワード(例: `meto_oc`)を付けます。
  これで「meto_oc」という言葉にキャラの見た目が覚えられます。服装のタグは残すので、服は後から変えられます。
- 未成年・実写と判定されるタグが付いた画像があると止まります。
- 表示されたとおり、`character.yaml` に `trigger: meto_oc` を追加します。

### 学習する
**ComfyUI のターミナルで Ctrl+C を押して ComfyUI を止めてから** 実行します(VRAM を空けるため)。
```bash
python -m illustgen lora-train -c characters/meto
```
- 既定: 10 エポック、合計 約 1600 ステップ。RX 9070 XT で 1〜2 時間程度が目安です。
- 結果は `ComfyUI/models/loras/meto_oc.safetensors`。2 エポックごとの途中経過(`meto_oc-000002` …)も残ります。
- `--dry-run` で、実行するコマンドだけを確認できます。

### 使う
`character.yaml` に追記します:
```yaml
trigger: meto_oc
lora:
  - name: meto_oc.safetensors
    strength: 0.8
```
ComfyUI を起動し直してから、参考画像なしで生成します:
```bash
python -m illustgen generate -c characters/meto -s "standing, smile, cowboy shot" --no-reference
# 途中経過のほうがよい場合もあるので比べる
python -m illustgen generate -c characters/meto -s "standing, smile, cowboy shot" --no-reference --lora meto_oc-000006 --seed 1
```
似すぎて崩れる・絵が固い → 強さを下げる(`--lora meto_oc:0.6`)か、早いエポックを使う。
似ない → 強さを上げる、エポックを増やす(`--epochs 14`)、学習画像を増やす。

### 髪型を切り替える
`character.yaml` に、基本の髪型を `hair:`、切り替え用を `hairstyles:` に書きます(髪の色は `appearance` に残す)。
```yaml
hair: "medium hair, wolf cut, bangs"
hairstyles:
  ponytail: "long hair, high ponytail, bangs"
  bob: "short hair, bob cut, bangs"
```
生成時に `--hairstyle ponytail` で選びます(duo では `--hairstyle-a` / `--hairstyle-b`)。
キャラ LoRA は、作るときに髪型のタグも消すと髪型まで覚えてしまい、あとから変えにくくなります。
髪型を変えたいキャラは **`lora-prep --keep-hairstyle`** で、髪型(長さ・形)のタグを残して学習してください。

### 服装を切り替える
`character.yaml` の `outfits:` に、名前と服装のタグを書きます。いつもの服は今までどおり `outfit:` に書きます。
```yaml
outfit: "orange hoodie, white shirt, red necktie, pleated skirt"
outfits:
  bunny: "playboy bunny, black leotard, rabbit ears, fishnet pantyhose"
  towel: "naked towel, white towel"
```
生成時に `--outfit-preset bunny` で選びます(duo では `--outfit-preset-a` / `--outfit-preset-b`)。
UI では、服装の欄に `outfits` の名前のボタン(👗)が並ぶので、押すだけで切り替わります。
「続けて描く」のほかのキャラにその名前の服がないときは、そのキャラのいつもの服で描きます。セットにも服の名前ごと登録できます。

### 服をトリガーワードで覚えさせる
タグでは描けない、そのキャラだけの服は、服ごとのトリガーワードで覚えさせられます。
1. `train/` の中に、トリガーワードの名前でフォルダを作り、その服を着た画像を入れる(10 枚以上)
   - フォルダ名は半角の小文字・数字・`_` だけ(例: `train/kagari_trenca/`)
   - ほかの服の画像は、今までどおり `train/` の直下に置く
2. `character.yaml` の `outfit_triggers:` に、トリガーワードと「その服の特徴のタグ」を書く。書いたタグは学習データから外れ、外れた分をトリガーワードが覚える
```yaml
outfit_triggers:
  kagari_trenca: "leotard, harness, thighhighs, stirrup legwear"
```
3. いつもどおり `lora-prep` → `lora-train` で学習し直す。`lora-prep` の表示で、フォルダの画像の `.txt` の先頭が `kagari_oc, kagari_trenca, ...` になっていれば OK
4. 描くときは `--outfit "kagari_trenca"` と書く。いつもの服にするなら `outfit: "kagari_trenca"` と YAML に書く

**服ごとにトリガーがあって、キャラ自身の `trigger:` が空のキャラ**(例: 服ごとに `aaren`・`bbren`・`ccren` を服のタグの先頭に書くキャラ)は、そのトリガーを `outfit_triggers:` に書いておく(外すタグは `""` でよい)。こうすると、服を `--outfit`(UI の「指定」)や `--no-outfit`(「全裸」)で置きかえても、普段の服のトリガー(例: `aaren`)を残して LoRA がキャラを呼べる。置きかえた服に自分のトリガーがあれば(例: `--outfit "bbren, ..."`)、それを使う。UI の「普段の服を混ぜない」でも、トリガーはネガティブに入れない
```yaml
trigger: ""
outfit: "aaren, red vest, ..."
outfit_triggers:
  aaren: ""
  bbren: ""
  ccren: ""
```

## 5b. 画風 LoRA を作る

キャラクターとは別に「絵柄」だけを覚えさせる LoRA です。キャラ LoRA と重ねて使えます。

**UI で作る(スマホからもできる)**: 「管理」の「作って学習する」で「🎨 画風」に切り替えます。
1. 「新しい画風を作る」で名前・学習画像の出どころ・強さを入れて「この画風を作る」を押す。トリガーワードと LoRA のファイル名は、名前と同じになります(例: `cute` → `cute.safetensors`)。
2. 「学習する画風」で画風を選び、同じ絵柄の画像を 30〜100 枚入れる。
3. 「1. タグ付け」→ 終わったら「2. 学習」。学習が終わると、② の「画風」で選べます(まだ学習していない画風には「(未学習)」と出ます)。

**コマンドで作るとき**:

1. `styles/example/` をコピーして `styles/<名前>/` を作り、`style.yaml` を書く
   - `source:` は必須。`own`(自分で描いた/自分で生成した画像)か `permitted`(作者から学習の許可を得た画像)
   - 他人の絵を許可なく集めて、その人の画風をまねる LoRA は作れません
2. `styles/<名前>/train/` に **同じ絵柄の画像を 30〜100 枚** 置く(キャラはばらばらでよい)
3. 学習データを作って学習する(ComfyUI は止めておく)
   ```bash
   python -m illustgen lora-prep --style styles/<名前>
   python -m illustgen lora-train --style styles/<名前>
   ```
   キャラ LoRA と違い、髪・目などのタグは消さずに残します(トリガーワードに絵柄だけを覚えさせるため)。
4. 使う(キャラ LoRA に重ねる)
   ```bash
   python -m illustgen generate -c characters/meto -s "..." --no-reference --style <名前>
   python -m illustgen generate -c characters/meto -s "..." --no-reference --style <名前> --style-strength 0.5
   python -m illustgen generate -c characters/meto -s "..." --no-reference --style <名前> --style-file <トリガー>-000006
   ```
   画風が強すぎてキャラが崩れる → `--style-strength` を下げる。キャラ LoRA の強さ(character.yaml)とのバランスで調整します。
5. キャラごとの既定にする(`character.yaml` に書くと、`--style` などを毎回付けなくてよい)
   ```yaml
   style: styles/<名前>
   style_strength: 0.4
   cfg: 4.5
   ```
   コマンドの `--style` / `--style-strength` / `--cfg` が優先されます。画風なしで描くときは `--no-style`。

## 5c. 2 人を 1 枚に描く(duo)

```bash
python -m illustgen duo -a characters/meto -b characters/beni -s "standing, smile, cowboy shot, white background" -n 8
```
左に `-a`、右に `-b` のキャラクターを描きます。中では次の 3 段階を 1 回で行います。

1. **構図**: キャラ LoRA を使わず、左半分に A、右半分に B の外見タグを効かせて、2 人が並んだ絵を描く
2. **左の人**: 左半分だけを A の LoRA で描き直す
3. **右の人**: 右半分だけを B の LoRA で描き直す

LoRA を左右で別々に効かせるので、2 人の特徴が混ざりにくくなります。

| オプション | 内容 |
|---|---|
| `--scene-a` / `--scene-b` | 左 / 右の人だけのタグ(ポーズ・表情など) |
| `--outfit-a` / `--outfit-b` / `--no-outfit` | 服装の差し替え |
| `--lora-a` / `--lora-b` | LoRA の差し替え(例: `--lora-a meto_oc:0.7`) |
| `--refine 0.55` | 描き直しの強さ。上げるとキャラに似るが、構図や 2 人の境目が崩れやすい |
| `--style` など | 画風・CFG は、省略時は `-a` の character.yaml の設定を使う |

既定のサイズは横長の 1216×832 です。結果は `outputs/duo/<A>_<B>/` に保存されます。
2 人が絡む構図(抱き合う・重なるなど)は境目で崩れやすいので、並んで立つ・座る構図が向いています。

## 5c-2. 高解像度で描き直す(--hires)

いつもの大きさで描いたあとに、絵を大きくして同じシードで薄く描き直します(hires fix)。線・目・髪がくっきりします。ComfyUI の標準ノードだけを使うので、追加のインストールは要りません。

```bash
python -m illustgen generate -c characters/beni -s "..." --seed 1234567890 -n 1 --hires 1.5
```
- `--hires 1.5` で 832x1216 → 1248x1824。2 倍まで指定できるが、時間と VRAM が増える
- `--hires-denoise`(既定 0.4)は描き直しの強さ。上げると描き込みが増えるが、元の絵から変わりやすい(0.3〜0.5 が目安)
- 1 枚にかかる時間は 2〜3 倍になるので、気に入ったシードだけを `--seed 番号 -n 1` で描き直すのがおすすめ

## 5d. 画面で組み立てて生成する(ui)

キャラを選び、シーンを決め、結果を見る、の 3 ステップで生成できる画面です。iPhone のホーム画面に追加すると、アプリのように全画面で使えます。

1. 1つ目のターミナルで ComfyUI を起動しておく
2. 2つ目のターミナルで画面を起動する
   ```bash
   cd ~/clode/illust && source .venv/bin/activate
   python -m illustgen ui                                  # PC だけで使う → http://localhost:8189
   python -m illustgen ui --host $(tailscale ip -4)        # スマホからも使う(Tailscale)
   ```
3. 表示されたアドレスを開く。Tailscale のときは `http://<PC の名前>:8189`(例: `http://desktop-xxxx:8189`)でも開ける

**Windows からダブルクリックで起動する**: `illust/windows/` の bat をデスクトップにコピーしておくと、ターミナルを開かずに起動できる。
```bash
cp ~/clode/illust/windows/*.bat "$(wslpath "$(cmd.exe /c 'echo %USERPROFILE%' 2>/dev/null | tr -d '\r')")/Desktop/"
```
(デスクトップが OneDrive の中にあるときは `/Desktop/` を `/OneDrive/Desktop/` に変える)
- `start_all.bat`: ComfyUI と画面の両方を別のウィンドウで開く(画面は 15 秒待ってから)
- `start_comfyui.bat` / `start_ui.bat`: 片方だけ開く(スマホから使える `--host 0.0.0.0` で起動)
- 止めるときは、そのウィンドウで `Ctrl+C`(「バッチ ジョブを終了しますか」には `Y`)か、ウィンドウを閉じる
- エラーで止まったときはウィンドウが開いたままになるので、メッセージを読める
- WSL のディストリビューションが既定のものでないときは、bat の `wsl.exe` を `wsl.exe -d Ubuntu` のように書き換える

**PC 用のソフト(illustgen.exe)**: 生成・ComfyUI の起動・絵のフォルダを開くのを、1 つの画面でできる Windows のソフト。
- 作り方(1 回だけ): WSL で `explorer.exe "$(wslpath -w ~/clode/illust/windows)"` を実行して開いたフォルダの `build_exe.bat` をダブルクリックする。デスクトップに `illustgen.exe` ができる。Windows に最初から入っている .NET Framework 4 のコンパイラを使うので、何も入れなくてよい
- 上の段: 「ComfyUI 起動」(`--lowvram` も選べる)、ComfyUI が動いているかの表示、「スマホ用 UI 起動」「UI を開く」「更新 (git pull)」
- **Claude との連携**: チャットでコードの「コピー」を押すと、`python -m illustgen generate` / `duo` のコマンドなら「コマンドを貼る」欄に自動で入る(生成は「▶ 生成」を押したときだけ)。止めたいときは「Claude のコマンドをコピーで取り込む」のチェックを外す
- 「入力して作る」タブ: キャラ・レーティング・枚数・CFG・サイズ・髪型・服(いつもの / プリセット / 指定 / 全裸)・シーン・ネガティブ・画風なし・seed・hires から生成する。服を「全裸」にしてレーティングが general のときは、R18 に変えるか聞く。服が「全裸」や「服のプリセット」のときは、タグ置き場のタグを服の欄に入れようとしてもシーンに入り、服装は変わらない(`--outfit "completely nude"` だけのときも `--no-outfit` と同じに扱う)。「コマンドにする」で、同じ内容のコマンドにできる(Claude に貼って相談するときに使える)
- 右側: 生成のログと、できた絵のサムネイル(クリックで開く)、「この回のフォルダを開く」「出力フォルダ全体を開く」
- 左端の**タグ置き場**: ブラウザの UI と同じタグ置き場(`my_tags.yaml`)。どちらで足しても両方に出る
  - タグをクリック → 最後に選んだ欄(シーン・服・ネガティブ)に入る。ネガのタグはネガティブ欄へ。もう入っているタグは飛ばす
  - タグ、カテゴリの一覧の行、「＋ 全部入れる」を欄にドラッグ → その欄に入る(カテゴリは丸ごと)
  - **登録**: Claude のチャットなどで選んだ文字を、タグ置き場(一覧かタグの所)にドロップする。欄の名前の横の「⠿ 置き場へ」をつまんでドロップすると、その欄のタグを登録できる。「ネガ:」の後ろはネガティブ用として登録する。確認の画面で、足すカテゴリか、新しいカテゴリの名前を選ぶ
  - 中では `python -m illustgen tags list` / `tags add` を呼んでいる(安全チェックもブラウザの UI と同じ)
- **翻訳**(まず辞書、辞書にない言葉は DeepL)
  - 日本語 → 英語: 欄の名前の横の「あ→A 英語に」、または「全部の欄を英語にする」。`照れた顔、(腕組み:1.2)` のような日本語の部分だけを英語のタグに変える(強さ・英語の部分・行の分け方はそのまま)
  - 英語 → 日本語: 「意味を見る(英→日)」で、タグと日本語の意味を表で見る(コマンドのタブでは `-s` / `--outfit` / `--negative` などの中身)
  - タグ置き場に登録したとき、辞書にないタグにも日本語の名前が付く(DeepL のキーがあるとき)
  - 辞書: タグ置き場の名前、`illustgen/ui/tag_ja.yaml`、自分で付けた名前(`my_labels.yaml`)
  - DeepL のキー: 上の段の「DeepL キー」で入れる(`illust/deepl_key.txt` に保存。環境変数 `DEEPL_API_KEY` でもよい)。無料版(キーが `:fx` で終わる)で十分。キーがないときは辞書だけで訳し、訳せなかった言葉はそのまま残る
  - DeepL の訳は `illust/translate_cache.yaml` に覚えるので、同じ言葉で何度も API を使わない
  - **注意**: 辞書にない言葉は DeepL に送られる(R18 のタグも)
  - 中では `python -m illustgen translate --to en|ja --file <ファイル>` を呼んでいる
- 前回の入力と設定は `%APPDATA%\illustgen\settings.txt` に残る。「設定」ボタンで開ける。WSL のディストリビューションが既定のものでないときは `wsl_distro=Ubuntu` のように書き、ソフトを開き直す
- コマンドは `illust/.launcher/run.sh` に書いてから WSL で動かす(引用符や改行もそのまま動く)
- `git pull` でソフトの中身(`windows/IllustLauncher.cs`)が変わったときは、`build_exe.bat` をもう一度実行する(ソフトを閉じてから)

**iPhone のホーム画面に追加する**: Safari でアドレスを開き、共有ボタン →「ホーム画面に追加」。アイコンから開くと、アドレスバーのない全画面で開く。PC で UI が動いているときだけ使える。

画面の下のタブで切り替えます。

**① キャラ**
- キャラのカードを押して選ぶ。カードの絵は、見本(★)があれば見本、なければ最新の絵
- 服装を「いつもの服」「👗 YAML の outfits」「全裸」「指定」から、髪型を「いつもの髪型」「💇 YAML の hairstyles」から選ぶ
- 「この組み合わせの絵」に、選んだキャラ・服装・髪型で描いた過去の絵が並ぶ(`prompt.txt` から判定)。絵を開いて「☆ 見本にする」を押すと、いちばん上に並び、キャラのカードの絵にもなる。見本は `illust/ui_samples.yaml` に保存(git には入らない)
- 「詳細」の見出しに、今の LoRA・画風・CFG の値が出る(キャラの標準から変えた値には `*`)
- 「詳細」の「このキャラをコピーして、別のキャラを作る」で、同じ LoRA・参考画像のまま、タグだけ違うキャラを作れる(例: ren → ren_slim)。コピーしたらすぐ YAML 編集が開くので、体や服のタグを変えて保存する。学習画像・LoRA の学習データ・backups はコピーしない
- 「詳細」で LoRA・画風・CFG を変えたり、`character.yaml` を編集したりできる(保存時に書き方と安全チェックを確かめ、前の中身は `characters/<名前>/backups/` に 20 個まで残る)。「普段の服を混ぜない」がオンなら、服を替えた回はそのキャラの普段の服をネガティブに入れる(普段の服に入っている髪のタグ(そのキャラの髪・選んだ髪型・appearance にあるもの)と、シーンに自分で入れたタグ、着る服にもあるタグは入れない)

**② シーン**
- 上の「セット」を押すと、シーン・ネガティブが欄に入る(★ は自分で登録したセット)。LoRA・画風・CFG・髪型はそのキャラの標準に戻る
- 「＋ シチュエーションを登録」で、コマンドかタグを貼り付けて名前を付けるだけで登録できる(キャラ・LoRA などは登録しないので、どのキャラでも使える)
- 「まとめて貼り付け」で、タグやコマンド全体を貼り付けて欄に入れる。「入れて生成」でそのまま生成
- 「タグ置き場」のタグをタップすると欄に入る(PC ではドラッグでも入れられる)。−/＋ で強さを 0.1 ずつ変える。強さを付けたタグが多いと注意が出る(色が崩れやすいため)
- 欄のタグの名前の部分をタップすると、日本語の名前(説明)を自分で付けられる。辞書にないタグは「✎ 名前を付ける」と出る。付けた名前はタグ置き場の「★ 自分の辞書」にも並ぶ。保存先は `illust/my_labels.yaml`(git には入らない)
- タグ置き場の辞書と自分の名前にないタグも、よく使うもの(約 500 個)は付属の訳の辞書 `illustgen/ui/tag_ja.yaml` から日本語の訳が出る(英語の横に「訳」の印)。名前の出る順は 自分の名前 → タグ置き場の辞書 → 訳の辞書。訳が気に入らなければタップして自分の名前を付ける。欄に日本語で書いたときも、訳の辞書で英語のタグに変わる(例: 上目づかい → `upturned eyes`)
- 欄の「タグを追加」には日本語でも書ける。自分の辞書と `tags.yaml` の日本語名でぴったり合えば英語のタグに変えて入れ、合わなければ候補のボタンが出る。絵のモデルは英語のタグしかわからないので、日本語のまま欄には入らない
- 服装の欄は、① で「指定」を選んだときだけ出る
- 枚数・繰り返す回数・続けて描くキャラ・シード・高解像度・絵の大きさ・フォルダ名・R18 を決めて、下の「生成」を押す。「続けて描く」のキャラは、それぞれの標準の設定で描く(同じ名前の outfits があればその服)
- 「コマンドを見る・コピー」で、ターミナル用のコマンドをコピーできる

**③ 結果**
- 生成中は「あと ○ 枚・残り約 ○ 分」が出て、「止める」も押せる。PC で始めた生成も、スマホで開けば進み具合が見える(画面から始めた生成のみ)
- 生成中に「生成」を押すと、予約に入る(ボタンが「予約する(待ち N)」になる。20 個まで)。今の生成が終わると、上から順に描く。「今の生成」の下の一覧で、✕ で 1 つ消す・「予約を全部消す」ができる。「止める」は今の生成だけを止め、次の予約が始まる
- ② の「組み合わせ」の上の **お助けスイッチ**(色を落ち着かせる / 修正線を消す / キャラが増えるのを防ぐ / 目をはっきり描く)は、押している間、決まったタグをシーンとネガティブに足す(コマンドにも入る)。「修正線を消す」は R18 のときだけ。中身は `illustgen/ui/tags.yaml` の `helpers:` で直せる
- 「今の生成」の下で、服装(いつもの服・全裸・👗 YAML の outfits・② で指定した服)、髪型(いつもの髪型・💇 YAML の hairstyles)、画風(キャラの標準・🎨 styles/ の画風・画風なし)、画風の強さ(スライダーと − / ＋ で 0.05 ずつ、「標準」でキャラの標準に戻す)、枚数(− / ＋、`1` `4` `8` `16`)を変えて、「この設定で生成」でそのまま描ける。② の今の設定で描く(服装・髪型・画風・画風の強さ・枚数は ① ② と同じもの)。シードが入っていると「シードを外す」が出る
- 絵を押すと、大きく見る・seed を確かめる・「見本にする」・「コマンドをコピー」ができる(同じシードで描き直すときは、② の seed の欄にその seed を入れる)
- 「コマンドをコピー」は、その絵を描いたコマンドと seed をコピーする(欄は変わらない)。Claude に貼って「ここを変えて」と頼むときに使う
- 拡大した絵は左右にスワイプ(PC は ‹ › のボタンか ← → キー)で、同じ並びの前後の絵に移れる。下に「3 / 12」のように何枚目かが出る。Esc か背景を押すと閉じる
- これまでのフォルダごとに「★ このプロンプトを登録」(そのときのプロンプトをセットとして登録。今の欄は変わらない)と「② に読み込む」がある
- 「登録したセット」で、セットを使う・名前を変える・消すができる。保存先は `illust/my_presets.yaml`(git には入らない)
- セットの「コピー」で、そのセットのコマンドをコピーできる(今の欄は変えない。キャラ・R18・枚数・サイズは今の画面の設定、LoRA・画風・CFG・髪型はキャラの標準)。Claude のチャットに貼って「◯◯を変えて」と頼むときに使う。iPhone でコピーできなかったときは、コマンドを見せる画面が開くので、そこの「コピー」を押す

**セットの管理**(② のセットの並びの「⚙ セットを管理」、③、管理 から開く)
- ★(自分のセット)も、★なし(組み込みのセット)も、まとめて「直す」「複製」「使う」「消す」ができる。上の「＋ 新しいセット」で新しく作れる
- 編集の画面では、ポジティブ(シーン)とネガティブを別々の欄に貼り付ける。改行や「Positive:」「Negative:」の見出しが混ざっていても、タグだけにして保存する。`(tag:1.2)` の強さはそのまま残る
- 服装は「いつもの服」「全裸」「服を指定」「YAML の outfits の名前」から選ぶ。「コマンドから読み込む」に `python -m illustgen ...` を丸ごと貼ると、各欄に分けて入る
- 組み込みのセットを直しても `illustgen/ui/tags.yaml` は書き換えない(`git pull` で止まらないように)。直したものは同じ名前で `illust/my_presets.yaml` に保存され、「元に戻す」で消すと組み込みのほうに戻る
- 組み込みのセットを消すと `illust/hidden_presets.yaml` に名前が入って隠れる。下の「消した組み込みのセット」の「戻す」で、いつでも出せる

**服のタグを外す**(① の服装の下)
- 「いつもの服」か「👗 切り替えの服」のとき、その服のタグがボタンで並ぶ。タップで OFF(打ち消し線)、もう一度で ON。例: hinano の `stuffed bunny toy, holding stuffed bunny toy` を外すと、ぬいぐるみを持たずに描く
- OFF があると、残りのタグを `--outfit "…"` で渡し(`--outfit-preset` の代わり。全部 OFF なら `--no-outfit`)、外したタグはネガティブに入る(シーンに自分で入れたタグは入れない)
- OFF はキャラごとに覚える。服を切り替えても、同じタグがあれば OFF のまま。「全部戻す」で今の服の OFF を戻す。③ の結果の「服装」の下にも同じボタンが並び、そこで切り替えて「この設定で生成」できる(① と ③ は同じ状態)

**体の調整(スライダー)**(② のネガティブ欄の下。押すと開く)
- 胸の開き方(寄せる ↔ 開く)・乳首の大きさ・乳首の太さ(細い ↔ 太い)・陥没乳首(出ている ↔ 陥没)・乳輪の大きさ・乳輪のぷっくり(平ら ↔ ぷっくり)・陰毛の量(無毛 ↔ 生えている)・陰毛の範囲(上だけ ↔ ビラビラのまわりまで)・まんこの形(一本線 ↔ ビラビラ)は、真ん中が「指定なし」(キャラのまま)。左右に動かすと、その向きのタグの強さが 0.5〜1.5 で 0.1 ずつ変わる(例: 乳輪を右に → `(large areolae:1.3)`)。「−」「＋」で 1 目盛りずつ動かせる
- 胸の大きさは、種類(小さめ / ふつう / 大きめ / とても大きい / 爆乳)を選ぶと、下に強さ(0.5〜1.5、初めは 1.2)が出る
- 強くすると足されるタグもある(開き方 1.2 以上で `wide-set breasts`、陰毛 0.8 以下で `sparse pubic hair`・1.3 以上で `excessive pubic hair`、ビラビラ側はいつも `(detailed pussy:1.1)` も入る)。反対のタグはネガティブの後ろに入る(ほかのスライダーでシーンに入ったタグはネガティブに入れない。例: 乳首の大きさを右・陥没乳首を右にすると、両方シーンに入る)。各行の下に入るタグが出て、コマンドにも出る
- 欄にもう同じタグがあれば重ねない(欄の強さが優先)。シーンに自分で入れたタグは、ネガティブには入れない
- 強さを付けたタグが多いと色が崩れやすいので、警告の数にスライダーの分も数える
- キャラごとに覚える。セットを使っても変わらない。「全部 指定なしに戻す」で戻る
- 規則の表は `illustgen/ui.py` の `BODY_SLIDERS` と `BREAST_KINDS`

**タグ置き場の管理**(② のタグ置き場の見出しの「⚙ 管理」、管理 から開く)
- 上でカテゴリ(ポーズ・構図…)を選ぶと、中のタグが並ぶ。各タグを「直す」(日本語の名前・タグ・強さ)「消す」ができる
- 「＋ このカテゴリに足す」で1つずつ、「まとめて貼り付け」に `mirror, (hand over eyes:1.2)` のように貼ると一度に足せる(強さもそのまま。日本語の名前は辞書にあればそれ、なければタグのまま。あとで直せる)。同じタグがもうあれば飛ばす
- ふつうのカテゴリにも「ネガティブ欄に入れる」タグを入れられる(足すときのチェック、または「直す」で)。同じ目的のポジティブとネガティブを1つのカテゴリにまとめておける(例: 「ビラビラ詳細」に `(labia:1.3)` と、ネガティブ用の `(cleft of venus:1.3)`)。② のタグ置き場では「ネガ:」と付いて、タップするとネガティブ欄に入る。「＋ 全部入れる」はそれぞれの欄に分けて入れる。「まとめて貼り付け」では、「ネガ:」(または `--- Negative ---` の見出し)より後ろのタグがネガティブ用になる
- 「＋ カテゴリ」で自分のカテゴリを作れる(ネガティブ欄用にもできる)。カテゴリの名前を変える・消すもできる
- 「★ 自分の辞書」のタブでは、自分で付けた日本語の名前を直す・消す・足すができる
- 組み込みのタグやカテゴリを直したり消したりしても `illustgen/ui/tags.yaml` は書き換えない。変更は `illust/my_tags.yaml`(git には入らない)に保存される。直したものは「元に戻す」、消したものは下の「消したタグ・カテゴリ」の「戻す」で戻せる
- 安全チェックに引っかかる語(例: `selfie`)は足せない
- ② のタグ置き場でカテゴリのタブを開くと、先頭に「＋ 全部入れる(N 個)」が出る。押すと、そのカテゴリのタグを全部(登録した強さで)シーン欄に入れる(服装欄を選んでいて指定の服ならそちら。ネガティブ欄用のカテゴリはネガティブ欄)。もう入っているタグは飛ばす。例: 自分のカテゴリ「エマの胸」に乳首・乳輪のタグを入れておき、胸を出すときだけ押す

**管理**
- 「比べる」をオンにすると、② の「生成」で、選んだ LoRA(途中経過 `000004`・`000006`… と完成版)× 強さ(例: `0.7, 0.8, 0.9`)を同じシードで 1 組ずつ描いて並べる
- 「新しいキャラを作る」「学習画像」「学習する(1. タグ付け → 2. 学習)」を画面から実行できる。進み具合とログは ③ に出る。学習中はほかの生成はできない

タグの辞書は `illustgen/ui/tags.yaml`。日本語名とタグを足せば画面に出る。

## 5e. 描いた絵を動画にする(video)

描いた絵 1 枚と、動きを書いた英語の文から、約 3 秒の動画(mp4)を作ります。モデルは Wan 2.2 TI2V 5B です(VRAM 16GB に入ります)。

### 準備(最初の 1 回)
ComfyUI を止めてから、次を実行します。ComfyUI を新しくして、動画のモデル(合計 約 18GB)を入れます。途中で止まっても、もう一度実行すれば続きから取ります。
```bash
cd ~/clode && bash scripts/05_install_wan_video.sh
```
終わったら、ComfyUI と UI を立ち上げ直します。

### コマンドで作る
```bash
cd ~/clode/illust && python -m illustgen video -i outputs/<キャラ>/<フォルダ>/123_0.png -m "she smiles and waves her hand at the viewer"
```
- 動画は、元の絵と同じフォルダに `123_0_video_<seed>.mp4` で保存されます。作ったコマンドは同じフォルダの `video.txt` に残ります。
- 一般 / R18 は、元の絵のフォルダの `prompt.txt` から自動で決まります(`-r r18` で指定もできます)。
- `--seconds 2`(短いほど早く、崩れにくい。1〜8)、`--seed 番号`、`--steps 20`、`--cfg 5`。
- 大きさは、元の絵の縦横比のまま、長い辺が 832 になります(832×1216 の絵 → 576×832)。
- 1 本に数分〜十数分かかります。初めての 1 本は、モデルの読み込みで特に長くかかります。

### 画面(UI)で見る
動画は、UI からは作れません(上のコマンドで作ります)。
できた動画は、結果と「最近の結果」に ▶ の印付きで並び、押すと再生します。動画のプレビューの「🔁 GIF にする」で、ループする GIF にもできます。

### ループする GIF にする
動画を、再生のあと逆再生で戻る GIF にします(行って戻るので、つなぎ目が必ずきれいです。ピストン・揺れ・まばたきのような往復の動きに向きます)。
最初に 1 回だけ、`cd ~/clode/illust && pip install -r requirements.txt` を実行してください(動画を読む `av` が入ります)。
- 動画と一緒に作る: `video` に `--gif` を付けます。
- 作ってある動画から作る: UI では動画のプレビューの「🔁 GIF にする」を押します。コマンドなら次のとおりです(ComfyUI は使わないので、すぐ終わります)。
  ```bash
  cd ~/clode/illust && python -m illustgen gif -i outputs/<キャラ>/<フォルダ>/123_0_video_<seed>.mp4
  ```
- GIF は、動画と同じフォルダに `.gif` で保存されます。1 秒 12 コマ、長い辺 480 です(3 秒で数 MB)。
- なめらかにしたいとき: `--fps 24`。軽くしたいとき: `--size 360`。逆再生で戻らないとき: `--no-pingpong`。
  `video --gif` のときは、`--gif-fps`・`--gif-size` で同じ指定ができます。

### うまくいかないとき
- `out of memory`(VRAM が足りない): `--seconds 2` にする。それでもだめなら、`config.yaml` の `video:` に `long_side: 640` を書くか、ComfyUI を `bash scripts/comfyui.sh --lowvram` で立ち上げる。
- 「ComfyUI がワークフローを拒否しました」で `Wan22ImageToVideoLatent` などが出る: ComfyUI が古いので、`05_install_wan_video.sh` をもう一度実行する。
- 動きが小さい・崩れる: 動きの文を 1 つの動作だけにする(「手を振る」と「振り向く」を同時に頼まない)。

## 6. 画像の一部だけ直す(インペイント)

ComfyUI の画面で使うワークフローを用意しています(illustgen の安全チェックは通らないので、
成人の自作キャラクターの画像だけに使ってください)。

1. `workflows/inpaint.json`(LoRA を作ったあとは `inpaint_lora.json`)を ComfyUI の画面にドラッグ&ドロップ
2. 「直したい画像」ノードの **upload** から画像を選ぶ
3. そのノードを右クリック → **マスクエディタで開く** → 直したい部分を塗って **保存**
4. Positive に直したあとの内容のタグを書く(例: `smile, closed mouth` / `detailed hands, five fingers`)
5. 「生成」ノードの **denoise** を調整して実行(0.4〜0.6: 軽く直す、0.7〜1.0: 大きく変える)

塗った部分以外は元の画像のまま残ります。結果は `ComfyUI/output/inpaint_*.png` です。

**大きい画像で時間がかかる場合**は `inpaint_crop.json` / `inpaint_crop_lora.json` を使います。
塗った周りだけを 1024×1024 に切り出して描き直し、元の解像度のまま貼り戻すので速く、細部もきれいになります
(カスタムノード ComfyUI-Inpaint-CropAndStitch が必要。`scripts/03_install_comfyui.sh` を再実行すると入ります)。
「切り出す」ノードの `context_from_mask_extend_factor`(既定 1.5)を上げると、周りの状況をより多く見て描きます。

画風 LoRA(`--style`)を付けて生成した画像は、**`inpaint_crop_lora_style.json`** で直すと、描き直した部分の絵柄が周りと合います。
「キャラ LoRA」と「画風 LoRA」ノードの強さを、生成したときと同じにしてください。

## ファイル構成

| パス | 内容 |
|---|---|
| `illustgen/cli.py` | コマンド本体(プロンプト組み立て・生成・保存) |
| `illustgen/safety.py` | 安全チェック(年齢・禁止語・写真判定・強制プロンプト) |
| `illustgen/character.py` | `character.yaml` の読み込み |
| `illustgen/lora.py` | LoRA 学習データの準備(自動タグ付け)と学習コマンド |
| `illustgen/providers/comfyui.py` | ComfyUI API クライアント、LoRA の自動挿入 |
| `workflows/sdxl_ipadapter.json` | 参考画像あり(IP-Adapter)のワークフロー |
| `workflows/inpaint.json` / `inpaint_lora.json` | ComfyUI の画面で使うインペイント用(LoRA なし / あり) |
| `workflows/inpaint_crop.json` / `inpaint_crop_lora.json` | 塗った周りだけ切り出して描き直すインペイント(大きい画像向け) |
| `workflows/inpaint_crop_lora_style.json` | 上に画風 LoRA も加えた版。画風を付けて生成した画像を直すとき、絵柄を合わせられる |
| `workflows/sdxl_txt2img.json` | 参考画像なしのワークフロー |
| `illustgen/video.py` / `workflows/wan22_i2v.json` | 描いた絵を動画にする(Wan 2.2 TI2V 5B)、ループする GIF にする |
| `tests/` | `python -m pytest tests` |

ワークフローは ComfyUI の「API 形式で保存」と同じ形式で、`"{{positive}}"` のようなプレースホルダが値に置き換わります。
ComfyUI で作り込んだワークフローを API 形式で書き出し、値をプレースホルダにすれば差し替えられます。
