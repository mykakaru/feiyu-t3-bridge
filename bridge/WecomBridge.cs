using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Map = System.Collections.Generic.Dictionary<string,object>;

internal static class Bridge
{
    internal static readonly string Root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),"Wecom Assistant","bridge");
    internal static readonly UTF8Encoding Utf8 = new UTF8Encoding(false);
    internal static Map Parse(string text) { return new JavaScriptSerializer { MaxJsonLength=8388608 }.Deserialize<Map>(text); }
    internal static string Json(object obj) { return new JavaScriptSerializer().Serialize(obj); }
    internal static Map Read(string name)
    {
        try { return Parse(File.ReadAllText(Path.Combine(Root,name),Utf8)); }
        catch (IOException) { return new Map(); }
        catch (ArgumentException) { return new Map(); }
        catch (InvalidOperationException) { return new Map(); }
    }
    internal static Map ReadAbsolute(string path)
    {
        try { return Parse(File.ReadAllText(path,Utf8)); }
        catch { return new Map(); }
    }
    internal static object Get(Map m,string k) { object v; return m!=null && m.TryGetValue(k,out v) ? v : null; }
    internal static string Text(Map m,string k) { return Convert.ToString(Get(m,k)); }
    internal static bool True(Map m,string k) { return Object.Equals(Get(m,k),true); }
    internal static int Int(Map m,string k,int fallback)
    {
        object v=Get(m,k);
        if(v==null) return fallback;
        try { return Convert.ToInt32(v); } catch { return fallback; }
    }
    internal static bool Fresh(Map m,int seconds)
    {
        DateTimeOffset dt;
        if (!DateTimeOffset.TryParse(Text(m,"updated_at"),out dt)) return false;
        double age=(DateTimeOffset.UtcNow-dt).TotalSeconds;
        return age>=-1 && age<seconds;
    }
    internal static void OpenWebUrl(string url)
    {
        if(String.IsNullOrEmpty(url)) return;
        string trimmed=url.Trim();
        if(!trimmed.StartsWith("https://",StringComparison.OrdinalIgnoreCase)
            && !trimmed.StartsWith("http://",StringComparison.OrdinalIgnoreCase)) return;
        try { Process.Start(new ProcessStartInfo(trimmed){UseShellExecute=true}); } catch {}
    }
    internal static async Task<Map> Call(string action, object input)
    {
        string python=Text(Read("panel-runtime.json"),"python");
        if (!Path.IsPathRooted(python) || !File.Exists(python)) throw new IOException("找不到已配置的 Python 运行时");
        var info=new ProcessStartInfo(python,"\""+Path.Combine(Root,"panel_backend.py")+"\" "+action) {
            WorkingDirectory=Root,UseShellExecute=false,CreateNoWindow=true,
            RedirectStandardOutput=true,RedirectStandardError=true,RedirectStandardInput=true,
            StandardOutputEncoding=Utf8,StandardErrorEncoding=Utf8
        };
        info.EnvironmentVariables["PYTHONIOENCODING"]="utf-8";
        using(var process=Process.Start(info))
        {
            Task<string> output=process.StandardOutput.ReadToEndAsync();
            Task<string> error=process.StandardError.ReadToEndAsync();
            if(input!=null) {
                byte[] bytes=Utf8.GetBytes(Json(input));
                await process.StandardInput.BaseStream.WriteAsync(bytes,0,bytes.Length);
            }
            process.StandardInput.Close();
            await Task.WhenAll(output,error);
            await Task.Run((Action)process.WaitForExit);
            if(process.ExitCode!=0) {
                string detail="";
                try {
                    var errMap=Parse(output.Result);
                    detail=Text(errMap,"detail");
                } catch {}
                if(String.IsNullOrEmpty(detail)) detail="桥接服务未完成操作，请查看运行日志";
                throw new IOException(detail);
            }
            return Parse(output.Result);
        }
    }
    internal static void Note(string note)
    {
        try { File.AppendAllText(Path.Combine(Root,"tray-lifecycle.log"),DateTimeOffset.Now.ToString("o")+"  "+note+Environment.NewLine,Utf8); }
        catch(IOException) {}
        catch(UnauthorizedAccessException) {}
    }

    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdcBlt, uint nFlags);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd, out RECT lpRect);
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int Left, Top, Right, Bottom; }

    internal static void CaptureForm(Form form, string outPath)
    {
        Directory.CreateDirectory(Path.GetDirectoryName(Path.GetFullPath(outPath)));
        RECT r;
        int w=form.Width, h=form.Height;
        if(GetWindowRect(form.Handle,out r) && r.Right>r.Left && r.Bottom>r.Top) {
            w=r.Right-r.Left; h=r.Bottom-r.Top;
        }
        using(var bmp=new Bitmap(Math.Max(1,w),Math.Max(1,h),PixelFormat.Format32bppArgb))
        {
            bool ok=false;
            using(var g=Graphics.FromImage(bmp)) {
                g.Clear(Color.White);
                IntPtr hdc=g.GetHdc();
                try { ok=PrintWindow(form.Handle,hdc,2); if(!ok) ok=PrintWindow(form.Handle,hdc,0); }
                finally { g.ReleaseHdc(hdc); }
            }
            if(!ok) form.DrawToBitmap(bmp,new Rectangle(0,0,form.Width,form.Height));
            bmp.Save(outPath,ImageFormat.Png);
        }
    }

    static string ArgValue(string[] args, string flag)
    {
        int i=Array.IndexOf(args,flag);
        return (i>=0 && i+1<args.Length) ? args[i+1] : "";
    }

    static int RunPreview(string[] args)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        string updateJson=ArgValue(args,"--preview-update");
        string capturePath=ArgValue(args,"--capture");
        bool showSettings=Array.IndexOf(args,"--preview-settings")>=0;

        if(showSettings) {
            var win=new BridgeWindow(null,true);
            win.ShowInTaskbar=true;
            win.SelectTab(3);
            Map overrideUpdate=!String.IsNullOrEmpty(updateJson) ? ReadAbsolute(updateJson) : null;
            win.Shown+=async(s,e)=>{
                await win.RefreshDataAsync();
                if(overrideUpdate!=null && overrideUpdate.Count>0) win.SyncUpdate(overrideUpdate);
                if(!String.IsNullOrEmpty(capturePath)) {
                    await Task.Delay(350);
                    win.Refresh();
                    CaptureForm(win,capturePath);
                    win.Close();
                }
            };
            Application.Run(win);
            return 0;
        }
        if(!String.IsNullOrEmpty(updateJson)) {
            var info=ReadAbsolute(updateJson);
            var dlg=new UpdateDialog(null,info,true);
            if(!String.IsNullOrEmpty(capturePath)) {
                dlg.Shown+=async(s,e)=>{
                    await Task.Delay(350);
                    dlg.Refresh();
                    CaptureForm(dlg,capturePath);
                    dlg.Close();
                };
            }
            Application.Run(dlg);
            return 0;
        }
        return 0;
    }

    [STAThread] internal static int Main(string[] args)
    {
        if(Array.IndexOf(args,"--preview-update")>=0 || Array.IndexOf(args,"--preview-settings")>=0) {
            return RunPreview(args);
        }
        bool first;
        using(var mutex=new Mutex(true,@"Local\XiaoaiWecomNativePanel",out first))
        using(var recheck=new EventWaitHandle(false,EventResetMode.AutoReset,@"Local\XiaoaiWecomTrayRecheck"))
        {
            if(!first) { if(Array.IndexOf(args,"--login")<0) recheck.Set(); return 0; }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
            Application.ThreadException+=(s,e)=>Note("界面异常 "+e.Exception.GetType().Name);
            SynchronizationContext.SetSynchronizationContext(new WindowsFormsSynchronizationContext());
            try { using(var app=new TrayHost(recheck, Array.IndexOf(args,"--restore-panel") >= 0)) Application.Run(app); }
            catch(Exception e) { Note("启动失败 "+e.GetType().Name); return 1; }
            finally { mutex.ReleaseMutex(); }
        }
        return 0;
    }
}

internal static class FishArt
{
    [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr handle);

    internal static Bitmap RenderEmblem(int size, Color bodyColor, Color dotColor)
    {
        var bmp=new Bitmap(size,size,PixelFormat.Format32bppArgb);
        using(var g=Graphics.FromImage(bmp))
        using(var fill=new SolidBrush(bodyColor))
        using(var status=new SolidBrush(dotColor))
        {
            g.SmoothingMode=SmoothingMode.AntiAlias;
            g.Clear(Color.Transparent);
            float s=size/32f;
            g.FillEllipse(fill,2*s,6*s,23*s,18*s);
            g.FillPolygon(fill,new[]{new PointF(21*s,15*s),new PointF(30*s,7*s),new PointF(30*s,23*s)});
            g.FillEllipse(Brushes.White,7*s,11*s,4*s,4*s);
            g.FillEllipse(Brushes.White,18*s,18*s,14*s,14*s);
            g.FillEllipse(status,20*s,20*s,10*s,10*s);
        }
        return bmp;
    }

    internal static Icon CreateIcon(Color accent)
    {
        using(var bmp=RenderEmblem(32,Color.FromArgb(29,54,78),accent))
        {
            IntPtr handle=bmp.GetHicon();
            try { using(var original=Icon.FromHandle(handle)) return (Icon)original.Clone(); }
            finally { DestroyIcon(handle); }
        }
    }
}

