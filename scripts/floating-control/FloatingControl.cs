// FloatingControl - a small always-on-top round button for a Lead Finder Windows machine (CRM T1826).
//   GREEN = jobs run on this machine, AMBER = stopping (work or a browser window still open),
//   RED = stopped, GREY = CRM not reachable / agent not running.
//   Click -> "Stop all jobs on <device>" / "Start all jobs on <device>" (Yes/No), "Hide until next login", "Exit".
// Stop = PAUSE IN PLACE (CRM edge function lead-finder-agent, action self_pause): the jobs stay on this
// machine and go on after Start (self_resume). State is polled every 30 s (self_state).
// 2.0 (T1843): the click writes data\agent.paused FIRST - the agent obeys that file within seconds, with or
// without internet, and it survives restarts and reboots. What the agent really does comes from
// data\agent.state.json (rewritten every 2 s); the button is red only when nothing works any more.
// Token + device are read exactly like scripts\start-agent.ps1 (CrmTarget): .env CRM_AGENT_TOKEN,
// data\device_name. Built by build.ps1 with the .NET Framework C# 5 compiler - keep the code C# 5.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

static class Program
{
    public const string Version = "2.0.0";

    [STAThread]
    static void Main(string[] args)
    {
        bool created;
        using (Mutex m = new Mutex(true, "Local\\HVT.LeadFinder.FloatingControl", out created))
        {
            if (!created) return;
            ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; // TLS 1.2
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            string root = null;
            for (int i = 0; i + 1 < args.Length; i++) if (args[i] == "--root") root = args[i + 1];
            if (root == null) root = FindRoot();
            Application.Run(new Dot(root));
            GC.KeepAlive(m);
        }
    }

    // The exe lives in <root>\scripts\floating-control\ (repo) and runs from a copy in <root>\data\.
    static string FindRoot()
    {
        string exeDir = Path.GetDirectoryName(Application.ExecutablePath);
        string d = exeDir;
        for (int i = 0; i < 4 && d != null; i++)
        {
            if (File.Exists(Path.Combine(d, "run-agent-loop.bat")) || Directory.Exists(Path.Combine(d, "webscraper"))) return d;
            d = Path.GetDirectoryName(d);
        }
        string two = Path.GetDirectoryName(exeDir);
        if (two != null) two = Path.GetDirectoryName(two);
        return two ?? exeDir;
    }
}

class CrmTarget
{
    public string Token = "";
    public string Url = "";
    public string Device = "";
}

class Dot : Form
{
    enum St { Unknown, Running, Stopping, Paused }

    readonly string root;
    readonly string posFile;
    readonly string logFile;
    readonly string pauseFile, stateFile, statusFile;
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    readonly System.Windows.Forms.Timer localTimer = new System.Windows.Forms.Timer();
    bool crmKnown = false, crmPaused = false;
    string crmErr = "";
    int ticks = 0;
    string queued = null;
    readonly ToolTip tip = new ToolTip();
    readonly ContextMenuStrip menu = new ContextMenuStrip();
    St state = St.Unknown;
    string device = "";
    string detail = "checking...";
    int runningJobs = 0;
    string lastLogged = "";
    bool busy = false;
    bool down = false, dragged = false;
    Point downScreen, downLoc;

    public Dot(string rootDir)
    {
        root = rootDir;
        posFile = Path.Combine(root, "data\\floating-control.json");
        logFile = Path.Combine(root, "data\\floating-control.log");
        pauseFile = Path.Combine(root, "data\\agent.paused");
        stateFile = Path.Combine(root, "data\\agent.state.json");
        statusFile = Path.Combine(root, "data\\floating-control.status.json");
        FormBorderStyle = FormBorderStyle.None;
        ShowInTaskbar = false;
        TopMost = true;
        StartPosition = FormStartPosition.Manual;
        Text = "Lead Finder control";
        int size;
        using (Graphics g = CreateGraphics()) size = (int)Math.Round(48 * g.DpiX / 96f);
        ClientSize = new Size(size, size);
        MinimumSize = MaximumSize = new Size(size, size);
        Location = LoadPosition(size);
        device = ReadTarget().Device;
        tip.InitialDelay = 300;
        tip.ReshowDelay = 100;
        tip.AutoPopDelay = 15000;
        timer.Interval = 30000;
        timer.Tick += delegate { Poll(); };
        localTimer.Interval = 2000;
        localTimer.Tick += delegate { Evaluate("local"); if (ticks++ % 15 == 0) WriteStatus(); };
    }

