# Deterministic WinSta0\Default WXWork desktop verifier & whitelisted video sender.
# Uses built-in Windows UIA + Win32 PrintWindow/SendInput/CF_HDROP + Windows WinRT OCR (zero pip dependencies).
param(
    [ValidateSet('probe', 'verify', 'send')]
    [string]$Action = 'probe',
    [string]$GroupName = '',
    [string]$FilePath = '',
    [string]$Caption = '',
    [switch]$ForceOcr
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Runtime.WindowsRuntime

Add-Type @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class DesktopState {
    [StructLayout(LayoutKind.Sequential)] public struct Rect { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] public struct LASTINPUTINFO { public uint cbSize; public uint dwTime; }
    [StructLayout(LayoutKind.Sequential)] public struct INPUT { public uint type; public InputUnion U; }
    [StructLayout(LayoutKind.Explicit)]
    public struct InputUnion {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct MOUSEINPUT {
        public int dx, dy;
        public uint mouseData, dwFlags, time;
        public IntPtr dwExtraInfo;
    }
    [StructLayout(LayoutKind.Sequential)]
    public struct KEYBDINPUT {
        public ushort wVk, wScan;
        public uint dwFlags, time;
        public IntPtr dwExtraInfo;
    }

    public const uint INPUT_MOUSE = 0;
    public const uint INPUT_KEYBOARD = 1;
    public const uint KEYEVENTF_KEYUP = 0x0002;
    public const uint MOUSEEVENTF_LEFTDOWN = 0x0002;
    public const uint MOUSEEVENTF_LEFTUP = 0x0004;
    public const int SW_RESTORE = 9;

    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] public static extern bool PrintWindow(IntPtr hwnd, IntPtr dc, uint flags);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hwnd, out Rect r);
    [DllImport("user32.dll", SetLastError=true)] public static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] public static extern bool CloseDesktop(IntPtr h);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern bool GetUserObjectInformation(IntPtr h, int idx, StringBuilder s, int len, out int needed);
    [DllImport("user32.dll")] public static extern IntPtr GetThreadDesktop(uint id);
    [DllImport("user32.dll")] public static extern IntPtr GetProcessWindowStation();
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool EnumWindows(Callback cb, IntPtr data);
    public delegate bool Callback(IntPtr h, IntPtr data);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, StringBuilder s, int count);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr h);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
    [DllImport("user32.dll")] public static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);

    public static string Name(IntPtr h) {
        var s = new StringBuilder(128);
        int n;
        return GetUserObjectInformation(h, 2, s, 256, out n) ? s.ToString() : "";
    }

    public static uint IdleMs() {
        var info = new LASTINPUTINFO { cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO)) };
        if (!GetLastInputInfo(ref info)) return 0;
        return unchecked((uint)Environment.TickCount - info.dwTime);
    }

    public static bool FocusWindow(IntPtr target) {
        if (target == IntPtr.Zero) return false;
        if (IsIconic(target) || !IsWindowVisible(target)) ShowWindow(target, SW_RESTORE);
        IntPtr fg = GetForegroundWindow();
        if (fg == target) return true;
        uint curTid = GetCurrentThreadId();
        uint dummy;
        uint fgTid = fg != IntPtr.Zero ? GetWindowThreadProcessId(fg, out dummy) : 0;
        uint tgtTid = GetWindowThreadProcessId(target, out dummy);
        bool attachedFg = false, attachedTgt = false;
        try {
            if (fgTid != 0 && fgTid != curTid) attachedFg = AttachThreadInput(curTid, fgTid, true);
            if (tgtTid != 0 && tgtTid != curTid) attachedTgt = AttachThreadInput(curTid, tgtTid, true);
            BringWindowToTop(target);
            SetForegroundWindow(target);
        } finally {
            if (attachedTgt) AttachThreadInput(curTid, tgtTid, false);
            if (attachedFg) AttachThreadInput(curTid, fgTid, false);
        }
        return GetForegroundWindow() == target;
    }

    public static void SendKeyCombo(ushort modifierVk, ushort keyVk) {
        var inputs = new INPUT[4];
        inputs[0].type = INPUT_KEYBOARD; inputs[0].U.ki.wVk = modifierVk;
        inputs[1].type = INPUT_KEYBOARD; inputs[1].U.ki.wVk = keyVk;
        inputs[2].type = INPUT_KEYBOARD; inputs[2].U.ki.wVk = keyVk; inputs[2].U.ki.dwFlags = KEYEVENTF_KEYUP;
        inputs[3].type = INPUT_KEYBOARD; inputs[3].U.ki.wVk = modifierVk; inputs[3].U.ki.dwFlags = KEYEVENTF_KEYUP;
        SendInput(4, inputs, Marshal.SizeOf(typeof(INPUT)));
    }

    public static void SendKey(ushort keyVk) {
        var inputs = new INPUT[2];
        inputs[0].type = INPUT_KEYBOARD; inputs[0].U.ki.wVk = keyVk;
        inputs[1].type = INPUT_KEYBOARD; inputs[1].U.ki.wVk = keyVk; inputs[1].U.ki.dwFlags = KEYEVENTF_KEYUP;
        SendInput(2, inputs, Marshal.SizeOf(typeof(INPUT)));
    }

    public static void ClickAt(int x, int y) {
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(40);
        var inputs = new INPUT[2];
        inputs[0].type = INPUT_MOUSE; inputs[0].U.mi.dwFlags = MOUSEEVENTF_LEFTDOWN;
        inputs[1].type = INPUT_MOUSE; inputs[1].U.mi.dwFlags = MOUSEEVENTF_LEFTUP;
        SendInput(2, inputs, Marshal.SizeOf(typeof(INPUT)));
    }
}
'@

