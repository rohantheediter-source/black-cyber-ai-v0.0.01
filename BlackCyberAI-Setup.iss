; Black Cyber AI — Public Windows Installer Script (Inno Setup 6)
; Installs per-user under {localappdata}\Programs\BlackCyberAI so config/api_keys.json,
; memory/, and logs/ remain writable without requiring Administrator elevation.

#define MyAppName "Black Cyber AI"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "Black Cyber AI"
#define MyAppURL "https://github.com/rohantheediter-source/black-cyber-ai-v0.0.01"
#define MyAppExeName "BlackCyberAI.exe"

[Setup]
AppId={{8D6B2A1E-5B7C-4D3A-9C1F-3F4E5B6C7D8E}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\Programs\BlackCyberAI
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
LicenseFile=LICENSE
OutputDir=..\..\Windows EXE File
OutputBaseFilename=BlackCyberAI-Setup
SetupIconFile=config\bcai.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist_public\BlackCyberAI\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "__pycache__,*.pyc,config\api_keys.json,config\certs\*,memory\long_term.json,memory\routines.json,memory\tasks\*,logs\*,downloads\*,screenshots\*,reports\*,uploads\*"

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