internal sealed class TrayHost : ApplicationContext
{
    readonly NotifyIcon tray=new NotifyIcon();
    readonly ContextMenuStrip menu=new ContextMenuStrip();
    readonly System.Windows.Forms.Timer timer=new System.Windows.Forms.Timer();
    readonly EventWaitHandle recheck;
    readonly EventWaitHandle desktopDeliverySignal=new EventWaitHandle(false,EventResetMode.AutoReset,@"Local\XiaoaiWecomDesktopDelivery");
    RegisteredWaitHandle desktopDeliveryWait;
    bool desktopDeliveryBusy;
    async void CheckDesktopDelivery()
    {
        if(desktopDeliveryBusy) return;
        desktopDeliveryBusy=true;
        try {
            string queue=Path.Combine(Bridge.Root,"desktop-delivery-queue");
            if(!Directory.Exists(queue) || (File.GetAttributes(queue)&FileAttributes.ReparsePoint)!=0) return;
            string request=Directory.EnumerateFiles(queue,"*.request.json")
                .FirstOrDefault(p=>Regex.IsMatch(Path.GetFileName(p),@"\A[a-f0-9]{32}\.request\.json\z")
                    && (File.GetAttributes(p)&FileAttributes.ReparsePoint)==0
                    && !File.Exists(p.Replace(".request.json",".working.json"))
                    && !File.Exists(p.Replace(".request.json",".result.json")));
            if(request==null) return;
            string python=Bridge.Text(Bridge.Read("panel-runtime.json"),"python");
            if(!Path.IsPathRooted(python) || !File.Exists(python)) throw new IOException("Python runtime unavailable");
            string script=Path.Combine(Bridge.Root,"desktop_video_delivery.py");
            var info=new ProcessStartInfo(python,"\""+script+"\" execute --request \""+request+"\"") {
                WorkingDirectory=Bridge.Root,UseShellExecute=false,CreateNoWindow=true
            };
            using(var process=Process.Start(info)) {
                await Task.Run((Action)process.WaitForExit);
            }
        } catch(Exception e) { Bridge.Note("桌面视频预检 "+e.GetType().Name); }
        finally { desktopDeliveryBusy=false; }
    }
    readonly Icon[] icons={FishArt.CreateIcon(Color.FromArgb(111,123,138)),FishArt.CreateIcon(Color.FromArgb(213,141,29)),FishArt.CreateIcon(Color.FromArgb(34,161,130))};
    BridgeWindow panel;
    UpdateDialog updateDialog;
    internal bool Starting { get; private set; }
    internal string Health { get; private set; }
    internal string Operation { get; private set; }
    internal bool PanelVisible { get { return panel!=null && !panel.IsDisposed && panel.Visible; } }
    string previous="";
    DateTime nextRefresh=DateTime.MinValue, auditRefresh=DateTime.MinValue;
    DateTime nextUpdatePoll=DateTime.UtcNow.AddSeconds(20);
    bool updateChecking;
    DateTime? unhealthySince=null;
    DateTime nextAutoRecover=DateTime.MinValue;
    int autoRecoverAttempts=0;
    string lastDataVersion="";
    string DataVersion()
    {
        return String.Join("|", new[]{"business.sqlite3-wal","business.sqlite3","local-tasks.sqlite3-wal","local-tasks.sqlite3","queue","t3-bridge-config.json","update-state.json","version.json"}.Select(name=>File.GetLastWriteTimeUtc(Path.Combine(Bridge.Root,name)).Ticks.ToString()).ToArray());
    }
    bool localHealthy, servicesHealthy;
    void Heartbeat(bool running)
    {
        bool visible=running && panel!=null && !panel.IsDisposed && panel.Visible;
        string target=Path.Combine(Bridge.Root,"tray_ui_state.json"), temp=target+".tray-new";
        try {
            File.WriteAllText(temp,Bridge.Json(new {pid=Process.GetCurrentProcess().Id,updated_at=DateTimeOffset.UtcNow.ToString("o"),
                tray_visible=running,window_visible=visible,state=running?"running":"stopped",health=previous,engine="t3"}),Bridge.Utf8);
            if(File.Exists(target))File.Replace(temp,target,null);else File.Move(temp,target);
        } catch(IOException) {} catch(UnauthorizedAccessException) {}
    }
    readonly bool restorePanel;
    static bool ConsumeRecoveryRequest()
    {
        string p=Path.Combine(Bridge.Root,"recovery.request");
        if(!File.Exists(p)) return false;
        try { File.Delete(p); } catch(IOException) {} catch(UnauthorizedAccessException) {}
        return true;
    }
    static bool ManuallyStopped()
    {
        return File.Exists(Path.Combine(Bridge.Root,"stop.request"))
            || File.Exists(Path.Combine(Bridge.Root,"bridge-daemon.stop"))
            || File.Exists(Path.Combine(Bridge.Root,"watchdog.stop"));
    }
    internal TrayHost(EventWaitHandle signal, bool showPreviousPanel)
    {
        recheck=signal;
        restorePanel=showPreviousPanel;
        Health="正在检查"; Operation="";
        tray.Icon=icons[0]; tray.Text="大肥鱼 T3 消息桥 · 正在检查";
        menu.Items.Add("打开主面板",null,(s,e)=>Reveal());
        menu.Items.Add("检查更新…",null,async(s,e)=>await CheckUpdatesAsync(true,true));
        menu.Items.Add("检查 / 恢复服务",null,async(s,e)=>await Recover());
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add("退出托盘",null,(s,e)=>ExitThread());
        tray.ContextMenuStrip=menu;
        tray.MouseClick+=(s,e)=>{ if(e.Button==MouseButtons.Left) Reveal(); };
        tray.Visible=true;
        timer.Interval=1000;
        var ui=SynchronizationContext.Current;
        desktopDeliveryWait=ThreadPool.RegisterWaitForSingleObject(desktopDeliverySignal,
            (state,timeout)=>ui.Post(_=>CheckDesktopDelivery(),null),null,Timeout.Infinite,false);
        timer.Tick+=async(s,e)=>{
            Tick();
            CheckDesktopDelivery();
            bool requested=recheck.WaitOne(0) | ConsumeRecoveryRequest();
            if(requested) {
                if(!Starting) {
                    Bridge.Note("收到外部服务恢复请求，正在独立会话中拉起缺失服务");
                    await Recover();
                }
                return;
            }
            if(!servicesHealthy && !Starting && !ManuallyStopped()) {
                var now=DateTime.UtcNow;
                if(!unhealthySince.HasValue) unhealthySince=now;
                if((now-unhealthySince.Value).TotalSeconds>=25 && now>=nextAutoRecover) {
                    autoRecoverAttempts++;
                    int delay=Math.Min(300, 30 * (1 << Math.Min(autoRecoverAttempts - 1, 4)));
                    nextAutoRecover=now.AddSeconds(delay);
                    Bridge.Note("检测到桥接服务持续异常，托盘自动执行第 "+autoRecoverAttempts+" 次自愈恢复");
                    await Recover();
                }
            }
            if(!updateChecking && DateTime.UtcNow>=nextUpdatePoll) {
                nextUpdatePoll=DateTime.UtcNow.AddHours(1);
                await CheckUpdatesAsync(false,false);
            }
        };
        timer.Start();
        Tick();
        Bridge.Note("T3 托盘已启动");
        Application.Idle+=FirstIdle;
    }
    async void FirstIdle(object sender,EventArgs e)
    {
        Application.Idle-=FirstIdle;
        if(restorePanel) Reveal();
        await Recover();
    }
    static bool Receiver(Map s) { return Bridge.Fresh(s,15) && Bridge.Text(s,"state")=="authenticated"; }
    bool Healthy() { return localHealthy; }
    void Tick()
    {
        var rx=Bridge.Read("status.json");
        var pb=Bridge.Read("private-bot-status.json");
        bool pbConfigured=File.Exists(Path.Combine(Bridge.Root,"private-bot-credentials.dpapi"));
        var daemon=Bridge.Read("bridge-daemon-status.json");
        var dispatchMap=Bridge.Read("local-dispatch-status.json");
        var guard=Bridge.Read("watchdog-state.json");
        var cfg=Bridge.Read("t3-bridge-config.json");
        bool r=Receiver(rx);
        bool pbOk=!pbConfigured || Receiver(pb);
        bool d=Bridge.Fresh(daemon,25) && Bridge.Text(daemon,"state")=="running";
        bool t3=d && Bridge.True(daemon,"t3_server_ok");
        bool dispatch=Bridge.Fresh(dispatchMap,25) && Bridge.True(cfg,"enabled");
        bool w=Bridge.Fresh(guard,35) && String.IsNullOrEmpty(Bridge.Text(guard,"stopped_at"));
        servicesHealthy=r && pbOk && d && dispatch && w;
        localHealthy=servicesHealthy && t3;
        if(servicesHealthy) {
            unhealthySince=null; autoRecoverAttempts=0; nextAutoRecover=DateTime.MinValue;
        }
        string state=localHealthy ? "收件与 T3 调度就绪" : (r || d || dispatch ? "部分服务待检查" : "离线");
        string pbLabel=pbConfigured ? ("   克劳德 "+(pbOk?"在线":"待检查")) : "";
        Health="企微收件 "+(r?"在线":"待检查")+pbLabel+"   T3 服务 "+(t3?"就绪":"待启动")+"   调度引擎 "+(dispatch?"心跳正常":"待检查")+"   守护 "+(w?"运行中":"待检查");
        if(state!=previous) {
            tray.Icon=icons[localHealthy?2:state=="离线"?0:1];
            tray.Text="大肥鱼 T3 消息桥 · "+state;
            Bridge.Note(state+"  "+Health); previous=state;
        }
        if(panel!=null && !panel.IsDisposed && panel.Visible) {
            panel.SetStatus();
            if(DateTime.UtcNow>=nextRefresh) {
                var now=DateTime.UtcNow; nextRefresh=now.AddSeconds(2);
                string version=DataVersion();
                if(version!=lastDataVersion || now>=auditRefresh) {
                    lastDataVersion=version; auditRefresh=now.AddSeconds(60); panel.RefreshData();
                }
            }
        }
        Heartbeat(true);
    }
    internal async Task<Map> CheckUpdatesAsync(bool force, bool notifyIfLatest)
    {
        if(updateChecking) return null;
        updateChecking=true;
        try {
            var info=await Bridge.Call("update_check", new {force=force});
            if(panel!=null && !panel.IsDisposed) panel.SyncUpdate(info);
            if(Bridge.True(info,"should_prompt")) {
                ShowUpdateDialog(info);
            } else if(notifyIfLatest) {
                string err=Bridge.Text(info,"last_check_error");
                if(!Bridge.True(info,"last_check_ok") && !String.IsNullOrEmpty(err)) {
                    MessageBox.Show("检查更新失败：\r\n"+err,"大肥鱼 T3 消息桥 · 检查更新",MessageBoxButtons.OK,MessageBoxIcon.Warning);
                } else {
                    MessageBox.Show("当前已是最新版本 v"+Bridge.Text(info,"current_version")+"！","大肥鱼 T3 消息桥 · 检查更新",MessageBoxButtons.OK,MessageBoxIcon.Information);
                }
            }
            return info;
        } catch(Exception e) {
            Bridge.Note("检查更新异常 "+e.Message);
            if(notifyIfLatest) MessageBox.Show("检查更新失败：\r\n"+e.Message,"大肥鱼 T3 消息桥 · 检查更新",MessageBoxButtons.OK,MessageBoxIcon.Warning);
            return null;
        } finally {
            updateChecking=false;
        }
    }
    internal void ShowUpdateDialog(Map info)
    {
        if(info==null) return;
        if(updateDialog!=null && !updateDialog.IsDisposed) {
            updateDialog.BindInfo(info);
            if(!updateDialog.Visible) updateDialog.Show();
            updateDialog.WindowState=FormWindowState.Normal;
            updateDialog.Activate();
            return;
        }
        updateDialog=new UpdateDialog(this,info,false);
        updateDialog.FormClosed+=(s,e)=>{
            updateDialog=null;
            if(panel!=null && !panel.IsDisposed) panel.RefreshData();
        };
        updateDialog.Show();
        updateDialog.Activate();
    }
    internal void RefreshPanelNow()
    {
        if(panel!=null && !panel.IsDisposed) panel.RefreshData();
    }
    internal void ExitForUpdate()
    {
        Bridge.Note("收到热更新重启指令，退出旧托盘进程等待平滑替换");
        ExitThread();
    }
    internal async Task Recover()
    {
        if(Starting) return;
        Starting=true; Operation="正在检查服务…";
        if(panel!=null && !panel.IsDisposed) panel.SetStatus();
        try {
            var data=await Bridge.Call("start",null);
            foreach(Map result in (IEnumerable)Bridge.Get(data,"results"))
                if(Convert.ToInt32(Bridge.Get(result,"exit"))!=0) throw new IOException("服务恢复未完成");
            Operation="服务检查完成";
        } catch(Exception e) { Operation=e.Message; }
        finally { Starting=false; Bridge.Note(Operation); Tick(); }
    }
    void Reveal()
    {
        if(panel==null || panel.IsDisposed) panel=new BridgeWindow(this,false);
        panel.Show(); panel.WindowState=FormWindowState.Normal; panel.Activate(); Heartbeat(true);
        panel.SetStatus(); panel.RefreshData(); nextRefresh=DateTime.UtcNow.AddSeconds(2);
    }
    protected override void Dispose(bool disposing)
    {
        if(disposing) {
            Application.Idle-=FirstIdle; timer.Dispose(); tray.Visible=false; tray.Dispose(); menu.Dispose();
            if(desktopDeliveryWait!=null) desktopDeliveryWait.Unregister(null);
            desktopDeliverySignal.Dispose();
            if(updateDialog!=null && !updateDialog.IsDisposed) updateDialog.Dispose();
            if(panel!=null && !panel.IsDisposed) panel.Dispose();
            foreach(var icon in icons) icon.Dispose();
            Heartbeat(false); Bridge.Note("T3 托盘已退出");
        }
        base.Dispose(disposing);
    }
}

