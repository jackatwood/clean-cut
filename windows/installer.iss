; Clean Cut for Windows: the setup wizard (Inno Setup 6).
; Built on GitHub by .github/workflows/windows.yml:  iscc /DAppVersion=2.2 windows\installer.iss

#ifndef AppVersion
  #define AppVersion "0.0"
#endif

[Setup]
AppId={{7C1E5B2A-4F7D-4B8E-9C3A-5D2E8F1A0C11}
AppName=Clean Cut
AppVersion={#AppVersion}
AppVerName=Clean Cut {#AppVersion}
AppPublisher=Clean Cut
AppPublisherURL=https://jackatwood.github.io/clean-cut/
AppSupportURL=https://github.com/jackatwood/clean-cut
DefaultDirName={autopf}\Clean Cut
DefaultGroupName=Clean Cut
DisableProgramGroupPage=yes
DisableDirPage=yes
DisableWelcomePage=no
DisableReadyPage=yes
; Installs just for this person, so Windows doesn't ask for an administrator password.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=Output
OutputBaseFilename=Clean-Cut-Setup
SetupIconFile=art\cleancut.ico
UninstallDisplayIcon={app}\CleanCut.exe
UninstallDisplayName=Clean Cut
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
WizardSizePercent=110
WizardImageFile=art\wizard-100.bmp,art\wizard-125.bmp,art\wizard-150.bmp,art\wizard-175.bmp,art\wizard-200.bmp,art\wizard-250.bmp
WizardSmallImageFile=art\small-100.bmp,art\small-125.bmp,art\small-150.bmp,art\small-175.bmp,art\small-200.bmp,art\small-250.bmp
WizardImageStretch=no
CloseApplications=yes

[Messages]
WelcomeLabel1=Welcome to Clean Cut
WelcomeLabel2=Clean Cut mutes the swearing in your movies and keeps everything else.%n%nIt runs on this PC. Nothing is uploaded, and your original movie is never changed.
SelectTasksDesc=Choose where Clean Cut shows up.
SelectTasksLabel2=Pick the shortcuts you want, then click Next to install Clean Cut.
FinishedHeadingLabel=Clean Cut is ready
FinishedLabelNoIcons=Clean Cut is installed. Open it from the Start menu, then drop in a movie.
FinishedLabel=Clean Cut is installed. Open it from the Start menu or the desktop, then drop in a movie.
ClickFinish=Click Finish to close setup.

[Tasks]
Name: "desktopicon"; Description: "Put Clean Cut on the desktop"; GroupDescription: "Shortcuts:"
Name: "contextmenu"; Description: "Add ""Clean with Clean Cut"" when you right-click a movie"; GroupDescription: "Shortcuts:"

[Files]
Source: "..\dist\CleanCut\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Clean Cut"; Filename: "{app}\CleanCut.exe"; Comment: "Mute the swearing in your movies"
Name: "{autodesktop}\Clean Cut"; Filename: "{app}\CleanCut.exe"; Tasks: desktopicon; Comment: "Mute the swearing in your movies"

[Registry]
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mkv\shell\CleanCut"; ValueType: string; ValueName: ""; ValueData: "Clean with Clean Cut"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mkv\shell\CleanCut"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\CleanCut.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mkv\shell\CleanCut\command"; ValueType: string; ValueName: ""; ValueData: """{app}\CleanCut.exe"" ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mp4\shell\CleanCut"; ValueType: string; ValueName: ""; ValueData: "Clean with Clean Cut"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mp4\shell\CleanCut"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\CleanCut.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.mp4\shell\CleanCut\command"; ValueType: string; ValueName: ""; ValueData: """{app}\CleanCut.exe"" ""%1"""; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.m4v\shell\CleanCut"; ValueType: string; ValueName: ""; ValueData: "Clean with Clean Cut"; Tasks: contextmenu; Flags: uninsdeletekey
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.m4v\shell\CleanCut"; ValueType: string; ValueName: "Icon"; ValueData: "{app}\CleanCut.exe"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\SystemFileAssociations\.m4v\shell\CleanCut\command"; ValueType: string; ValueName: ""; ValueData: """{app}\CleanCut.exe"" ""%1"""; Tasks: contextmenu

[Run]
Filename: "{app}\CleanCut.exe"; Description: "Open Clean Cut now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/IM CleanCut.exe /T /F"; Flags: runhidden; RunOnceId: "StopCleanCut"
