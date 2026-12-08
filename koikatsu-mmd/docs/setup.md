# 導入（最初の 1 回だけ）

## 1. 前提：BepInEx 環境

コイカツ！本体だけでは VMD を読めません。プラグインを動かすために **BepInEx**（MOD ローダー）が必要です。
いちばん簡単なのは、本体＋BepInEx＋定番プラグイン一式をまとめて入れてくれる **HF Patch** を使う方法です。

- 導入後、ゲームフォルダに `BepInEx\` フォルダと `BepInEx\plugins\` があれば OK
- `CharaStudio.exe` を起動して、画面左上などに MOD のバージョン表示やエラーが出ないか確認
- **F1** キーで「Plugin / mod settings（ConfigurationManager）」が開けば、プラグイン設定画面も使えます

## 2. VMD 再生プラグインを入れる

スタジオのキャラに VMD を適用するプラグイン（Honey Select 時代の **VMDPlayPlugin** をコイカツ！向けにした
`KKVMDPlayPlugin` などの「VMDPlay 系」プラグイン）を入れます。
プラグインは配布元・版によって名前や画面が少しずつ違うので、**必ず配布物の README を先に読んでください**。

一般的な入れ方：

1. 配布 zip を展開し、中の `BepInEx\plugins\...\*.dll` を、ゲームフォルダの `BepInEx\plugins\` にコピー
   （zip の中が `BepInEx` から始まっていれば、ゲームフォルダにそのまま上書き展開）
2. `CharaStudio.exe` を起動
3. **F1** の設定画面にプラグイン名が出ていれば読み込み成功。
   ここで **ウィンドウを開くショートカットキー** や VMD フォルダの設定を確認・変更できます

> 確認ポイント：`BepInEx\LogOutput.log` を開き、プラグイン名で検索してエラー（`Error` / `Exception`）が無いか見る。

## 3. 補助ツールの設定（任意）

`tools\config.example.ini` を同じフォルダに `config.ini` という名前でコピーし、ゲームの場所を書きます。

```ini
[koikatsu]
game_dir = C:\illusion\Koikatu
vmd_dir = UserData/VMD
ascii_filenames = true
```

- `game_dir` を空のままにすると、`tools\out\` にまとめるだけになります（あとで手動でコピー）
- `vmd_dir` は、使うプラグインが **決まったフォルダから VMD を読む** タイプなら、そのフォルダに合わせます。
  **ファイル選択ダイアログ** で選ぶタイプならどこでも構いません（`UserData\VMD` にまとめておくと探しやすい）

## 4. 音源の変換用（任意）

プラグインによっては **mp3 を読めない**（wav / ogg のみ）ことがあります。
[ffmpeg](https://ffmpeg.org/) を入れて PATH を通しておくと、取り込み時に mp3 などを自動で wav に変換します。
