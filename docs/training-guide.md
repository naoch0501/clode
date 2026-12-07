# 声の学習 手順書（詳細版）

セットアップ（ROCm・Style-Bert-VITS2 のインストール）が終わっている前提の、**毎回の学習手順** です。
モデル名は `myvoice` の例で書いています。別の名前にする場合は読み替えてください。

---

## 0. 録音ファイルを置く（Windows 側）

> 環境音（物音・車・エアコンなど）がところどころ入っている録音は、`sources\myvoice` に置いて
> `python scripts/make_refs.py -n myvoice --mode sbv2` を実行すると、きれいな区間だけが `inputs\myvoice` に入ります
> （手順 1 で Ubuntu を起動してから実行。詳しくは [drama3-refs.md](drama3-refs.md)）。

1. エクスプローラーのアドレス欄に次を貼り付けて Enter:
   ```
   \\wsl$\Ubuntu-24.04\home\naoch\clode\inputs\myvoice
   ```
   フォルダが無い場合は `inputs` の中に `myvoice` フォルダを作る。
2. 録音ファイル（wav / mp3 / m4a / flac など）をドラッグ＆ドロップで入れる。
   - 合計 **30 分以上** が目安。1 ファイルは短くても長くてもよい（2 秒未満の部分は捨てられる）。
   - 学習に使いたくない録音（ささやき声・BGM 入りなど）は入れない。

---

## 1. Ubuntu を起動して準備する

1. スタートメニュー →「**Ubuntu 24.04**」をクリック。
2. 黒い画面（ターミナル）で次を 1 行ずつ実行:
   ```bash
   cd ~/clode
   git pull
   source scripts/env.sh
   ```
3. 行の先頭が `(venv) naoch@...:~/clode$` になっていれば OK。

> ⚠ 以降のコマンドは、すべてこの `(venv)` が付いた状態で実行する。
> Ubuntu を開き直したら、毎回 手順 1 からやり直す。

---

## 2. 前回の文字起こし修正を退避する（2 回目以降のみ）

前に `esd.list` を手で直したことがある場合だけ実行:
```bash
cp Style-Bert-VITS2/Data/myvoice/esd.list ~/esd.list.mine
```
初めての場合や、前回の修正が不要な場合は飛ばしてよい。

---

## 3. 分割と自動文字起こし

```bash
bash scripts/train.sh prepare myvoice
```

画面に出るものと意味:

| 表示 | 意味 |
|---|---|
| `Found ○ audio files.` | 録音ファイルが ○ 個見つかった |
| `already exists, deleting...` | 前回の分割結果を消して作り直している（正常） |
| `Slice done! Total time: ○ min, ○ files.` | 分割完了。合計 ○ 分・○ 個 |
| `Loading HF Whisper model` | 文字起こしモデル読み込み（初回は約 3GB ダウンロード） |
| `○/○ [..]` | 文字起こしの進み具合 |
| `文字起こし完了: ○ 件` | **完了** |

- `UserWarning` / `deprecated` / `onnxruntime ... GPU device discovery failed` は無視してよい。
- `Total time` が 30 分未満なら、録音を足すと品質が上がる。

---

## 4. 前回の修正を戻す（手順 2 を実行した場合のみ）

```bash
cd ~/clode/Style-Bert-VITS2/Data/myvoice
awk -F'|' 'NR==FNR{fix[$1]=$0; next} ($1 in fix){print fix[$1]; next} {print}' \
  ~/esd.list.mine esd.list > esd.list.merged && mv esd.list.merged esd.list
cd ~/clode
```
同じ録音から作られた行は前回の修正内容に置き換わり、新しい行だけが Whisper の結果のまま残る。

---

## 5. 文字起こしを確認・修正する（品質に一番効く）

1. エクスプローラーで開く:
   ```
   \\wsl$\Ubuntu-24.04\home\naoch\clode\Style-Bert-VITS2\Data\myvoice\esd.list
   ```
   右クリック →「プログラムから開く」→ メモ帳。
2. 1 行がこの形になっている:
   ```
   ファイル名.wav|myvoice|JP|話した内容
   ```
   **一番右の「話した内容」だけ** を直す。左の 3 つと `|` は触らない。
3. 直すポイント:
   - 聞き間違い（例: 休養 → 急用）を直す。
   - 意味が通らない行、咳・笑い・雑音だけの行は **行ごと削除**。
   - 迷ったら削除してよい（数行減っても問題ない）。
4. 音を確認したいとき: 同じ場所の `raw` フォルダの wav をダブルクリック。
5. **上書き保存**（文字コードは UTF-8 のまま）。

---

## 6. 学習する

```bash
bash scripts/train.sh train myvoice
```

流れ:

| 表示 | 意味 |
|---|---|
| `Step 2: start resampling` | 音量・サンプリングレートを揃える |
| `Step 3: start preprocessing text` | テキストの読みを解析 |
| `Step 4: start bert_gen` | BERT 特徴量の計算（最初は止まって見えることがある） |
| `Epoch 1(…%)/100` | **学習中**。100 エポックで終了 |
| `Saving model ... model_assets/myvoice/myvoice_e○_s○.safetensors` | 途中保存（1000 ステップごと） |
| `学習完了。モデル: ...` | **完了** |

- 所要時間の目安: 素材 30 分で数時間。
- 学習中は Ubuntu の画面を **閉じない**。PC のスリープもオフにしておく。
- 途中で止めるとき: `Ctrl + C`。
- 止めたところから再開するとき:
  ```bash
  cd ~/clode && source scripts/env.sh
  cd Style-Bert-VITS2
  python train_ms_jp_extra.py --skip_default_style
  ```
- エポック数を変えたいとき: `EPOCHS=200 bash scripts/train.sh train myvoice`
- `HIP out of memory` が出たら: `BATCH=2 bash scripts/train.sh train myvoice`

---

## 7. 喋らせる

```bash
python scripts/speak.py -m myvoice --text "こんにちは。今日はいい天気ですね。" --out a.wav
```
- `保存しました: /home/naoch/clode/a.wav` と出たら完成。
- エクスプローラーで `\\wsl$\Ubuntu-24.04\home\naoch\clode\a.wav` をダブルクリックで再生。

便利なオプション:

| オプション | 例 | 意味 |
|---|---|---|
| `--speed` | `--speed 1.2` | 話速（大きいほど速い） |
| `--file` | `--file genkou.txt` | テキストファイルを読み上げ（改行ごとに区切る） |
| `--checkpoint` | `--checkpoint myvoice_e50_s5000.safetensors` | 途中保存のモデルを使う |
| `--style` | `--style Neutral` | スタイル（`--list-styles` で一覧） |

### 一番良いモデルを選ぶ
途中保存されたモデルの一覧:
```bash
ls Style-Bert-VITS2/model_assets/myvoice/
```
いくつか `--checkpoint` で同じ文を喋らせ、聞き比べて一番自然なものを使う。
学習が進みすぎると逆に不自然になることもある。

---

## 8. 終わるとき

- 画面を閉じる: `exit`
- WSL を完全に止める（メモリ解放）: PowerShell で `wsl --shutdown`

---

## うまくいかないとき

[troubleshooting.md](troubleshooting.md) を参照。解決しない場合は、エラーの最後の 30 行ほどを控えておく。
