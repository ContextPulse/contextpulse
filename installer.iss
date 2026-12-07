; ContextPulse Windows Installer -- Inno Setup 6 script
; Packs the PyInstaller onedir output (dist\ContextPulse\) into one setup exe.
; Build with scripts\build_windows_installer.ps1, which passes the version:
;   ISCC.exe /DMyAppVersion=0.1.5 installer.iss
;
; Installs per-user (no admin): %LOCALAPPDATA%\Programs\ContextPulse by default.
; Silent install for scripted tests / deployment:
;   ContextPulseSetup-<ver>.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /DIR="C:\path" /MERGETASKS="!autostart"
; Silent uninstall:
;   "<dir>\unins000.exe" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
;
; Installed programs:
;   ContextPulse.exe     tray daemon (capture + its own MCP server on 127.0.0.1:8420)
;   ContextPulseCLI.exe  console twin: --license-status, --activate-license FILE

#define MyAppName "ContextPulse"
#ifndef MyAppVersion
  #define MyAppVersion "0.1.5"
#endif
#define MyAppPublisher "Jerard Ventures LLC"
#define MyAppURL "https://contextpulse.ai"
#define MyAppExeName "ContextPulse.exe"
#define MyCliExeName "ContextPulseCLI.exe"

[Setup]
AppId={{A3F7E2B1-6D4C-4E8A-B2C1-5D9F3A7E1B3C}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
VersionInfoVersion={#MyAppVersion}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; Pages that ask nothing are skipped (target fn-cooper-setup-steps). The install
; is per-user, so there is no folder to choose (/DIR= still sets one for scripted
; installs); the Ready page only repeated the task choices. The Tasks page is now
; last, and CurPageChanged below labels its button Install. Setup closes when
; it finishes and ContextPulse starts itself (see [Run]); its welcome dialog is
; the "done" a stranger sees. Inno still shows the Finished page if a restart is
; needed.
DisableDirPage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
OutputDir=installer_output
OutputBaseFilename=ContextPulseSetup-{#MyAppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
CloseApplications=no
RestartApplications=no
SetupIconFile=assets\contextpulse.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
; The disclosure (what is captured, what leaves this PC, how to pause or quit) is
; shown on the Tasks page above the choices it explains, not on a page of its own
; (target fn-cooper-setup-steps: one Next fewer). See InitializeWizard below; the
; text is assets\installer-info-before.txt, carried as a dontcopy file. A larger
; wizard keeps both the text and the four choices readable.
WizardSizePercent=120,150

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
; The Tasks page is the last before installing and its button reads Install
; (CurPageChanged), so the default "then click Next." would name a button that
; is not there.
SelectTasksLabel2=Select the additional tasks you would like Setup to perform while installing [name], then click Install.

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "autostart"; Description: "Start ContextPulse when Windows starts"; GroupDescription: "Startup:"
; Auto-context: on by default. Unticking it, or /MERGETASKS="!autocontext", leaves
; Claude Code's settings alone. Inno remembers the choice on upgrade.
Name: "autocontext"; Description: "Tell Claude Code sessions what you are working on (auto-context). A short block of recent screen text, activity and distilled facts is sent to your AI provider with each prompt"; GroupDescription: "Claude Code:"
; Recall tools: on by default, so Claude Code can answer from ContextPulse with no
; hand-edited ~/.claude.json. Before 2026-12-06 the only route was the welcome
; dialog's "Copy MCP config" button and a paste into that file.
Name: "mcpclaude"; Description: "Let Claude Code use the ContextPulse recall tools (adds a ""contextpulse"" server with this PC's local access key to ~/.claude.json). What a tool returns is sent to your AI provider when Claude Code calls it"; GroupDescription: "Claude Code:"

[Files]
; Everything PyInstaller produced: both exes and the shared _internal\ folder.
Source: "dist\ContextPulse\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; AGPL-3.0: the licence text and notices travel with the binary.
Source: "LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "NOTICE"; DestDir: "{app}"; DestName: "NOTICE.txt"; Flags: ignoreversion
Source: "THIRD_PARTY_LICENSES.md"; DestDir: "{app}"; Flags: ignoreversion
; The install-time disclosure, read into the Tasks page; never installed.
Source: "assets\installer-info-before.txt"; Flags: dontcopy

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Auto-start on login (current user only, no admin needed)
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "ContextPulse"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: autostart

[Run]
; Register the auto-context hook in ~/.claude/settings.json. --respect-opt-out: a
; user who ran `auto_context uninstall` is not opted back in by an upgrade.
Filename: "{app}\{#MyCliExeName}"; Parameters: "-m contextpulse_core.auto_context install --yes --respect-opt-out"; StatusMsg: "Adding auto-context to Claude Code..."; Flags: runhidden waituntilterminated; Tasks: autocontext
; Add the "contextpulse" MCP server to ~/.claude.json (merge, atomic replace, one
; backup; contextpulse_sight.setup.setup_client). Creates the access key if this is
; the first run, so the daemon started below serves the same key.
Filename: "{app}\{#MyCliExeName}"; Parameters: "-m contextpulse_sight.setup install claude-code"; WorkingDir: "{app}"; StatusMsg: "Adding the recall tools to Claude Code..."; Flags: runhidden waituntilterminated; Tasks: mcpclaude
; Start ContextPulse once installed. Not `postinstall`: that flag is a checkbox
; on the Finished page, which is disabled, so the entry would never run.
; skipifsilent keeps scripted installs unchanged.
Filename: "{app}\{#MyAppExeName}"; StatusMsg: "Starting ContextPulse..."; Flags: nowait skipifsilent runasoriginaluser

[Code]
procedure StopRunningCopies();
var
  ResultCode: Integer;
begin
  // The tray daemon and its MCP server child are both ContextPulse.exe.
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/f /im {#MyAppExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/f /im {#MyCliExeName}', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure InitializeWizard();
var
  Disclosure: TNewMemo;
  DisclosureText: AnsiString;
  Bottom: Integer;
begin
  // Put the disclosure on the Tasks page, above the choices, so a stranger reads
  // what is captured and what leaves the PC on the page where they consent to it.
  // It used to be an Information page of its own, which cost one more Next.
  // A missing file must fail the install loudly rather than show an empty box.
  ExtractTemporaryFile('installer-info-before.txt');
  if not LoadStringFromFile(ExpandConstant('{tmp}\installer-info-before.txt'), DisclosureText) then
    RaiseException('installer-info-before.txt could not be read');
  Bottom := WizardForm.TasksList.Top + WizardForm.TasksList.Height;
  Disclosure := TNewMemo.Create(WizardForm);
  Disclosure.Name := 'DisclosureMemo';
  Disclosure.Parent := WizardForm.SelectTasksPage;
  Disclosure.Left := WizardForm.TasksList.Left;
  Disclosure.Width := WizardForm.TasksList.Width;
  Disclosure.Top := WizardForm.SelectTasksLabel.Top;
  // Two fifths for the text (it scrolls), three fifths for the choices, so all
  // four tasks, the recall-tools opt-out last, show without scrolling (smoke
  // screenshot 00-installer-first-page, run 47800998278, hid the fourth at 11/20).
  Disclosure.Height := (Bottom - Disclosure.Top) * 2 div 5;
  Disclosure.ReadOnly := True;
  Disclosure.ScrollBars := ssVertical;
  Disclosure.WordWrap := True;
  Disclosure.Text := String(DisclosureText);
  WizardForm.SelectTasksLabel.Top := Disclosure.Top + Disclosure.Height + ScaleY(8);
  WizardForm.TasksList.Top := WizardForm.SelectTasksLabel.Top + WizardForm.SelectTasksLabel.Height + ScaleY(4);
  WizardForm.TasksList.Height := Bottom - WizardForm.TasksList.Top;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  // DisableReadyPage=yes does not relabel the new last page's Next button
  // (Inno Setup help, DisableReadyPage), so a stranger would not know that
  // clicking it starts the install. The Finished page keeps its own caption.
  if CurPageID = wpSelectTasks then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonInstall)
  else if CurPageID = wpFinished then
    WizardForm.NextButton.Caption := SetupMessage(msgButtonFinish)
  else
    WizardForm.NextButton.Caption := SetupMessage(msgButtonNext);
end;

function InitializeSetup(): Boolean;
begin
  // Upgrade in place: a running copy would hold its DLLs open.
  StopRunningCopies();
  Result := True;
end;

function InitializeUninstall(): Boolean;
begin
  // Otherwise files in use survive the uninstall.
  StopRunningCopies();
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  ResultCode: Integer;
begin
  // Auto-context registers "<app>\ContextPulseCLI.exe -m contextpulse_core.auto_context hook"
  // in ~/.claude/settings.json. Left there, Claude Code runs a deleted exe on every
  // session and prompt. Remove only our hook, while the exe still exists. A failure
  // here must not block the uninstall. --app-uninstall: removing the app is not
  // the user declining auto-context, so a later reinstall adds it again.
  // The MCP entry likewise points Claude Code at a server that is gone; only an
  // entry for this install's endpoint (127.0.0.1:8420) is removed.
  if CurUninstallStep = usUninstall then
  begin
    Exec(ExpandConstant('{app}\{#MyCliExeName}'), '-m contextpulse_core.auto_context uninstall --app-uninstall',
      '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    // Working dir {app}: setup refuses a config path under the current directory,
    // so a current directory above the home folder would refuse ~/.claude.json.
    Exec(ExpandConstant('{app}\{#MyCliExeName}'), '-m contextpulse_sight.setup uninstall claude-code',
      ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;
