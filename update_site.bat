@echo off
title PR 评论看板 - 线上数据更新
cd /d "%~dp0"

echo ============================================
echo   PR 评论看板 - 线上数据更新
echo ============================================
echo.

rem 1) 用本地最新缓存生成快照
python build_static.py
if errorlevel 1 (
  echo [失败] 快照生成失败，请确认本地服务已完成采集。
  pause
  exit /b 1
)

rem 2) 提交（无变化则跳过推送）
git add docs/data.json output/auto_cache.json
git diff --cached --quiet HEAD -- docs/data.json output/auto_cache.json
if not errorlevel 1 (
  echo.
  echo 线上快照与本地数据一致，无需推送。
  pause
  exit /b 0
)
git commit -m "data: manual sync" -- docs/data.json output/auto_cache.json
if errorlevel 1 (
  echo [失败] git commit 失败。
  pause
  exit /b 1
)

rem 3) 推送
git push origin main
if errorlevel 1 (
  echo [失败] 推送失败，请检查网络或 gh 登录状态。
  pause
  exit /b 1
)

echo.
echo 推送完成！GitHub Pages 约 1~2 分钟后生效，
echo 浏览器打开 https://xuepinggeng.github.io/pr-comment-tool/ 点"刷新数据"即可看到最新快照。
pause