function Finish($data) {
    $data | ConvertTo-Json -Depth 4 -Compress
    exit 0
}

function Normalize-Group([string]$text) {
    if ([string]::IsNullOrWhiteSpace($text)) { return '' }
    $t = $text.Trim()
    if ($t.StartsWith([char]0x3010) -and $t.EndsWith([char]0x3011)) {
        $t = $t.Substring(1, $t.Length - 2).Trim()
    }
    return $t
}

function Test-OcrLineMatchesGroup([string]$line, [string]$expected) {
    if ([string]::IsNullOrWhiteSpace($line) -or [string]::IsNullOrWhiteSpace($expected)) { return $false }
    $clean = [regex]::Replace($line, '\s+', '')
    $clean = [regex]::Replace($clean, '[\(\uFF08]\d+[\)\uFF09]$', '')
    if ($clean -ceq $expected) { return $true }
    # Strict single-glyph OCR disambiguation for Latin 'I' often read as CJK '丨' or '|' by zh-Hans WinRT OCR.
    $sb = New-Object Text.StringBuilder
    [void]$sb.Append('^')
    foreach ($ch in $expected.ToCharArray()) {
        if ($ch -ceq 'I') {
            [void]$sb.Append('[I\u4E28\|l1]')
        } else {
            [void]$sb.Append([regex]::Escape([string]$ch))
        }
    }
    [void]$sb.Append('$')
    return [regex]::IsMatch($clean, $sb.ToString())
}

$script:WinRtAwait = $null
$script:OcrEngine = $null
function Get-OcrEngine {
    if ($null -ne $script:OcrEngine) { return $script:OcrEngine }
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $null = [Windows.Globalization.Language, Windows.Foundation, ContentType=WindowsRuntime]
    $script:WinRtAwait = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    $lang = [Windows.Globalization.Language]::new('zh-Hans-CN')
    $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
    if (-not $eng) { $eng = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages() }
    $script:OcrEngine = $eng
    return $eng
}

function Await-WinRt($op, $resultType) {
    $t = $script:WinRtAwait.MakeGenericMethod($resultType).Invoke($null, @($op))
    $t.Wait()
    return $t.Result
}