    protected override CreateParams CreateParams
    {
        get
        {
            CreateParams cp = base.CreateParams;
            cp.ExStyle |= 0x00080000 | 0x00000080 | 0x00000008; // LAYERED | TOOLWINDOW | TOPMOST
            return cp;
        }
    }

    protected override void OnShown(EventArgs e)
    {
        base.OnShown(e);
        Render();
        UpdateTip();
        timer.Start();
        localTimer.Start();
        Poll();
    }

    // ---------- files ----------

    static Dictionary<string, string> ReadDotEnv(string path)
    {
        Dictionary<string, string> m = new Dictionary<string, string>();
        if (!File.Exists(path)) return m;
        foreach (string line in File.ReadAllLines(path))
        {
            string t = line.Trim();
            if (t == "" || t.StartsWith("#")) continue;
            if (t.StartsWith("export ")) t = t.Substring(7).Trim();
            int i = t.IndexOf('=');
            if (i < 1) continue;
            string k = t.Substring(0, i).Trim();
            string v = t.Substring(i + 1).Trim();
            if (v.Length >= 2 && ((v.StartsWith("\"") && v.EndsWith("\"")) || (v.StartsWith("'") && v.EndsWith("'"))))
                v = v.Substring(1, v.Length - 2);
            m[k] = v;
        }
        return m;
    }

    static string EnvVal(Dictionary<string, string> m, string name)
    {
        string p = Environment.GetEnvironmentVariable(name);
        if (!string.IsNullOrEmpty(p)) return p;
        string v;
        return m.TryGetValue(name, out v) ? v : "";
    }

    // Mirrors CrmTarget in scripts\start-agent.ps1.
    CrmTarget ReadTarget()
    {
        CrmTarget t = new CrmTarget();
        try
        {
            Dictionary<string, string> e = ReadDotEnv(Path.Combine(root, ".env"));
            t.Token = EnvVal(e, "CRM_AGENT_TOKEN");
            if (t.Token == "") t.Token = EnvVal(e, "AGENT_TOKEN");
            string b = EnvVal(e, "CRM_FUNCTIONS_URL");
            if (b == "")
            {
                string supa = EnvVal(e, "VITE_SUPABASE_URL");
                b = supa != "" ? supa.TrimEnd('/') + "/functions/v1" : "https://fyfhkjxewzbyxdwspkuc.supabase.co/functions/v1";
            }
            t.Url = b.TrimEnd('/') + "/lead-finder-agent";
            string dn = Path.Combine(root, "data\\device_name");
            if (File.Exists(dn)) t.Device = File.ReadAllText(dn).Trim();
            if (t.Device == "") t.Device = EnvVal(e, "LEAD_FINDER_DEVICE");
            if (t.Device == "") t.Device = Environment.MachineName;
        }
        catch (Exception) { if (t.Device == "") t.Device = Environment.MachineName; }
        return t;
    }