internal sealed class UpdateDialog : Form
{
    readonly TrayHost host;
    readonly bool previewMode;
    Map currentInfo=new Map();
    readonly Label titleLbl=new Label(), subtitleLbl=new Label();
    readonly Label curVerLbl=new Label(), newVerLbl=new Label(), newBadge=new Label();
    readonly Label dateLbl=new Label(), sourceLbl=new Label();
    readonly LinkLabel releaseLink=new LinkLabel();
    readonly TextBox notesBox=new TextBox();
    readonly Label progressLbl=new Label();
    readonly ProgressBar progressBar=new ProgressBar();
    readonly CheckBox disableAutoBox=new CheckBox();
    readonly Button skipBtn=new Button(), remindBtn=new Button(), updateBtn=new Button();
    readonly PictureBox emblemBox=new PictureBox();
    bool busy;

    static string FormatReleaseNotes(string raw)
    {
        if(String.IsNullOrWhiteSpace(raw)) return "暂无更新公告，可点击右上角“在浏览器中查看 Release”了解详细变更。";
        string text=raw.Replace("\r\n","\n").Replace("\r","\n");
        var lines=text.Split('\n');
        var sb=new StringBuilder();
        foreach(var rawLine in lines) {
            string line=rawLine.TrimEnd();
            string trimmed=line.TrimStart();
            if(trimmed.StartsWith("### ")) line="▸ "+trimmed.Substring(4).Trim();
            else if(trimmed.StartsWith("## ")) line="【"+trimmed.Substring(3).Trim()+"】";
            else if(trimmed.StartsWith("# ")) line="【"+trimmed.Substring(2).Trim()+"】";
            else if(trimmed.StartsWith("- ") || trimmed.StartsWith("* ")) line="• "+trimmed.Substring(2);
            line=Regex.Replace(line,@"\*\*(.+?)\*\*","$1");
            line=line.Replace("`","");
            sb.AppendLine(line);
        }
        return sb.ToString().TrimEnd();
    }

    static string FormatDate(string raw)
    {
        if(String.IsNullOrWhiteSpace(raw)) return "近期发布";
        DateTimeOffset dt;
        if(DateTimeOffset.TryParse(raw,out dt)) return dt.ToLocalTime().ToString("yyyy-MM-dd HH:mm");
        return raw.Trim();
    }

    static Panel BorderedPanel(int x,int y,int w,int h,Color bg,Color border)
    {
        var p=new Panel{Location=new Point(x,y),Size=new Size(w,h),BackColor=bg};
        p.Paint+=(s,e)=>{
            using(var pen=new Pen(border,1)) e.Graphics.DrawRectangle(pen,0,0,p.Width-1,p.Height-1);
        };
        return p;
    }

