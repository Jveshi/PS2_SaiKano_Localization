@echo off
chcp 936 >nul
setlocal

rem ===== 需要的话只改这几行 =====
set "TOOLS=S:\SaiKano\拆包工作\！脚本结果\claude的工作\指令集"
set "TSV=S:\SaiKano\拆包工作\！脚本结果\claude的工作\elf_text_v2.tsv"
set "ISO=S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo.iso"
set "ORIG=S:\SaiKano\拆包工作\原始镜像\Saishuu Heiki Kanojo"
set "PATCH=S:\SaiKano\拆包工作\测试补丁"
set "OUT=S:\SaiKano\拆包工作\测试镜像"
rem ===============================

cd /d "%TOOLS%" || goto fail
if not exist "%PATCH%\字库_V4输出\SAI_FONT8.BIN" (echo 找不到 字库_V4输出\SAI_FONT8.BIN，请先运行第1步 FontFinal.py & goto fail)
if not exist "%PATCH%\字库_V4输出\映射_最终.tsv" (echo 找不到 映射_最终.tsv & goto fail)
if not exist "%TSV%" (echo 找不到译文表格 %TSV% & goto fail)
if not exist "%OUT%" mkdir "%OUT%"
if not exist "%PATCH%\DATA0补丁" mkdir "%PATCH%\DATA0补丁"
del /q "%PATCH%\DATA0补丁\*" 2>nul

echo.
echo ===== 第2步：字库封进 DATA0.DAT =====
copy /y "%PATCH%\字库_V4输出\SAI_FONT8.BIN" "%PATCH%\DATA0补丁\SAI_FONT8.BIN" >nul || goto fail
python DatTool.py patch "%ORIG%\DATA0.DAT" "%PATCH%\DATA0补丁" "%OUT%\DATA0.DAT" || goto fail

echo.
echo ===== 第3步：译文写进 ELF =====
python ElfTool.py apply "%ORIG%\SLPM_652.75" "%TSV%" "%PATCH%\字库_V4输出\映射_最终.tsv" "%PATCH%\SLPM_652.75" || goto fail

echo.
echo ===== 第4步：写进 ISO =====
python IsoPatch.py patch-multi "%ISO%" "%OUT%\测试.iso" DATA0.DAT "%OUT%\DATA0.DAT" SLPM_652.75 "%PATCH%\SLPM_652.75" || goto fail

echo.
echo 完成：%OUT%\测试.iso
pause
exit /b 0

:fail
echo.
echo ***** 出错了，请把上面的输出发给我 *****
pause
exit /b 1
