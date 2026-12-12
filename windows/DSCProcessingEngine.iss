#ifndef Bundle
  #error Specificare la cartella della build verificata
#endif
#ifndef Output
  #error Specificare la cartella di destinazione
#endif

[Setup]
AppId={{F3D0C10C-273B-4801-A116-FEE3167C3414}
AppName=DSC Processing Engine
AppVersion=0.5.1
AppVerName=DSC Processing Engine 0.5.1 - Early Access
AppPublisher=Drone Sky Check
AppPublisherURL=https://droneskycheck.it/
DefaultDirName={localappdata}\Programs\DSC Processing Engine EA
DefaultGroupName=Drone Sky Check
DisableDirPage=yes
DisableProgramGroupPage=yes
UsePreviousAppDir=no
Uninstallable=not Portable
CreateUninstallRegKey=not Portable
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0.22000
CloseApplications=no
RestartApplications=no
OutputDir={#Output}
OutputBaseFilename=DSC-Processing-Engine-0.5.1-Early-Access-x64
UninstallDisplayIcon={app}\DSCProcessingEngine.exe
VersionInfoVersion=0.5.1.0
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
LicenseFile={#Bundle}\licenses\Microsoft.txt

[Languages]
Name: "italian"; MessagesFile: "compiler:Languages\Italian.isl"

Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Bundle}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\DSC Processing Engine"; Filename: "{app}\DSCProcessingEngine.exe"; Check: not Portable
Name: "{group}\Guida di DSC Processing Engine"; Filename: "{app}\README.md"; Check: not Portable
Name: "{group}\Licenze di DSC Processing Engine"; Filename: "{app}\THIRD-PARTY-NOTICES.md"; Check: not Portable
Name: "{userdesktop}\DSC Processing Engine"; Filename: "{app}\DSCProcessingEngine.exe"; Tasks: desktopicon; Check: not Portable

[Run]
Filename: "{app}\DSCProcessingEngine.exe"; Description: "{cm:LaunchProgram,DSC Processing Engine}"; Flags: nowait postinstall skipifsilent; Check: not Portable

[Code]
function Portable: Boolean;
begin
  Result := ExpandConstant('{param:PORTABLE|0}') = '1';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target: String;
begin
  Result := '';
  Target := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  if Portable then begin
    if DirExists(Target) then Result := 'Choose a new directory for the portable test.';
  end else if CompareText(Target, ExpandConstant('{localappdata}\Programs\DSC Processing Engine EA')) <> 0 then
    Result := 'Use the default installation directory.';
end;
