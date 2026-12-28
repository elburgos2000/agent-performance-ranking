$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$rootDir = Split-Path -Parent $scriptDir
$pyw = "C:\Users\YOUR_USER\.gemini\antigravity\scratch\.venv\Scripts\pythonw.exe"
if (-not (Test-Path $pyw)) {
    $pyw = "C:\Users\YOUR_USER\.gemini\antigravity\scratch\.venv\Scripts\python.exe"
}
$bridgeScript = Join-Path $scriptDir "puente_auto_sync.py"
$startupDir = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startupDir "Puente_Ranking_FCR_AHT.lnk"

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($shortcutPath)
$sc.TargetPath = $pyw
$sc.Arguments = "`"$bridgeScript`""
$sc.WorkingDirectory = $rootDir
$sc.WindowStyle = 7
$sc.Description = "Puente automatico SQL -> Web Ranking FCR y AHT (Kestrel Telecom UNIT_A)"
$sc.Save()

Write-Host "[OK] Auto-arranque instalado en: $shortcutPath" -ForegroundColor Green
Write-Host "Cada vez que inicies sesion en Windows, el puente se activara en segundo plano." -ForegroundColor Cyan