    internal UpdateDialog(TrayHost owner, Map info, bool preview)
    {
        host=owner; previewMode=preview;
        Text="大肥鱼 T3 消息桥 · 软件更新";
        Font=new Font("Microsoft YaHei UI",9.5F);
        AutoScaleMode=AutoScaleMode.Dpi;
        ClientSize=new Size(600,526);
        FormBorderStyle=FormBorderStyle.FixedDialog;
        MaximizeBox=false; MinimizeBox=false;
        StartPosition=FormStartPosition.CenterScreen;
        BackColor=Color.White;
        Icon=FishArt.CreateIcon(Color.FromArgb(34,161,130));

        // 1. Honeycam-inspired top header banner
        var header=new Panel{Location=new Point(0,0),Size=new Size(600,82),BackColor=Color.FromArgb(24,53,76)};
        var accentLine=new Panel{Location=new Point(0,79),Size=new Size(600,3),BackColor=Color.FromArgb(34,161,130)};
        header.Controls.Add(accentLine);
        emblemBox.SetBounds(22,18,44,44);
        emblemBox.SizeMode=PictureBoxSizeMode.StretchImage;
        emblemBox.BackColor=Color.Transparent;
        emblemBox.Image=FishArt.RenderEmblem(64,Color.FromArgb(46,94,132),Color.FromArgb(34,161,130));
        header.Controls.Add(emblemBox);

        titleLbl.SetBounds(78,15,498,28);
        titleLbl.Font=new Font("Microsoft YaHei UI",13F,FontStyle.Bold);
        titleLbl.ForeColor=Color.White;
        titleLbl.Text="发现大肥鱼 T3 消息桥新版本！";
        header.Controls.Add(titleLbl);

        subtitleLbl.SetBounds(78,46,498,22);
        subtitleLbl.Font=new Font("Microsoft YaHei UI",9F);
        subtitleLbl.ForeColor=Color.FromArgb(203,213,225);
        subtitleLbl.Text="有新的版本可供更新，建议升级以获取最新功能与稳定性修复";
        header.Controls.Add(subtitleLbl);
        Controls.Add(header);

        // 2. Version comparison card
        var card=BorderedPanel(22,96,556,96,Color.FromArgb(245,249,251),Color.FromArgb(215,227,234));
        var lblCurCaption=new Label{Text="当前版本：",Location=new Point(16,12),Size=new Size(74,24),TextAlign=ContentAlignment.MiddleLeft,ForeColor=Color.FromArgb(100,116,139)};
        curVerLbl.SetBounds(90,12,96,24); curVerLbl.TextAlign=ContentAlignment.MiddleLeft; curVerLbl.Font=new Font("Microsoft YaHei UI",9.5F,FontStyle.Bold); curVerLbl.ForeColor=Color.FromArgb(51,65,85);
        var arrowLbl=new Label{Text="→",Location=new Point(188,12),Size=new Size(28,24),Font=new Font("Microsoft YaHei UI",11F,FontStyle.Bold),ForeColor=Color.FromArgb(148,163,184),TextAlign=ContentAlignment.MiddleCenter};
        var lblNewCaption=new Label{Text="最新版本：",Location=new Point(220,12),Size=new Size(74,24),TextAlign=ContentAlignment.MiddleLeft,ForeColor=Color.FromArgb(100,116,139)};
        newVerLbl.SetBounds(294,11,96,25); newVerLbl.TextAlign=ContentAlignment.MiddleLeft; newVerLbl.Font=new Font("Microsoft YaHei UI",10.5F,FontStyle.Bold); newVerLbl.ForeColor=Color.FromArgb(15,118,110);
        newBadge.SetBounds(394,13,52,21); newBadge.Text="NEW"; newBadge.Font=new Font("Microsoft YaHei UI",8F,FontStyle.Bold);
        newBadge.ForeColor=Color.FromArgb(15,118,110); newBadge.BackColor=Color.FromArgb(224,244,239); newBadge.TextAlign=ContentAlignment.MiddleCenter;

        var lblDateCaption=new Label{Text="发布时间：",Location=new Point(16,41),Size=new Size(74,22),TextAlign=ContentAlignment.MiddleLeft,ForeColor=Color.FromArgb(100,116,139)};
        dateLbl.SetBounds(90,41,126,22); dateLbl.TextAlign=ContentAlignment.MiddleLeft; dateLbl.ForeColor=Color.FromArgb(51,65,85);
        var lblSrcCaption=new Label{Text="更新源：",Location=new Point(220,41),Size=new Size(68,22),TextAlign=ContentAlignment.MiddleLeft,ForeColor=Color.FromArgb(100,116,139)};
        sourceLbl.SetBounds(288,41,258,22); sourceLbl.TextAlign=ContentAlignment.MiddleLeft; sourceLbl.AutoEllipsis=true; sourceLbl.ForeColor=Color.FromArgb(51,65,85);

        var safeNote=new Label{
            Text="✓ 安全热更新：自动备份旧源码，严格保留本机配置、DPAPI 凭据、数据库与队列",
            Location=new Point(16,69),Size=new Size(528,20),TextAlign=ContentAlignment.MiddleLeft,Font=new Font("Microsoft YaHei UI",8.6F),
            ForeColor=Color.FromArgb(15,118,110)
        };
        card.Controls.AddRange(new Control[]{lblCurCaption,curVerLbl,arrowLbl,lblNewCaption,newVerLbl,newBadge,lblDateCaption,dateLbl,lblSrcCaption,sourceLbl,safeNote});
        Controls.Add(card);

        // 3. Release notes area
        var notesTitle=new Label{Text="更新公告",Location=new Point(22,204),Size=new Size(140,24),Font=new Font("Microsoft YaHei UI",9.5F,FontStyle.Bold),ForeColor=Color.FromArgb(15,23,42)};
        Controls.Add(notesTitle);

        releaseLink.Text="在浏览器中查看 Release ↗";
        releaseLink.SetBounds(398,205,180,22);
        releaseLink.TextAlign=ContentAlignment.MiddleRight;
        releaseLink.LinkColor=Color.FromArgb(15,118,110);
        releaseLink.ActiveLinkColor=Color.FromArgb(17,94,89);
        releaseLink.LinkBehavior=LinkBehavior.HoverUnderline;
        releaseLink.LinkClicked+=(s,e)=>Bridge.OpenWebUrl(Bridge.Text(currentInfo,"latest_html_url"));
        Controls.Add(releaseLink);

        var notesHost=BorderedPanel(22,230,556,186,Color.FromArgb(250,252,253),Color.FromArgb(215,227,234));
        notesHost.Padding=new Padding(12,10,8,10);
        notesBox.Dock=DockStyle.Fill;
        notesBox.Multiline=true; notesBox.ReadOnly=true;
        notesBox.ScrollBars=ScrollBars.Vertical; notesBox.WordWrap=true;
        notesBox.BorderStyle=BorderStyle.None;
        notesBox.BackColor=Color.FromArgb(250,252,253);
        notesBox.ForeColor=Color.FromArgb(30,41,59);
        notesBox.Font=new Font("Microsoft YaHei UI",9.2F);
        notesHost.Controls.Add(notesBox);
        Controls.Add(notesHost);

        // 4. Status / progress strip
        progressLbl.SetBounds(22,424,386,24);
        progressLbl.Font=new Font("Microsoft YaHei UI",8.8F);
        progressLbl.ForeColor=Color.FromArgb(71,85,105);
        progressLbl.TextAlign=ContentAlignment.MiddleLeft;
        Controls.Add(progressLbl);

        progressBar.SetBounds(416,428,162,15);
        progressBar.Style=ProgressBarStyle.Marquee;
        progressBar.MarqueeAnimationSpeed=28;
        progressBar.Visible=false;
        Controls.Add(progressBar);

        // 5. Honeycam-style bottom action bar
        var footer=new Panel{Location=new Point(0,456),Size=new Size(600,70),BackColor=Color.FromArgb(248,250,252)};
        footer.Paint+=(s,e)=>{
            using(var pen=new Pen(Color.FromArgb(226,232,240),1)) e.Graphics.DrawLine(pen,0,0,footer.Width,0);
        };

        disableAutoBox.Text="不再自动检查更新";
        disableAutoBox.SetBounds(22,23,164,24);
        disableAutoBox.ForeColor=Color.FromArgb(71,85,105);
        disableAutoBox.Font=new Font("Microsoft YaHei UI",9F);
        footer.Controls.Add(disableAutoBox);

        StyleSecondary(skipBtn,"跳过此版本",226,17,102,36);
        StyleSecondary(remindBtn,"稍后提醒",338,17,102,36);
        StylePrimary(updateBtn,"立即更新",450,17,128,36);
        footer.Controls.AddRange(new Control[]{skipBtn,remindBtn,updateBtn});
        Controls.Add(footer);

        AcceptButton=updateBtn;
        CancelButton=remindBtn;

        skipBtn.Click+=async(s,e)=>await HandleSkipAsync();
        remindBtn.Click+=async(s,e)=>await HandleRemindAsync();
        updateBtn.Click+=async(s,e)=>await HandleApplyAsync();

        BindInfo(info);
    }

    static void StyleSecondary(Button btn,string text,int x,int y,int w,int h)
    {
        btn.Text=text; btn.SetBounds(x,y,w,h);
        btn.FlatStyle=FlatStyle.Flat;
        btn.FlatAppearance.BorderColor=Color.FromArgb(203,213,225);
        btn.FlatAppearance.BorderSize=1;
        btn.FlatAppearance.MouseOverBackColor=Color.FromArgb(241,245,249);
        btn.BackColor=Color.White;
        btn.ForeColor=Color.FromArgb(51,65,85);
        btn.Cursor=Cursors.Hand;
    }
    static void StylePrimary(Button btn,string text,int x,int y,int w,int h)
    {
        btn.Text=text; btn.SetBounds(x,y,w,h);
        btn.FlatStyle=FlatStyle.Flat;
        btn.FlatAppearance.BorderSize=0;
        btn.FlatAppearance.MouseOverBackColor=Color.FromArgb(17,94,89);
        btn.BackColor=Color.FromArgb(21,122,110);
        btn.ForeColor=Color.White;
        btn.Font=new Font("Microsoft YaHei UI",9.5F,FontStyle.Bold);
        btn.Cursor=Cursors.Hand;
    }

    internal void BindInfo(Map info)
    {
        currentInfo=info ?? new Map();
        string cur=Bridge.Text(currentInfo,"current_version");
        string latest=Bridge.Text(currentInfo,"latest_version");
        if(String.IsNullOrEmpty(cur)) cur="0.0.0";
        if(String.IsNullOrEmpty(latest)) latest=cur;
        bool hasNew=Bridge.True(currentInfo,"update_available");
        string repo=Bridge.Text(currentInfo,"repo");
        if(String.IsNullOrEmpty(repo)) repo="mykakaru/feiyu-t3-bridge";

        titleLbl.Text=hasNew ? "发现大肥鱼 T3 消息桥新版本！" : "大肥鱼 T3 消息桥 · 版本更新说明";
        subtitleLbl.Text=hasNew ? "有新的版本可供更新，建议升级以获得最新功能与稳定性修复" : "当前已是最新版本，以下是当前版本的更新公告";
        curVerLbl.Text="v"+cur;
        newVerLbl.Text="v"+latest;
        newBadge.Visible=hasNew;
        dateLbl.Text=FormatDate(Bridge.Text(currentInfo,"latest_published_at"));
        sourceLbl.Text="GitHub · "+repo;
        notesBox.Text=FormatReleaseNotes(Bridge.Text(currentInfo,"latest_notes"));
        notesBox.SelectionStart=0; notesBox.SelectionLength=0;

        int days=Bridge.Int(currentInfo,"interval_days",3);
        bool enabled=Bridge.True(currentInfo,"enabled") && days>0;
        disableAutoBox.Checked=!enabled;
        string freqText=enabled ? ("当前已开启每 "+days+" 天自动检查更新，可在设置页调整") : "当前已关闭自动检查更新，可在设置页重新开启";
        progressLbl.Text=freqText;
        updateBtn.Enabled=hasNew;
        skipBtn.Enabled=hasNew;
        remindBtn.Text=hasNew ? "稍后提醒" : "关闭";
    }

    async Task PersistAutoCheckToggleIfNeeded()
    {
        if(previewMode) return;
        bool wasEnabled=Bridge.True(currentInfo,"enabled") && Bridge.Int(currentInfo,"interval_days",3)>0;
        bool wantDisabled=disableAutoBox.Checked;
        if(wantDisabled && wasEnabled) {
            await Bridge.Call("update_save_settings",new {interval_days=0, enabled=false});
        } else if(!wantDisabled && !wasEnabled) {
            await Bridge.Call("update_save_settings",new {interval_days=3, enabled=true});
        }
    }

    void SetBusy(bool state, string message)
    {
        busy=state;
        skipBtn.Enabled=!state && Bridge.True(currentInfo,"update_available");
        remindBtn.Enabled=!state;
        updateBtn.Enabled=!state && Bridge.True(currentInfo,"update_available");
        disableAutoBox.Enabled=!state;
        progressBar.Visible=state;
        if(!String.IsNullOrEmpty(message)) progressLbl.Text=message;
    }

    async Task HandleSkipAsync()
    {
        if(busy || previewMode) { Close(); return; }
        SetBusy(true,"正在记录跳过此版本…");
        try {
            await PersistAutoCheckToggleIfNeeded();
            await Bridge.Call("update_skip",new {version=Bridge.Text(currentInfo,"latest_version")});
            if(host!=null) host.RefreshPanelNow();
            Close();
        } catch(Exception ex) {
            SetBusy(false,"操作失败："+ex.Message);
        }
    }

    async Task HandleRemindAsync()
    {
        if(busy || previewMode) { Close(); return; }
        SetBusy(true,"正在保存提醒设置…");
        try {
            await PersistAutoCheckToggleIfNeeded();
            if(Bridge.True(currentInfo,"update_available"))
                await Bridge.Call("update_remind",new {hours=24});
            if(host!=null) host.RefreshPanelNow();
            Close();
        } catch(Exception ex) {
            SetBusy(false,"操作失败："+ex.Message);
        }
    }

