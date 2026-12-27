#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AutoPilotKit 打包脚本（--onedir + Inno Setup staging）

- PyInstaller --onedir（EXE + COLLECT）：exe 只有几 MB，依赖放 _internal/，
  启动无需解包到 %TEMP%，避免 onefile 启动时 bootloader 父子进程切换
  导致的任务栏图标闪一下、以及 10 秒以上的启动延迟
- tesseract-ocr 因体积过大（114MB）保留为独立目录，不随 PyInstaller 收集
- 只暴露 exe + _internal + tesseract-ocr + 配置文件 给用户
"""

import shutil, os, sys, subprocess, json
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent  # 打包口径唯一来源：PROJECT_ROOT/AutoPilotKit.spec
DIST_DIR = SCRIPT_DIR / "dist"          # PyInstaller onefile 输出
BUILD_DIR = SCRIPT_DIR / "build"        # PyInstaller 构建缓存
STAGING_DIR = SCRIPT_DIR / "dist_onedir" / "AutoPilotKit"  # Inno Setup staging
EXE_NAME = "AutoPilotKit"

def run(cmd_args):
    print(f"\n>>> {' '.join(cmd_args)}")
    subprocess.run(cmd_args, check=True)

def main():
    os.chdir(str(PROJECT_ROOT))

    # 清理旧构建产物（跳过，保留旧 exe / 安装包）
    # for d in [DIST_DIR, BUILD_DIR, STAGING_DIR.parent]:
    #     if d.exists():
    #         try:
    #             shutil.rmtree(d)
    #             print(f"[信息] 清理: {d}")
    #         except PermissionError as e:
    #             print(f"[警告] 无法清理 {d}: {e}，跳过")

    # ==== 第一步：PyInstaller --onedir 打包 ====
    print("\n========== 第一步：PyInstaller --onedir ==========")
    run([sys.executable, "-m", "PyInstaller",
         str(PROJECT_ROOT / "AutoPilotKit.spec"),
         "--noconfirm",
         "--distpath", str(DIST_DIR),
         "--workpath", str(BUILD_DIR)])

    exe_path = DIST_DIR / EXE_NAME / f"{EXE_NAME}.exe"
    if not exe_path.is_file():
        print(f"[错误] 未找到输出文件: {exe_path}")
        sys.exit(1)

    print(f"\n[信息] --onedir 构建完成: {exe_path}")
    exe_size_mb = exe_path.stat().st_size / (1024 * 1024)
    print(f"[信息] exe 大小: {exe_size_mb:.1f} MB")

    # ==== 第二步：创建 Inno Setup staging 目录 ====
    print("\n========== 第二步：创建安装包 staging 目录 ==========")
    STAGING_DIR.mkdir(parents=True, exist_ok=True)

    # 2a. 复制 onedir 产物（exe + _internal 全部依赖），整体覆盖
    src_onedir = DIST_DIR / EXE_NAME
    for item in src_onedir.iterdir():
        dest = STAGING_DIR / item.name
        if item.is_dir():
            # 目录用 robocopy /MIR 镜像同步：staging 里的旧目录被占用时，
            # rmtree 删不掉、copytree 又会 FileExistsError（WinError 183），镜像最稳。
            # robocopy 退出码 1 表示已复制、非错误。
            shutil_sub = subprocess.run(
                ["robocopy", str(item), str(dest), "/MIR", "/NFL", "/NDL",
                 "/NJH", "/NJS", "/NP"],
                check=False)
            if shutil_sub.returncode > 7:
                print(f"[警告] robocopy 同步失败（{shutil_sub.returncode}）: {item.name}")
        else:
            if dest.exists():
                dest.unlink()
            shutil.copy2(item, dest)
    print(f"[信息] 复制 onedir 产物 → staging（含 _internal）")

    # 2a-2. 清理 staging 内的运行期残留（data/ logs/）
    #      避免把本机真实账号配置、日志打进交付目录（setup.iss 不引用它们，但防止误分发）
    for runtime_dir in ["data", "logs"]:
        leftover = STAGING_DIR / runtime_dir
        if leftover.exists():
            shutil.rmtree(leftover, ignore_errors=True)
            print(f"[信息] 清理运行期残留: {runtime_dir}/")

    # 清理 onefile 时代残留的顶层 exe（若与本次产物同名已被覆盖，此处仅防御）
    stale_exe = STAGING_DIR / f"{EXE_NAME}.exe"
    if stale_exe.is_file() and stale_exe.stat().st_size > 100 * 1024 * 1024:
        print(f"[警告] staging exe 仍为 onefile 体积: {stale_exe.stat().st_size}")

    # 2b. 复制 tesseract-ocr（不嵌入 exe，太大 114MB）
    tess_src = SCRIPT_DIR / "tesseract-ocr"
    if not tess_src.is_dir():
        # 本地无便携版，从系统 Tesseract 安装目录复制
        for system_tess in [r"C:\Program Files\Tesseract-OCR", r"C:\Program Files (x86)\Tesseract-OCR"]:
            sys_path = Path(system_tess)
            if sys_path.is_dir():
                print(f"[信息] 从系统路径复制 Tesseract: {system_tess}")
                tess_src = sys_path
                break

    if tess_src.is_dir():
        tess_dest = STAGING_DIR / "tesseract-ocr"
        if tess_dest.exists():
            if tess_dest.is_dir():
                shutil.rmtree(tess_dest, ignore_errors=True)
            else:
                tess_dest.unlink()
        shutil.copytree(tess_src, tess_dest, dirs_exist_ok=True)
        print(f"[信息] 复制: tesseract-ocr (来自 {tess_src})")
    else:
        print(f"[警告] 未找到 tesseract-ocr（请安装 Tesseract-OCR 或放置便携版到 src/tesseract-ocr）")

    # 2c. 创建空配置文件（首次安装用，不含任何用户数据）
    # 口径唯一来源：直接取程序的默认配置表，不在打包脚本里手抄键名，
    # 避免默认表增删键后此处残留旧键 / 缺新键
    _src_dir = str(SCRIPT_DIR)
    if _src_dir not in sys.path:
        sys.path.insert(0, _src_dir)
    from gmt_backend import _default_config as _mk_default_config
    empty_config = _mk_default_config()
    config_path = STAGING_DIR / "config.json"
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(empty_config, f, ensure_ascii=False, indent=2)
    print(f"[信息] 创建空配置: config.json")

    # 2d. 复制调度配置（首次安装用空模板）
    scheduler_config = {"schedules": []}
    sched_path = STAGING_DIR / "scheduler_config.json"
    with open(sched_path, "w", encoding="utf-8") as f:
        json.dump(scheduler_config, f, ensure_ascii=False, indent=2)
    print(f"[信息] 创建空调度配置: scheduler_config.json")

    # 2e. 复制使用说明
    for doc_file in ["使用说明.md", "使用说明.txt"]:
        src_doc = SCRIPT_DIR / doc_file
        if src_doc.is_file():
            shutil.copy2(src_doc, STAGING_DIR / doc_file)
            print(f"[信息] 复制: {doc_file}")
        else:
            print(f"[警告] 未找到 {doc_file}")

    # 2f. 复制 BetterGI 脚本（用户手动复制到 BetterGI\User\JsScript\）
    for script_dir in ["BetterGI-UID识别脚本", "BetterGI-主界面检测脚本", "BetterGI-LoginAccount", "BettterGI-自动参量质变仪与爱可菲烹饪"]:
        src = SCRIPT_DIR / script_dir
        if src.is_dir():
            dest = STAGING_DIR / script_dir
            # 与 _internal 同口径：robocopy /MIR 镜像同步。
            # staging 里的旧目录删不干净时 rmtree+copytree 会抛 WinError 183。
            # /XF 排除开发期备份（*.bak / *.bak_日期）：这些文件会跟着装进用户机器，
            # BetterGI 扫描脚本目录时容易把备份的 settings/main 当正式文件读，报出
            # 莫名其妙的"文件损坏/加载失败"，生产包里不该有它们。
            ret = subprocess.run(
                ["robocopy", str(src), str(dest), "/MIR", "/NFL", "/NDL",
                 "/NJH", "/NJS", "/NP", "/XF", "*.bak", "*.bak_*"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode
            if ret > 7:
                print(f"[警告] robocopy 同步失败（{ret}）: {script_dir}")
            else:
                print(f"[信息] 复制脚本: {script_dir}")

    # 2g. 清空 staging 里所有开发期备份（*.bak / *.bak_日期）
    # 为什么要单独再清一遍：/XF 只能阻止「复制」这些文件，删不掉已经躺在 staging
    # 里的旧备份（robocopy /MIR 对被 /XF 排除的项既不复制也不删除，会永久残留）；
    # 而 PyInstaller 的 datas 是把整个脚本目录原样收进 _internal，完全不受 /XF 约束。
    # 上一版安装包里就混进过 6 个 .bak_*（顶层 3 个 + _internal 3 个），BetterGI 扫
    # 脚本目录时会把备份的 settings/main 当正式文件读，报「文件损坏/加载失败」。
    _bak_removed = 0
    for _bak in STAGING_DIR.rglob("*.bak*"):
        try:
            if _bak.is_file():
                try:
                    os.chmod(_bak, 0o666)   # 备份可能是只读的，先放开再删
                except Exception:
                    pass
                _bak.unlink()
                _bak_removed += 1
        except Exception as e:
            print(f"[警告] 删除备份失败 {_bak}: {e}")
    _bak_left = [p for p in STAGING_DIR.rglob("*.bak*") if p.is_file()]
    print(f"[信息] 清理开发期备份: {_bak_removed} 个，剩余 {len(_bak_left)} 个")
    if _bak_left:
        print("[警告] staging 仍残留备份文件，会随安装包一起分发，请检查占用/权限：")
        for _p in _bak_left:
            print(f"        {_p.relative_to(STAGING_DIR)}")

    print("\n" + "=" * 50)
    print(f"打包完成!")
    print(f"  onefile exe : {exe_path}")
    print(f"  staging 目录: {STAGING_DIR}")
    print(f"  → 下一步: ISCC.exe setup.iss")
    print("=" * 50)

if __name__ == "__main__":
    main()
