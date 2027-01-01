; AutoPilotKit - Inno Setup 安装脚本
; 使用前请先执行 build_onedir.py 生成 dist_onedir 目录
; 本文件为 UTF-8 (BOM) 编码，Inno Setup 6/7 均可直接编译
#define MyAppName "AutoPilotKit"
#define MyAppVersion "1.0.05"
#define MyAppPublisher "GenshinAutoTool"
#define MyAppURL ""
#define MyAppExeName "AutoPilotKit.exe"

[Setup]
; 固定 AppId：升级时安装器自动沿用上次安装目录（UsePreviousAppDir），
; 避免老用户升级后 data 目录换位置导致账号配置"看似丢失"
AppId={{F3A7C1D2-4B5E-4C8A-9D21-6E3B7A0C4F18}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}

; 安装路径（支持自定义）
DefaultDirName={autopf}\{#MyAppName}
DisableDirPage=no
UsePreviousAppDir=yes
DefaultGroupName={#MyAppName}

; 输出
OutputDir=.\dist_installer
OutputBaseFilename={#MyAppName}_Setup_v{#MyAppVersion}
SetupIconFile=icon.ico
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern

; 架构：32/64 位通用
ArchitecturesInstallIn64BitMode=x64compatible

; 要求管理员权限（写入 Program Files 需要）
PrivilegesRequired=admin

; 版本信息
VersionInfoVersion={#MyAppVersion}
VersionInfoCompany={#MyAppPublisher}

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce
Name: "autostart"; Description: "开机自动启动（后台常驻，到点执行任务）"; GroupDescription: "启动选项:"; Flags: checkedonce

[Files]
; ==== 主程序（onedir 的 exe 引导器，代码与依赖在 _internal）====
Source: "dist_onedir\{#MyAppName}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
; ==== onedir 依赖目录（启动无需解包）====
; Excludes 排掉开发期备份（*.bak / *.bak_日期）：PyInstaller 的 datas 会把脚本目录
; 原样收进 _internal，构建末尾那遍清理只在 staging 已存在的东西上生效，写过一轮又
; 新生成的备份照样会被收进来。这类备份一旦装到用户机器，BetterGI 扫描脚本目录时
; 会把它们当正式文件读，报「文件损坏/加载失败」，所以在安装包这一层再拦一道。
Source: "dist_onedir\{#MyAppName}\_internal\*"; DestDir: "{app}\_internal"; Excludes: "*.bak,*.bak_*"; Flags: ignoreversion recursesubdirs createallsubdirs

; ==== tesseract-ocr 引擎（体积过大，保留为独立目录）====
Source: "dist_onedir\{#MyAppName}\tesseract-ocr\*"; DestDir: "{app}\tesseract-ocr"; Flags: ignoreversion recursesubdirs createallsubdirs

; ==== 配置文件：不打包任何配置，安装后 data 目录为空，由程序首次启动生成 ====

; ==== 使用说明（始终覆盖，确保与当前版本同步）====
Source: "dist_onedir\{#MyAppName}\使用说明.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "dist_onedir\{#MyAppName}\使用说明.txt"; DestDir: "{app}"; Flags: ignoreversion

; ==== BetterGI 脚本（安装到程序目录，用户可复制到 BetterGI\User\JsScript）====
Source: "dist_onedir\{#MyAppName}\BetterGI-UID识别脚本\*"; DestDir: "{app}\BetterGI-UID识别脚本"; Excludes: "*.bak,*.bak_*"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "dist_onedir\{#MyAppName}\BetterGI-主界面检测脚本\*"; DestDir: "{app}\BetterGI-主界面检测脚本"; Excludes: "*.bak,*.bak_*"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "dist_onedir\{#MyAppName}\BetterGI-LoginAccount\*"; DestDir: "{app}\BetterGI-LoginAccount"; Excludes: "*.bak,*.bak_*"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "dist_onedir\{#MyAppName}\BettterGI-自动参量质变仪与爱可菲烹饪\*"; DestDir: "{app}\BettterGI-自动参量质变仪与爱可菲烹饪"; Excludes: "*.bak,*.bak_*"; Flags: ignoreversion recursesubdirs createallsubdirs

[Dirs]
Name: "{app}\data"; Flags: uninsneveruninstall

[Icons]
; 开始菜单快捷方式
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
; 桌面快捷方式（用户可选）
Name: "{commondesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
; 安装完成后可选启动程序
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[Registry]
; 卸载项由 Inno Setup 自动写入
;   HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{F3A7C1D2-...}_is1
; 不再手写 Uninstall\{#MyAppName} 键：手写项与自动项并存会让"应用和功能"出现两条同名程序，
; 且手写项的卸载命令与真实 unins000.exe 不一致，点第二条卸载会失败。

; 开机自启：路径用 {app} 由安装器按实际安装目录展开，换电脑、改安装路径均自动对齐，不写死本机路径
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "{#MyAppName}"; ValueData: """{app}\{#MyAppExeName}"" --auto-start-scheduler"; Flags: uninsdeletevalue; Tasks: autostart

[UninstallDelete]
; 清理程序生成的数据文件（logs 等运行时生成的文件）
Type: filesandordirs; Name: "{app}\logs"
Type: files; Name: "{app}\*.log"

[Code]
function InitializeSetup: Boolean;
var
  ResultCode: Integer;
begin
  Result := True;

  // 结束可能正在运行的旧版本（含子进程），避免残留进程锁定 _internal 文件导致覆盖失败
  // 进程不存在时 taskkill 静默失败，不影响安装
  Exec('taskkill', '/f /t /im AutoPilotKit.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(1500);
end;
