# 将 StockPulse 静默后台服务添加到当前用户的 Windows 开机自启文件夹
$BaseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath = Join-Path $BaseDir "start_background.vbs"
$StartupDir = [Environment]::GetFolderPath("Startup")
$ShortcutPath = Join-Path $StartupDir "StockPulse.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = "wscript.exe"
$Shortcut.Arguments = "`"$VbsPath`""
$Shortcut.WorkingDirectory = $BaseDir
$Shortcut.Description = "StockPulse US & Japan Stock Real-Time Tracker"
$Shortcut.Save()

Write-Host "已成功配置 Windows 开机自动静默启动：$ShortcutPath" -ForegroundColor Green
Write-Host "如需取消开机自启，删除上述快捷方式即可。"