function Invoke-OcrOnBitmap([Drawing.Bitmap]$bmp) {
    $engine = Get-OcrEngine
    if (-not $engine) { return @() }
    $scale = 2.5
    $pad = 24
    $w = [int][Math]::Round($bmp.Width * $scale) + $pad * 2
    $h = [int][Math]::Round($bmp.Height * $scale) + $pad * 2
    $up = [Drawing.Bitmap]::new($w, $h)
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("feiyu-ocr-" + [guid]::NewGuid().ToString('N') + ".png")
    try {
        $g = [Drawing.Graphics]::FromImage($up)
        try {
            $g.InterpolationMode = [Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
            $g.Clear([Drawing.Color]::White)
            $g.DrawImage($bmp, $pad, $pad, [int][Math]::Round($bmp.Width * $scale), [int][Math]::Round($bmp.Height * $scale))
        } finally { $g.Dispose() }
        $up.Save($tmp, [Drawing.Imaging.ImageFormat]::Png)
        $file = Await-WinRt ([Windows.Storage.StorageFile]::GetFileFromPathAsync($tmp)) ([Windows.Storage.StorageFile])
        $stream = Await-WinRt ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await-WinRt ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $sbmp = Await-WinRt ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $res = Await-WinRt ($engine.RecognizeAsync($sbmp)) ([Windows.Media.Ocr.OcrResult])
            return @($res.Lines | ForEach-Object { $_.Text })
        } finally {
            if ($stream) { $stream.Dispose() }
        }
    } finally {
        $up.Dispose()
        if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
    }
}

function Capture-WindowBitmap([IntPtr]$hwnd) {
    [void][DesktopState]::SetProcessDPIAware()
    $r = New-Object DesktopState+Rect
    if (-not [DesktopState]::GetWindowRect($hwnd, [ref]$r)) { return $null }
    $width = $r.right - $r.left
    $height = $r.bottom - $r.top
    if ($width -le 100 -or $height -le 100) { return $null }
    $bitmap = [Drawing.Bitmap]::new($width, $height)
    $g = [Drawing.Graphics]::FromImage($bitmap)
    $dc = $g.GetHdc()
    try { $captured = [DesktopState]::PrintWindow($hwnd, $dc, 2) }
    finally { $g.ReleaseHdc($dc); $g.Dispose() }
    if (-not $captured) { $bitmap.Dispose(); return $null }
    return @{ bitmap = $bitmap; rect = $r; width = $width; height = $height }
}

function Get-BitmapCropSha256([Drawing.Bitmap]$bitmap, [int]$x, [int]$y, [int]$w, [int]$h) {
    $cx = [Math]::Max(0, [Math]::Min($x, $bitmap.Width - 1))
    $cy = [Math]::Max(0, [Math]::Min($y, $bitmap.Height - 1))
    $cw = [Math]::Max(1, [Math]::Min($w, $bitmap.Width - $cx))
    $ch = [Math]::Max(1, [Math]::Min($h, $bitmap.Height - $cy))
    $crop = $bitmap.Clone([Drawing.Rectangle]::new($cx, $cy, $cw, $ch), $bitmap.PixelFormat)
    $stream = [IO.MemoryStream]::new()
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $crop.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
        return [BitConverter]::ToString($sha.ComputeHash($stream.ToArray())).Replace('-', '')
    } finally {
        $sha.Dispose(); $stream.Dispose(); $crop.Dispose()
    }
}

function Verify-ActiveGroupHeader([IntPtr]$hwnd, [uint32]$wxPid, [string]$expectedGroup) {
    $cap = Capture-WindowBitmap $hwnd
    if (-not $cap) { return @{ matched = $false; method = 'capture_failed'; matched_group = $null; ocr_line_count = 0 } }
    $bitmap = $cap.bitmap
    $width = $cap.width
    $height = $cap.height
    try {
        $profilePath = Join-Path $PSScriptRoot 'desktop-title-reference.local.json'
        if (-not $ForceOcr -and (Test-Path -LiteralPath $profilePath -PathType Leaf)) {
            try {
                $profile = Get-Content -Raw -Encoding UTF8 -LiteralPath $profilePath | ConvertFrom-Json
                $version = (Get-Process -Id $wxPid).MainModule.FileVersionInfo.FileVersion
                if ($width -eq $profile.width -and $height -eq $profile.height -and $version -ceq $profile.version) {
                    $hash = Get-BitmapCropSha256 $bitmap ([int]$profile.x) ([int]$profile.y) ([int]$profile.w) ([int]$profile.h)
                    if ($hash -ceq $profile.sha256) {
                        $pg = Normalize-Group $profile.group
                        if ([string]::IsNullOrEmpty($expectedGroup) -or $pg -ceq $expectedGroup) {
                            return @{ matched = $true; method = 'pixel_reference'; matched_group = $pg; ocr_line_count = 0 }
                        }
                    }
                }
            } catch {}
        }

        if (-not [string]::IsNullOrEmpty($expectedGroup)) {
            $hx = [int][Math]::Round($width * 0.34)
            $hy = [int][Math]::Round([Math]::Min(24, $height * 0.02))
            $hw = [int][Math]::Round($width * 0.44)
            $hh = [int][Math]::Round([Math]::Min(110, $height * 0.11))
            $crop = $bitmap.Clone([Drawing.Rectangle]::new($hx, $hy, [Math]::Min($hw, $width - $hx), [Math]::Min($hh, $height - $hy)), $bitmap.PixelFormat)
            try {
                $lines = Invoke-OcrOnBitmap $crop
                foreach ($line in $lines) {
                    if (Test-OcrLineMatchesGroup $line $expectedGroup) {
                        return @{ matched = $true; method = 'winrt_ocr'; matched_group = $expectedGroup; ocr_line_count = $lines.Count }
                    }
                }
                return @{ matched = $false; method = 'winrt_ocr_mismatch'; matched_group = $null; ocr_line_count = $lines.Count }
            } finally { $crop.Dispose() }
        }
        return @{ matched = $false; method = 'no_match'; matched_group = $null; ocr_line_count = 0 }
    } finally {
        $bitmap.Dispose()
    }
}

