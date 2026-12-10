// illustgen の PC 用ソフト(Windows)。build_exe.bat で exe にする。
// Windows に最初から入っている .NET Framework 4 の csc.exe (C# 5) でコンパイルできるように書く:
// $"..." や ?. や => のメソッドは使わない。
//
// - ComfyUI / スマホ用 UI を 1 クリックで起動する
// - Claude が書いたコマンドを、コピーしただけで生成欄に取り込む(クリップボードを見張る)
// - 入力欄からコマンドを組み立てて生成する
// - 生成した絵のサムネイルと、フォルダを開くボタン
// 生成そのものは WSL の python -m illustgen を wsl.exe で動かす。
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

namespace IllustLauncher
{
    static class Program
    {
        [DllImport("user32.dll")]
        static extern bool SetProcessDPIAware();

        [STAThread]
        static void Main()
        {
            try { SetProcessDPIAware(); } catch { }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new MainForm());
        }
    }

    // 「入力して作る」タブの値
    public class FormValues
    {
        public string Character = "";
        public bool R18;
        public int Count = 4;
        public decimal Cfg = 4m;
        public int Width = 832, Height = 1216;
        public string Hairstyle = "";      // 空ならいつもの髪型
        public string OutfitMode = "default"; // default / preset / custom / none
        public string OutfitPreset = "";
        public string Outfit = "";
        public bool NoStyle;
        public string Seed = "";
        public string Hires = "";          // 空ならなし
        public string Scene = "";
        public string Negative = "";
    }

    // 画面に関係しない処理(テストしやすいように分けておく)
    public static class Util
    {
        public const string Branch = "claude/funny-edison-303o2b";

        // bash 用に '...' で囲む(中の ' は '\'' にする)
        public static string BashQuote(string s)
        {
            return "'" + (s ?? "").Replace("'", "'\\''") + "'";
        }

        // Windows のコマンドライン用に 1 つの引数として囲む(CommandLineToArgvW の規則)
        public static string WinArgQuote(string s)
        {
            var sb = new StringBuilder("\"");
            int bs = 0;
            foreach (char c in s ?? "")
            {
                if (c == '\\') { bs++; continue; }
                if (c == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; continue; }
                sb.Append('\\', bs); bs = 0;
                sb.Append(c);
            }
            sb.Append('\\', bs * 2);
            sb.Append('"');
            return sb.ToString();
        }

        public static string ToLf(string s)
        {
            return (s ?? "").Replace("\r\n", "\n").Replace("\r", "\n");
        }

        public static string ToCrLf(string s)
        {
            return ToLf(s).Replace("\n", "\r\n");
        }

        // Claude が書いた illustgen の生成コマンドか
        public static bool IsIllustCommand(string t)
        {
            if (string.IsNullOrEmpty(t) || t.Length > 50000) return false;
            return Regex.IsMatch(t, @"python3?\s+-m\s+illustgen\s+(generate|duo)(\s|$)");
        }

        // Linux の絶対パスを Windows から見たパスにする。
        // winRoot は linuxRoot を wslpath -w したもの(例: \\wsl.localhost\Ubuntu\home\me\clode\illust)
        public static string ToWinPath(string linuxPath, string linuxRoot, string winRoot)
        {
            if (string.IsNullOrEmpty(linuxPath) || !linuxPath.StartsWith("/")) return null;
            if (string.IsNullOrEmpty(linuxRoot) || string.IsNullOrEmpty(winRoot)) return null;
            string tail = linuxRoot.TrimEnd('/').Replace('/', '\\');
            string w = winRoot.TrimEnd('\\');
            if (!w.EndsWith(tail, StringComparison.Ordinal)) return null;
            string prefix = w.Substring(0, w.Length - tail.Length);
            return prefix + linuxPath.Replace('/', '\\');
        }

        // ログの「保存: /home/.../123_0.png」から Linux のパスを取り出す
        public static string SavedPath(string line)
        {
            var m = Regex.Match(line ?? "", @"保存:\s*(/\S.*?\.(png|jpg|jpeg|webp))\s*$", RegexOptions.IgnoreCase);
            return m.Success ? m.Groups[1].Value : null;
        }

        // YAML の section: の下の 1 段目のキーを並べる(outfits: / hairstyles:)
        public static List<string> YamlKeys(string yaml, string section)
        {
            var keys = new List<string>();
            bool inSec = false;
            int indent = -1;
            foreach (string raw in ToLf(yaml).Split('\n'))
            {
                string line = raw.TrimEnd();
                string trimmed = line.TrimStart();
                if (trimmed.Length == 0 || trimmed.StartsWith("#")) continue;
                if (!char.IsWhiteSpace(line[0]))
                {
                    inSec = Regex.IsMatch(line, "^" + Regex.Escape(section) + @"\s*:\s*(#.*)?$");
                    indent = -1;
                    continue;
                }
                if (!inSec) continue;
                var m = Regex.Match(line, @"^(\s+)([A-Za-z0-9_.\-]+)\s*:");
                if (!m.Success) continue;
                int ind = m.Groups[1].Value.Length;
                if (indent < 0) indent = ind;
                if (ind == indent && !keys.Contains(m.Groups[2].Value)) keys.Add(m.Groups[2].Value);
            }
            return keys;
        }

        // 「入力して作る」の値からコマンドを作る
        public static string BuildCommand(FormValues v)
        {
            var sb = new StringBuilder("cd ~/clode/illust && python -m illustgen generate -c ");
            sb.Append(BashQuote("characters/" + v.Character));
            if (v.R18) sb.Append(" -r r18");
            sb.Append(" -n ").Append(v.Count.ToString(CultureInfo.InvariantCulture));
            sb.Append(" --cfg ").Append(v.Cfg.ToString("0.##", CultureInfo.InvariantCulture));
            sb.Append(" --width ").Append(v.Width.ToString(CultureInfo.InvariantCulture));
            sb.Append(" --height ").Append(v.Height.ToString(CultureInfo.InvariantCulture));
            if (!string.IsNullOrEmpty(v.Hairstyle)) sb.Append(" --hairstyle ").Append(BashQuote(v.Hairstyle));
            if (v.OutfitMode == "preset" && !string.IsNullOrEmpty(v.OutfitPreset))
                sb.Append(" --outfit-preset ").Append(BashQuote(v.OutfitPreset));
            else if (v.OutfitMode == "custom" && !string.IsNullOrEmpty((v.Outfit ?? "").Trim()))
                sb.Append(" --outfit ").Append(BashQuote(v.Outfit.Trim()));
            else if (v.OutfitMode == "none")
                sb.Append(" --no-outfit");
            if (v.NoStyle) sb.Append(" --no-style");
            if (Regex.IsMatch(v.Seed ?? "", @"^\s*\d+\s*$")) sb.Append(" --seed ").Append(v.Seed.Trim());
            if (!string.IsNullOrEmpty(v.Hires)) sb.Append(" --hires ").Append(v.Hires);
            sb.Append(" -s ").Append(BashQuote(ToLf(v.Scene).Trim()));
            string neg = ToLf(v.Negative).Trim();
            if (neg.Length > 0) sb.Append(" --negative ").Append(BashQuote(neg));
            return sb.ToString();
        }
    }

    // %APPDATA%\illustgen\settings.txt に「キー=値」で覚える(改行は \n にする)
    public class Settings
    {
        public readonly Dictionary<string, string> Values = new Dictionary<string, string>();

        public static string FilePath
        {
            get
            {
                return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                                    "illustgen", "settings.txt");
            }
        }

        public string Get(string key, string def)
        {
            string v;
            return Values.TryGetValue(key, out v) ? v : def;
        }

        public bool GetBool(string key, bool def)
        {
            string v = Get(key, null);
            return v == null ? def : v == "1";
        }

        public void Set(string key, string value) { Values[key] = value ?? ""; }
        public void SetBool(string key, bool value) { Values[key] = value ? "1" : "0"; }

        public static Settings Load()
        {
            var s = new Settings();
            try
            {
                if (!File.Exists(FilePath)) return s;
                foreach (string line in File.ReadAllLines(FilePath, Encoding.UTF8))
                {
                    int i = line.IndexOf('=');
                    if (i <= 0 || line.StartsWith("#")) continue;
                    s.Values[line.Substring(0, i).Trim()] = Unescape(line.Substring(i + 1));
                }
            }
            catch { }
            return s;
        }

        public void Save()
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(FilePath));
                var sb = new StringBuilder();
                sb.AppendLine("# illustgen の PC 用ソフトの設定。wsl_distro に名前を書くと wsl.exe -d <名前> で動かす");
                foreach (var kv in Values) sb.Append(kv.Key).Append('=').Append(Escape(kv.Value)).Append("\r\n");
                File.WriteAllText(FilePath, sb.ToString(), new UTF8Encoding(false));
            }
            catch { }
        }

        static string Escape(string v)
        {
            return (v ?? "").Replace("\\", "\\\\").Replace("\r", "").Replace("\n", "\\n");
        }

        static string Unescape(string v)
        {
            var sb = new StringBuilder();
            for (int i = 0; i < v.Length; i++)
            {
                if (v[i] == '\\' && i + 1 < v.Length)
                {
                    char n = v[++i];
                    sb.Append(n == 'n' ? '\n' : n);
                }
                else sb.Append(v[i]);
            }
            return sb.ToString();
        }
    }

    public class MainForm : Form
    {
        const int WM_CLIPBOARDUPDATE = 0x031D;

        [DllImport("user32.dll", SetLastError = true)]
        static extern bool AddClipboardFormatListener(IntPtr hwnd);

        [DllImport("user32.dll", SetLastError = true)]
        static extern bool RemoveClipboardFormatListener(IntPtr hwnd);

        [StructLayout(LayoutKind.Sequential)]
        struct FLASHWINFO
        {
            public uint cbSize;
            public IntPtr hwnd;
            public uint dwFlags;
            public uint uCount;
            public uint dwTimeout;
        }

        [DllImport("user32.dll")]
        static extern bool FlashWindowEx(ref FLASHWINFO pwfi);

        readonly Settings settings;
        string illustDir;      // WSL の中の場所(bash で使う。例: ~/clode/illust)
        string linuxRoot;      // 例: /home/me/clode/illust
        string winRoot;        // 例: \\wsl.localhost\Ubuntu\home\me\clode\illust
        string lastRunDir;     // 今回の絵のフォルダ(Windows から見た場所)
        string lastImported;
        Process running;
        bool checkingComfy;

        // 上の段
        Button btnComfy, btnUi, btnOpenUi, btnUpdate, btnSettings;
        CheckBox chkLowvram, chkAuto;
        Label lblComfy;
        // 左
        TabControl tabs;
        TabPage tabCmd, tabForm;
        TextBox txtCmd;
        Label lblImport;
        ComboBox cmbChar, cmbRating, cmbSize, cmbHair, cmbOutfitMode, cmbPreset, cmbHires;
        NumericUpDown nudCount, nudCfg;
        TextBox txtOutfit, txtScene, txtNeg, txtSeed;
        CheckBox chkNoStyle;
        Button btnGenerate, btnStop;
        // 右
        TextBox txtLog;
        FlowLayoutPanel thumbs;
        Button btnOpenRun, btnOpenOut;
        Label lblStatus;
        System.Windows.Forms.Timer comfyTimer;

        public MainForm()
        {
            settings = Settings.Load();
            illustDir = settings.Get("illust_dir", "~/clode/illust");
            Text = "illustgen";
            Font = new Font("Yu Gothic UI", 10f);
            AutoScaleMode = AutoScaleMode.Dpi;
            ClientSize = new Size(1240, 820);
            MinimumSize = new Size(900, 600);
            StartPosition = FormStartPosition.CenterScreen;
            BuildLayout();
            RestoreInputs();
            Shown += delegate { InitWsl(); };
            FormClosing += OnClosing;

            comfyTimer = new System.Windows.Forms.Timer();
            comfyTimer.Interval = 3000;
            comfyTimer.Tick += delegate { CheckComfy(); };
            comfyTimer.Start();
            CheckComfy();
        }

        // ------------------------------------------------------------------ 画面
        Button MakeButton(string text, EventHandler onClick)
        {
            var b = new Button();
            b.Text = text;
            b.AutoSize = true;
            b.Padding = new Padding(6, 2, 6, 2);
            b.Click += onClick;
            return b;
        }

        Label MakeLabel(string text)
        {
            var l = new Label();
            l.Text = text;
            l.AutoSize = true;
            l.Anchor = AnchorStyles.Left;
            l.Margin = new Padding(3, 8, 6, 3);
            return l;
        }

        ComboBox MakeCombo(int width, params string[] items)
        {
            var c = new ComboBox();
            c.DropDownStyle = ComboBoxStyle.DropDownList;
            c.Width = width;
            c.Items.AddRange(items);
            if (items.Length > 0) c.SelectedIndex = 0;
            return c;
        }

        TextBox MakeMultiline()
        {
            var t = new TextBox();
            t.Multiline = true;
            t.AcceptsReturn = true;
            t.ScrollBars = ScrollBars.Vertical;
            t.WordWrap = true;
            t.Dock = DockStyle.Fill;
            return t;
        }

        void BuildLayout()
        {
            // 上の段: 起動まわり
            var top = new FlowLayoutPanel();
            top.Dock = DockStyle.Top;
            top.AutoSize = true;
            top.Padding = new Padding(6);
            btnComfy = MakeButton("ComfyUI 起動", OnStartComfy);
            chkLowvram = new CheckBox();
            chkLowvram.Text = "--lowvram";
            chkLowvram.AutoSize = true;
            chkLowvram.Margin = new Padding(3, 7, 3, 3);
            lblComfy = new Label();
            lblComfy.AutoSize = true;
            lblComfy.Text = "● ComfyUI 確認中";
            lblComfy.ForeColor = Color.Gray;
            lblComfy.Margin = new Padding(6, 8, 16, 3);
            btnUi = MakeButton("スマホ用 UI 起動", OnStartUi);
            btnOpenUi = MakeButton("UI を開く", delegate { OpenShell("http://localhost:8189"); });
            btnUpdate = MakeButton("更新 (git pull)", OnUpdate);
            chkAuto = new CheckBox();
            chkAuto.Text = "Claude のコマンドをコピーで取り込む";
            chkAuto.AutoSize = true;
            chkAuto.Margin = new Padding(16, 7, 3, 3);
            btnSettings = MakeButton("設定", delegate
            {
                SaveInputs();
                settings.Save();
                OpenShell("notepad.exe", Settings.FilePath);
            });
            top.Controls.AddRange(new Control[] { btnComfy, chkLowvram, lblComfy, btnUi, btnOpenUi, btnUpdate, chkAuto, btnSettings });

            var split = new SplitContainer();
            split.Dock = DockStyle.Fill;
            split.Orientation = Orientation.Vertical;

            // ---- 左: 入力
            tabs = new TabControl();
            tabs.Dock = DockStyle.Fill;

            tabCmd = new TabPage("コマンドを貼る");
            txtCmd = MakeMultiline();
            txtCmd.Font = new Font("Consolas", 10f);
            lblImport = new Label();
            lblImport.Dock = DockStyle.Top;
            lblImport.Height = 44;
            lblImport.ForeColor = Color.DimGray;
            lblImport.Text = "Claude のチャットで、コードの「コピー」を押すとここに入ります。\n貼り付けても使えます。";
            var cmdButtons = new FlowLayoutPanel();
            cmdButtons.Dock = DockStyle.Bottom;
            cmdButtons.AutoSize = true;
            cmdButtons.Controls.Add(MakeButton("コピー", delegate
            {
                if (txtCmd.Text.Trim().Length == 0) return;
                lastImported = txtCmd.Text.Trim();
                try { Clipboard.SetText(txtCmd.Text); SetStatus("コマンドをコピーしました"); } catch { }
            }));
            cmdButtons.Controls.Add(MakeButton("消す", delegate { txtCmd.Clear(); }));
            tabCmd.Controls.Add(txtCmd);
            tabCmd.Controls.Add(cmdButtons);
            tabCmd.Controls.Add(lblImport);

            tabForm = new TabPage("入力して作る");
            tabForm.Controls.Add(BuildFormTable());

            tabs.TabPages.Add(tabCmd);
            tabs.TabPages.Add(tabForm);

            var genPanel = new FlowLayoutPanel();
            genPanel.Dock = DockStyle.Bottom;
            genPanel.AutoSize = true;
            genPanel.Padding = new Padding(4);
            btnGenerate = MakeButton("▶ 生成", OnGenerate);
            btnGenerate.Font = new Font(Font.FontFamily, 12f, FontStyle.Bold);
            btnGenerate.Padding = new Padding(18, 4, 18, 4);
            btnStop = MakeButton("■ 止める", OnStop);
            btnStop.Enabled = false;
            genPanel.Controls.Add(btnGenerate);
            genPanel.Controls.Add(btnStop);

            split.Panel1.Controls.Add(tabs);
            split.Panel1.Controls.Add(genPanel);

            // ---- 右: 結果
            txtLog = MakeMultiline();
            txtLog.ReadOnly = true;
            txtLog.BackColor = Color.FromArgb(30, 30, 30);
            txtLog.ForeColor = Color.Gainsboro;
            txtLog.Font = new Font("Consolas", 9.5f);
            thumbs = new FlowLayoutPanel();
            thumbs.Dock = DockStyle.Bottom;
            thumbs.Height = 230;
            thumbs.AutoScroll = true;
            thumbs.WrapContents = false;
            thumbs.BackColor = Color.FromArgb(245, 245, 245);
            var resButtons = new FlowLayoutPanel();
            resButtons.Dock = DockStyle.Bottom;
            resButtons.AutoSize = true;
            btnOpenRun = MakeButton("この回のフォルダを開く", delegate
            {
                if (lastRunDir != null) OpenShell("explorer.exe", lastRunDir);
            });
            btnOpenRun.Enabled = false;
            btnOpenOut = MakeButton("出力フォルダ全体を開く", delegate
            {
                if (winRoot == null) { SetStatus("WSL の場所がまだわかりません"); return; }
                string outDir = Path.Combine(winRoot, "outputs");
                OpenShell("explorer.exe", Directory.Exists(outDir) ? outDir : winRoot);
            });
            lblStatus = new Label();
            lblStatus.AutoSize = true;
            lblStatus.Margin = new Padding(10, 8, 3, 3);
            resButtons.Controls.AddRange(new Control[] { btnOpenRun, btnOpenOut, lblStatus });

            split.Panel2.Controls.Add(txtLog);
            split.Panel2.Controls.Add(thumbs);
            split.Panel2.Controls.Add(resButtons);

            Controls.Add(split);
            Controls.Add(top);
            Load += delegate
            {
                try { split.SplitterDistance = Math.Max(300, ClientSize.Width * 45 / 100); } catch { }
            };
        }

        Control BuildFormTable()
        {
            var t = new TableLayoutPanel();
            t.Dock = DockStyle.Fill;
            t.ColumnCount = 2;
            t.Padding = new Padding(4);
            t.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            t.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));

            cmbChar = MakeCombo(220);
            cmbChar.SelectedIndexChanged += delegate { LoadCharacterOptions(); };
            var charRow = new FlowLayoutPanel();
            charRow.AutoSize = true;
            charRow.Margin = Padding.Empty;
            charRow.Controls.Add(cmbChar);
            charRow.Controls.Add(MakeButton("↻", delegate { LoadCharacters(); }));

            cmbRating = MakeCombo(160, "general(一般)", "r18");

            nudCount = new NumericUpDown();
            nudCount.Minimum = 1;
            nudCount.Maximum = 32;
            nudCount.Value = 4;
            nudCount.Width = 60;
            nudCfg = new NumericUpDown();
            nudCfg.Minimum = 1;
            nudCfg.Maximum = 15;
            nudCfg.DecimalPlaces = 1;
            nudCfg.Increment = 0.5m;
            nudCfg.Value = 4;
            nudCfg.Width = 70;
            var numRow = new FlowLayoutPanel();
            numRow.AutoSize = true;
            numRow.Margin = Padding.Empty;
            numRow.Controls.AddRange(new Control[] { nudCount, MakeLabel("CFG"), nudCfg });

            cmbSize = MakeCombo(220, "縦 832x1216", "横 1216x832", "16:9 1344x768", "正方形 1024x1024");
            cmbHair = MakeCombo(220, "いつもの髪型");

            cmbOutfitMode = MakeCombo(150, "いつもの服", "服のプリセット", "服を指定", "全裸(服なし)");
            cmbOutfitMode.SelectedIndexChanged += delegate { UpdateOutfitUi(); };
            cmbPreset = MakeCombo(180);
            var outfitRow = new FlowLayoutPanel();
            outfitRow.AutoSize = true;
            outfitRow.Margin = Padding.Empty;
            outfitRow.Controls.Add(cmbOutfitMode);
            outfitRow.Controls.Add(cmbPreset);
            txtOutfit = new TextBox();
            txtOutfit.Dock = DockStyle.Fill;

            txtScene = MakeMultiline();
            txtNeg = MakeMultiline();

            chkNoStyle = new CheckBox();
            chkNoStyle.Text = "画風なし(--no-style)";
            chkNoStyle.AutoSize = true;
            chkNoStyle.Margin = new Padding(3, 6, 10, 3);
            txtSeed = new TextBox();
            txtSeed.Width = 120;
            cmbHires = MakeCombo(70, "なし", "1.3", "1.5");
            var optRow = new FlowLayoutPanel();
            optRow.AutoSize = true;
            optRow.Margin = Padding.Empty;
            optRow.Controls.AddRange(new Control[] { chkNoStyle, MakeLabel("seed"), txtSeed, MakeLabel("hires"), cmbHires });

            var toCmd = MakeButton("コマンドにする(コマンドのタブへ)", delegate
            {
                if (!CheckForm()) return;
                txtCmd.Text = Util.ToCrLf(Util.BuildCommand(ReadForm()));
                tabs.SelectedTab = tabCmd;
            });

            AddRow(t, "キャラ", charRow, SizeType.AutoSize, 0);
            AddRow(t, "レーティング", cmbRating, SizeType.AutoSize, 0);
            AddRow(t, "枚数", numRow, SizeType.AutoSize, 0);
            AddRow(t, "サイズ", cmbSize, SizeType.AutoSize, 0);
            AddRow(t, "髪型", cmbHair, SizeType.AutoSize, 0);
            AddRow(t, "服", outfitRow, SizeType.AutoSize, 0);
            AddRow(t, "服の指定", txtOutfit, SizeType.AutoSize, 0);
            AddRow(t, "シーン", txtScene, SizeType.Percent, 60);
            AddRow(t, "ネガティブ", txtNeg, SizeType.Percent, 40);
            AddRow(t, "そのほか", optRow, SizeType.AutoSize, 0);
            AddRow(t, "", toCmd, SizeType.AutoSize, 0);
            UpdateOutfitUi();
            return t;
        }

        static void AddRow(TableLayoutPanel t, string label, Control c, SizeType st, float h)
        {
            int r = t.RowCount;
            t.RowCount = r + 1;
            t.RowStyles.Add(st == SizeType.Percent ? new RowStyle(SizeType.Percent, h) : new RowStyle(SizeType.AutoSize));
            var l = new Label();
            l.Text = label;
            l.AutoSize = true;
            l.Margin = new Padding(3, 8, 8, 3);
            t.Controls.Add(l, 0, r);
            t.Controls.Add(c, 1, r);
        }

        void UpdateOutfitUi()
        {
            cmbPreset.Enabled = cmbOutfitMode.SelectedIndex == 1;
            txtOutfit.Enabled = cmbOutfitMode.SelectedIndex == 2;
        }

        // ------------------------------------------------------------------ WSL
        string DistroArg()
        {
            string d = settings.Get("wsl_distro", "").Trim();
            return d.Length > 0 ? "-d " + Util.WinArgQuote(d) + " " : "";
        }

        ProcessStartInfo WslInfo(string bash, bool login)
        {
            var psi = new ProcessStartInfo("wsl.exe", DistroArg() + "-e bash " + (login ? "-lc " : "-c ") + Util.WinArgQuote(bash));
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = Encoding.UTF8;
            psi.StandardErrorEncoding = Encoding.UTF8;
            psi.EnvironmentVariables["WSL_UTF8"] = "1";
            return psi;
        }

        // 終わるまで待って出力を返す(別スレッドから呼ぶ)
        string RunCapture(string bash, int timeoutMs)
        {
            using (var p = Process.Start(WslInfo(bash, true)))
            {
                string err = null;
                var errThread = new Thread(delegate () { err = p.StandardError.ReadToEnd(); });
                errThread.Start();
                string output = p.StandardOutput.ReadToEnd();
                if (!p.WaitForExit(timeoutMs)) { try { p.Kill(); } catch { } }
                errThread.Join(2000);
                return output + (string.IsNullOrEmpty(err) ? "" : "\n" + err);
            }
        }

        // 新しいウィンドウで動かす(ComfyUI・スマホ用 UI)
        void RunInNewWindow(string bash)
        {
            try
            {
                string full = bash + "; echo; read -rp 'Enter キーで閉じます... '";
                var psi = new ProcessStartInfo("wsl.exe", DistroArg() + "-e bash -lc " + Util.WinArgQuote(full));
                psi.UseShellExecute = true;
                Process.Start(psi);
            }
            catch (Exception e) { AppendLog("[起動できませんでした] " + e.Message); }
        }

        void InitWsl()
        {
            SetStatus("WSL を確認中...");
            AppendLog("WSL の場所を確認しています(初回は少し時間がかかります)...");
            ThreadPool.QueueUserWorkItem(delegate
            {
                string output, error = null;
                try { output = RunCapture("cd " + illustDir + " && pwd && wslpath -w .", 60000); }
                catch (Exception e) { output = ""; error = e.Message; }
                BeginInvoke(new Action(delegate
                {
                    var lines = new List<string>();
                    foreach (string l in Util.ToLf(output).Split('\n')) if (l.Trim().Length > 0) lines.Add(l.Trim());
                    if (error == null && lines.Count >= 2 && lines[0].StartsWith("/") && lines[1].StartsWith("\\\\"))
                    {
                        linuxRoot = lines[0];
                        winRoot = lines[1];
                        AppendLog("WSL: " + linuxRoot + "  (Windows から: " + winRoot + ")");
                        SetStatus("準備できました");
                        LoadCharacters();
                    }
                    else
                    {
                        AppendLog("[WSL の場所がわかりませんでした] " + (error ?? output.Trim()));
                        AppendLog("「設定」で wsl_distro(例: Ubuntu)や illust_dir(例: ~/clode/illust)を書いて、ソフトを開き直してください。");
                        SetStatus("WSL に接続できません");
                    }
                }));
            });
        }

        // ------------------------------------------------------------------ キャラ
        void LoadCharacters()
        {
            if (winRoot == null) return;
            string keep = cmbChar.SelectedItem as string ?? settings.Get("char", "");
            cmbChar.Items.Clear();
            try
            {
                var names = new List<string>();
                foreach (string d in Directory.GetDirectories(Path.Combine(winRoot, "characters")))
                    if (File.Exists(Path.Combine(d, "character.yaml"))) names.Add(Path.GetFileName(d));
                names.Sort(StringComparer.OrdinalIgnoreCase);
                foreach (string n in names) cmbChar.Items.Add(n);
            }
            catch (Exception e) { AppendLog("[キャラを読めませんでした] " + e.Message); }
            int i = cmbChar.Items.IndexOf(keep);
            if (cmbChar.Items.Count > 0) cmbChar.SelectedIndex = i >= 0 ? i : 0;
        }

        void LoadCharacterOptions()
        {
            string ch = cmbChar.SelectedItem as string;
            string keepHair = cmbHair.SelectedIndex > 0 ? cmbHair.SelectedItem as string : settings.Get("hair", "");
            string keepPreset = cmbPreset.SelectedItem as string ?? settings.Get("preset", "");
            cmbHair.Items.Clear();
            cmbHair.Items.Add("いつもの髪型");
            cmbPreset.Items.Clear();
            if (ch != null && winRoot != null)
            {
                try
                {
                    string yaml = File.ReadAllText(Path.Combine(winRoot, "characters", ch, "character.yaml"), Encoding.UTF8);
                    foreach (string k in Util.YamlKeys(yaml, "hairstyles")) cmbHair.Items.Add(k);
                    foreach (string k in Util.YamlKeys(yaml, "outfits")) cmbPreset.Items.Add(k);
                }
                catch (Exception e) { AppendLog("[character.yaml を読めませんでした] " + e.Message); }
            }
            int hi = cmbHair.Items.IndexOf(keepHair);
            cmbHair.SelectedIndex = hi > 0 ? hi : 0;
            int pi = cmbPreset.Items.IndexOf(keepPreset);
            if (cmbPreset.Items.Count > 0) cmbPreset.SelectedIndex = pi >= 0 ? pi : 0;
        }

        // ------------------------------------------------------------------ 入力の保存
        FormValues ReadForm()
        {
            var v = new FormValues();
            v.Character = cmbChar.SelectedItem as string ?? "";
            v.R18 = cmbRating.SelectedIndex == 1;
            v.Count = (int)nudCount.Value;
            v.Cfg = nudCfg.Value;
            var m = Regex.Match(cmbSize.SelectedItem as string ?? "", @"(\d+)x(\d+)");
            if (m.Success)
            {
                v.Width = int.Parse(m.Groups[1].Value);
                v.Height = int.Parse(m.Groups[2].Value);
            }
            v.Hairstyle = cmbHair.SelectedIndex > 0 ? cmbHair.SelectedItem as string : "";
            string[] modes = { "default", "preset", "custom", "none" };
            v.OutfitMode = modes[Math.Max(0, cmbOutfitMode.SelectedIndex)];
            v.OutfitPreset = cmbPreset.SelectedItem as string ?? "";
            v.Outfit = txtOutfit.Text;
            v.NoStyle = chkNoStyle.Checked;
            v.Seed = txtSeed.Text;
            v.Hires = cmbHires.SelectedIndex > 0 ? cmbHires.SelectedItem as string : "";
            v.Scene = txtScene.Text;
            v.Negative = txtNeg.Text;
            return v;
        }

        bool CheckForm()
        {
            if (cmbChar.SelectedItem == null) { MessageBox.Show(this, "キャラを選んでください。", "illustgen"); return false; }
            if (txtScene.Text.Trim().Length == 0) { MessageBox.Show(this, "シーンを入れてください。", "illustgen"); return false; }
            return true;
        }

        static void SelectIndex(ComboBox c, string idx)
        {
            int i;
            if (int.TryParse(idx, out i) && i >= 0 && i < c.Items.Count) c.SelectedIndex = i;
        }

        void RestoreInputs()
        {
            chkAuto.Checked = settings.GetBool("auto_import", true);
            chkLowvram.Checked = settings.GetBool("lowvram", false);
            txtCmd.Text = Util.ToCrLf(settings.Get("cmd", ""));
            SelectIndex(cmbRating, settings.Get("rating", "0"));
            decimal d;
            if (decimal.TryParse(settings.Get("count", "4"), NumberStyles.Number, CultureInfo.InvariantCulture, out d))
                nudCount.Value = Math.Min(nudCount.Maximum, Math.Max(nudCount.Minimum, d));
            if (decimal.TryParse(settings.Get("cfg", "4"), NumberStyles.Number, CultureInfo.InvariantCulture, out d))
                nudCfg.Value = Math.Min(nudCfg.Maximum, Math.Max(nudCfg.Minimum, d));
            SelectIndex(cmbSize, settings.Get("size", "0"));
            SelectIndex(cmbOutfitMode, settings.Get("outfit_mode", "0"));
            txtOutfit.Text = settings.Get("outfit", "");
            txtScene.Text = Util.ToCrLf(settings.Get("scene", ""));
            txtNeg.Text = Util.ToCrLf(settings.Get("negative", ""));
            chkNoStyle.Checked = settings.GetBool("no_style", false);
            SelectIndex(cmbHires, settings.Get("hires", "0"));
            SelectIndex(tabs, settings.Get("tab", "0"));
        }

        static void SelectIndex(TabControl t, string idx)
        {
            int i;
            if (int.TryParse(idx, out i) && i >= 0 && i < t.TabCount) t.SelectedIndex = i;
        }

        void SaveInputs()
        {
            settings.Set("illust_dir", illustDir);
            if (!settings.Values.ContainsKey("wsl_distro")) settings.Set("wsl_distro", "");
            if (!settings.Values.ContainsKey("comfy_url")) settings.Set("comfy_url", "http://127.0.0.1:8188");
            settings.SetBool("auto_import", chkAuto.Checked);
            settings.SetBool("lowvram", chkLowvram.Checked);
            settings.Set("cmd", Util.ToLf(txtCmd.Text));
            if (cmbChar.SelectedItem != null) settings.Set("char", cmbChar.SelectedItem as string);
            settings.Set("rating", cmbRating.SelectedIndex.ToString());
            settings.Set("count", nudCount.Value.ToString(CultureInfo.InvariantCulture));
            settings.Set("cfg", nudCfg.Value.ToString(CultureInfo.InvariantCulture));
            settings.Set("size", cmbSize.SelectedIndex.ToString());
            settings.Set("hair", cmbHair.SelectedIndex > 0 ? cmbHair.SelectedItem as string : "");
            settings.Set("outfit_mode", cmbOutfitMode.SelectedIndex.ToString());
            settings.Set("preset", cmbPreset.SelectedItem as string ?? "");
            settings.Set("outfit", txtOutfit.Text);
            settings.Set("scene", Util.ToLf(txtScene.Text));
            settings.Set("negative", Util.ToLf(txtNeg.Text));
            settings.SetBool("no_style", chkNoStyle.Checked);
            settings.Set("hires", cmbHires.SelectedIndex.ToString());
            settings.Set("tab", tabs.SelectedIndex.ToString());
        }

        void OnClosing(object sender, FormClosingEventArgs e)
        {
            if (running != null)
            {
                if (MessageBox.Show(this, "生成中です。止めて閉じますか？", "illustgen", MessageBoxButtons.YesNo) != DialogResult.Yes)
                {
                    e.Cancel = true;
                    return;
                }
                OnStop(null, EventArgs.Empty);
            }
            SaveInputs();
            settings.Save();
        }

        // ------------------------------------------------------------------ クリップボード(Claude との連携)
        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            try { AddClipboardFormatListener(Handle); } catch { }
        }

        protected override void OnHandleDestroyed(EventArgs e)
        {
            try { RemoveClipboardFormatListener(Handle); } catch { }
            base.OnHandleDestroyed(e);
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == WM_CLIPBOARDUPDATE) BeginInvoke(new Action(OnClipboardChanged));
            base.WndProc(ref m);
        }

        void OnClipboardChanged()
        {
            if (!chkAuto.Checked) return;
            string text = null;
            for (int i = 0; i < 3 && text == null; i++)
            {
                try { if (Clipboard.ContainsText()) text = Clipboard.GetText(); else return; }
                catch { Thread.Sleep(50); }
            }
            if (text == null) return;
            text = text.Trim();
            if (!Util.IsIllustCommand(text) || text == lastImported) return;
            lastImported = text;
            txtCmd.Text = Util.ToCrLf(text);
            tabs.SelectedTab = tabCmd;
            lblImport.Text = "Claude のコマンドを取り込みました(" + DateTime.Now.ToString("HH:mm:ss") + ")。\n中身を確かめて「▶ 生成」を押してください。";
            lblImport.ForeColor = Color.SeaGreen;
            SetStatus("コマンドを取り込みました");
            Flash();
        }

        void Flash()
        {
            try
            {
                var fi = new FLASHWINFO();
                fi.cbSize = (uint)Marshal.SizeOf(typeof(FLASHWINFO));
                fi.hwnd = Handle;
                fi.dwFlags = 3 | 12; // FLASHW_ALL | FLASHW_TIMERNOFG
                fi.uCount = 3;
                fi.dwTimeout = 0;
                FlashWindowEx(ref fi);
            }
            catch { }
        }

        // ------------------------------------------------------------------ 生成
        void OnGenerate(object sender, EventArgs e)
        {
            if (running != null) return;
            if (winRoot == null) { MessageBox.Show(this, "WSL の場所がまだわかりません。少し待つか、「設定」を確かめてください。", "illustgen"); return; }
            string cmd;
            if (tabs.SelectedTab == tabForm)
            {
                if (!CheckForm()) return;
                cmd = Util.BuildCommand(ReadForm());
                txtCmd.Text = Util.ToCrLf(cmd);
            }
            else
            {
                cmd = Util.ToLf(txtCmd.Text).Trim();
                if (cmd.Length == 0) { MessageBox.Show(this, "コマンドを貼ってください。", "illustgen"); return; }
            }
            SaveInputs();
            settings.Save();
            foreach (Control c in thumbs.Controls) c.Dispose();
            thumbs.Controls.Clear();
            lastRunDir = null;
            btnOpenRun.Enabled = false;
            RunScript(cmd, "生成");
        }

        void OnUpdate(object sender, EventArgs e)
        {
            if (running != null) return;
            RunScript("git pull origin " + Util.Branch + " && echo && echo 'ソフト自体を新しくするときは、windows/build_exe.bat をもう一度実行してください。'", "更新");
        }

        // コマンドを .launcher/run.sh に書いて、出力を読みながら動かす
        void RunScript(string script, string what)
        {
            try
            {
                string dir = Path.Combine(winRoot, ".launcher");
                Directory.CreateDirectory(dir);
                File.WriteAllText(Path.Combine(dir, "run.sh"), "#!/usr/bin/env bash\n" + Util.ToLf(script) + "\n", new UTF8Encoding(false));
            }
            catch (Exception ex) { AppendLog("[run.sh を書けませんでした] " + ex.Message); return; }

            string bash = "cd " + illustDir + " && if [ -f .venv/bin/activate ]; then source .venv/bin/activate; fi"
                        + " && export PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8 && bash .launcher/run.sh";
            AppendLog("");
            AppendLog("==== " + what + "を始めます (" + DateTime.Now.ToString("HH:mm:ss") + ") ====");
            try
            {
                var p = new Process();
                p.StartInfo = WslInfo(bash, true);
                p.EnableRaisingEvents = true;
                p.OutputDataReceived += OnOutput;
                p.ErrorDataReceived += OnOutput;
                p.Exited += delegate
                {
                    p.WaitForExit();
                    int code = -1;
                    try { code = p.ExitCode; } catch { }
                    BeginInvoke(new Action(delegate { OnRunExited(what, code); }));
                };
                p.Start();
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();
                running = p;
                btnGenerate.Enabled = false;
                btnUpdate.Enabled = false;
                btnStop.Enabled = true;
                SetStatus(what + "中...");
            }
            catch (Exception ex) { AppendLog("[wsl.exe を動かせませんでした] " + ex.Message); }
        }

        void OnOutput(object sender, DataReceivedEventArgs e)
        {
            if (e.Data == null) return;
            string line = e.Data;
            try { BeginInvoke(new Action(delegate { OnLine(line); })); } catch { }
        }

        void OnLine(string line)
        {
            AppendLog(line);
            string lp = Util.SavedPath(line);
            if (lp == null) return;
            string wp = Util.ToWinPath(lp, linuxRoot, winRoot);
            if (wp == null) return;
            lastRunDir = Path.GetDirectoryName(wp);
            btnOpenRun.Enabled = true;
            AddThumb(wp);
        }

        void OnRunExited(string what, int code)
        {
            running = null;
            btnGenerate.Enabled = true;
            btnUpdate.Enabled = true;
            btnStop.Enabled = false;
            string msg = code == 0 ? what + "が終わりました" : what + "が止まりました(終了コード " + code + ")";
            AppendLog("==== " + msg + " ====");
            SetStatus(msg);
            if (code == 0 && what == "生成") Flash();
        }

        void OnStop(object sender, EventArgs e)
        {
            var p = running;
            if (p == null) return;
            try { p.Kill(); } catch { }
            ThreadPool.QueueUserWorkItem(delegate
            {
                try { RunCapture("pkill -f 'illustgen (generate|duo)' || true", 15000); } catch { }
            });
            AppendLog("[止めました]");
        }

        void AddThumb(string path)
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                Image thumb = null;
                for (int i = 0; i < 5 && thumb == null; i++)
                {
                    try
                    {
                        byte[] bytes = File.ReadAllBytes(path);
                        using (var ms = new MemoryStream(bytes))
                        using (var img = Image.FromStream(ms))
                        {
                            int h = 200;
                            int w = Math.Max(1, img.Width * h / Math.Max(1, img.Height));
                            thumb = new Bitmap(img, new Size(w, h));
                        }
                    }
                    catch { Thread.Sleep(300); }
                }
                if (thumb == null) return;
                BeginInvoke(new Action(delegate
                {
                    var pb = new PictureBox();
                    pb.Image = thumb;
                    pb.Size = thumb.Size;
                    pb.Margin = new Padding(4);
                    pb.Cursor = Cursors.Hand;
                    var tip = new ToolTip();
                    tip.SetToolTip(pb, Path.GetFileName(path) + "(クリックで開く)");
                    pb.Click += delegate { OpenShell(path); };
                    thumbs.Controls.Add(pb);
                }));
            });
        }

        // ------------------------------------------------------------------ 起動ボタン
        void OnStartComfy(object sender, EventArgs e)
        {
            RunInNewWindow("cd " + illustDir + "/.. && COMFY_LISTEN=0.0.0.0 bash scripts/comfyui.sh" + (chkLowvram.Checked ? " --lowvram" : ""));
            AppendLog("ComfyUI を別のウィンドウで起動しました。止めるときはそのウィンドウで Ctrl+C。");
        }

        void OnStartUi(object sender, EventArgs e)
        {
            RunInNewWindow("cd " + illustDir + " && source .venv/bin/activate && python -m illustgen ui --host 0.0.0.0");
            AppendLog("スマホ用 UI を別のウィンドウで起動しました(http://localhost:8189)。");
        }

        void CheckComfy()
        {
            if (checkingComfy) return;
            checkingComfy = true;
            string url = settings.Get("comfy_url", "http://127.0.0.1:8188").TrimEnd('/') + "/system_stats";
            ThreadPool.QueueUserWorkItem(delegate
            {
                bool ok = false;
                try
                {
                    var req = (HttpWebRequest)WebRequest.Create(url);
                    req.Timeout = 1500;
                    req.Proxy = null;
                    using (var res = (HttpWebResponse)req.GetResponse()) ok = res.StatusCode == HttpStatusCode.OK;
                }
                catch { }
                try
                {
                    BeginInvoke(new Action(delegate
                    {
                        checkingComfy = false;
                        lblComfy.Text = ok ? "● ComfyUI 起動中" : "● ComfyUI 停止";
                        lblComfy.ForeColor = ok ? Color.SeaGreen : Color.Firebrick;
                    }));
                }
                catch { checkingComfy = false; }
            });
        }

        // ------------------------------------------------------------------ 小物
        void OpenShell(string file)
        {
            OpenShell(file, null);
        }

        void OpenShell(string file, string arg)
        {
            try
            {
                var psi = new ProcessStartInfo(file);
                if (arg != null) psi.Arguments = "\"" + arg + "\"";
                psi.UseShellExecute = true;
                Process.Start(psi);
            }
            catch (Exception e) { AppendLog("[開けませんでした] " + e.Message); }
        }

        void AppendLog(string line)
        {
            if (txtLog.TextLength > 400000) txtLog.Text = txtLog.Text.Substring(200000);
            txtLog.AppendText(line + "\r\n");
        }

        void SetStatus(string s)
        {
            lblStatus.Text = s;
        }
    }
}
