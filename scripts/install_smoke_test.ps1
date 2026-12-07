# SPDX-License-Identifier: AGPL-3.0-or-later
# Clean-machine install smoke test for the ContextPulse Windows installer.
#
# Runs what a stranger does with ContextPulseSetup-<ver>.exe, on a machine that
# has never had ContextPulse: silent install, first launch, the welcome dialog,
# the MCP endpoint and its token, a second launch, auto-context from the
# installed build, the voice model, and uninstall. Every check is written to
# <OutDir>\summary.json and printed as PASS / FAIL / SKIP / INFO. Exit code is
# the number of FAILs (0 = all passed).
#
# Made for a throwaway GitHub Actions windows-latest runner
# (.github/workflows/install-smoke.yml). It installs into, writes to and
# uninstalls from the CURRENT USER's profile, so do not run it on a machine
# that already has ContextPulse installed: it refuses if it finds one.
#
# Usage:
#   pwsh -File scripts\install_smoke_test.ps1 -Installer installer_output\ContextPulseSetup-0.1.2.exe -OutDir smoke
param(
    [Parameter(Mandatory)] [string]$Installer,
    [string]$OutDir = "smoke",
    [int]$StayUpSeconds = 60,
    [int]$VoiceTimeoutSeconds = 900
)
$ErrorActionPreference = "Stop"
# A step that throws is recorded as a FAIL and the run goes on, so one broken
# step still leaves the logs and the uninstall checks.
trap { Check "script.error" "FAIL" ("line {0}: {1}" -f $_.InvocationInfo.ScriptLineNumber, $_); continue }
$OutDir = (New-Item -ItemType Directory -Force -Path $OutDir).FullName
$Installer = (Resolve-Path $Installer).Path

$results = [System.Collections.Generic.List[object]]::new()
function Check([string]$name, [string]$status, [string]$detail = "") {
    $results.Add([pscustomobject]@{ check = $name; status = $status; detail = $detail })
    $color = @{ PASS = "Green"; FAIL = "Red"; SKIP = "Yellow"; INFO = "Cyan" }[$status]
    Write-Host ("[{0}] {1}  {2}" -f $status, $name, $detail) -ForegroundColor $color
}
function Expect([string]$name, [bool]$ok, [string]$detail = "") {
    Check $name ($(if ($ok) { "PASS" } else { "FAIL" })) $detail
}
function Wait-Until([scriptblock]$cond, [int]$seconds, [int]$stepMs = 500) {
    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $seconds) {
        if (& $cond) { return $sw.Elapsed.TotalSeconds }
        Start-Sleep -Milliseconds $stepMs
    }
    return -1
}
function CP-Processes {
    @(Get-CimInstance Win32_Process -Filter "Name='ContextPulse.exe' OR Name='ContextPulseCLI.exe'")
}
function Port-Open([int]$port) {
    $c = [Net.Sockets.TcpClient]::new()
    try { $c.ConnectAsync("127.0.0.1", $port).Wait(500) -and $c.Connected } catch { $false } finally { $c.Dispose() }
}

