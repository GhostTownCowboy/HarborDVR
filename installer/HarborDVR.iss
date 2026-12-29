#define AppName "HarborDVR"
#define AppVersion "0.15.2"
[Setup]
AppId={{C2A5118B-4E2A-4CF6-85F4-69091D779C64}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=GhostTownCowboy
AppPublisherURL=https://github.com/GhostTownCowboy/HarborDVR
DefaultDirName={localappdata}\Programs\HarborDVR
DefaultGroupName=HarborDVR
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputBaseFilename=HarborDVR-Setup-v{#AppVersion}
OutputDir=output
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
AppMutex=Local\HarborDVR.Server.v1
CloseApplications=no
RestartApplications=no
UninstallDisplayIcon={app}\HarborDVR.exe
InfoBeforeFile=before-install.txt

[Tasks]
Name: "autostart"; Description: "Start HarborDVR when I sign in to Windows"

[Files]
Source: "..\dist\HarborDVR\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\docs\*.md"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Start HarborDVR"; Filename: "{app}\HarborDVR.exe"; WorkingDir: "{app}"; Flags: runminimized
Name: "{group}\HarborDVR Web Portal"; Filename: "http://localhost:8090"
Name: "{group}\Uninstall HarborDVR"; Filename: "{uninstallexe}"
Name: "{userstartup}\HarborDVR"; Filename: "{app}\HarborDVR.exe"; WorkingDir: "{app}"; Tasks: autostart; Flags: runminimized

[InstallDelete]
Type: files; Name: "{userstartup}\HarborDVR.lnk"; Tasks: not autostart

[Run]
Filename: "{app}\HarborDVR.exe"; Description: "Start HarborDVR server"; Flags: nowait postinstall skipifsilent runminimized

; No UninstallDelete rules: application data, logs, databases, and media
; are not installed by Setup and are not deleted by the uninstaller.

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  DataDir, AppDir: String;
begin
  Result := '';
  AppDir := ExpandConstant('{app}');
  DataDir := GetEnv('HARBORDVR_DATA');
  if DataDir = '' then
    DataDir := AddBackslash(GetEnv('USERPROFILE')) + 'HarborDVR';
  if (CompareText(RemoveBackslashUnlessRoot(ExpandFileName(AppDir)),
                  RemoveBackslashUnlessRoot(ExpandFileName(DataDir))) = 0) or
     FileExists(AddBackslash(AppDir) + 'dvr.sqlite3') then
    Result := 'Choose an application folder separate from your HarborDVR database and data folder.';
end;