    Point LoadPosition(int size)
    {
        Rectangle wa = Screen.PrimaryScreen.WorkingArea;
        Point p = new Point(wa.Right - size - 24, wa.Bottom - size - 120);
        try
        {
            if (File.Exists(posFile))
            {
                Dictionary<string, object> d = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(posFile));
                Point q = new Point(Convert.ToInt32(d["x"]), Convert.ToInt32(d["y"]));
                // Only if it is still on a screen (a monitor may be gone since).
                Rectangle r = new Rectangle(q, new Size(size, size));
                foreach (Screen s in Screen.AllScreens) if (s.WorkingArea.Contains(r)) { p = q; break; }
            }
        }
        catch (Exception) { }
        return p;
    }

    void SavePosition()
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(posFile));
            File.WriteAllText(posFile, "{\"x\":" + Left + ",\"y\":" + Top + "}");
        }
        catch (Exception) { }
    }

    void Log(string line)
    {
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(logFile));
            if (File.Exists(logFile) && new FileInfo(logFile).Length > 200000) File.Delete(logFile);
            File.AppendAllText(logFile, DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", System.Globalization.CultureInfo.InvariantCulture) + " " + line + Environment.NewLine);
        }
        catch (Exception) { }
    }

    // ---------- this machine's pause + what the agent is doing ----------

    Dictionary<string, object> ReadJson(string path)
    {
        try
        {
            string text;
            using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (StreamReader sr = new StreamReader(fs, Encoding.UTF8)) text = sr.ReadToEnd();
            return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text);
        }
        catch (Exception) { return null; }
    }

    void WritePause(bool synced)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(pauseFile));
        File.WriteAllText(pauseFile, "{\"by\": \"button\", \"synced\": " + (synced ? "true" : "false") + ", \"at\": \"" +
            DateTime.UtcNow.ToString("yyyy-MM-ddTHH:mm:ss", System.Globalization.CultureInfo.InvariantCulture) + "+00:00\"}");
    }

    bool PauseUnsynced()
    {
        if (!File.Exists(pauseFile)) return false;
        Dictionary<string, object> d = ReadJson(pauseFile);
        return d != null && d.ContainsKey("synced") && !Convert.ToBoolean(d["synced"]);
    }

    // For the agent's self-check (CRM Setup tab): is this button on the screen and what does it show.
    void WriteStatus()
    {
        try
        {
            long ts = (long)(DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            File.WriteAllText(statusFile, "{\"ts\": " + ts + ", \"version\": \"" + Program.Version + "\", \"visible\": " +
                (Visible ? "true" : "false") + ", \"x\": " + Left + ", \"y\": " + Top + ", \"state\": \"" + state.ToString().ToUpperInvariant() + "\"}");
        }
        catch (Exception) { }
    }

    // ---------- CRM ----------

    static Dictionary<string, object> Post(CrmTarget t, string action)
    {
        if (t.Token == "") throw new Exception("no CRM_AGENT_TOKEN in .env");
        JavaScriptSerializer js = new JavaScriptSerializer();
        Dictionary<string, object> body = new Dictionary<string, object>();
        body["action"] = action;
        body["device"] = t.Device;
        byte[] data = Encoding.UTF8.GetBytes(js.Serialize(body));
        HttpWebRequest req = (HttpWebRequest)WebRequest.Create(t.Url);
        req.Method = "POST";
        req.ContentType = "application/json";
        req.Headers["X-Agent-Token"] = t.Token;
        req.UserAgent = "hvt-floating-control/" + Program.Version;
        req.Timeout = 20000;
        req.ReadWriteTimeout = 20000;
        req.ContentLength = data.Length;
        string text;
        try
        {
            using (Stream s = req.GetRequestStream()) s.Write(data, 0, data.Length);
            using (WebResponse resp = req.GetResponse())
            using (StreamReader sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8)) text = sr.ReadToEnd();
        }
        catch (WebException ex)
        {
            if (ex.Response == null) throw new Exception(ex.Message);
            string err;
            using (StreamReader sr = new StreamReader(ex.Response.GetResponseStream(), Encoding.UTF8)) err = sr.ReadToEnd();
            string msg = "HTTP " + (int)((HttpWebResponse)ex.Response).StatusCode;
            try
            {
                Dictionary<string, object> d = js.Deserialize<Dictionary<string, object>>(err);
                if (d != null && d.ContainsKey("error")) msg += ": " + Convert.ToString(d["error"]);
            }
            catch (Exception) { }
            throw new Exception(msg);
        }
        Dictionary<string, object> r = js.Deserialize<Dictionary<string, object>>(text);
        if (r == null || !r.ContainsKey("paused")) throw new Exception("unexpected answer from the CRM");
        return r;
    }

    // A stop the CRM has not heard about yet (clicked while offline) is sent again instead of asking.
    void Poll() { Call(PauseUnsynced() ? "self_pause" : "self_state", false); }

    void Call(string action, bool showError)
    {
        if (busy)
        {   // a background poll is under way: a click waits for it instead of being dropped
            if (showError) queued = action;
            return;
        }
        busy = true;
        CrmTarget t = ReadTarget();
        ThreadPool.QueueUserWorkItem(delegate
        {
            Dictionary<string, object> r = null;
            string err = null;
            try { r = Post(t, action); }
            catch (Exception ex) { err = ex.Message; }
            try
            {
                BeginInvoke((MethodInvoker)delegate
                {
                    busy = false;
                    string next = queued; queued = null;   // a click made while this call ran
                    if (err == null && action == "self_pause" && File.Exists(pauseFile)) try { WritePause(true); } catch (Exception) { }
                    if (err == null && action == "self_resume" && next != "self_pause") try { File.Delete(pauseFile); } catch (Exception) { }
                    Apply(t, action, r, err);
                    if (next != null) { Call(next, true); return; }
                    if (err != null && showError && action == "self_pause")
                        MessageBox.Show(this, "Stopped on this machine.\n\nThe CRM could not be reached (" + err + "). It is told as soon as it answers again.",
                            "Lead Finder - " + t.Device, MessageBoxButtons.OK, MessageBoxIcon.Information);
                    else if (err != null && showError)
                        MessageBox.Show(this, "Could not reach the CRM:\n" + err + "\n\nNothing was changed. Try again.",
                            "Lead Finder - " + t.Device, MessageBoxButtons.OK, MessageBoxIcon.Warning);
                });
            }
            catch (Exception) { busy = false; }
        });
    }

    void Apply(CrmTarget t, string action, Dictionary<string, object> r, string err)
    {
        device = t.Device;
        crmKnown = r != null;
        crmErr = err ?? "";
        if (r != null)
        {
            crmPaused = Convert.ToBoolean(r["paused"]);
            runningJobs = r.ContainsKey("running_jobs") ? Convert.ToInt32(r["running_jobs"]) : 0;
        }
        Evaluate(action);
    }

    // The colour = what this machine really does: the pause file, the agent's own report, then the CRM.
    void Evaluate(string action)
    {
        St was = state;
        bool here = File.Exists(pauseFile);
        bool paused = here || (crmKnown && crmPaused);
        Dictionary<string, object> a = ReadJson(stateFile);
        double age = 1e9;
        int working = 0;
        try
        {
            if (a != null)
            {
                age = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds - Convert.ToDouble(a["ts"]);
                working = Convert.ToInt32(a["working"]);
            }
        }
        catch (Exception) { }
        bool alive = age < 90;
        string jobs = runningJobs + (runningJobs == 1 ? " job" : " jobs");
        if (paused && alive && working > 0)
        {
            state = St.Stopping;
            detail = "STOPPING - finishing the lead in hand, closing the browsers";
        }
        else if (paused)
        {
            state = St.Paused;
            detail = "STOPPED - " + jobs + " waiting on this machine" + (PauseUnsynced() ? " (CRM not told yet)" : "");
        }
        else if (!alive)
        {
            state = St.Unknown;
            detail = "the Lead Finder agent is not running on this machine (or is restarting)";
        }
        else if (!crmKnown)
        {
            state = St.Unknown;
            detail = crmErr == "" ? "checking..." : "CRM not reachable (" + crmErr + ")";
        }
        else
        {
            state = St.Running;
            detail = "RUNNING - " + jobs + " in progress";
        }
        string key = (action.StartsWith("self_state") || action == "local" ? "" : action) + state + "|" + detail;
        if (key != lastLogged) { lastLogged = key; Log(action + " -> " + device + ": " + detail + (crmErr != "" ? " [" + crmErr + "]" : "")); }
        if (was != state) { Render(); WriteStatus(); }
        UpdateTip();
    }

    void UpdateTip()
    {
        string text = "Lead Finder - " + device + "\n" + detail + "\nClick: stop / start all jobs";
        if (tip.GetToolTip(this) != text) tip.SetToolTip(this, text);   // every 2 s: do not make it flicker
    }

    // ---------- drawing (per-pixel alpha layered window = a smooth round button) ----------

    void Render()
    {
        if (!IsHandleCreated) return;
        int s = Width;
        Color c = state == St.Running ? Color.FromArgb(34, 160, 72) : state == St.Stopping ? Color.FromArgb(217, 119, 6) : state == St.Paused ? Color.FromArgb(214, 48, 49) : Color.FromArgb(128, 128, 128);
        using (Bitmap bmp = new Bitmap(s, s, PixelFormat.Format32bppArgb))
        {
            using (Graphics g = Graphics.FromImage(bmp))
            {
                g.SmoothingMode = SmoothingMode.AntiAlias;
                g.Clear(Color.Transparent);
                float pad = s / 16f;
                RectangleF outer = new RectangleF(pad, pad, s - 2 * pad, s - 2 * pad);
                using (SolidBrush sh = new SolidBrush(Color.FromArgb(70, 0, 0, 0))) g.FillEllipse(sh, 0.5f, 0.5f, s - 1f, s - 1f);
                using (SolidBrush b = new SolidBrush(c)) g.FillEllipse(b, outer);
                using (Pen p = new Pen(Color.FromArgb(235, 255, 255, 255), Math.Max(1.5f, s / 24f))) g.DrawEllipse(p, outer);
                using (SolidBrush w = new SolidBrush(Color.White))
                {
                    float cx = s / 2f, cy = s / 2f, u = s / 6f;
                    if (state == St.Running)
                    {   // play triangle
                        g.FillPolygon(w, new PointF[] { new PointF(cx - u * 0.7f, cy - u), new PointF(cx - u * 0.7f, cy + u), new PointF(cx + u * 1.1f, cy) });
                    }
                    else if (state == St.Paused || state == St.Stopping)
                    {   // stop square
                        g.FillRectangle(w, cx - u * 0.85f, cy - u * 0.85f, u * 1.7f, u * 1.7f);
                    }
                    else
                    {
                        using (Font f = new Font("Segoe UI", s / 2.6f, FontStyle.Bold, GraphicsUnit.Pixel))
                        using (StringFormat sf = new StringFormat())
                        {
                            sf.Alignment = StringAlignment.Center;
                            sf.LineAlignment = StringAlignment.Center;
                            g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.AntiAlias;
                            g.DrawString("?", f, w, new RectangleF(0, 0, s, s), sf);
                        }
                    }
                }
            }
            IntPtr screenDc = GetDC(IntPtr.Zero);
            IntPtr memDc = CreateCompatibleDC(screenDc);
            IntPtr hBmp = IntPtr.Zero, old = IntPtr.Zero;
            try
            {
                hBmp = bmp.GetHbitmap(Color.FromArgb(0));
                old = SelectObject(memDc, hBmp);
                SIZE size = new SIZE(); size.cx = s; size.cy = s;
                POINT src = new POINT();
                POINT top = new POINT(); top.x = Left; top.y = Top;
                BLENDFUNCTION bf = new BLENDFUNCTION();
                bf.BlendOp = 0; bf.BlendFlags = 0; bf.SourceConstantAlpha = 255; bf.AlphaFormat = 1;
                UpdateLayeredWindow(Handle, screenDc, ref top, ref size, memDc, ref src, 0, ref bf, 2);
            }
            finally
            {
                ReleaseDC(IntPtr.Zero, screenDc);
                if (hBmp != IntPtr.Zero) { SelectObject(memDc, old); DeleteObject(hBmp); }
                DeleteDC(memDc);
            }
        }
    }

    // ---------- mouse: drag to move, click for the menu ----------

    protected override void OnMouseDown(MouseEventArgs e)
    {
        base.OnMouseDown(e);
        if (e.Button != MouseButtons.Left) return;
        down = true; dragged = false;
        downScreen = Cursor.Position; downLoc = Location;
    }

    protected override void OnMouseMove(MouseEventArgs e)
    {
        base.OnMouseMove(e);
        if (!down) return;
        Point c = Cursor.Position;
        int dx = c.X - downScreen.X, dy = c.Y - downScreen.Y;
        if (!dragged && Math.Abs(dx) < 5 && Math.Abs(dy) < 5) return;
        dragged = true;
        Location = new Point(downLoc.X + dx, downLoc.Y + dy);
    }

    protected override void OnMouseUp(MouseEventArgs e)
    {
        base.OnMouseUp(e);
        if (e.Button == MouseButtons.Right) { ShowMenu(); return; }
        if (!down) return;
        down = false;
        if (dragged) { SavePosition(); return; }
        ShowMenu();
    }

    void ShowMenu()
    {
        menu.Items.Clear();
        ToolStripMenuItem head = new ToolStripMenuItem(device + ": " + detail);
        head.Enabled = false;
        menu.Items.Add(head);
        menu.Items.Add(new ToolStripSeparator());
        ToolStripMenuItem stop = new ToolStripMenuItem("Stop all jobs on " + device);
        stop.Enabled = state != St.Paused && state != St.Stopping;
        stop.Click += delegate { Confirm(true); };
        menu.Items.Add(stop);
        ToolStripMenuItem start = new ToolStripMenuItem("Start all jobs on " + device);
        start.Enabled = state != St.Running;
        start.Click += delegate { Confirm(false); };
        menu.Items.Add(start);
        ToolStripMenuItem refresh = new ToolStripMenuItem("Refresh now");
        refresh.Click += delegate { Poll(); };
        menu.Items.Add(refresh);
        menu.Items.Add(new ToolStripSeparator());
        ToolStripMenuItem hide = new ToolStripMenuItem("Hide until next login");
        hide.Click += delegate { timer.Stop(); Hide(); WriteStatus(); Log("hidden until next login"); };
        menu.Items.Add(hide);
        ToolStripMenuItem exit = new ToolStripMenuItem("Exit");
        exit.Click += delegate { Close(); };
        menu.Items.Add(exit);
        menu.Show(Cursor.Position);
    }

    void Confirm(bool stop)
    {
        string q = stop
            ? "Stop all Lead Finder jobs on " + device + "?\n\nThe jobs stay on this machine and continue when you start them again."
            : "Start all Lead Finder jobs on " + device + " again?";
        DialogResult a = MessageBox.Show(this, q, "Lead Finder - " + device, MessageBoxButtons.YesNo,
            stop ? MessageBoxIcon.Warning : MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
        if (a != DialogResult.Yes) return;
        if (stop)
        {
            try { WritePause(false); }
            catch (Exception ex) { Log("could not write agent.paused: " + ex.Message); }
            Evaluate("click stop");
        }
        else Log("click start");
        Call(stop ? "self_pause" : "self_resume", true);
    }

    // ---------- Win32 ----------

    [StructLayout(LayoutKind.Sequential)] struct POINT { public int x, y; }
    [StructLayout(LayoutKind.Sequential)] struct SIZE { public int cx, cy; }
    [StructLayout(LayoutKind.Sequential, Pack = 1)] struct BLENDFUNCTION { public byte BlendOp, BlendFlags, SourceConstantAlpha, AlphaFormat; }
    [DllImport("user32.dll", SetLastError = true)]
    static extern bool UpdateLayeredWindow(IntPtr hwnd, IntPtr hdcDst, ref POINT pptDst, ref SIZE psize, IntPtr hdcSrc, ref POINT pptSrc, int crKey, ref BLENDFUNCTION pblend, int dwFlags);
    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("gdi32.dll")] static extern IntPtr CreateCompatibleDC(IntPtr hDC);
    [DllImport("gdi32.dll")] static extern bool DeleteDC(IntPtr hdc);
    [DllImport("gdi32.dll")] static extern IntPtr SelectObject(IntPtr hDC, IntPtr hObject);
    [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr hObject);
}
