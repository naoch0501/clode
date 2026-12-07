# 参照音声づくり（Drama-3-Japanese 用）／ きれいな区間だけを学習素材にする

`scripts/make_refs.py` は、録音から **環境音の入っていない区間だけ** を自動で選んで切り出すツールです。

| モード | 用途 | 長さ | 出力先 | 書き起こし |
|---|---|---|---|---|
| `drama`（既定） | Aratako/Drama-3-Japanese など、参照音声で声をまねる TTS | **10〜15 秒** | `refs/<名前>/` | あり（`.lab`） |
| `sbv2` | Style-Bert-VITS2 の学習素材 | 2〜12 秒 | `inputs/<名前>/` | なし（`train.sh prepare` が行う） |

雑音があると判定した区間は **保存せずに捨てます**。

---

## 1. 録音を置く

エクスプローラーで次のフォルダを作り、録音ファイルを入れます（形式は wav / mp3 / m4a / flac など何でも可）。
```
\\wsl$\Ubuntu-24.04\home\naoch\clode\sources\myvoice
```

## 2. まず判定結果だけ見る（おすすめ）

```bash
cd ~/clode
source scripts/env.sh
python scripts/make_refs.py -n myvoice --dry-run
```

候補ごとに次のように表示されます（保存はされません）:
```
rec01.m4a: 候補 12 / 採用 8 (95 秒) / 除外 4（背景雑音 2、物音 2）
     12.3s〜   24.1s (11.8s)  BAK 4.12  OVRL 3.31  物音 + 3.2dB  採用
     25.0s〜   36.4s (11.4s)  BAK 3.21  OVRL 2.70  物音 + 5.0dB  除外: 背景雑音
     ...
```

| 数値 | 意味 | 既定の合格ライン |
|---|---|---|
| BAK | 背景雑音の少なさ（1〜5。5 が最も静か） | 3.8 以上 |
| OVRL | 総合的な音質（1〜5） | 3.0 以上 |
| 物音 | 発話の合間で一番大きかった音（静かなときの音量から何 dB 大きいか） | +15dB 以上の音が合計 0.1 秒以上あると除外 |

## 3. 本番の実行

```bash
python scripts/make_refs.py -n myvoice              # Drama-3 用
python scripts/make_refs.py -n myvoice --mode sbv2  # Style-Bert-VITS2 用（inputs/myvoice へ）
```

Drama-3 用では、採用したクリップを Whisper large-v3 で書き起こし、次のように保存します。
```
refs/myvoice/
  rec01_0012300.wav     … 10〜15 秒の音声（44.1kHz / 16bit / モノラル）
  rec01_0012300.lab     … その書き起こし（UTF-8 テキスト）
  refs.list             … 一覧（ファイル名|BAK|OVRL|秒数|テキスト）
  best/                 … 品質（BAK+OVRL）が高い上位 3 本の wav と lab
```

- **`.lab` の書き起こしは必ず確認してください。** 参照音声とテキストがずれていると、声のまね方が不安定になります。
  間違いはメモ帳で直して上書き保存（UTF-8）すれば OK です。
- 同じ録音でもう一度実行しても、すでにあるクリップは作り直しません（重複しない）。
  作り直したいときは `refs/myvoice/` の該当ファイルを消してから実行します。

## 4. Drama-3-Japanese に渡す

`refs/myvoice/best/` の **wav と、対応する書き起こし（`.lab` の中身）** を、参照音声として指定します
（Drama-3-Japanese は同じ話者の参照音声を最大 3 本まで使えます）。
指定方法は使う推論環境（SGLang-Omni / audio.cpp / デモ Space など）によって違うので、それぞれの説明に従ってください。

> ⚠ Drama-3-Japanese は約 360 億パラメータで、RX 9070 XT（16GB）には載りません。
> 生成は 24GB 以上の GPU やクラウドで行い、このツールでは **参照データの準備まで** を行います。
> ライセンス（Fish Audio Community License）では、本人の同意なく実在の人物の声をまねることは禁止されています。
> 自分の声、または許可を得た声だけを使ってください。

---

## 判定の調整

| 症状 | 対処 |
|---|---|
| きれいなのに「背景雑音」で落ちる | `--bak 3.5`（ゆるく）。録音機材のノイズが乗っている場合によく起きる |
| 雑音入りが採用されてしまう | `--bak 4.0` や `--event-db 10`（厳しく） |
| 息継ぎ・リップノイズで「物音」になる | `--event-db 20` |
| 候補が少ない（話の間が長い録音） | `--max-gap 2.5`（1 クリップ内で許す沈黙を長く） |
| クリップの長さを変えたい | `--min-sec 8 --max-sec 12` など |

その他のオプションは `python scripts/make_refs.py --help` で確認できます。

## 仕組み

1. ffmpeg で読み込み、silero-VAD（Style-Bert-VITS2 の分割と同じもの）で発話区間を検出。
2. drama モードでは、続けて話している発話を間の沈黙ごとつなぎ、10〜15 秒にまとめる（沈黙が 1.5 秒を超えたら区切る）。
3. 各クリップを [DNSMOS P.835](https://github.com/microsoft/DNS-Challenge)（Microsoft、CC BY 4.0）で採点し、
   背景雑音（BAK）と総合品質（OVRL）を確認。モデルは初回に `models/dnsmos/` へ自動ダウンロード（約 1MB）。
4. 発話の合間に、静かなときより大きな音や、声ではない短い音（ドア・食器・咳払いなど）がないかを確認。
5. 両方を通ったものだけを保存し、drama モードでは Whisper で書き起こす。