Add-Type -Namespace Smoke -Name Win -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
public delegate bool EnumProc(IntPtr h, IntPtr l);
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);
[DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
[DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
[DllImport("kernel32.dll")] public static extern bool ProcessIdToSessionId(uint pid, out uint sid);
public static System.Collections.Generic.List<string> Titles = new System.Collections.Generic.List<string>();
public static System.Collections.Generic.List<IntPtr> Handles = new System.Collections.Generic.List<IntPtr>();
[DllImport("user32.dll")] public static extern bool EnumChildWindows(IntPtr p, EnumProc cb, IntPtr l);
public static string ChildText(IntPtr parent) {
  var sb = new System.Text.StringBuilder();
  EnumChildWindows(parent, (h, l) => { var s = new System.Text.StringBuilder(8192); GetWindowText(h, s, 8192); if (s.Length > 0) sb.AppendLine(s.ToString()); return true; }, IntPtr.Zero);
  return sb.ToString();
}
// Like ChildText, but asks each control for its text with WM_GETTEXT. GetWindowText
// returns only a caption for a window in another process, so an edit or memo
// control (the installer's disclosure box) reads empty through ChildText.
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern IntPtr SendMessageTimeout(IntPtr h, uint m, IntPtr w, System.Text.StringBuilder l, uint flags, uint ms, out IntPtr r);
public static string ChildTextMsg(IntPtr parent) {
  var sb = new System.Text.StringBuilder();
  EnumChildWindows(parent, (h, l) => { var s = new System.Text.StringBuilder(32768); IntPtr r; SendMessageTimeout(h, 0x000D, (IntPtr)32768, s, 0x0002, 2000, out r); if (s.Length > 0) sb.AppendLine(s.ToString()); return true; }, IntPtr.Zero);
  return sb.ToString();
}
[DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassName(IntPtr h, System.Text.StringBuilder s, int n);
// pystray's hidden message window, class "<name><id>SystemTrayIcon"; it is
// what owns the notification-area icon. Hidden, so Scan() never sees it.
public static int TrayWindows(string prefix) {
  int n = 0;
  EnumWindows((h, l) => {
    var sb = new System.Text.StringBuilder(256); GetClassName(h, sb, 256);
    var c = sb.ToString();
    if (c.StartsWith(prefix) && c.EndsWith("SystemTrayIcon")) n++;
    return true; }, IntPtr.Zero);
  return n;
}
public static void Scan() {
  Titles.Clear(); Handles.Clear();
  EnumWindows((h, l) => {
    if (!IsWindowVisible(h)) return true;
    var sb = new System.Text.StringBuilder(512); GetWindowText(h, sb, 512);
    if (sb.Length > 0) { Titles.Add(sb.ToString()); Handles.Add(h); }
    return true; }, IntPtr.Zero);
}
'@
Add-Type -AssemblyName System.Drawing, System.Windows.Forms
function Save-Screenshot([string]$name) {
    try {
        $b = [Windows.Forms.SystemInformation]::VirtualScreen
        $bmp = [Drawing.Bitmap]::new($b.Width, $b.Height)
        $g = [Drawing.Graphics]::FromImage($bmp)
        $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
        $bmp.Save((Join-Path $OutDir "$name.png"), [Drawing.Imaging.ImageFormat]::Png)
        $g.Dispose(); $bmp.Dispose()
    } catch { Write-Host "screenshot $name failed: $_" }
}
function Find-Window([string]$like) {
    [Smoke.Win]::Scan()
    for ($i = 0; $i -lt [Smoke.Win]::Titles.Count; $i++) {
        if ([Smoke.Win]::Titles[$i] -like $like) { return [Smoke.Win]::Handles[$i] }
    }
    return [IntPtr]::Zero
}

$appData = Join-Path $env:APPDATA "ContextPulse"
$outputDir = Join-Path $env:USERPROFILE "screenshots"
$installDir = Join-Path $env:LOCALAPPDATA "Programs\ContextPulse"
$exe = Join-Path $installDir "ContextPulse.exe"
$cli = Join-Path $installDir "ContextPulseCLI.exe"
$claudeSettings = Join-Path $env:USERPROFILE ".claude\settings.json"
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$logFile = Join-Path $outputDir "contextpulse.log"

# ── 0. Preconditions: a clean machine ──────────────────────────────────────
$sid = [uint32]0
[void][Smoke.Win]::ProcessIdToSessionId([uint32]$PID, [ref]$sid)
Check "runner.session_id" "INFO" "session $sid (the daemon refuses to run in session 0)"
if ((Test-Path $installDir) -or (Test-Path $appData) -or (CP-Processes).Count) {
    throw "ContextPulse already present on this machine; this test needs a clean profile"
}
$sig = Get-AuthenticodeSignature $Installer
Check "installer.signature" "INFO" "$($sig.Status) (an unsigned installer gets a SmartScreen warning when downloaded)"
Check "installer.size_mb" "INFO" ("{0:N1} MB" -f ((Get-Item $Installer).Length / 1MB))

# ── 0b. Setup steps a stranger takes, counted from installer.iss ───────────
# setup.steps: user actions from running the downloaded installer to a first
# useful answer, on the default (interactive) path. Wizard pages are read from
# installer.iss so a page added or disabled there moves the number; a page the
# .iss does not mention takes the Inno Setup 6 default (Welcome off, Select
# Directory "auto" = shown on a first install, Ready and Finished shown).
# Scorecard reads the leading number (target fn-cooper-setup-steps).
function Count-SetupSteps([string]$iss, [string]$signatureStatus) {
    $text = if (Test-Path $iss) { Get-Content $iss -Raw } else { "" }
    function Directive([string]$name, [string]$default) {
        $m = [regex]::Match($text, "(?im)^\s*$name\s*=\s*(\S+)")
        if ($m.Success) { $m.Groups[1].Value.ToLower() } else { $default }
    }
    $steps = [System.Collections.Generic.List[string]]::new()
    if ($signatureStatus -ne "Valid") { $steps.Add("SmartScreen: More info"); $steps.Add("SmartScreen: Run anyway") }
    $steps.Add("run the installer")
    if ((Directive "DisableWelcomePage" "yes") -eq "no") { $steps.Add("Welcome: Next") }
    if ($text -match "(?im)^\s*LicenseFile\s*=") { $steps.Add("License: accept"); $steps.Add("License: Next") }
    if ($text -match "(?im)^\s*InfoBeforeFile\s*=") { $steps.Add("Information: Next") }
    if ((Directive "DisableDirPage" "auto") -ne "yes") { $steps.Add("Destination: Next") }
    if ((Directive "DisableProgramGroupPage" "auto") -ne "yes") { $steps.Add("Start Menu folder: Next") }
    if ($text -match "(?im)^\[Tasks\]") {
        if ((Directive "DisableReadyPage" "no") -eq "yes") { $steps.Add("Tasks: Install") } else { $steps.Add("Tasks: Next") }
    }
    if ((Directive "DisableReadyPage" "no") -ne "yes") { $steps.Add("Ready: Install") }
    if ((Directive "DisableFinishedPage" "no") -ne "yes") { $steps.Add("Finish (launches ContextPulse)") }
    $steps.Add("welcome dialog: Get Started")
    # This test reaches 8420 with the token directly; a stranger's Claude Code
    # has the recall tools only if the installer wrote ~/.claude.json, or the
    # stranger copies the config from the welcome dialog and pastes it there.
    if ($text -notmatch "contextpulse_sight\.setup install claude-code") {
        $steps.Add("welcome dialog: Copy MCP config"); $steps.Add("paste into ~/.claude.json"); $steps.Add("restart Claude Code")
    }
    $steps.Add("ask Claude Code (auto-context and the MCP tools answer)")
    return ,$steps
}
$issPath = Join-Path $PSScriptRoot "..\installer.iss"
$setupSteps = Count-SetupSteps $issPath "$($sig.Status)"
if (Test-Path $issPath) {
    Check "setup.steps" "INFO" ("{0} steps: {1}" -f $setupSteps.Count, ($setupSteps -join " > "))
} else {
    Check "setup.steps" "SKIP" "installer.iss not found at $issPath; steps not counted"
}

# ── 0c. The installer's first page, as a stranger sees it ──────────────────
# Run the installer interactively, read its first page, then close it before
# anything is installed. The disclosure must be on the same page as the choices
# it explains (installer.iss InitializeWizard), because that page is now the
# only one before the install starts.
$wiz = Start-Process -FilePath $Installer -PassThru
$wizAt = Wait-Until { (Find-Window "Setup - ContextPulse*") -ne [IntPtr]::Zero } 60
if ($wizAt -ge 0) {
    Start-Sleep -Seconds 2
    Save-Screenshot "00-installer-first-page"
    $hw = Find-Window "Setup - ContextPulse*"
    $pageText = [Smoke.Win]::ChildTextMsg($hw)
    Set-Content (Join-Path $OutDir "installer-first-page.txt") $pageText
    $hasDisclosure = $pageText -match "What ContextPulse records" -and $pageText -match "auto-context is on by default" -and $pageText -match "How to pause or stop it"
    # The page's own instruction must name the button it has (Install, not Next).
    $hasInstall = ($pageText -match "(?m)^&?Install\s*$") -and ($pageText -match "then click Install\.")
    Expect "installer.first_page_shows_disclosure" ($hasDisclosure -and $hasInstall) `
        ("disclosure text found: {0}; Install button found: {1} (full text in installer-first-page.txt)" -f $hasDisclosure, $hasInstall)
    $wizPid = [uint32]0
    [void][Smoke.Win]::GetWindowThreadProcessId($hw, [ref]$wizPid)
    # The wizard runs in a child (setup .tmp) of the downloaded exe; stop both.
    foreach ($id in @($wizPid, $wiz.Id)) { if ($id) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue } }
    $closed = Wait-Until { (Find-Window "Setup - ContextPulse*") -eq [IntPtr]::Zero } 15
    Expect "installer.first_page_closed_without_install" ($closed -ge 0 -and -not (Test-Path $installDir)) `
        ("wizard closed: {0}; install folder present: {1}" -f ($closed -ge 0), (Test-Path $installDir))
} else {
    [Smoke.Win]::Scan()
    Check "installer.first_page_shows_disclosure" "FAIL" ("no window titled 'Setup - ContextPulse*' in 60s; visible: " + ([Smoke.Win]::Titles -join " | "))
    Save-Screenshot "00-no-installer-window"
    if (-not $wiz.HasExited) { Stop-Process -Id $wiz.Id -Force -ErrorAction SilentlyContinue }
}

# ── 1. Silent install (default tasks: auto-start on) ───────────────────────
# first_value.seconds runs from here to the first recall answer over MCP (step 3).
# It includes this script's own waits (a 3 s screenshot pause) and the welcome
# dialog's time on screen, which a person would spend reading it.
$firstValueClock = [Diagnostics.Stopwatch]::StartNew()
$sw = [Diagnostics.Stopwatch]::StartNew()
$p = Start-Process -FilePath $Installer -PassThru -Wait -ArgumentList @(
    "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$OutDir\install.log`"")
Expect "install.exit_code" ($p.ExitCode -eq 0) "exit $($p.ExitCode) in $([int]$sw.Elapsed.TotalSeconds)s"
Expect "install.files" ((Test-Path $exe) -and (Test-Path $cli)) $installDir
# Developer scripts (the recall harness among them) are not part of the product.
$devScripts = @(Get-ChildItem $installDir -Recurse -File -Filter "promise_harness*" -ErrorAction SilentlyContinue)
Expect "install.no_dev_harness" ($devScripts.Count -eq 0) (($devScripts | ForEach-Object FullName) -join ", ")
$run = (Get-ItemProperty $runKey -ErrorAction SilentlyContinue).ContextPulse
Expect "install.autostart_registered" ([bool]$run) "$run"
$lnk = Get-ChildItem "$env:APPDATA\Microsoft\Windows\Start Menu\Programs" -Recurse -Filter "ContextPulse*.lnk" -ErrorAction SilentlyContinue
Expect "install.start_menu_shortcut" ($lnk.Count -ge 1) (($lnk | ForEach-Object Name) -join ", ")
Expect "install.no_daemon_started_by_silent_install" ((CP-Processes).Count -eq 0) "silent install skips the postinstall launch"
# Auto-context is a default task: the silent install alone must register the hook.
$defaultHook = (Test-Path $claudeSettings) -and ((Get-Content $claudeSettings -Raw) -match "contextpulse_core\.auto_context hook")
Expect "install.auto_context_on_by_default" $defaultHook $claudeSettings
$claudeJson = Join-Path $env:USERPROFILE ".claude.json"
function Our-McpEntry {
    if (-not (Test-Path $claudeJson)) { return $null }
    try { (Get-Content $claudeJson -Raw | ConvertFrom-Json).mcpServers.contextpulse } catch { $null }
}
$mcpEntry = Our-McpEntry
Expect "install.mcp_registered_by_default" ($mcpEntry -and $mcpEntry.url -eq "http://127.0.0.1:8420/mcp") $claudeJson
$exeSig = Get-AuthenticodeSignature $exe
Check "install.exe_signature" "INFO" "$($exeSig.Status)"
# The fact consolidator must ship in the installed CLI, or an installed build can
# never write a distilled fact (cp-first-answer-has-no-facts). --help makes no
# network call.
$consOut = & $cli -m contextpulse_core.probe_consolidator --help 2>&1 | Out-String
Expect "install.consolidator_packaged" (($LASTEXITCODE -eq 0) -and ($consOut -match "--hours")) `
    ("exit $LASTEXITCODE; " + ($consOut.Trim() -split "`n" | Select-Object -First 1))
$ver = (Get-Item $exe).VersionInfo
Check "install.exe_version" "INFO" "$($ver.ProductVersion) / $($ver.FileVersion)"

# ── 1b. Facts reach a session on a fresh install, before any activity.db ───
# The promise is that a new Claude Code session already knows the project. At
# this point the daemon has never run, so there is no activity.db. Plant one
# distilled fact where facts_about reads it (probe.db beside activity.db), run
# the hook the installer registered with a SessionStart for that project, and
# require the fact in what it prints. This is the path 4697de7 fixed: a missing
# activity store used to end the hook before the facts were read.
$activityDb = Join-Path $outputDir "activity.db"
$probeDb = Join-Path $outputDir "probe.db"
$factText = "Larkspur ships its smoke build every Friday"
$factProject = Join-Path $env:USERPROFILE "Projects\Larkspur"
Expect "fresh_facts.no_activity_db" (-not (Test-Path $activityDb)) $activityDb
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
$hookCmd = $null
if (Test-Path $claudeSettings) {
    $hookCmd = @(((Get-Content $claudeSettings -Raw) | ConvertFrom-Json).hooks.SessionStart |
        ForEach-Object { $_.hooks } | ForEach-Object { $_.command }) | Select-Object -First 1
}
if (-not $py) {
    Check "fresh_facts.delivered" "SKIP" "no python on PATH to write the fact store"
} elseif (-not $hookCmd) {
    Check "fresh_facts.delivered" "FAIL" "no SessionStart hook registered by the silent install"
} else {
    $hadOutputDir = Test-Path $outputDir
    $hadProjects = Test-Path (Join-Path $env:USERPROFILE "Projects")
    New-Item -ItemType Directory -Force -Path $outputDir, $factProject | Out-Null
    $seed = Join-Path $OutDir "seed_fact.py"
    Set-Content -Encoding UTF8 $seed @'
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1])
conn.execute("CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY AUTOINCREMENT, entity TEXT NOT NULL, fact TEXT NOT NULL, valid_from REAL, source_event_ids TEXT, confidence REAL DEFAULT 0.5, created_at REAL NOT NULL DEFAULT 0, UNIQUE(entity, fact))")
conn.execute("INSERT INTO facts (entity, fact, valid_from, confidence, created_at) VALUES (?, ?, ?, 0.9, ?)", ("Larkspur", sys.argv[2], time.time() - 3600, time.time()))
conn.commit()
conn.close()
'@
    & $py $seed $probeDb $factText
    $bash = (Get-Command bash -ErrorAction SilentlyContinue).Source
    $payload = @{ hook_event_name = "SessionStart"; session_id = "install-smoke-facts"; cwd = $factProject } | ConvertTo-Json -Compress
    $factOut = $payload | & $bash -c $hookCmd 2>&1 | Out-String
    $code = $LASTEXITCODE
    Set-Content (Join-Path $OutDir "hook-fresh-facts.txt") $factOut
    Expect "fresh_facts.hook_exit" ($code -eq 0) "exit $code"
    Expect "fresh_facts.delivered" ($factOut -match [regex]::Escape($factText)) ("{0} chars on stdout; see hook-fresh-facts.txt" -f $factOut.Length)
    Expect "fresh_facts.still_no_activity_db" (-not (Test-Path $activityDb)) "the hook must not create the activity store"
    # Leave the profile as the install left it for the first-launch steps.
    # Only what this step created is removed.
    Remove-Item -Force $probeDb -ErrorAction SilentlyContinue
    Remove-Item -Force $factProject -ErrorAction SilentlyContinue
    if (-not $hadProjects) { Remove-Item -Force (Join-Path $env:USERPROFILE "Projects") -ErrorAction SilentlyContinue }
    if (-not $hadOutputDir -and -not (Get-ChildItem -Force $outputDir -ErrorAction SilentlyContinue)) {
        Remove-Item -Force $outputDir -ErrorAction SilentlyContinue
    }
}

# ── 2. First launch: welcome dialog ────────────────────────────────────────
$launch = Get-Date
$daemon = Start-Process -FilePath $exe -PassThru
$dlgAt = Wait-Until { (Find-Window "*Welcome*") -ne [IntPtr]::Zero } 90
if ($dlgAt -ge 0) {
    Check "first_run.welcome_dialog_shown" "PASS" ("after {0:N1}s" -f $dlgAt)
    Start-Sleep -Seconds 3
    Save-Screenshot "01-welcome-dialog"
    # What a stranger has before clicking Get Started: the dialog must not hold
    # capture or the MCP server back (cp-first-run-dialog-blocks-capture). Both
    # checks only count while the dialog is still on screen.
    $openPortAt = Wait-Until { Port-Open 8420 } 120
    $stillOpen = (Find-Window "*Welcome*") -ne [IntPtr]::Zero
    Expect "first_run.mcp_up_while_dialog_open" ($openPortAt -ge 0 -and $stillOpen) `
        ("port 8420 open after {0:N1}s with the dialog untouched; dialog still open: {1}" -f $openPortAt, $stillOpen)
    $sightAt = Wait-Until { (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "Sight module started" -Quiet) } 60
    $stillOpen = (Find-Window "*Welcome*") -ne [IntPtr]::Zero
    Expect "first_run.capture_started_while_dialog_open" ($sightAt -ge 0 -and $stillOpen) `
        ("'Sight module started' logged; dialog still open: {0}" -f $stillOpen)
    # Consent: the tray icon (Pause Capture, Quit) must be up before the
    # dialog that says capture is running. Two signals: pystray's tray window
    # exists now, and "Tray icon visible" was logged before the dialog opened.
    $trayWins = [Smoke.Win]::TrayWindows("ContextPulse")
    $log = if (Test-Path $logFile) { @(Get-Content $logFile) } else { @() }
    $iTray = [Array]::FindIndex([string[]]$log, [Predicate[string]]{ param($l) $l -match "Tray icon visible" })
    $iDlg = [Array]::FindIndex([string[]]$log, [Predicate[string]]{ param($l) $l -match "showing welcome dialog" })
    $stillOpen = (Find-Window "*Welcome*") -ne [IntPtr]::Zero
    Expect "first_run.tray_icon_up_while_dialog_open" ($trayWins -ge 1 -and $iTray -ge 0 -and $iDlg -gt $iTray -and $stillOpen) `
        ("tray windows: {0}; log line of 'Tray icon visible': {1}, of the dialog: {2}; dialog still open: {3}" -f $trayWins, $iTray, $iDlg, $stillOpen)
    $dlgLines = if (Test-Path $logFile) { Select-String -Path $logFile -Pattern "First run|Sight module started|MCP server started|Tray icon visible" | ForEach-Object Line } else { @() }
    Check "first_run.startup_order" "INFO" (($dlgLines | Select-Object -First 6) -join " || ")
    $h = Find-Window "*Welcome*"
    [void][Smoke.Win]::PostMessage($h, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)  # WM_CLOSE = Get Started
    $gone = Wait-Until { (Find-Window "*Welcome*") -eq [IntPtr]::Zero } 15
    Expect "first_run.welcome_dialog_dismissed" ($gone -ge 0)
} else {
    [Smoke.Win]::Scan()
    Check "first_run.welcome_dialog_shown" "FAIL" ("no window titled *Welcome* in 90s; visible: " + ([Smoke.Win]::Titles -join " | "))
    Save-Screenshot "01-no-welcome-dialog"
    $crash = Find-Window "Unhandled exception*"
    if ($crash -ne [IntPtr]::Zero) {
        $text = [Smoke.Win]::ChildText($crash)
        Set-Content (Join-Path $OutDir "unhandled-exception.txt") $text
        Check "first_run.unhandled_exception" "FAIL" (($text -replace "\s+", " ").Trim())
    }
}
Expect "first_run.marker_written" (Test-Path (Join-Path $appData ".first_run_complete"))

# ── 3. MCP endpoint and its token ──────────────────────────────────────────
$portAt = Wait-Until { Port-Open 8420 } 120
Expect "mcp.port_listening" ($portAt -ge 0) ("127.0.0.1:8420 after {0:N1}s from dialog close" -f $portAt)
$tokenFile = Join-Path $appData "mcp_token"
$tokAt = Wait-Until { Test-Path $tokenFile } 30
Expect "mcp.token_file_created" ($tokAt -ge 0) $tokenFile
$token = if (Test-Path $tokenFile) { (Get-Content $tokenFile -Raw).Trim() } else { "" }
Expect "mcp.token_format" ($token -like "cpmcp_*") ("prefix " + ($token.Substring(0, [Math]::Min(6, $token.Length))))
$mcpEntry = Our-McpEntry
Expect "mcp.claude_json_key_matches" ($mcpEntry -and $mcpEntry.headers.Authorization -eq "Bearer $token") "the key the installer wrote to ~/.claude.json is the one the server checks"
$acl = (icacls $tokenFile 2>&1) -join " "
Check "mcp.token_acl" "INFO" $acl

$uri = "http://127.0.0.1:8420/mcp"
$init = @{ jsonrpc = "2.0"; id = 1; method = "initialize"; params = @{
        protocolVersion = "2025-06-18"; capabilities = @{}; clientInfo = @{ name = "install-smoke"; version = "0" } } } | ConvertTo-Json -Depth 5 -Compress
$hdr = @{ Accept = "application/json, text/event-stream" }
function Mcp-Post($body, $headers) {
    try {
        Invoke-WebRequest -Uri $uri -Method Post -Body $body -ContentType "application/json" -Headers $headers -SkipHttpErrorCheck -TimeoutSec 30
    } catch {
        [pscustomobject]@{ StatusCode = 0; Content = "$_"; Headers = @{} }
    }
}
$r = Mcp-Post $init $hdr
Expect "mcp.no_token_refused" ($r.StatusCode -eq 401) "HTTP $($r.StatusCode)"
$r = Mcp-Post $init ($hdr + @{ Authorization = "Bearer cpmcp_wrong" })
Expect "mcp.wrong_token_refused" ($r.StatusCode -eq 401) "HTTP $($r.StatusCode)"
$auth = $hdr + @{ Authorization = "Bearer $token" }
$r = Mcp-Post $init $auth
$ok = $r.StatusCode -eq 200 -and "$($r.Content)" -match "serverInfo"
$flat = "$($r.Content)" -replace "\s+", " "
Expect "mcp.initialize_with_token" $ok ("HTTP $($r.StatusCode) " + $flat.Substring(0, [Math]::Min(200, $flat.Length)))
$session = "$($r.Headers['mcp-session-id'])"
if ($ok) {
    $auth2 = $auth + @{ "mcp-session-id" = $session }
    [void](Mcp-Post '{"jsonrpc":"2.0","method":"notifications/initialized"}' $auth2)
    $r = Mcp-Post '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' $auth2
    $names = [regex]::Matches("$($r.Content)", '"name"\s*:\s*"([^"]+)"') | ForEach-Object { $_.Groups[1].Value }
    Expect "mcp.tools_list" ($r.StatusCode -eq 200 -and $names.Count -gt 0) "$($names.Count) tools: $(($names | Select-Object -First 8) -join ', ')"
    # First useful answer: the recall tool an agent calls for "what am I doing".
    # Retried until it returns non-error text, so the clock stops at the first
    # answer the installed build can actually give.
    if ($names -contains "context_at") {
        $call = '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"context_at","arguments":{"when":"now"}}}'
        $answer = $null
        $answerAt = Wait-Until {
            $cr = Mcp-Post $call $auth2
            $body = "$($cr.Content)"
            if ($cr.StatusCode -eq 200 -and $body -match '"result"' -and $body -notmatch '"isError"\s*:\s*true' -and $body -match '"text"\s*:\s*"[^"]{20,}') {
                $script:answer = $body; return $true
            }
            return $false
        } 120 2000
        if ($answerAt -ge 0) {
            $secs = $firstValueClock.Elapsed.TotalSeconds
            Check "first_value.seconds" "INFO" ("{0:F0} s from installer start to the first context_at answer (incl. install, welcome dialog, harness waits)" -f $secs)
            $flatA = ($answer -replace "\s+", " ")
            Check "first_value.answer" "INFO" $flatA.Substring(0, [Math]::Min(240, $flatA.Length))
        } else {
            Check "first_value.seconds" "FAIL" "context_at returned no usable answer within 120 s of tools/list"
        }
    } else {
        Check "first_value.seconds" "FAIL" "context_at is not in tools/list, so no recall answer to time"
    }
}

# ── 4. Data dirs from first run ────────────────────────────────────────────
Expect "first_run.appdata_dir" (Test-Path $appData) $appData
Expect "first_run.output_dir" (Test-Path $outputDir) "$outputDir (a folder named 'screenshots' in the home dir)"
Expect "first_run.log_file" (Test-Path $logFile) $logFile
Check "first_run.appdata_contents" "INFO" ((Get-ChildItem $appData -Force -Name) -join ", ")

# ── 5. Stays up; a second launch does not disturb it ───────────────────────
$procs = CP-Processes
$daemonProc = $procs | Where-Object { $_.CommandLine -notmatch "--mcp-server" } | Select-Object -First 1
$mcpProc = $procs | Where-Object { $_.CommandLine -match "--mcp-server" } | Select-Object -First 1
Check "daemon.processes" "INFO" (($procs | ForEach-Object { "$($_.ProcessId):$($_.CommandLine)" }) -join " || ")
$second = Start-Process -FilePath $exe -PassThru
$secondExit = $second.WaitForExit(30000)
Expect "daemon.second_launch_exits" $secondExit "exit code $(if ($secondExit) { $second.ExitCode } else { 'still running after 30s' })"
if (-not $secondExit) { Stop-Process -Id $second.Id -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds $StayUpSeconds
$alive = Get-Process -Id $daemonProc.ProcessId -ErrorAction SilentlyContinue
$mcpAlive = if ($mcpProc) { Get-Process -Id $mcpProc.ProcessId -ErrorAction SilentlyContinue } else { $null }
Expect "daemon.alive_after_${StayUpSeconds}s" ([bool]$alive) "pid $($daemonProc.ProcessId)"
Expect "daemon.mcp_child_alive_after_${StayUpSeconds}s" ([bool]$mcpAlive) "pid $($mcpProc.ProcessId)"
Expect "daemon.mcp_still_answers" ((Mcp-Post $init $auth).StatusCode -eq 200)
Save-Screenshot "02-running"

# ── 6. Auto-context from the installed build ───────────────────────────────
$out = & $cli -m contextpulse_core.auto_context install --yes 2>&1 | Out-String
Expect "auto_context.install_exit" ($LASTEXITCODE -eq 0) ($out -split "`n" | Select-Object -Last 3 | Out-String).Trim()
$settings = if (Test-Path $claudeSettings) { Get-Content $claudeSettings -Raw } else { "" }
Copy-Item $claudeSettings (Join-Path $OutDir "claude-settings-after-install.json") -ErrorAction SilentlyContinue
$cmds = @()
if ($settings) {
    $j = $settings | ConvertFrom-Json
    foreach ($ev in "SessionStart", "UserPromptSubmit") {
        $cmds += @($j.hooks.$ev | ForEach-Object { $_.hooks } | ForEach-Object { $_.command })
    }
}
$cliPosix = $cli -replace "\\", "/"
Expect "auto_context.hooks_registered" ($cmds.Count -eq 2 -and ($cmds | Where-Object { $_ -like "*$cliPosix*" }).Count -eq 2) ($cmds -join " | ")
if ($cmds.Count) {
    $bash = (Get-Command bash -ErrorAction SilentlyContinue).Source
    foreach ($ev in "SessionStart", "UserPromptSubmit") {
        $payload = @{ hook_event_name = $ev; session_id = "install-smoke"; cwd = $env:USERPROFILE; prompt = "what am I working on" } | ConvertTo-Json -Compress
        $t = [Diagnostics.Stopwatch]::StartNew()
        $hookOut = $payload | & $bash -c $cmds[0] 2>&1 | Out-String
        $code = $LASTEXITCODE
        Expect "auto_context.hook_runs_$ev" ($code -eq 0) ("exit $code in {0} ms; {1} chars on stdout" -f $t.ElapsedMilliseconds, $hookOut.Length)
        if ($hookOut.Trim()) { Set-Content (Join-Path $OutDir "hook-$ev.txt") $hookOut }
    }
    $st = & $cli -m contextpulse_core.auto_context status 2>&1 | Out-String
    Check "auto_context.status" "INFO" (($st -replace "\s+", " ").Trim())
}

# ── 7. Voice: module start, model download, transcription ──────────────────
if (-not (Test-Path $logFile)) { $VoiceTimeoutSeconds = 1 }  # no daemon log: nothing to wait for
$voiceAt = Wait-Until { (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "VoiceModule started|Whisper model loaded|Failed to download model|Voice.*(failed|error)" -Quiet) } $VoiceTimeoutSeconds 2000
$voiceLines = if (Test-Path $logFile) { Select-String -Path $logFile -Pattern "Voice|Whisper|model|Audio device" | ForEach-Object Line } else { @() }
Check "voice.log_lines" "INFO" (($voiceLines | Select-Object -First 12) -join " || ")
$loaded = (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "Whisper model loaded" -Quiet)
Expect "voice.model_loaded" $loaded ("first voice log result after {0:N0}s" -f $voiceAt)
$modelDir = Get-ChildItem (Join-Path $appData "voice\models") -Directory -ErrorAction SilentlyContinue
$modelMb = ($modelDir | Get-ChildItem -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1MB
Check "voice.model_on_disk" $(if ($modelMb -gt 50) { "PASS" } else { "FAIL" }) ("{0} ({1:N0} MB)" -f (($modelDir | ForEach-Object Name) -join ","), $modelMb)
# The wait above ends at the FIRST voice line ("Whisper model loaded"). The module
# logs "VoiceModule started" after it, once the overlay and hotkey listener are up
# (about 1 s later on run 46363357952), so wait for that line or a start failure
# rather than reading the log in the same instant.
$startWait = if ($loaded) { 60 } else { 1 }
$startAt = Wait-Until { (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "VoiceModule started|Voice module failed to start" -Quiet) } $startWait 500
$startLine = if (Test-Path $logFile) { Select-String -Path $logFile -Pattern "VoiceModule started|Voice module failed to start" | Select-Object -First 1 | ForEach-Object Line } else { "" }
$started = [bool]($startLine -match "VoiceModule started")
Expect "voice.module_started" $started $(if ($startLine) { "{0} (+{1:N1}s after model load)" -f $startLine, $startAt } else { "no start line within {0}s of model load" -f $startWait })
# A first-time model download must be announced, or the first dictation looks
# dead. The "Downloading" notice is raised while the welcome dialog is still
# open, so it is queued until the tray is up (a "ready" notice may replace it).
$dlNotice = (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "Tray notice (shown|queued until the tray is visible): Downloading voice model" -Quiet)
Expect "voice.download_notice_raised" $dlNotice "a 'Downloading voice model' tray notice was raised on the first voice start"
$readyAt = Wait-Until { (Test-Path $logFile) -and (Select-String -Path $logFile -Pattern "Tray notice shown: Voice dictation ready" -Quiet) } 60
$noticeLines = if (Test-Path $logFile) { Select-String -Path $logFile -Pattern "Tray notice" | ForEach-Object Line } else { @() }
Expect "voice.ready_notice_shown" ($readyAt -ge 0) (($noticeLines | Select-Object -First 6) -join " || ")

$wav = Join-Path $OutDir "speech.wav"
$phrase = "The quick brown fox jumps over the lazy dog."
try {
    Add-Type -AssemblyName System.Speech
    $synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
    $fmt = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
    $synth.SetOutputToWaveFile($wav, $fmt); $synth.Speak($phrase); $synth.Dispose()
} catch { Check "voice.wav_generated" "SKIP" "System.Speech unavailable: $_" }
if (Test-Path $wav) {
    $t = [Diagnostics.Stopwatch]::StartNew()
    $txt = & $cli --transcribe $wav 2>&1 | Out-String
    $code = $LASTEXITCODE
    $words = @("quick", "brown", "fox", "lazy", "dog") | Where-Object { $txt -match $_ }
    Expect "voice.transcribe_wav" ($code -eq 0 -and $words.Count -ge 4) ("exit $code in {0:N1}s, {1}/5 words: {2}" -f $t.Elapsed.TotalSeconds, $words.Count, ($txt -replace "\s+", " ").Trim())
}

# ── 8. Uninstall ───────────────────────────────────────────────────────────
Save-Screenshot "03-before-uninstall"
foreach ($f in @($logFile, (Join-Path $outputDir "mcp_server.log"), (Join-Path $outputDir "contextpulse_crash.log"))) {
    if (Test-Path $f) { Copy-Item $f $OutDir }
}
$uninst = Join-Path $installDir "unins000.exe"
$p = Start-Process -FilePath $uninst -PassThru -Wait -ArgumentList @(
    "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$OutDir\uninstall.log`"")
# unins000.exe hands off to a copy of itself in %TEMP%; wait for the files.
$doneAt = Wait-Until { -not (Test-Path $exe) } 120
Expect "uninstall.exit_code" ($p.ExitCode -eq 0) "exit $($p.ExitCode)"
Expect "uninstall.program_files_removed" ($doneAt -ge 0) ("remaining: " + ((Get-ChildItem $installDir -Recurse -Force -Name -ErrorAction SilentlyContinue) -join ", "))
Start-Sleep -Seconds 3
Expect "uninstall.processes_gone" ((CP-Processes).Count -eq 0) (((CP-Processes) | ForEach-Object Name) -join ",")
Expect "uninstall.port_closed" (-not (Port-Open 8420))
Expect "uninstall.autostart_removed" (-not (Get-ItemProperty $runKey -ErrorAction SilentlyContinue).ContextPulse)
$lnk = Get-ChildItem "$env:APPDATA\Microsoft\Windows\Start Menu\Programs" -Recurse -Filter "ContextPulse*.lnk" -ErrorAction SilentlyContinue
Expect "uninstall.start_menu_removed" ($lnk.Count -eq 0)
$after = if (Test-Path $claudeSettings) { Get-Content $claudeSettings -Raw } else { "" }
Copy-Item $claudeSettings (Join-Path $OutDir "claude-settings-after-uninstall.json") -ErrorAction SilentlyContinue
Expect "uninstall.auto_context_hooks_removed" ($after -notmatch "contextpulse_core\.auto_context") "a hook left behind points Claude Code at a deleted exe on every prompt"
Expect "uninstall.mcp_entry_removed" (-not (Our-McpEntry)) "an entry left behind points Claude Code at a server that is gone"
Check "uninstall.user_data_kept" "INFO" ("{0}: {1}; {2}: {3}" -f $appData, (Test-Path $appData), $outputDir, (Test-Path $outputDir))

$results | ConvertTo-Json -Depth 3 | Set-Content (Join-Path $OutDir "summary.json") -Encoding utf8
$fails = @($results | Where-Object status -eq "FAIL")
"`n{0} checks: {1} PASS, {2} FAIL, {3} SKIP, {4} INFO" -f $results.Count, `
    @($results | Where-Object status -eq "PASS").Count, $fails.Count, `
    @($results | Where-Object status -eq "SKIP").Count, @($results | Where-Object status -eq "INFO").Count | Write-Host
if ($env:GITHUB_STEP_SUMMARY) {
    $md = @("| status | check | detail |", "|---|---|---|")
    $md += $results | ForEach-Object { "| $($_.status) | $($_.check) | $(($_.detail -replace '\|', '/') ) |" }
    $md -join "`n" | Add-Content $env:GITHUB_STEP_SUMMARY
}
exit $fails.Count