function Get-WxWorkVisibleWindows([uint32[]]$pids) {
    $list = [Collections.Generic.List[IntPtr]]::new()
    $cb = [DesktopState+Callback]{
        param($wh, $unused)
        if (-not [DesktopState]::IsWindowVisible($wh)) { return $true }
        [uint32]$p = 0
        [void][DesktopState]::GetWindowThreadProcessId($wh, [ref]$p)
        if ($pids -contains $p) { $list.Add($wh) }
        return $true
    }
    [void][DesktopState]::EnumWindows($cb, [IntPtr]::Zero)
    return @($list | ForEach-Object { $_.ToInt64() })
}

# --- 1. Interactive Desktop & Lock Checks ---
$station = [DesktopState]::Name([DesktopState]::GetProcessWindowStation())
if ($station -ine 'WinSta0') { Finish @{ code = 'desktop_unavailable' } }
$handle = [DesktopState]::OpenInputDesktop(0, $false, 1)
if ($handle -eq [IntPtr]::Zero) { Finish @{ code = 'workstation_locked' } }
try { $desktop = [DesktopState]::Name($handle) } finally { [void][DesktopState]::CloseDesktop($handle) }
if ($desktop -cne 'Default') { Finish @{ code = 'workstation_locked' } }
if ([DesktopState]::Name([DesktopState]::GetThreadDesktop([DesktopState]::GetCurrentThreadId())) -cne $desktop) {
    Finish @{ code = 'desktop_unavailable' }
}

# --- 2. WXWork Process & Main Window Checks ---
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
$wx = @(Get-Process -Name WXWork -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session)
if (-not $wx.Count) { Finish @{ code = 'wxwork_not_running' } }
$wxPids = @($wx | ForEach-Object { [uint32]$_.Id })

$found = [Collections.Generic.List[IntPtr]]::new()
$callback = [DesktopState+Callback]{
    param($wh, $unused)
    [uint32]$processId = 0
    [void][DesktopState]::GetWindowThreadProcessId($wh, [ref]$processId)
    if ($wxPids -contains $processId) {
        $name = New-Object Text.StringBuilder 128
        [void][DesktopState]::GetClassName($wh, $name, 128)
        if ($name.ToString() -ceq 'WeWorkWindow') { $found.Add($wh) }
    }
    return $true
}
[void][DesktopState]::EnumWindows($callback, [IntPtr]::Zero)
if ($found.Count -ne 1) { Finish @{ code = 'wxwork_state_unknown'; window_count = $found.Count } }

$h = $found[0]
[uint32]$processId = 0
[void][DesktopState]::GetWindowThreadProcessId($h, [ref]$processId)
$w = [System.Windows.Automation.AutomationElement]::FromHandle($h)
$all = $w.FindAll([System.Windows.Automation.TreeScope]::Subtree, [System.Windows.Automation.Condition]::TrueCondition)
$login = @($all | Where-Object { $_.Current.Name -match '^(?:\u626b\u7801\u767b\u5f55|\u767b\u5f55\u4f01\u4e1a\u5fae\u4fe1|Scan to log in)$' })
if ($login.Count) {
    Finish @{ code = 'wxwork_not_logged_in'; station = $station; desktop = $desktop; wxwork_pid = $processId; uia_nodes = $all.Count }
}

