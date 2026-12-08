# コイカツ！× MMD：スタジオで VMD モーションを踊らせる

コイカツ！（Koikatu / Koikatsu Party）の **CharaStudio** で、MMD 用のモーションファイル（**VMD**）を
キャラに読み込んで踊らせるための手順と、面倒な下準備を自動化する補助ツールです。

## 最短手順（3 ステップ）

1. **準備（最初の 1 回だけ）** — BepInEx 環境と VMD 再生プラグインを入れる → [docs/setup.md](docs/setup.md)
2. **VMD を取り込む** — 初回は `tools/vmd_drop.bat` をダブルクリックしてコイカツ！の場所を設定（[詳しく](docs/setup.md#3-補助ツールの設定自動最初の-1-回だけ)）。
   以降は、配布 zip を展開したフォルダ（または VMD・音源ファイル）を
   [`tools/vmd_drop.bat`](tools/vmd_drop.bat) にドラッグ＆ドロップ
   - モーション / カメラ / 表情 / 音源を自動で判別し、長さを表示
   - 曲ごとのフォルダに **半角英数字のファイル名** でまとめてコピー（文字化け対策）
3. **スタジオで再生** — キャラを置く → プラグインの画面でモーションを選ぶ → 再生 → [docs/usage.md](docs/usage.md)

うまく動かないときは [docs/troubleshooting.md](docs/troubleshooting.md)。

## フォルダ構成

```
koikatsu-mmd/
  docs/setup.md            導入（BepInEx・プラグイン・確認方法）
  docs/usage.md            スタジオでの操作手順（読み込み〜音合わせ〜保存）
  docs/troubleshooting.md  よくある問題と対処
  tools/vmd_tool.py        VMD 確認・整理ツール（Python 標準ライブラリのみ）
  tools/vmd_drop.bat       ↑をドラッグ＆ドロップで使うための Windows 用バッチ
  tools/config.example.ini 配置先の設定（config.ini にコピーして使う）
```

## 補助ツールをコマンドで使う場合

Windows に Python 3.9 以上が入っていれば動きます（追加インストール不要）。

```bash
python tools/vmd_tool.py setup                    # コイカツ！の場所を設定（初回）
python tools/vmd_tool.py info  "ダンス.vmd"        # 種別・長さ・キー数・指/足IK/表情の有無
python tools/vmd_tool.py scan  "展開したフォルダ"    # フォルダ内の VMD と音源を一覧
python tools/vmd_tool.py import "展開したフォルダ" --name MyDance   # 曲ごとにまとめてコピー
```

> ⚠️ 配布されているモーション・カメラ・楽曲は、それぞれの **配布元の利用規約** に従って使ってください
>（改変・再配布・動画公開の可否などは作品ごとに異なります）。