    async Task HandleApplyAsync()
    {
        if(busy || previewMode) return;
        SetBusy(true,"正在从 GitHub 下载更新包、备份源码并执行安全热更新…");
        try {
            await PersistAutoCheckToggleIfNeeded();
            var res=await Bridge.Call("update_apply",new {
                zipball_url=Bridge.Text(currentInfo,"latest_zipball_url"),
                target_version=Bridge.Text(currentInfo,"latest_version"),
                restart_services=true,
                tray_pid=Process.GetCurrentProcess().Id,
                restore_panel=host!=null && host.PanelVisible
            });
            string msg=Bridge.Text(res,"message");
            bool restartTray=Bridge.True(res,"tray_restart_required");
            if(restartTray) {
                progressLbl.Text="更新包已就绪，正在平滑重启大肥鱼托盘…";
                await Task.Delay(900);
                Close();
                if(host!=null) host.ExitForUpdate();
                return;
            }
            SetBusy(false,"更新完成！");
            MessageBox.Show(String.IsNullOrEmpty(msg) ? "更新已完成！" : msg,"大肥鱼 T3 消息桥 · 更新完成",MessageBoxButtons.OK,MessageBoxIcon.Information);
            if(host!=null) host.RefreshPanelNow();
            Close();
        } catch(Exception ex) {
            SetBusy(false,"更新失败："+ex.Message);
            MessageBox.Show("本地热更新未能完成：\r\n"+ex.Message+"\r\n\r\n你的本地配置、凭据与数据库均未受影响，也可点击右上角打开 GitHub Release 手动更新。","大肥鱼 T3 消息桥 · 更新失败",MessageBoxButtons.OK,MessageBoxIcon.Warning);
        }
    }
}

internal sealed class BridgeWindow : Form
{
    readonly TrayHost host;
    readonly bool previewMode;
    readonly TabControl tabs=new TabControl();
    readonly Label status=new Label(), feedback=new Label(), modelNote=new Label(), conclusionNote=new Label();
    readonly ListView history=List("时间","事件","反馈","消息 / 任务");
    readonly ListView jobs=List("创建时间","状态","路由 / 模型","T3 线程 ID");
    readonly ListView cases=CaseList();
    readonly ListView notesList=NoteList("编号","标题","群会话尾号","更新时间");
    readonly ListView followupsList=NoteList("编号","状态","同事追问内容","群会话尾号");
    readonly TextBox detail=new TextBox{Dock=DockStyle.Fill,Multiline=true,ReadOnly=true,ScrollBars=ScrollBars.Both,WordWrap=true,BorderStyle=BorderStyle.None};
    string selectedCase="", selectedLink="", selectedWorkspace="";
    int detailVersion;
    readonly ComboBox entryModel=ModelPicker(), escModel=ModelPicker();
    readonly ComboBox entryEffort=Effort(), escEffort=Effort();
    readonly ComboBox clarMode=ModelPicker();