$visible = [DesktopState]::IsWindowVisible($h)
$minimized = [DesktopState]::IsIconic($h)
$expectedGroup = Normalize-Group $GroupName

# --- 3. Passive Probe / Verify Modes (Zero Input) ---
if ($Action -ne 'send') {
    $hdr = if ($visible -and -not $minimized) {
        Verify-ActiveGroupHeader $h $processId $expectedGroup
    } else {
        @{ matched = $false; method = 'window_not_visible'; matched_group = $null; ocr_line_count = 0 }
    }
    Finish @{
        code = 'probe_ok'
        station = $station
        desktop = $desktop
        wxwork_pid = $processId
        window_class = $w.Current.ClassName
        visible = $visible
        minimized = $minimized
        uia_nodes = $all.Count
        visual_reference_group = $hdr.matched_group
        active_title_verified = [bool]$hdr.matched
        verification_method = $hdr.method
        ocr_line_count = $hdr.ocr_line_count
    }
}

# --- 4. Deterministic Send Mode (Hard-Gated by Whitelist + Header Verification) ---
if ([string]::IsNullOrEmpty($expectedGroup)) { Finish @{ code = 'invalid_group' } }
if ([string]::IsNullOrEmpty($FilePath) -or -not (Test-Path -LiteralPath $FilePath -PathType Leaf)) {
    Finish @{ code = 'invalid_file' }
}

# Wait briefly if user is actively typing/moving mouse; never fight active foreground input.
$idleWaited = 0
while ([DesktopState]::IdleMs() -lt 1200 -and $idleWaited -lt 2500) {
    Start-Sleep -Milliseconds 250
    $idleWaited += 250
}
if ([DesktopState]::IdleMs() -lt 900) {
    Finish @{ code = 'user_active'; idle_ms = [DesktopState]::IdleMs() }
}

$prevFg = [DesktopState]::GetForegroundWindow()
$hadTextClipboard = $false
$savedClipboardText = $null
try {
    if ([System.Windows.Forms.Clipboard]::ContainsText()) {
        $savedClipboardText = [System.Windows.Forms.Clipboard]::GetText()
        $hadTextClipboard = $true
    }
} catch {}

