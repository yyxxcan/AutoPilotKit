; GenshinMultiAccountTool - Inno Setup 瀹夎鑴氭湰
; 浣跨敤鍓嶈鍏堟墽琛?build_onedir.py 鐢熸垚 dist_onedir 鐩綍
; 瀹夎鍖呯粨鏋? exe + tesseract-ocr + 閰嶇疆鏂囦欢锛堝叾浠栧叏閮ㄥ祵鍏?exe锛?
#define MyAppName "GenshinMultiAccountTool"
#define MyAppVersion "1.1.8"
#define MyAppPublisher "GenshinAutoTool"
#define MyAppURL ""
#define MyAppExeName "GenshinMultiAccountTool.exe"

[Setup]
; 绛惧悕淇℃伅
AppId={{A1B2C3D4-E5F6-7890-ABCD-EF1234567890}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}

; 瀹夎璺緞锛堟敮鎸佽嚜瀹氫箟锛?
DefaultDirName={autopf}\{#MyAppName}
DisableDirPage=no
DefaultGroupName={#MyAppName}

; 杈撳嚭
OutputDir=.\dist_installer
OutputBaseFilename={#MyAppName}_Setup_v{#MyAppVersion}
SetupIconFile=icon.ico
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern

; 鏋舵瀯锛?2/64 浣嶉€氱敤锛?ArchitecturesInstallIn64BitMode=x64compatible

; 瑕佹眰绠＄悊鍛樻潈闄愶紙鍐欏叆 Program Files 闇€瑕侊級
PrivilegesRequired=admin

; 鐗堟湰淇℃伅
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
; ==== 涓荤▼搴忥紙鍗曟枃浠?exe锛屾墍鏈?Python 浠ｇ爜鍜屼緷璧栧凡宓屽叆锛?===
Source: "dist_onedir\{#MyAppName}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion

; ==== tesseract-ocr 寮曟搸锛堜綋绉繃澶э紝淇濈暀涓虹嫭绔嬬洰褰曪級====
Source: "dist_onedir\{#MyAppName}\tesseract-ocr\*"; DestDir: "{app}\tesseract-ocr"; Flags: ignoreversion recursesubdirs createallsubdirs

; ==== 閰嶇疆鏂囦欢锛氫粎棣栨瀹夎鏃跺鍒讹紙鍗囩骇涓嶈鐩栧凡鏈夌敤鎴锋暟鎹級====
Source: "dist_onedir\{#MyAppName}\config.json"; DestDir: "{app}"; Flags: ignoreversion onlyifdoesntexist
Source: "dist_onedir\{#MyAppName}\scheduler_config.json"; DestDir: "{app}"; Flags: ignoreversion onlyifdoesntexist

[Icons]
; 寮€濮嬭彍鍗曞揩鎹锋柟寮?Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"

; 妗岄潰蹇嵎鏂瑰紡锛堢敤鎴峰彲閫夛級
Name: "{commondesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
; 瀹夎瀹屾垚鍚庡彲閫夊惎鍔ㄧ▼搴?Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Registry]
; 鍐欏叆娉ㄥ唽琛ㄤ互渚?Windows 璁剧疆 鈫?搴旂敤 涓樉绀哄苟姝ｅ父鍗歌浇
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: string; ValueName: "DisplayName"; ValueData: "{#MyAppName}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: string; ValueName: "DisplayVersion"; ValueData: "{#MyAppVersion}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: string; ValueName: "Publisher"; ValueData: "{#MyAppPublisher}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: string; ValueName: "UninstallString"; ValueData: "{uninstallexe}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: string; ValueName: "DisplayIcon"; ValueData: "{app}\{#MyAppExeName}"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: dword; ValueName: "NoModify"; ValueData: "$00000001"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: dword; ValueName: "NoRepair"; ValueData: "$00000001"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppName}"; \
    ValueType: dword; ValueName: "EstimatedSize"; ValueData: "$00007A12"; Flags: uninsdeletekey

[UninstallDelete]
; 娓呯悊绋嬪簭鐢熸垚鐨勬暟鎹枃浠讹紙logs 绛夎繍琛屾椂鐢熸垚鐨勬枃浠讹級
Type: filesandordirs; Name: "{app}\logs"
Type: files; Name: "{app}\*.log"

[Code]
function InitializeSetup: Boolean;
begin
  Result := True;
end;


