@echo off
chcp 65001 >nul
setlocal
set PY="E:\Program Files (x86)\python\python.exe"
set SRC=%~dp0
cd /d "%SRC%"

echo [1/3] 清理旧构建...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [2/3] 开始打包...
%PY% -m PyInstaller --noconfirm --clean --onefile --windowed ^
  --name "YikeAlbumDownloader" ^
  --collect-all playwright ^
  --add-data "version.json;." ^
  --add-data "操作说明.md;." ^
  app.py

echo [3/3] 完成，输出目录：%SRC%dist