    // Update settings controls inside Tab 4
    readonly Label updVersionLbl=new Label(), updRepoLbl=new Label(), updStatusLbl=new Label();
    readonly ComboBox updIntervalCombo=new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList};
    readonly Button updCheckBtn=new Button(), updNotesBtn=new Button(), updResetSkipBtn=new Button();
    readonly LinkLabel updReleaseLink=new LinkLabel();
    Map latestUpdateInfo=new Map();
    bool bindingUpdate;

    bool busy, loaded, bindingModels;
    string catalogKey="", savedEntry="", savedEsc="", savedClar="";

    sealed class Option
    {
        internal string Provider, Id, Label, Default;
        internal string[] Efforts;
        public override string ToString(){ return Label + " [" + Provider + "]"; }
    }
    sealed class IntervalItem
    {
        internal int Days;
        internal string Label;
        public override string ToString(){ return Label; }
    }
    static ComboBox ModelPicker(){ return new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList,MaxDropDownItems=14,IntegralHeight=false,DropDownHeight=300}; }
    static Option SelectedOption(ComboBox combo){ return combo.SelectedItem as Option; }
    static string SelectedEffort(ComboBox combo){ return Convert.ToString(combo.SelectedItem); }
    static string[] Supported={"low","medium","high","xhigh","max","ultra"};

    void BindEfforts(ComboBox picker, ComboBox effort, string preferred)
    {
        var model=SelectedOption(picker);
        var levels=model==null ? new string[0] : model.Efforts;
        effort.BeginUpdate();
        try {
            effort.Items.Clear(); effort.Items.AddRange(levels); effort.Enabled=levels.Length>0;
            if(levels.Length>0) effort.SelectedItem=levels.Contains(preferred) ? preferred : levels.Contains(model.Default) ? model.Default : levels[0];
        } finally { effort.EndUpdate(); }
    }
    void BindModels(ComboBox picker, List<Option> options, string provider, string modelId)
    {
        picker.BeginUpdate();
        try {
            picker.Items.Clear();
            picker.Items.AddRange(options.ToArray());
            var saved=options.FirstOrDefault(o=>o.Id==modelId && (String.IsNullOrEmpty(provider) || o.Provider==provider));
            if(saved!=null) picker.SelectedItem=saved;
            else if(options.Count>0) picker.SelectedIndex=0;
        } finally { picker.EndUpdate(); }
    }
    static string PrefKey(string p, string m, string e){ return p+"|"+m+"|"+e; }
    void SyncModels(Map prefs, object catalog)
    {
        if(entryModel.DroppedDown || escModel.DroppedDown || entryEffort.DroppedDown || escEffort.DroppedDown || clarMode.DroppedDown) return;
        var rows=catalog as IEnumerable;
        if(rows==null) return;
        var options=new List<Option>();
        foreach(var row in rows.OfType<Map>()) {
            var raw=Bridge.Get(row,"efforts") as IEnumerable;
            if(raw==null) continue;
            var levels=raw.OfType<string>().Where(x=>Supported.Contains(x)).Distinct().ToArray();
            if(levels.Length>0) options.Add(new Option{
                Provider=Bridge.Text(row,"provider"), Id=Bridge.Text(row,"id"),
                Label=Bridge.Text(row,"label"), Default=Bridge.Text(row,"default"), Efforts=levels
            });
        }
        if(options.Count==0){ modelNote.Text="T3 模型目录暂不可用。"; return; }
        string version=String.Join("\n",options.Select(o=>o.Provider+"|"+o.Id+"|"+String.Join(",",o.Efforts)));
        var em=Bridge.Get(prefs,"entry_model") as Map;
        var sm=Bridge.Get(prefs,"escalation_model") as Map;
        string ep=Bridge.Text(em,"provider"), ei=Bridge.Text(em,"model"), ee=Bridge.Text(em,"effort");
        string sp=Bridge.Text(sm,"provider"), si=Bridge.Text(sm,"model"), se=Bridge.Text(sm,"effort");
        string cm=Bridge.Text(prefs,"clarification_mode"); if(String.IsNullOrEmpty(cm)) cm="strict";
        string peKey=PrefKey(ep,ei,ee), psKey=PrefKey(sp,si,se);
        if(loaded && version==catalogKey && savedEntry==peKey && savedEsc==psKey && savedClar==cm) return;
        bindingModels=true;
        try {
            BindModels(entryModel,options,ep,ei); BindEfforts(entryModel,entryEffort,ee);
            BindModels(escModel,options,sp,si); BindEfforts(escModel,escEffort,se);
            clarMode.SelectedIndex = cm=="standard" ? 1 : 0;
        } finally { bindingModels=false; }
        catalogKey=version; savedEntry=peKey; savedEsc=psKey; savedClar=cm; loaded=true;
        Controls.Find("saveModels",true)[0].Enabled=true;
    }

    internal void SyncUpdate(Map info)
    {
        if(info==null) return;
        latestUpdateInfo=info;
        string cur=Bridge.Text(info,"current_version");
        if(String.IsNullOrEmpty(cur)) cur="0.0.0";
        string repo=Bridge.Text(info,"repo");
        if(String.IsNullOrEmpty(repo)) repo="mykakaru/feiyu-t3-bridge";
        bool avail=Bridge.True(info,"update_available");
        string skipped=Bridge.Text(info,"skipped_version");
        int days=Bridge.Int(info,"interval_days",3);
        if(!Bridge.True(info,"enabled")) days=0;

        updVersionLbl.Text="当前版本：v"+cur;
        updRepoLbl.Text="更新源：GitHub Releases ("+repo+")";
        updStatusLbl.Text=Bridge.Text(info,"status_text");
        updStatusLbl.ForeColor=avail ? Color.FromArgb(15,118,110) : Color.FromArgb(51,65,85);
        updNotesBtn.Text=avail ? "查看新版本与公告" : "查看当前版本公告";
        updResetSkipBtn.Visible=!String.IsNullOrEmpty(skipped);

        if(!updIntervalCombo.DroppedDown) {
            bindingUpdate=true;
            try {
                for(int i=0;i<updIntervalCombo.Items.Count;i++) {
                    var item=updIntervalCombo.Items[i] as IntervalItem;
                    if(item!=null && item.Days==days) { updIntervalCombo.SelectedIndex=i; break; }
                }
            } finally { bindingUpdate=false; }
        }
    }

    static ListView List(params string[] names)
    {
        var view=new ListView{Dock=DockStyle.Fill,View=View.Details,FullRowSelect=true,HideSelection=false,BorderStyle=BorderStyle.None};
        int[] widths={150,115,360,360};
        for(int i=0;i<names.Length;i++) view.Columns.Add(names[i],widths[i]);
        return view;
    }
    static ListView NoteList(params string[] names)
    {
        var view=new ListView{Dock=DockStyle.Fill,View=View.Details,FullRowSelect=true,HideSelection=false,MultiSelect=false,BorderStyle=BorderStyle.None};
        int[] widths={100,260,360,160};
        for(int i=0;i<names.Length;i++) view.Columns.Add(names[i],widths[i]);
        return view;
    }
    static ListView CaseList()
    {
        var view=new ListView{Dock=DockStyle.Fill,View=View.Details,FullRowSelect=true,HideSelection=false,MultiSelect=false,BorderStyle=BorderStyle.None};
        string[] names={"更新时间","业务事项","状态","路由 / 模型","消息 / 文件","T3 线程"};
        int[] widths={140,260,95,210,85,245};
        for(int i=0;i<names.Length;i++) view.Columns.Add(names[i],widths[i]);
        return view;
    }
    static ComboBox Effort()
    {
        var c=new ComboBox{DropDownStyle=ComboBoxStyle.DropDownList,Width=130};
        c.Items.AddRange(new object[]{"low","medium","high","xhigh","max","ultra"}); c.SelectedItem="high"; return c;
    }
    static void Place(Control parent, Control child,int x,int y,int w,int h)
    { child.SetBounds(x,y,w,h); parent.Controls.Add(child); }
    static Label Caption(string value) { return new Label{Text=value,AutoSize=false,TextAlign=ContentAlignment.MiddleLeft}; }

    internal void SelectTab(int index)
    {
        if(index>=0 && index<tabs.TabPages.Count) tabs.SelectedIndex=index;
    }

    internal BridgeWindow(TrayHost parent, bool preview)
    {
        host=parent; previewMode=preview;
        Text="大肥鱼 T3 消息桥"; Font=new Font("Microsoft YaHei UI",9.5F);
        AutoScaleMode=AutoScaleMode.Dpi; ClientSize=new Size(1120,760); MinimumSize=new Size(920,650);
        StartPosition=FormStartPosition.CenterScreen; ShowInTaskbar=false; BackColor=Color.White;
        Icon=FishArt.CreateIcon(Color.FromArgb(34,161,130));
        var title=Caption("大肥鱼 T3 消息桥"); title.Font=new Font(Font.FontFamily,20,FontStyle.Bold);
        Place(this,title,24,12,480,48); Place(this,status,27,74,1060,28);
        status.Anchor=AnchorStyles.Top|AnchorStyles.Left|AnchorStyles.Right;
        status.ForeColor=Color.FromArgb(25,88,95);
        tabs.Anchor=AnchorStyles.Top|AnchorStyles.Bottom|AnchorStyles.Left|AnchorStyles.Right;
        Place(this,tabs,24,112,1072,570);

        // Tab 1: 业务事项
        var casePage=new TabPage("业务事项");
        var split=new SplitContainer{Dock=DockStyle.Fill,Orientation=Orientation.Horizontal,SplitterWidth=7};
        var caseTop=new Panel{Dock=DockStyle.Fill};
        cases.Dock=DockStyle.Fill; caseTop.Controls.Add(cases);
        var caseBar=new FlowLayoutPanel{Dock=DockStyle.Top,Height=34,Padding=new Padding(2,2,2,2)};
        var openThreadBtn=new Button{Text="打开 T3 线程",Width=110,Height=28,Enabled=false};
        var openFolderBtn=new Button{Text="打开任务目录",Width=110,Height=28,Enabled=false};
        openThreadBtn.Click+=(s,e)=>{ if(!String.IsNullOrEmpty(selectedLink)) try { Process.Start(selectedLink); } catch {} };
        openFolderBtn.Click+=(s,e)=>{ if(!String.IsNullOrEmpty(selectedWorkspace) && Directory.Exists(selectedWorkspace)) try { Process.Start("explorer.exe",selectedWorkspace); } catch {} };
        caseBar.Controls.AddRange(new Control[]{openThreadBtn,openFolderBtn});
        split.Panel1.Controls.Add(caseTop);
        split.Panel2.Controls.Add(detail); split.Panel2.Controls.Add(caseBar);
        casePage.Controls.Add(split);
        split.Size=new Size(1060,530); split.SplitterDistance=245;
        cases.SelectedIndexChanged+=async(s,e)=>{
            if(cases.SelectedItems.Count!=1) return;
            var row=cases.SelectedItems[0].Tag as Map;
            selectedCase=Bridge.Text(row,"id");
            selectedLink=Bridge.Text(row,"t3_link");
            selectedWorkspace=Bridge.Text(row,"workspace");
            openThreadBtn.Enabled=!String.IsNullOrEmpty(selectedLink);
            openFolderBtn.Enabled=!String.IsNullOrEmpty(selectedWorkspace) && Directory.Exists(selectedWorkspace);
            await ShowCase(row);
        };

        // Tab 2 & 3
        var logPage=new TabPage("历史时间线"); logPage.Controls.Add(history);
        var tasksPage=new TabPage("T3 执行记录"); tasksPage.Controls.Add(jobs);
        jobs.DoubleClick+=(s,e)=>{
            if(jobs.SelectedItems.Count!=1) return;
            var row=jobs.SelectedItems[0].Tag as Map;
            var link=Bridge.Text(row,"t3_link");
            var ws=Bridge.Text(row,"workspace");
            if(!String.IsNullOrEmpty(link)) try { Process.Start(link); return; } catch {}
            if(!String.IsNullOrEmpty(ws) && Directory.Exists(ws)) try { Process.Start("explorer.exe",ws); } catch {}
        };

        // Tab 4: 模型与路由设置 + 版本与自动更新
        var settingsPage=new TabPage("模型与路由设置"){BackColor=Color.White};
        Place(settingsPage,Caption("默认轻量入口模型（每条新消息首先由此模型做清晰度门禁与复杂度判断）"),24,14,760,24);
        Place(settingsPage,entryModel,24,42,460,30); Place(settingsPage,entryEffort,500,41,145,30);
        Place(settingsPage,Caption("复杂任务升级主控模型（轻量模型判为复杂时转交此模型择优执行或组织多 Agent 讨论）"),24,84,780,24);
        Place(settingsPage,escModel,24,112,460,30); Place(settingsPage,escEffort,500,111,145,30);
        Place(settingsPage,Caption("模糊 / 矛盾指令追问策略"),24,154,460,24);
        clarMode.Items.AddRange(new object[]{"严格防猜想（有关键不确定性先追问，推荐）","标准模式（明显矛盾或高风险缺口先追问）"});
        Place(settingsPage,clarMode,24,182,460,30);
        entryModel.SelectedIndexChanged+=(s,e)=>{ if(!bindingModels) BindEfforts(entryModel,entryEffort,SelectedEffort(entryEffort)); };
        escModel.SelectedIndexChanged+=(s,e)=>{ if(!bindingModels) BindEfforts(escModel,escEffort,SelectedEffort(escEffort)); };
        var save=new Button{Text="保存模型设置",Enabled=false,Name="saveModels"};
        Place(settingsPage,save,24,226,135,34);
        modelNote.TextAlign=ContentAlignment.MiddleLeft; Place(settingsPage,modelNote,175,226,720,34);
        var modelHint=Caption("提示：若消息中显式指定模型（如【模型：gpt-6.2-astra max】或“用 neon”），将直接按指定模型与档位执行。");
        modelHint.ForeColor=Color.FromArgb(100,116,139);
        Place(settingsPage,modelHint,24,266,960,24);

        save.Click+=async(s,e)=>{
            save.Enabled=false;
            try {
                var eOpt=SelectedOption(entryModel); var sOpt=SelectedOption(escModel);
                if(eOpt==null || sOpt==null) throw new InvalidOperationException("请选择入口与升级模型");
                await Bridge.Call("save_t3_settings", new {
                    entry_model=new {provider=eOpt.Provider, model=eOpt.Id, effort=SelectedEffort(entryEffort)},
                    escalation_model=new {provider=sOpt.Provider, model=sOpt.Id, effort=SelectedEffort(escEffort)},
                    clarification_mode=clarMode.SelectedIndex==1 ? "standard" : "strict"
                });
                modelNote.Text="已保存，对后续新消息立即生效。";
            } catch(Exception ex){ modelNote.Text="保存失败 · "+ex.Message; }
            finally { save.Enabled=true; }
        };

        // Update Settings Card inside Tab 4
        var updCard=new Panel{
            Location=new Point(24,306),Size=new Size(1012,204),
            BackColor=Color.FromArgb(247,250,252)
        };
        updCard.Paint+=(s,e)=>{
            using(var pen=new Pen(Color.FromArgb(215,227,234),1)) e.Graphics.DrawRectangle(pen,0,0,updCard.Width-1,updCard.Height-1);
        };
        var updHeader=new Label{Text="版本与自动更新",Location=new Point(20,14),Size=new Size(138,26),TextAlign=ContentAlignment.MiddleLeft,Font=new Font("Microsoft YaHei UI",10.5F,FontStyle.Bold),ForeColor=Color.FromArgb(15,23,42)};
        updVersionLbl.SetBounds(168,14,158,26); updVersionLbl.TextAlign=ContentAlignment.MiddleLeft; updVersionLbl.Font=new Font("Microsoft YaHei UI",9.5F,FontStyle.Bold); updVersionLbl.ForeColor=Color.FromArgb(15,118,110);
        updVersionLbl.Text="当前版本：读取中…";
        updRepoLbl.SetBounds(332,14,470,26); updRepoLbl.TextAlign=ContentAlignment.MiddleLeft; updRepoLbl.ForeColor=Color.FromArgb(100,116,139);
        updRepoLbl.Text="更新源：GitHub Releases (mykakaru/feiyu-t3-bridge)";
        updReleaseLink.Text="查看 GitHub 发布页 ↗";
        updReleaseLink.SetBounds(832,14,160,26); updReleaseLink.TextAlign=ContentAlignment.MiddleRight;
        updReleaseLink.LinkColor=Color.FromArgb(15,118,110); updReleaseLink.LinkBehavior=LinkBehavior.HoverUnderline;
        updReleaseLink.LinkClicked+=(s,e)=>Bridge.OpenWebUrl(Bridge.Text(latestUpdateInfo,"latest_html_url"));

        var freqCaption=new Label{Text="自动检查周期：",Location=new Point(20,58),Size=new Size(112,28),TextAlign=ContentAlignment.MiddleLeft,ForeColor=Color.FromArgb(51,65,85)};
        updIntervalCombo.SetBounds(134,58,236,30);
        updIntervalCombo.Items.AddRange(new object[]{
            new IntervalItem{Days=3,Label="每 3 天自动检查一次（推荐）"},
            new IntervalItem{Days=1,Label="每天自动检查一次"},
            new IntervalItem{Days=7,Label="每周自动检查一次"},
            new IntervalItem{Days=0,Label="关闭自动检查（仅手动）"}
        });
        updIntervalCombo.SelectedIndex=0;
        updIntervalCombo.SelectedIndexChanged+=async(s,e)=>{
            if(bindingUpdate || previewMode) return;
            var item=updIntervalCombo.SelectedItem as IntervalItem;
            if(item==null) return;
            try {
                var res=await Bridge.Call("update_save_settings",new {interval_days=item.Days, enabled=item.Days>0});
                SyncUpdate(res);
                updStatusLbl.Text="已保存自动更新策略："+item.Label;
            } catch(Exception ex) { updStatusLbl.Text="更新周期保存失败 · "+ex.Message; }
        };

        updCheckBtn.Text="立即检查更新";
        updCheckBtn.SetBounds(388,56,134,34);
        updCheckBtn.FlatStyle=FlatStyle.Flat; updCheckBtn.FlatAppearance.BorderSize=0;
        updCheckBtn.BackColor=Color.FromArgb(21,122,110); updCheckBtn.ForeColor=Color.White;
        updCheckBtn.Font=new Font("Microsoft YaHei UI",9.2F,FontStyle.Bold); updCheckBtn.Cursor=Cursors.Hand;
        updCheckBtn.Click+=async(s,e)=>{
            if(previewMode) return;
            updCheckBtn.Enabled=false;
            updStatusLbl.Text="正在连接 GitHub 检查最新版本…";
            try {
                Map info=host!=null ? await host.CheckUpdatesAsync(true,false) : await Bridge.Call("update_check",new {force=true});
                if(info!=null) {
                    SyncUpdate(info);
                    if(!Bridge.True(info,"update_available") && Bridge.True(info,"last_check_ok"))
                        updStatusLbl.Text="检查完成：当前已是最新版本 v"+Bridge.Text(info,"current_version")+"！";
                }
            } catch(Exception ex) {
                updStatusLbl.Text="检查更新失败 · "+ex.Message;
            } finally { updCheckBtn.Enabled=true; }
        };

        updNotesBtn.Text="查看当前版本公告";
        updNotesBtn.SetBounds(534,56,144,34);
        updNotesBtn.FlatStyle=FlatStyle.Flat; updNotesBtn.FlatAppearance.BorderColor=Color.FromArgb(203,213,225); updNotesBtn.FlatAppearance.BorderSize=1;
        updNotesBtn.BackColor=Color.White; updNotesBtn.ForeColor=Color.FromArgb(51,65,85); updNotesBtn.Cursor=Cursors.Hand;
        updNotesBtn.Click+=(s,e)=>{
            if(previewMode || latestUpdateInfo==null || latestUpdateInfo.Count==0) return;
            if(host!=null) host.ShowUpdateDialog(latestUpdateInfo);
            else { using(var dlg=new UpdateDialog(null,latestUpdateInfo,false)) dlg.ShowDialog(this); }
        };

        updResetSkipBtn.Text="取消跳过此版本";
        updResetSkipBtn.SetBounds(690,56,134,34);
        updResetSkipBtn.FlatStyle=FlatStyle.Flat; updResetSkipBtn.FlatAppearance.BorderColor=Color.FromArgb(203,213,225); updResetSkipBtn.FlatAppearance.BorderSize=1;
        updResetSkipBtn.BackColor=Color.White; updResetSkipBtn.ForeColor=Color.FromArgb(71,85,105); updResetSkipBtn.Cursor=Cursors.Hand;
        updResetSkipBtn.Visible=false;
        updResetSkipBtn.Click+=async(s,e)=>{
            if(previewMode) return;
            try {
                var item=updIntervalCombo.SelectedItem as IntervalItem;
                int days=item!=null ? item.Days : 3;
                var res=await Bridge.Call("update_save_settings",new {interval_days=days, enabled=days>0, clear_skipped=true});
                SyncUpdate(res);
            } catch(Exception ex) { updStatusLbl.Text="操作失败 · "+ex.Message; }
        };

        updStatusLbl.SetBounds(20,104,974,26);
        updStatusLbl.TextAlign=ContentAlignment.MiddleLeft;
        updStatusLbl.ForeColor=Color.FromArgb(51,65,85);
        updStatusLbl.Text="正在读取更新状态…";

        var updSafeTip=new Label{
            Text="安全热更新说明：自动更新仅下载并覆盖官方 GitHub 仓库的 bridge 源码并先备份旧版本，严格保留本机 t3-bridge-config.json、identity_mapping.json、*.dpapi 凭据、*.sqlite3 数据库与运行队列；如 WecomBridge.cs 有变更，将自动重编托盘程序并平滑重启。",
            Location=new Point(20,140),Size=new Size(974,48),
            Font=new Font("Microsoft YaHei UI",8.7F),ForeColor=Color.FromArgb(100,116,139)
        };
        updCard.Controls.AddRange(new Control[]{updHeader,updVersionLbl,updRepoLbl,updReleaseLink,freqCaption,updIntervalCombo,updCheckBtn,updNotesBtn,updResetSkipBtn,updStatusLbl,updSafeTip});
        settingsPage.Controls.Add(updCard);
        settingsPage.Resize+=(s,e)=>{
            int cw=Math.Max(780, settingsPage.ClientSize.Width-48);
            updCard.Width=cw;
            updReleaseLink.Left=cw-updReleaseLink.Width-20;
            updStatusLbl.Width=cw-40;
            updSafeTip.Width=cw-40;
            updCard.Invalidate();
        };

        // Tab 5: 群结论说明
        var conclusionPage=new TabPage("群结论说明（零模型）"){BackColor=Color.White};
        var banner=Caption("合规说明：群友查询仅检索主人预先发布的本群静态结论说明卡，全程零 Gemini/OpenAI 模型调用，彻底避免个人订阅反代风险。");
        banner.ForeColor=Color.FromArgb(20,105,70);
        Place(conclusionPage,banner,16,10,1020,26);
        Place(conclusionPage,Caption("已发布的静态结论说明（群内发送「@大肥鱼 【发布说明】」登记，同事发「@大肥鱼 【说明】编号」或引用原结论领取）"),16,42,820,24);
        var notesHost=new Panel{Location=new Point(16,68),Size=new Size(1024,185),Anchor=AnchorStyles.Top|AnchorStyles.Left|AnchorStyles.Right,BorderStyle=BorderStyle.FixedSingle};
        notesHost.Controls.Add(notesList); conclusionPage.Controls.Add(notesHost);
        var delNoteBtn=new Button{Text="停用选中说明",Location=new Point(16,259),Size=new Size(120,30)};
        delNoteBtn.Click+=async(s,e)=>{
            if(notesList.SelectedItems.Count!=1) return;
            var nid=notesList.SelectedItems[0].Text;
            try { await Bridge.Call("delete_conclusion",new {note_id=nid}); conclusionNote.Text="已停用 "+nid; RefreshData(); }
            catch(Exception ex){ conclusionNote.Text="操作失败 · "+ex.Message; }
        };
        conclusionPage.Controls.Add(delNoteBtn);
        Place(conclusionPage,Caption("同事新追问登记（仅本地记录，由你本人审阅后在群里直接回答或更新说明卡）"),16,298,720,24);
        var followHost=new Panel{Location=new Point(16,324),Size=new Size(1024,165),Anchor=AnchorStyles.Top|AnchorStyles.Bottom|AnchorStyles.Left|AnchorStyles.Right,BorderStyle=BorderStyle.FixedSingle};
        followHost.Controls.Add(followupsList); conclusionPage.Controls.Add(followHost);
        var resolveBtn=new Button{Text="标记已人工处理",Location=new Point(16,496),Size=new Size(135,30),Anchor=AnchorStyles.Left|AnchorStyles.Bottom};
        resolveBtn.Click+=async(s,e)=>{
            if(followupsList.SelectedItems.Count!=1) return;
            var fid=Convert.ToString(followupsList.SelectedItems[0].Tag);
            try { await Bridge.Call("resolve_followup",new {id=fid}); conclusionNote.Text="已标记处理完成"; RefreshData(); }
            catch(Exception ex){ conclusionNote.Text="操作失败 · "+ex.Message; }
        };
        conclusionPage.Controls.Add(resolveBtn);
        Place(conclusionPage,conclusionNote,165,496,680,30);
        conclusionNote.Anchor=AnchorStyles.Left|AnchorStyles.Bottom;

        tabs.TabPages.AddRange(new[]{casePage,logPage,tasksPage,settingsPage,conclusionPage});

        var restore=new Button{Text="检查/恢复服务",Anchor=AnchorStyles.Left|AnchorStyles.Bottom};
        Place(this,restore,24,704,124,36); restore.Click+=async(s,e)=>{ if(host!=null) await host.Recover(); };
        feedback.Anchor=AnchorStyles.Left|AnchorStyles.Right|AnchorStyles.Bottom; feedback.TextAlign=ContentAlignment.MiddleLeft;
        Place(this,feedback,162,704,800,36);
        var hide=new Button{Text="收起",Anchor=AnchorStyles.Right|AnchorStyles.Bottom};
        Place(this,hide,996,704,100,36); hide.Click+=(s,e)=>{ if(previewMode) Close(); else Hide(); };
        FormClosing+=(s,e)=>{ if(!previewMode && e.CloseReason==CloseReason.UserClosing){ e.Cancel=true; Hide(); } };
        if(previewMode) status.Text="企微收件 在线   克劳德 在线   T3 服务 就绪   调度引擎 心跳正常   守护 运行中";
    }

    internal void SetStatus(){ if(host!=null){ status.Text=host.Health; if(host.Starting) feedback.Text=host.Operation; } }
    static string Local(string value)
    {
        DateTimeOffset d; return DateTimeOffset.TryParse(value,out d) ? d.ToLocalTime().ToString("MM-dd HH:mm:ss") : value;
    }
    static string UnixLocal(object value)
    {
        try { return DateTimeOffset.FromUnixTimeSeconds(Convert.ToInt64(Convert.ToDouble(value))).ToLocalTime().ToString("MM-dd HH:mm"); }
        catch { return Convert.ToString(value); }
    }
    static readonly Dictionary<string,string> terms=new Dictionary<string,string> {
        {"received","收到消息"},{"reply","回报"},{"settings_saved","设置更新"},{"services_checked","服务检查"},
        {"bridge_updated","热更新"},
        {"pending","待处理"},{"queued","已排队"},{"running","执行中"},{"uncertain","待核实"},
        {"resume_queued","等待轻槽续办"},{"heavy_queued","等待重槽"},{"heavy_resume_queued","等待重槽续办"},
        {"light","轻槽"},{"office","轻槽"},{"regular","重槽"},{"heavy","重槽"},
        {"completed","已完成"},{"blocked","受阻"},{"failed","执行失败"},{"launching","启动中"},
        {"awaiting_clarification","等待确认"},{"colleague_followup","同事待补充"},{"cancelled","已取消"},
        {"collecting","收集中"},{"expired","已过期"},{"historical","历史记录"},{"t3_completed","T3完成"},
        {"t3_escalated","升级高阶模型"},{"clarification_asked","发起追问"},{"t3_worker_started","启动T3任务"}
    };
    static string Friendly(string value)
    {
        if(String.IsNullOrEmpty(value)) return "";
        string[] parts=value.Split(new[]{" / "},StringSplitOptions.None);
        for(int i=0;i<parts.Length;i++){ string label; if(terms.TryGetValue(parts[i],out label)) parts[i]=label; }
        return String.Join(" / ",parts);
    }
    static string Values(Map row,string key)
    {
        var list=Bridge.Get(row,key) as IEnumerable;
        return list==null ? Bridge.Text(row,key) : String.Join(Environment.NewLine,list.Cast<object>().Select(Convert.ToString));
    }
    static string CaseText(Map row)
    {
        var sb=new StringBuilder();
        sb.AppendLine("事项："+Bridge.Text(row,"title"));
        sb.AppendLine("状态："+Friendly(Bridge.Text(row,"state"))+"    路由/模型："+Bridge.Text(row,"model_summary"));
        sb.AppendLine("接收："+Local(Bridge.Text(row,"at"))+"    更新："+Local(Bridge.Text(row,"updated")));
        sb.AppendLine("事项 ID："+Bridge.Text(row,"id"));
        if(!String.IsNullOrEmpty(Bridge.Text(row,"t3_thread_id"))) sb.AppendLine("T3 线程："+Bridge.Text(row,"t3_thread_id"));
        if(!String.IsNullOrEmpty(Bridge.Text(row,"t3_link"))) sb.AppendLine("T3 链接："+Bridge.Text(row,"t3_link"));
        var clars=Bridge.Get(row,"clarifications") as IEnumerable;
        if(clars!=null) {
            var list=clars.OfType<Map>().ToList();
            if(list.Count>0) {
                sb.AppendLine().AppendLine("追问记录：");
                foreach(var c in list)
                    sb.AppendLine("  ["+Bridge.Text(c,"qid")+" · "+Bridge.Text(c,"state")+"] "+Bridge.Text(c,"reason")+" -> 答复："+(String.IsNullOrEmpty(Bridge.Text(c,"answer_text"))?"（待回复）":Bridge.Text(c,"answer_text")));
            }
        }
        sb.AppendLine().AppendLine("文件（"+Bridge.Text(row,"attachment_count")+"）：").AppendLine(Values(row,"files"));
        sb.AppendLine().AppendLine("执行状态：").AppendLine(Bridge.Text(row,"local"));
        sb.AppendLine().AppendLine("证据与日志：").AppendLine(Bridge.Text(row,"evidence"));
        sb.AppendLine().AppendLine("业务结果：").AppendLine(String.IsNullOrEmpty(Bridge.Text(row,"result_text"))?"暂无可读取的业务结果":Bridge.Text(row,"result_text"));
        return sb.ToString();
    }
    async Task ShowCase(Map row)
    {
        int version=++detailVersion; string id=Bridge.Text(row,"id");
        detail.Text=CaseText(row);
        try {
            var full=await Bridge.Call("case_detail",new {id=id});
            if(!IsDisposed && version==detailVersion && selectedCase==id) {
                string text=CaseText(full); if(detail.Text!=text) detail.Text=text;
            }
        } catch(Exception) { if(!IsDisposed && version==detailVersion) detail.AppendText("\r\n\r\n详细结果读取失败，稍后刷新重试。"); }
    }
    void FillCases(object rows)
    {
        var data=rows as IEnumerable; if(data==null) return;
        cases.BeginUpdate();
        try {
            cases.Items.Clear();
            foreach(Map row in data) {
                var item=new ListViewItem(new[]{
                    Local(Bridge.Text(row,"updated")), Bridge.Text(row,"title"), Friendly(Bridge.Text(row,"state")),
                    Bridge.Text(row,"model_summary"), Bridge.Text(row,"member_count")+" / "+Bridge.Text(row,"attachment_count"),
                    Bridge.Text(row,"t3_thread_id")
                });
                item.Tag=row; cases.Items.Add(item);
                if(Bridge.Text(row,"id")==selectedCase) item.Selected=true;
            }
            if(cases.Items.Count>0 && cases.SelectedItems.Count==0) cases.Items[0].Selected=true;
            if(cases.Items.Count==0){ selectedCase=""; ++detailVersion; detail.Text="暂无业务事项。"; }
        } finally { cases.EndUpdate(); }
    }
    void FillJobs(object rows)
    {
        var data=rows as IEnumerable; if(data==null) return;
        jobs.BeginUpdate();
        try {
            jobs.Items.Clear();
            foreach(Map row in data) {
                string route=Bridge.Text(row,"route_kind")+" / "+Bridge.Text(row,"requested_model")+" "+Bridge.Text(row,"requested_effort");
                string slot=Bridge.Text(row,"execution_slot");
                if(slot.Length>0) route=Friendly(slot)+" · "+route;
                var item=new ListViewItem(new[]{ Local(Bridge.Text(row,"created")), Friendly(Bridge.Text(row,"state")), route.Trim(), Bridge.Text(row,"thread_id") });
                item.Tag=row; jobs.Items.Add(item);
            }
        } finally { jobs.EndUpdate(); }
    }
    void FillConclusions(Map data)
    {
        if(data==null) return;
        notesList.BeginUpdate();
        try {
            notesList.Items.Clear();
            var notes=Bridge.Get(data,"notes") as IEnumerable;
            if(notes!=null) foreach(Map n in notes) {
                string ch=Bridge.Text(n,"chat"); if(ch.Length>8) ch="…"+ch.Substring(ch.Length-8);
                notesList.Items.Add(new ListViewItem(new[]{ Bridge.Text(n,"note_id"), Bridge.Text(n,"title"), ch, UnixLocal(Bridge.Get(n,"updated_at")) }));
            }
        } finally { notesList.EndUpdate(); }
        followupsList.BeginUpdate();
        try {
            followupsList.Items.Clear();
            var fups=Bridge.Get(data,"followups") as IEnumerable;
            if(fups!=null) foreach(Map f in fups) {
                string id=Bridge.Text(f,"id"); string shortId=id.Length>6 ? id.Substring(id.Length-6) : id;
                string ch=Bridge.Text(f,"chat"); if(ch.Length>8) ch="…"+ch.Substring(ch.Length-8);
                string st=Bridge.Text(f,"status")=="open" ? "待人工补充" : "已处理";
                var item=new ListViewItem(new[]{ shortId, st, Bridge.Text(f,"question"), ch });
                item.Tag=id; followupsList.Items.Add(item);
            }
        } finally { followupsList.EndUpdate(); }
    }
    static void Fill(ListView table, object rows, params string[] fields)
    {
        var data=rows as IEnumerable; if(data==null) return;
        int first=table.TopItem==null ? 0 : table.TopItem.Index;
        table.BeginUpdate();
        try {
            table.Items.Clear();
            foreach(Map row in data) {
                var cells=Array.ConvertAll(fields,k=>Bridge.Text(row,k));
                cells[0]=Local(cells[0]); cells[1]=Friendly(cells[1]);
                if(fields[2]=="detail") cells[2]=Friendly(cells[2]);
                table.Items.Add(new ListViewItem(cells));
            }
            if(first>0 && first<table.Items.Count) table.TopItem=table.Items[first];
        } finally { table.EndUpdate(); }
    }
    internal async Task RefreshDataAsync()
    {
        if(busy) return; busy=true;
        try {
            var data=await Bridge.Call("snapshot",null); if(IsDisposed) return;
            Fill(history,Bridge.Get(data,"log"),"at","kind","detail","msgid");
            FillJobs(Bridge.Get(data,"jobs"));
            FillCases(Bridge.Get(data,"cases"));
            FillConclusions(Bridge.Get(data,"conclusions") as Map);
            SyncModels(Bridge.Get(data,"settings") as Map,Bridge.Get(data,"model_catalog"));
            SyncUpdate(Bridge.Get(data,"update") as Map);
            var counts=Bridge.Get(data,"case_counts") as Map;
            if(host==null || !host.Starting)
                feedback.Text="重槽 "+Bridge.Text(data,"regular_slots")+" / 轻槽 "+Bridge.Text(data,"light_slots")+"　待派发 "+Bridge.Text(counts,"queued")+"　执行中 "+Bridge.Text(counts,"running")+"　待确认/待补充 "+Bridge.Text(counts,"clarifying")+"　需处理 "+Bridge.Text(counts,"attention")+"　已完成 "+Bridge.Text(counts,"completed");
        } catch(Exception e){ feedback.Text="读取失败 · "+e.Message; }
        finally { busy=false; }
    }
    internal async void RefreshData() { await RefreshDataAsync(); }
}