$steps = [Collections.Generic.List[string]]::new()
try {
    $focused = [DesktopState]::FocusWindow($h)
    $steps.Add("focus:$focused")
    Start-Sleep -Milliseconds 260
    if (-not [DesktopState]::IsWindowVisible($h) -or [DesktopState]::IsIconic($h)) {
        Finish @{ code = 'wxwork_focus_failed'; steps = @($steps) }
    }

    # Check if already on target group before searching.
    $hdr = Verify-ActiveGroupHeader $h $processId $expectedGroup
    $steps.Add("precheck:$($hdr.method):$($hdr.matched)")

    if (-not $hdr.matched) {
        # Navigate via Ctrl+F -> clipboard paste group name -> Enter.
        [DesktopState]::SendKeyCombo(0x11, 0x46) # Ctrl+F
        Start-Sleep -Milliseconds 320
        [System.Windows.Forms.Clipboard]::SetText($expectedGroup)
        Start-Sleep -Milliseconds 80
        [DesktopState]::SendKeyCombo(0x11, 0x41) # Ctrl+A
        Start-Sleep -Milliseconds 80
        [DesktopState]::SendKeyCombo(0x11, 0x56) # Ctrl+V
        Start-Sleep -Milliseconds 650
        [DesktopState]::SendKey(0x0D) # Enter
        Start-Sleep -Milliseconds 600
        $hdr = Verify-ActiveGroupHeader $h $processId $expectedGroup
        $steps.Add("search:$($hdr.method):$($hdr.matched)")
    }

    if (-not $hdr.matched) {
        [DesktopState]::SendKey(0x1B) # Escape to dismiss search popup
        Finish @{
            code = 'active_chat_mismatch'
            sent = $false
            station = $station
            desktop = $desktop
            wxwork_pid = $processId
            active_title_verified = $false
            verification_method = $hdr.method
            steps = @($steps)
        }
    }

    # Capture before-send message pane hash & existing WXWork visible windows.
    $beforeCap = Capture-WindowBitmap $h
    if (-not $beforeCap) { Finish @{ code = 'capture_failed'; steps = @($steps) } }
    try {
        $rect = $beforeCap.rect
        $width = $beforeCap.width
        $height = $beforeCap.height
        $beforePaneHash = Get-BitmapCropSha256 $beforeCap.bitmap ([int]($width * 0.36)) ([int]($height * 0.14)) ([int]($width * 0.60)) ([int]($height * 0.56))
    } finally {
        $beforeCap.bitmap.Dispose()
    }
    $beforeWindows = Get-WxWorkVisibleWindows $wxPids

    # Focus the right-side chat compose input box (safe interior coordinate).
    $inputX = $rect.left + [int][Math]::Round($width * 0.65)
    $inputY = $rect.top + [int][Math]::Round($height * 0.88)
    [DesktopState]::ClickAt($inputX, $inputY)
    Start-Sleep -Milliseconds 180
    $steps.Add("click_input")

    # Place video file on clipboard as CF_HDROP and paste via Ctrl+V.
    $files = New-Object System.Collections.Specialized.StringCollection
    [void]$files.Add($FilePath)
    [System.Windows.Forms.Clipboard]::SetFileDropList($files)
    Start-Sleep -Milliseconds 140
    [DesktopState]::SendKeyCombo(0x11, 0x56) # Ctrl+V
    Start-Sleep -Milliseconds 700
    $steps.Add("paste_cf_hdrop")

    $afterPasteWindows = Get-WxWorkVisibleWindows $wxPids
    $newDialogs = @($afterPasteWindows | Where-Object { $beforeWindows -notcontains $_ })
    $steps.Add("dialogs_after_paste:$($newDialogs.Count)")

    # Confirm send (works both for WXWork file-send modal dialog and in-compose file preview).
    [DesktopState]::SendKey(0x0D) # Enter
    $steps.Add("send_enter")

    # Poll up to 2.5s for modal close + message pane visual delta.
    $paneChanged = $false
    $dialogsRemaining = 0
    for ($i = 0; $i -lt 10; $i++) {
        Start-Sleep -Milliseconds 250
        $curWindows = Get-WxWorkVisibleWindows $wxPids
        $dialogsRemaining = @($curWindows | Where-Object { $beforeWindows -notcontains $_ }).Count
        $afterCap = Capture-WindowBitmap $h
        if ($afterCap) {
            try {
                $afterHash = Get-BitmapCropSha256 $afterCap.bitmap ([int]($afterCap.width * 0.36)) ([int]($afterCap.height * 0.14)) ([int]($afterCap.width * 0.60)) ([int]($afterCap.height * 0.56))
                if ($afterHash -cne $beforePaneHash) { $paneChanged = $true }
            } finally {
                $afterCap.bitmap.Dispose()
            }
        }
        if ($paneChanged -and $dialogsRemaining -eq 0) { break }
    }
    $steps.Add("postcheck:changed=$($paneChanged):dialogs=$($dialogsRemaining)")

    if ($paneChanged -and $dialogsRemaining -eq 0) {
        Finish @{
            code = 'sent_verified'
            sent = $true
            station = $station
            desktop = $desktop
            wxwork_pid = $processId
            window_class = $w.Current.ClassName
            visual_reference_group = $hdr.matched_group
            active_title_verified = $true
            verification_method = $hdr.method
            pane_changed = $true
            steps = @($steps)
        }
    }

    Finish @{
        code = 'send_not_verified'
        sent = $false
        station = $station
        desktop = $desktop
        wxwork_pid = $processId
        visual_reference_group = $hdr.matched_group
        active_title_verified = $true
        verification_method = $hdr.method
        pane_changed = $paneChanged
        dialogs_remaining = $dialogsRemaining
        steps = @($steps)
    }
} finally {
    if ($hadTextClipboard) {
        try { [System.Windows.Forms.Clipboard]::SetText($savedClipboardText) } catch {}
    } else {
        try { [System.Windows.Forms.Clipboard]::Clear() } catch {}
    }
    if ($prevFg -ne [IntPtr]::Zero -and $prevFg -ne $h) {
        try { [void][DesktopState]::SetForegroundWindow($prevFg) } catch {}
    }
}
