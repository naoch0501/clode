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

        // bash のコマンドを、引用符を外した言葉の並びにする('...'、"..."、\ の改行に対応)
        public static List<string> ShellSplit(string cmd)
        {
            var list = new List<string>();
            var cur = new StringBuilder();
            bool any = false;
            string s = cmd ?? "";
            for (int i = 0; i < s.Length; i++)
            {
                char c = s[i];
                if (c == '\'')
                {
                    any = true;
                    int j = s.IndexOf('\'', i + 1);
                    if (j < 0) j = s.Length;
                    cur.Append(s, i + 1, j - i - 1);
                    i = j;
                }
                else if (c == '"')
                {
                    any = true;
                    for (i++; i < s.Length && s[i] != '"'; i++)
                    {
                        if (s[i] == '\\' && i + 1 < s.Length && "\"\\$`\n".IndexOf(s[i + 1]) >= 0)
                        {
                            i++;
                            if (s[i] != '\n') cur.Append(s[i]);
                        }
                        else cur.Append(s[i]);
                    }
                }
                else if (c == '\\' && i + 1 < s.Length)
                {
                    i++;
                    if (s[i] != '\n') { cur.Append(s[i]); any = true; }
                }
                else if (char.IsWhiteSpace(c))
                {
                    if (any || cur.Length > 0) { list.Add(cur.ToString()); cur.Length = 0; any = false; }
                }
                else { cur.Append(c); any = true; }
            }
            if (any || cur.Length > 0) list.Add(cur.ToString());
            return list;
        }

        // コマンドの -s / --outfit / --negative などの中身を (欄の名前, 中身) で並べる
        public static List<KeyValuePair<string, string>> PromptSections(string cmd)
        {
            var names = new Dictionary<string, string>();
            names["-s"] = "シーン";
            names["--scene"] = "シーン";
            names["--scene-a"] = "シーン(左)";
            names["--scene-b"] = "シーン(右)";
            names["--outfit"] = "服";
            names["--outfit-a"] = "服(左)";
            names["--outfit-b"] = "服(右)";
            names["--negative"] = "ネガティブ";
            var list = new List<KeyValuePair<string, string>>();
            List<string> words = ShellSplit(cmd);
            for (int i = 0; i + 1 < words.Count; i++)
            {
                string n;
                if (names.TryGetValue(words[i], out n)) { list.Add(new KeyValuePair<string, string>(n, words[i + 1])); i++; }
            }
            return list;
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

    // タグ置き場のカテゴリとタグ
    public class TagItem
    {
        public string Ja = "", Tag = "";
        public double W = 1;
        public bool Neg;
    }

    public class TagCat
    {
        public string Id = "", Ja = "", Zone = "";
        public List<TagItem> Tags = new List<TagItem>();
        public override string ToString() { return Ja + " (" + Tags.Count + ")"; }
    }

    public static class TagUtil
    {
        // 比べるための形(小文字・括弧と強さなし)
        public static string Plain(string tag)
        {
            return Regex.Replace(tag ?? "", @"[()]|:[0-9.]+", "").Trim().ToLowerInvariant();
        }

        public static string Fmt(string tag, double w)
        {
            if (Math.Abs(w - 1) < 1e-6) return tag;
            return "(" + tag + ":" + w.ToString("0.##", CultureInfo.InvariantCulture) + ")";
        }

        public static string Fmt(TagItem t) { return Fmt(t.Tag, t.W); }

        // illustgen tags list の出力(タブ区切り)を読む
        public static List<TagCat> ParseList(string tsv)
        {
            var cats = new List<TagCat>();
            TagCat cur = null;
            foreach (string line in Util.ToLf(tsv).Split('\n'))
            {
                string[] c = line.Split('\t');
                if (c[0] == "C" && c.Length >= 3)
                {
                    cur = new TagCat();
                    cur.Id = c[1];
                    cur.Ja = c[2];
                    cur.Zone = c.Length > 3 ? c[3] : "";
                    cats.Add(cur);
                }
                else if (c[0] == "T" && c.Length >= 3 && cur != null)
                {
                    var t = new TagItem();
                    t.Ja = c[1];
                    t.Tag = c[2];
                    double w;
                    if (c.Length > 3 && double.TryParse(c[3], NumberStyles.Float, CultureInfo.InvariantCulture, out w)) t.W = w;
                    t.Neg = c.Length > 4 && c[4] == "1";
                    cur.Tags.Add(t);
                }
            }
            return cats;
        }

        // 欄の文字のタグの並び(カンマと改行で区切る)
        public static List<string> SplitField(string text)
        {
            var list = new List<string>();
            foreach (string part in Regex.Split(text ?? "", @"[,\r\n]+"))
            {
                string p = part.Trim();
                if (p.Length > 0) list.Add(p);
            }
            return list;
        }

        // 欄の最後にタグを足す。もうあるタグ(強さを無視して比べる)は飛ばす
        public static string Append(string field, IEnumerable<string> tags, out int added, out int skipped)
        {
            added = 0;
            skipped = 0;
            var have = new HashSet<string>();
            foreach (string t in SplitField(field)) have.Add(Plain(t));
            var sb = new StringBuilder((field ?? "").TrimEnd().TrimEnd(',').TrimEnd());
            foreach (string t in tags)
            {
                string p = Plain(t);
                if (p.Length == 0) continue;
                if (have.Contains(p)) { skipped++; continue; }
                have.Add(p);
                if (sb.Length > 0) sb.Append(", ");
                sb.Append(t.Trim());
                added++;
            }
            return sb.ToString();
        }

        // 貼り付けの文字を (ポジ, ネガ) に分ける(Python の split_tag_text と同じ規則)
        public static void SplitPosNeg(string text, List<string> pos, List<string> neg)
        {
            bool inNeg = false;
            var head = new Regex(@"^\s*-*\s*(ネガティブ|ネガ|negative(?:\s+prompt)?|ポジティブ|ポジ|positive(?:\s+prompt)?)\s*-*\s*[:：]?\s*-*", RegexOptions.IgnoreCase);
            foreach (string raw in Util.ToLf(text).Split('\n'))
            {
                string line = raw;
                if (line.Trim().StartsWith("```")) continue;
                var m = head.Match(line);
                if (m.Success)
                {
                    string h = m.Groups[1].Value.ToLowerInvariant();
                    inNeg = h.StartsWith("ネガ") || h.StartsWith("negative");
                    line = line.Substring(m.Length);
                }
                foreach (string part in line.Split(','))
                {
                    string t = Regex.Replace(part, @"\s+", " ").Trim().Trim('\'', '"', '`');
                    if (t.Length > 0 && Plain(t).Length > 0) (inNeg ? neg : pos).Add(t);
                }
            }
        }
    }

    // 翻訳まわりの小物
    public static class TrUtil
    {
        static readonly Regex JaRe = new Regex(@"[\u3040-\u30ff\u3400-\u9fff\uff66-\uff9f々]");

        public static bool HasJa(string s) { return JaRe.IsMatch(s ?? ""); }

        // translate の RESULT の \n と \\ を戻す
        public static string UnescapeResult(string s)
        {
            var sb = new StringBuilder();
            for (int i = 0; i < s.Length; i++)
            {
                if (s[i] == '\\' && i + 1 < s.Length)
                {
                    char n = s[++i];
                    sb.Append(n == 'n' ? '\n' : n);
                }
                else sb.Append(s[i]);
            }
            return sb.ToString();
        }

        // 表で引くための形(空白をそろえる)
        public static string Key(string tag)
        {
            return Regex.Replace(tag ?? "", @"\s+", " ").Trim().Trim('\'', '"', '`');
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
        // タグ置き場
        const string DragFormat = "illustgen.tags";   // 中身: "CAT\t<番号>" か "TAG\t<番号>\t<タグの番号>"
        const string FieldFormat = "illustgen.field";
        List<TagCat> cats = new List<TagCat>();
        ListBox lstCats;
        FlowLayoutPanel flowTags;
        Label lblPalette;
        TextBox lastField;
        ToolTip tips = new ToolTip();
        Point dragStart;
        bool dragArmed;

        public MainForm()
        {
            settings = Settings.Load();
            illustDir = settings.Get("illust_dir", "~/clode/illust");
            Text = "illustgen  (版 2026-12-14b: 全裸の修正入り)";
            Font = new Font("Yu Gothic UI", 10f);
            AutoScaleMode = AutoScaleMode.Dpi;
            ClientSize = new Size(1500, 860);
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
            var btnDeepl = MakeButton("DeepL キー", delegate { EditDeeplKey(); });
            top.Controls.AddRange(new Control[] { btnComfy, chkLowvram, lblComfy, btnUi, btnOpenUi, btnUpdate, chkAuto, btnSettings, btnDeepl });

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
            cmdButtons.Controls.Add(MakeButton("意味を見る(英→日)", delegate { ShowMeanings(CommandSections()); }));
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

            var outer = new SplitContainer();
            outer.Dock = DockStyle.Fill;
            outer.Orientation = Orientation.Vertical;
            outer.Panel1.Controls.Add(BuildPalette());
            outer.Panel2.Controls.Add(split);
            Controls.Add(outer);
            Controls.Add(top);
            Load += delegate
            {
                try
                {
                    outer.SplitterDistance = Math.Max(220, ClientSize.Width * 22 / 100);
                    split.SplitterDistance = Math.Max(300, outer.Panel2.Width * 50 / 100);
                }
                catch { }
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
            AddRow(t, FieldLabel("服の指定", txtOutfit, false), txtOutfit, SizeType.AutoSize, 0);
            AddRow(t, FieldLabel("シーン", txtScene, false), txtScene, SizeType.Percent, 60);
            AddRow(t, FieldLabel("ネガティブ", txtNeg, true), txtNeg, SizeType.Percent, 40);
            foreach (TextBox tb in new TextBox[] { txtScene, txtOutfit, txtNeg }) SetupField(tb);
            lastField = txtScene;
            AddRow(t, "そのほか", optRow, SizeType.AutoSize, 0);
            var formButtons = new FlowLayoutPanel();
            formButtons.AutoSize = true;
            formButtons.Margin = Padding.Empty;
            formButtons.Controls.Add(toCmd);
            formButtons.Controls.Add(MakeButton("全部の欄を英語にする", delegate { TranslateFields(cmbOutfitMode.SelectedIndex == 2 ? new TextBox[] { txtScene, txtOutfit, txtNeg } : new TextBox[] { txtScene, txtNeg }); }));
            formButtons.Controls.Add(MakeButton("意味を見る(英→日)", delegate { ShowMeanings(FormSections()); }));
            AddRow(t, "", formButtons, SizeType.AutoSize, 0);
            UpdateOutfitUi();
            return t;
        }

        static void AddRow(TableLayoutPanel t, string label, Control c, SizeType st, float h)
        {
            var l = new Label();
            l.Text = label;
            l.AutoSize = true;
            l.Margin = new Padding(3, 8, 8, 3);
            AddRow(t, l, c, st, h);
        }

        static void AddRow(TableLayoutPanel t, Control label, Control c, SizeType st, float h)
        {
            int r = t.RowCount;
            t.RowCount = r + 1;
            t.RowStyles.Add(st == SizeType.Percent ? new RowStyle(SizeType.Percent, h) : new RowStyle(SizeType.AutoSize));
            t.Controls.Add(label, 0, r);
            t.Controls.Add(c, 1, r);
        }

        void UpdateOutfitUi()
        {
            cmbPreset.Enabled = cmbOutfitMode.SelectedIndex == 1;
            txtOutfit.Enabled = cmbOutfitMode.SelectedIndex == 2;
        }

        // ------------------------------------------------------------------ タグ置き場
        Control BuildPalette()
        {
            var panel = new Panel();
            panel.Dock = DockStyle.Fill;

            var head = new FlowLayoutPanel();
            head.Dock = DockStyle.Top;
            head.AutoSize = true;
            var title = new Label();
            title.Text = "タグ置き場";
            title.AutoSize = true;
            title.Font = new Font(Font, FontStyle.Bold);
            title.Margin = new Padding(3, 8, 6, 3);
            head.Controls.Add(title);
            head.Controls.Add(MakeButton("↻", delegate { LoadPalette(); }));

            lstCats = new ListBox();
            lstCats.Dock = DockStyle.Top;
            lstCats.Height = 220;
            lstCats.IntegralHeight = false;
            lstCats.AllowDrop = true;
            lstCats.SelectedIndexChanged += delegate { RenderTags(); };
            lstCats.MouseDown += delegate (object s, MouseEventArgs e)
            {
                dragArmed = e.Button == MouseButtons.Left && lstCats.IndexFromPoint(e.Location) >= 0;
                dragStart = e.Location;
            };
            lstCats.MouseMove += delegate (object s, MouseEventArgs e)
            {
                if (!dragArmed || e.Button != MouseButtons.Left || !Moved(e.Location)) return;
                dragArmed = false;
                int i = lstCats.IndexFromPoint(dragStart);
                if (i >= 0) lstCats.DoDragDrop(InternalData("CAT\t" + i), DragDropEffects.Copy);
            };
            lstCats.MouseUp += delegate { dragArmed = false; };
            SetupPaletteDrop(lstCats);

            flowTags = new FlowLayoutPanel();
            flowTags.Dock = DockStyle.Fill;
            flowTags.AutoScroll = true;
            flowTags.AllowDrop = true;
            flowTags.BackColor = Color.FromArgb(250, 250, 250);
            SetupPaletteDrop(flowTags);

            lblPalette = new Label();
            lblPalette.Dock = DockStyle.Bottom;
            lblPalette.Height = 64;
            lblPalette.ForeColor = Color.DimGray;
            lblPalette.Text = "タグ: クリックで欄に入れる / 欄へドラッグ\nカテゴリ: 一覧の行か「＋ 全部入れる」を欄へドラッグ\n登録: 文字や「⠿」をここにドロップ";

            panel.Controls.Add(flowTags);
            panel.Controls.Add(lblPalette);
            panel.Controls.Add(lstCats);
            panel.Controls.Add(head);
            return panel;
        }

        bool Moved(Point p)
        {
            Size d = SystemInformation.DragSize;
            return Math.Abs(p.X - dragStart.X) > d.Width || Math.Abs(p.Y - dragStart.Y) > d.Height;
        }

        static DataObject InternalData(string payload)
        {
            var d = new DataObject();
            d.SetData(DragFormat, payload);
            return d;
        }

        string PyCmd(string args)
        {
            return "cd " + illustDir + " && if [ -f .venv/bin/activate ]; then source .venv/bin/activate; fi"
                 + " && PYTHONIOENCODING=utf-8 python -m illustgen " + args;
        }

        void LoadPalette()
        {
            if (winRoot == null) return;
            string keep = lstCats.SelectedIndex >= 0 && lstCats.SelectedIndex < cats.Count ? cats[lstCats.SelectedIndex].Id : settings.Get("tag_cat", "");
            ThreadPool.QueueUserWorkItem(delegate
            {
                string output;
                try { output = RunCapture(PyCmd("tags list"), 60000); }
                catch (Exception e) { output = "ERR\t" + e.Message; }
                BeginInvoke(new Action(delegate
                {
                    var list = TagUtil.ParseList(output);
                    if (list.Count == 0) { AppendLog("[タグ置き場を読めませんでした] " + output.Trim()); return; }
                    cats = list;
                    lstCats.BeginUpdate();
                    lstCats.Items.Clear();
                    int sel = 0;
                    for (int i = 0; i < cats.Count; i++)
                    {
                        lstCats.Items.Add(cats[i]);
                        if (cats[i].Id == keep) sel = i;
                    }
                    lstCats.EndUpdate();
                    lstCats.SelectedIndex = sel;
                }));
            });
        }

        TagCat CurrentCat()
        {
            int i = lstCats.SelectedIndex;
            return i >= 0 && i < cats.Count ? cats[i] : null;
        }

        static bool IsNegTag(TagCat c, TagItem t) { return c.Zone == "negative" || t.Neg; }

        void RenderTags()
        {
            flowTags.SuspendLayout();
            foreach (Control c in flowTags.Controls) c.Dispose();
            flowTags.Controls.Clear();
            TagCat cat = CurrentCat();
            if (cat != null)
            {
                settings.Set("tag_cat", cat.Id);
                int ci = lstCats.SelectedIndex;
                if (cat.Tags.Count > 0)
                {
                    var all = MakeChip("＋ 全部入れる(" + cat.Tags.Count + " 個)", Color.FromArgb(225, 238, 255), "CAT\t" + ci);
                    tips.SetToolTip(all, "クリックでシーン欄に、ドラッグで好きな欄に、まとめて入れます(ネガのタグはネガティブ欄へ)");
                    all.Font = new Font(Font, FontStyle.Bold);
                    flowTags.Controls.Add(all);
                    flowTags.SetFlowBreak(all, true);
                }
                for (int ti = 0; ti < cat.Tags.Count; ti++)
                {
                    TagItem t = cat.Tags[ti];
                    bool neg = IsNegTag(cat, t);
                    var chip = MakeChip((t.Neg && cat.Zone != "negative" ? "ネガ: " : "") + t.Ja,
                                        neg ? Color.FromArgb(255, 228, 228) : Color.White, "TAG\t" + ci + "\t" + ti);
                    tips.SetToolTip(chip, TagUtil.Fmt(t));
                    flowTags.Controls.Add(chip);
                }
            }
            flowTags.ResumeLayout();
        }

        Label MakeChip(string text, Color back, string payload)
        {
            var l = new Label();
            l.Text = text;
            l.AutoSize = true;
            l.BackColor = back;
            l.BorderStyle = BorderStyle.FixedSingle;
            l.Padding = new Padding(4, 3, 4, 3);
            l.Margin = new Padding(3);
            l.Cursor = Cursors.Hand;
            bool armed = false, dragged = false;
            l.MouseDown += delegate (object s, MouseEventArgs e)
            {
                if (e.Button != MouseButtons.Left) return;
                armed = true;
                dragged = false;
                dragStart = e.Location;
            };
            l.MouseMove += delegate (object s, MouseEventArgs e)
            {
                if (!armed || e.Button != MouseButtons.Left || !Moved(e.Location)) return;
                armed = false;
                dragged = true;
                l.DoDragDrop(InternalData(payload), DragDropEffects.Copy);
            };
            l.MouseUp += delegate (object s, MouseEventArgs e)
            {
                if (armed && !dragged && e.Button == MouseButtons.Left) InsertPayload(payload, null);
                armed = false;
            };
            return l;
        }

        // payload のタグを欄に入れる。target が null ならクリック: 最後に選んだ欄(カテゴリ丸ごとはシーン欄)
        void InsertPayload(string payload, TextBox target)
        {
            string[] p = (payload ?? "").Split('\t');
            int ci;
            if (p.Length < 2 || !int.TryParse(p[1], out ci) || ci < 0 || ci >= cats.Count) return;
            TagCat cat = cats[ci];
            var pos = new List<string>();
            var neg = new List<string>();
            if (p[0] == "CAT")
            {
                foreach (TagItem t in cat.Tags) (IsNegTag(cat, t) ? neg : pos).Add(TagUtil.Fmt(t));
                if (target == null) target = txtScene;
            }
            else
            {
                int ti;
                if (p.Length < 3 || !int.TryParse(p[2], out ti) || ti < 0 || ti >= cat.Tags.Count) return;
                TagItem t = cat.Tags[ti];
                (IsNegTag(cat, t) ? neg : pos).Add(TagUtil.Fmt(t));
                if (target == null) target = lastField ?? txtScene;
            }
            if (target == txtNeg) { neg.InsertRange(0, pos); pos.Clear(); }
            string note = "";
            if (target == txtOutfit && !txtOutfit.Enabled && cmbOutfitMode.SelectedIndex != 0)
            {
                // 全裸・プリセットのときは服の欄を使わないので、シーンに入れる(服装は変えない)
                target = txtScene;
                note = cmbOutfitMode.SelectedIndex == 3 ? "(全裸なので、シーンに入れました)" : "(服のプリセットなので、シーンに入れました)";
            }
            int added = 0, skipped = 0, a, s;
            if (pos.Count > 0)
            {
                target.Text = TagUtil.Append(target.Text, pos, out a, out s);
                added += a;
                skipped += s;
                if (target == txtOutfit && a > 0 && cmbOutfitMode.SelectedIndex == 0) cmbOutfitMode.SelectedIndex = 2;
            }
            if (neg.Count > 0)
            {
                txtNeg.Text = TagUtil.Append(txtNeg.Text, neg, out a, out s);
                added += a;
                skipped += s;
            }
            tabs.SelectedTab = tabForm;
            SetStatus(added + " 個入れました" + (skipped > 0 ? "(" + skipped + " 個はもう入っていました)" : "") + note);
        }

        // シーン・服・ネガティブの欄: タグ置き場から落とせる。最後に選んだ欄を覚える
        void SetupField(TextBox tb)
        {
            tb.AllowDrop = true;
            tb.Enter += delegate { lastField = tb; };
            tb.DragEnter += delegate (object s, DragEventArgs e)
            {
                bool ok = e.Data.GetDataPresent(DragFormat)
                          || (e.Data.GetDataPresent(DataFormats.UnicodeText) && !e.Data.GetDataPresent(FieldFormat));
                e.Effect = ok ? DragDropEffects.Copy : DragDropEffects.None;
            };
            tb.DragDrop += delegate (object s, DragEventArgs e)
            {
                if (e.Data.GetDataPresent(DragFormat)) InsertPayload(e.Data.GetData(DragFormat) as string, tb);
                else if (e.Data.GetDataPresent(DataFormats.UnicodeText))
                {
                    var pos = new List<string>();
                    var neg = new List<string>();
                    TagUtil.SplitPosNeg(e.Data.GetData(DataFormats.UnicodeText) as string, pos, neg);
                    int a, sk;
                    if (tb == txtNeg) { pos.AddRange(neg); neg.Clear(); }
                    tb.Text = TagUtil.Append(tb.Text, pos, out a, out sk);
                    if (neg.Count > 0) txtNeg.Text = TagUtil.Append(txtNeg.Text, neg, out a, out sk);
                }
                lastField = tb;
            };
        }

        // 欄の名前の横の「⠿」: つまむと欄の中身をタグ置き場へドラッグできる
        Control FieldLabel(string text, TextBox tb, bool negative)
        {
            var box = new FlowLayoutPanel();
            box.FlowDirection = FlowDirection.TopDown;
            box.AutoSize = true;
            box.Margin = Padding.Empty;
            var l = new Label();
            l.Text = text;
            l.AutoSize = true;
            l.Margin = new Padding(3, 8, 8, 0);
            var handle = new Label();
            handle.Text = "⠿ 置き場へ";
            handle.AutoSize = true;
            handle.ForeColor = Color.SteelBlue;
            handle.Cursor = Cursors.SizeAll;
            handle.Margin = new Padding(3, 2, 8, 3);
            tips.SetToolTip(handle, "つまんでタグ置き場にドロップすると、この欄のタグを登録できます");
            handle.MouseDown += delegate (object s, MouseEventArgs e)
            {
                if (e.Button != MouseButtons.Left || tb.Text.Trim().Length == 0) return;
                var d = new DataObject();
                d.SetData(DataFormats.UnicodeText, (negative ? "ネガ: " : "") + tb.Text.Trim());
                d.SetData(FieldFormat, "1");
                handle.DoDragDrop(d, DragDropEffects.Copy);
            };
            box.Controls.Add(l);
            box.Controls.Add(handle);
            var tr = new LinkLabel();
            tr.Text = "あ→A 英語に";
            tr.AutoSize = true;
            tr.Margin = new Padding(3, 0, 8, 3);
            tips.SetToolTip(tr, "この欄の日本語を英語のタグにします(辞書 → DeepL)");
            tr.LinkClicked += delegate { TranslateFields(new TextBox[] { tb }); };
            box.Controls.Add(tr);
            return box;
        }

        // タグ置き場に文字を落とすと登録する(チャットなどの文字、欄の「⠿」)
        void SetupPaletteDrop(Control c)
        {
            c.DragEnter += delegate (object s, DragEventArgs e)
            {
                e.Effect = !e.Data.GetDataPresent(DragFormat) && e.Data.GetDataPresent(DataFormats.UnicodeText)
                    ? DragDropEffects.Copy : DragDropEffects.None;
            };
            c.DragOver += delegate (object s, DragEventArgs e)
            {
                if (c != lstCats || e.Effect == DragDropEffects.None) return;
                int i = lstCats.IndexFromPoint(lstCats.PointToClient(new Point(e.X, e.Y)));
                if (i >= 0 && i != lstCats.SelectedIndex) lstCats.SelectedIndex = i;
            };
            c.DragDrop += delegate (object s, DragEventArgs e)
            {
                string text = e.Data.GetData(DataFormats.UnicodeText) as string;
                if (string.IsNullOrEmpty(text)) return;
                BeginInvoke(new Action(delegate { RegisterText(text); }));
            };
        }

        void RegisterText(string text)
        {
            if (winRoot == null) { SetStatus("WSL の場所がまだわかりません"); return; }
            var pos = new List<string>();
            var neg = new List<string>();
            TagUtil.SplitPosNeg(text, pos, neg);
            if (pos.Count + neg.Count == 0) { MessageBox.Show(this, "タグが見つかりません。", "タグ置き場"); return; }

            using (var dlg = new Form())
            {
                dlg.Text = "タグ置き場に登録";
                dlg.Font = Font;
                dlg.FormBorderStyle = FormBorderStyle.FixedDialog;
                dlg.StartPosition = FormStartPosition.CenterParent;
                dlg.MinimizeBox = dlg.MaximizeBox = false;
                dlg.ClientSize = new Size(520, 400);
                var t = new TableLayoutPanel();
                t.Dock = DockStyle.Fill;
                t.ColumnCount = 2;
                t.Padding = new Padding(8);
                t.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
                t.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));

                var rbCur = new RadioButton();
                rbCur.Text = "このカテゴリ";
                rbCur.AutoSize = true;
                var cmb = new ComboBox();
                cmb.DropDownStyle = ComboBoxStyle.DropDownList;
                cmb.Dock = DockStyle.Fill;
                foreach (TagCat c in cats) cmb.Items.Add(c);
                if (lstCats.SelectedIndex >= 0) cmb.SelectedIndex = lstCats.SelectedIndex;
                var rbNew = new RadioButton();
                rbNew.Text = "新しいカテゴリ";
                rbNew.AutoSize = true;
                var txtName = new TextBox();
                txtName.Dock = DockStyle.Fill;
                var chkNegCat = new CheckBox();
                chkNegCat.Text = "ネガティブ欄用のカテゴリにする";
                chkNegCat.AutoSize = true;
                (cmb.Items.Count > 0 ? rbCur : rbNew).Checked = true;
                txtName.TextChanged += delegate { if (txtName.Text.Length > 0) rbNew.Checked = true; };
                cmb.SelectedIndexChanged += delegate { rbCur.Checked = true; };

                var info = new Label();
                info.AutoSize = true;
                info.Text = "ポジティブ " + pos.Count + " 個・ネガティブ " + neg.Count + " 個";
                var preview = new TextBox();
                preview.Multiline = true;
                preview.ReadOnly = true;
                preview.ScrollBars = ScrollBars.Vertical;
                preview.Dock = DockStyle.Fill;
                preview.Text = string.Join(", ", pos.ToArray()) + (neg.Count > 0 ? "\r\nネガ: " + string.Join(", ", neg.ToArray()) : "");

                var buttons = new FlowLayoutPanel();
                buttons.FlowDirection = FlowDirection.RightToLeft;
                buttons.Dock = DockStyle.Fill;
                buttons.AutoSize = true;
                var ok = new Button();
                ok.Text = "登録する";
                ok.AutoSize = true;
                ok.DialogResult = DialogResult.OK;
                var cancel = new Button();
                cancel.Text = "やめる";
                cancel.AutoSize = true;
                cancel.DialogResult = DialogResult.Cancel;
                buttons.Controls.Add(cancel);
                buttons.Controls.Add(ok);
                dlg.AcceptButton = ok;
                dlg.CancelButton = cancel;

                AddRow(t, rbCur, cmb, SizeType.AutoSize, 0);
                AddRow(t, rbNew, txtName, SizeType.AutoSize, 0);
                AddRow(t, "", chkNegCat, SizeType.AutoSize, 0);
                AddRow(t, "中身", info, SizeType.AutoSize, 0);
                AddRow(t, "", preview, SizeType.Percent, 100);
                AddRow(t, "", buttons, SizeType.AutoSize, 0);
                dlg.Controls.Add(t);

                while (true)
                {
                    if (dlg.ShowDialog(this) != DialogResult.OK) return;
                    if (rbNew.Checked && txtName.Text.Trim().Length == 0) { MessageBox.Show(dlg, "新しいカテゴリの名前を入れてください。", "タグ置き場"); continue; }
                    if (rbCur.Checked && cmb.SelectedIndex < 0) { MessageBox.Show(dlg, "カテゴリを選んでください。", "タグ置き場"); continue; }
                    break;
                }
                string args = "tags add --file .launcher/tags_in.txt "
                            + (rbNew.Checked ? "--new-cat " + Util.BashQuote(txtName.Text.Trim()) + (chkNegCat.Checked ? " --negative-cat" : "")
                                             : "--cat " + Util.BashQuote(((TagCat)cmb.SelectedItem).Id));
                try
                {
                    string dir = Path.Combine(winRoot, ".launcher");
                    Directory.CreateDirectory(dir);
                    File.WriteAllText(Path.Combine(dir, "tags_in.txt"), Util.ToLf(text), new UTF8Encoding(false));
                }
                catch (Exception ex) { AppendLog("[tags_in.txt を書けませんでした] " + ex.Message); return; }
                SetStatus("タグ置き場に登録中...");
                ThreadPool.QueueUserWorkItem(delegate
                {
                    string output;
                    try { output = RunCapture(PyCmd(args), 60000); }
                    catch (Exception ex) { output = "ERR\t" + ex.Message; }
                    BeginInvoke(new Action(delegate { OnRegistered(output); }));
                });
            }
        }

        void OnRegistered(string output)
        {
            string result = null;
            foreach (string line in Util.ToLf(output).Split('\n'))
                if (line.StartsWith("OK\t") || line.StartsWith("ERR\t")) result = line;
            if (result == null) { AppendLog("[登録できませんでした] " + output.Trim()); SetStatus("登録できませんでした"); return; }
            string[] c = result.Split('\t');
            if (c[0] == "ERR")
            {
                MessageBox.Show(this, "登録できませんでした。\n" + (c.Length > 1 ? c[1] : ""), "タグ置き場");
                SetStatus("登録できませんでした");
                return;
            }
            if (c.Length > 3) settings.Set("tag_cat", c[3]);
            lstCats.ClearSelected();
            string msg = (c.Length > 1 ? c[1] : "?") + " 個登録しました" + (c.Length > 2 && c[2] != "0" ? "(" + c[2] + " 個はもうありました)" : "");
            SetStatus(msg);
            AppendLog("[タグ置き場] " + msg);
            LoadPalette();
        }

        // ------------------------------------------------------------------ 翻訳
        bool translating;

        // 文字を .launcher のファイルに書いて translate を呼ぶ(別スレッドから)
        string RunTranslate(string to, string text, string file)
        {
            string dir = Path.Combine(winRoot, ".launcher");
            Directory.CreateDirectory(dir);
            File.WriteAllText(Path.Combine(dir, file), Util.ToLf(text), new UTF8Encoding(false));
            return RunCapture(PyCmd("translate --to " + to + " --file .launcher/" + file), 120000);
        }

        bool BeginTranslate()
        {
            if (translating) return false;
            if (winRoot == null) { SetStatus("WSL の場所がまだわかりません"); return false; }
            translating = true;
            SetStatus("翻訳中...");
            Cursor = Cursors.AppStarting;
            return true;
        }

        void EndTranslate(string status)
        {
            translating = false;
            Cursor = Cursors.Default;
            SetStatus(status);
        }

        static List<string> Notes(string output)
        {
            var list = new List<string>();
            foreach (string line in Util.ToLf(output).Split('\n'))
                if (line.StartsWith("NOTE\t") && !list.Contains(line.Substring(5))) list.Add(line.Substring(5));
            return list;
        }

        // 日本語 → 英語: 欄の文字を英語のタグに置きかえる
        void TranslateFields(TextBox[] fields)
        {
            var todo = new List<TextBox>();
            foreach (TextBox tb in fields) if (TrUtil.HasJa(tb.Text)) todo.Add(tb);
            if (todo.Count == 0) { SetStatus("日本語の部分がありません"); return; }
            if (!BeginTranslate()) return;
            var texts = new List<string>();
            foreach (TextBox tb in todo) texts.Add(tb.Text);
            ThreadPool.QueueUserWorkItem(delegate
            {
                var outputs = new List<string>();
                string error = null;
                try { foreach (string t in texts) outputs.Add(RunTranslate("en", t, "tr_in.txt")); }
                catch (Exception e) { error = e.Message; }
                BeginInvoke(new Action(delegate
                {
                    if (error != null) { AppendLog("[翻訳できませんでした] " + error); EndTranslate("翻訳できませんでした"); return; }
                    int done = 0, left = 0;
                    var notes = new List<string>();
                    for (int i = 0; i < outputs.Count; i++)
                    {
                        string result = null;
                        foreach (string line in Util.ToLf(outputs[i]).Split('\n'))
                        {
                            if (line.StartsWith("RESULT\t")) result = TrUtil.UnescapeResult(line.Substring(7));
                            else if (line.StartsWith("W\t"))
                            {
                                string[] c = line.Split('\t');
                                if (c.Length > 3 && c[3] == "none") left++; else done++;
                            }
                        }
                        foreach (string n in Notes(outputs[i])) if (!notes.Contains(n)) notes.Add(n);
                        if (result == null) { AppendLog("[翻訳できませんでした] " + outputs[i].Trim()); continue; }
                        todo[i].Text = Util.ToCrLf(result.TrimEnd('\n'));
                        if (todo[i] == txtOutfit && todo[i].Text.Trim().Length > 0 && cmbOutfitMode.SelectedIndex == 0) cmbOutfitMode.SelectedIndex = 2;
                    }
                    foreach (string n in notes) AppendLog("[翻訳] " + n);
                    EndTranslate(done + " 個を英語にしました" + (left > 0 ? "(" + left + " 個は訳せずにそのまま)" : ""));
                }));
            });
        }

        // 英語 → 日本語: タグの意味を表で見る。sections は (欄の名前, 中身)
        void ShowMeanings(List<KeyValuePair<string, string>> sections)
        {
            sections = sections.FindAll(delegate (KeyValuePair<string, string> kv) { return kv.Value.Trim().Length > 0; });
            if (sections.Count == 0) { SetStatus("見るタグがありません"); return; }
            if (!BeginTranslate()) return;
            var all = new StringBuilder();
            foreach (var kv in sections) all.Append(kv.Value).Append('\n');
            string text = all.ToString();
            ThreadPool.QueueUserWorkItem(delegate
            {
                string output = null, error = null;
                try { output = RunTranslate("ja", text, "tr_in.txt"); }
                catch (Exception e) { error = e.Message; }
                BeginInvoke(new Action(delegate
                {
                    if (error != null) { AppendLog("[翻訳できませんでした] " + error); EndTranslate("翻訳できませんでした"); return; }
                    var map = new Dictionary<string, string[]>();
                    foreach (string line in Util.ToLf(output).Split('\n'))
                    {
                        string[] c = line.Split('\t');
                        if (c[0] == "W" && c.Length > 3) map[TrUtil.Key(c[1])] = c;
                    }
                    if (map.Count == 0) { AppendLog("[翻訳できませんでした] " + output.Trim()); EndTranslate("翻訳できませんでした"); return; }
                    foreach (string n in Notes(output)) AppendLog("[翻訳] " + n);
                    EndTranslate("意味を出しました");
                    ShowMeaningDialog(sections, map);
                }));
            });
        }

        void ShowMeaningDialog(List<KeyValuePair<string, string>> sections, Dictionary<string, string[]> map)
        {
            var dlg = new Form();
            dlg.Text = "タグの意味";
            dlg.Font = Font;
            dlg.StartPosition = FormStartPosition.CenterParent;
            dlg.ClientSize = new Size(760, 600);
            var lv = new ListView();
            lv.Dock = DockStyle.Fill;
            lv.View = View.Details;
            lv.FullRowSelect = true;
            lv.GridLines = true;
            lv.Columns.Add("欄", 110);
            lv.Columns.Add("タグ", 260);
            lv.Columns.Add("日本語", 260);
            lv.Columns.Add("訳", 80);
            var src = new Dictionary<string, string>();
            src["dict"] = "辞書";
            src["cache"] = "DeepL";
            src["deepl"] = "DeepL";
            src["ja"] = "日本語";
            src["none"] = "訳せず";
            foreach (var kv in sections)
            {
                var pos = new List<string>();
                var neg = new List<string>();
                TagUtil.SplitPosNeg(kv.Value, pos, neg);
                pos.AddRange(neg);
                foreach (string tag in pos)
                {
                    string[] c;
                    var item = new ListViewItem(kv.Key);
                    item.SubItems.Add(tag);
                    if (map.TryGetValue(TrUtil.Key(tag), out c))
                    {
                        item.SubItems.Add(c[2]);
                        string s;
                        item.SubItems.Add(src.TryGetValue(c[3], out s) ? s : c[3]);
                        if (c[3] == "none") item.ForeColor = Color.Gray;
                    }
                    else
                    {
                        item.SubItems.Add("");
                        item.SubItems.Add("");
                    }
                    if (kv.Key.StartsWith("ネガ")) item.BackColor = Color.FromArgb(255, 240, 240);
                    lv.Items.Add(item);
                }
            }
            dlg.Controls.Add(lv);
            dlg.Show(this);
        }

        // コマンドの -s / --outfit / --negative などの中身
        List<KeyValuePair<string, string>> CommandSections()
        {
            return Util.PromptSections(Util.ToLf(txtCmd.Text));
        }

        List<KeyValuePair<string, string>> FormSections()
        {
            var list = new List<KeyValuePair<string, string>>();
            list.Add(new KeyValuePair<string, string>("シーン", txtScene.Text));
            if (cmbOutfitMode.SelectedIndex == 2) list.Add(new KeyValuePair<string, string>("服", txtOutfit.Text));
            list.Add(new KeyValuePair<string, string>("ネガティブ", txtNeg.Text));
            return list;
        }

        // DeepL のキーを illust/deepl_key.txt に書く(空なら消す)
        void EditDeeplKey()
        {
            if (winRoot == null) { SetStatus("WSL の場所がまだわかりません"); return; }
            string path = Path.Combine(winRoot, "deepl_key.txt");
            bool has = File.Exists(path);
            using (var dlg = new Form())
            {
                dlg.Text = "DeepL のキー";
                dlg.Font = Font;
                dlg.FormBorderStyle = FormBorderStyle.FixedDialog;
                dlg.StartPosition = FormStartPosition.CenterParent;
                dlg.MinimizeBox = dlg.MaximizeBox = false;
                dlg.ClientSize = new Size(520, 190);
                var info = new Label();
                info.Dock = DockStyle.Top;
                info.Height = 80;
                info.Padding = new Padding(8);
                info.Text = "辞書にない言葉を DeepL で訳すためのキーです(無料版で十分です)。\n今は" + (has ? "入っています。" : "入っていません。")
                          + "\n空にして保存すると消します。キーは illust/deepl_key.txt に保存します。";
                var box = new TextBox();
                box.Dock = DockStyle.Top;
                box.UseSystemPasswordChar = true;
                var buttons = new FlowLayoutPanel();
                buttons.Dock = DockStyle.Bottom;
                buttons.FlowDirection = FlowDirection.RightToLeft;
                buttons.AutoSize = true;
                var ok = new Button();
                ok.Text = "保存";
                ok.AutoSize = true;
                ok.DialogResult = DialogResult.OK;
                var cancel = new Button();
                cancel.Text = "やめる";
                cancel.AutoSize = true;
                cancel.DialogResult = DialogResult.Cancel;
                buttons.Controls.Add(cancel);
                buttons.Controls.Add(ok);
                dlg.AcceptButton = ok;
                dlg.CancelButton = cancel;
                dlg.Controls.Add(box);
                dlg.Controls.Add(info);
                dlg.Controls.Add(buttons);
                if (dlg.ShowDialog(this) != DialogResult.OK) return;
                try
                {
                    string key = box.Text.Trim();
                    if (key.Length == 0)
                    {
                        if (File.Exists(path)) File.Delete(path);
                        SetStatus("DeepL のキーを消しました");
                    }
                    else
                    {
                        File.WriteAllText(path, key + "\n", new UTF8Encoding(false));
                        SetStatus("DeepL のキーを保存しました");
                    }
                }
                catch (Exception e) { AppendLog("[DeepL のキーを保存できませんでした] " + e.Message); }
            }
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
                        LoadPalette();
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
            if (cmbOutfitMode.SelectedIndex == 3 && cmbRating.SelectedIndex != 1)
            {
                var r = MessageBox.Show(this, "全裸は R18 にしないと、服を着てしまいます(general では nude がネガティブに入ります)。\r\nR18 に変えますか?",
                    "illustgen", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question);
                if (r == DialogResult.Cancel) return false;
                if (r == DialogResult.Yes) cmbRating.SelectedIndex = 1;
            }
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
