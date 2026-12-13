; Inno Setup script. Build: iscc /DMyAppVersion=0.1.0 packaging\installer.iss
#ifndef MyAppVersion
  #define MyAppVersion "0.1.0"
#endif

[Setup]
AppId={{6F1C2B9E-5A4D-4C1B-9E1F-3A7D5C2B8E10}
AppName=Workday Scanner
AppVersion={#MyAppVersion}
AppPublisher=Workday Scanner
DefaultDirName={localappdata}\Programs\Workday Scanner
DefaultGroupName=Workday Scanner
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=WorkdayScanner-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\WorkdayScanner.exe

[Files]
Source: "..\dist\WorkdayScanner\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Workday Scanner"; Filename: "{app}\WorkdayScanner.exe"
Name: "{group}\Uninstall Workday Scanner"; Filename: "{uninstallexe}"
Name: "{userdesktop}\Workday Scanner"; Filename: "{app}\WorkdayScanner.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Run]
Filename: "{app}\WorkdayScanner.exe"; Description: "Launch Workday Scanner"; Flags: nowait postinstall skipifsilent
