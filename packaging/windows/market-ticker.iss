; Windows installer for the packaged app (built by scripts/build_app.py; needs Inno Setup 6).
; Per-user install: no administrator rights, nothing outside the user's profile.
; Defines passed by build_app.py: AppVersion, SourceDir, OutputDir, IconFile, ZhTwIsl (optional).

#define AppName "Market Ticker"
#define AppExe "Market Ticker.exe"
#define RunKey "Software\Microsoft\Windows\CurrentVersion\Run"

[Setup]
AppId={{8F3C2A51-6B7E-4C1D-9A2F-3E5B7C9D1A42}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=market-ticker
AppPublisherURL=https://github.com/leon-dulce/market-ticker
DefaultDirName={localappdata}\Programs\{#AppName}
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=MarketTicker-{#AppVersion}-Windows-Setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
#ifdef ZhTwIsl
Name: "zhtw"; MessagesFile: "{#ZhTwIsl}"
#endif
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "autostart"; Description: "登入 Windows 時自動啟動"
Name: "desktopicon"; Description: "建立桌面捷徑"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Registry]
; Same value the app's own switch (admin page) writes, so either can turn it off.
Root: HKCU; Subkey: "{#RunKey}"; ValueType: string; ValueName: "market-ticker"; \
  ValueData: """{app}\{#AppExe}"""; Tasks: autostart

[Run]
Filename: "{app}\{#AppExe}"; Description: "立刻啟動 Market Ticker"; Flags: nowait postinstall skipifsilent

[Code]
const
  QuitFailed = 'Market Ticker 還在執行，沒辦法自動關閉。請在它的系統匣圖示按右鍵選「結束」，再試一次。';

{ Ask a running copy to quit over its single-instance channel and wait until it is gone.
  "--quit" exits 0 when the app stopped or was not running, 1 when it did not stop in time. }
function QuitRunningApp(): Boolean;
var
  ResultCode: Integer;
  Exe: String;
begin
  Exe := ExpandConstant('{app}\{#AppExe}');
  Result := True;
  if FileExists(Exe) then
    Result := Exec(Exe, '--quit', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  { Upgrade: the running copy must stop first, or its files cannot be replaced. }
  Result := '';
  if not QuitRunningApp() then
    Result := QuitFailed;
end;

function InitializeUninstall(): Boolean;
begin
  { Never remove the files of a copy that is still running. }
  Result := QuitRunningApp();
  if not Result then
    MsgBox(QuitFailed, mbError, MB_OK);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  { The login entry may also have been turned on later from the admin page. }
  if CurUninstallStep = usUninstall then
    RegDeleteValue(HKEY_CURRENT_USER, '{#RunKey}', 'market-ticker');
end;
