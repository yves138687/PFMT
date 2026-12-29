#requires -Version 7.0
param(
    [string]$NginxRoot = 'D:\software\nginx-1.28.3',
    [ValidateRange(1, 65535)][int]$Port = 5173,
    [ValidateRange(1, 65535)][int]$BackendPort = 8000,
    [switch]$SkipBuild,
    [switch]$DryRun
)
. "$PSScriptRoot\pfmt-dev-common.ps1"
$root = Get-PfmtRoot
$NginxRoot = (Resolve-Path -LiteralPath $NginxRoot).Path
$exe = Join-Path $NginxRoot 'nginx.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw "未找到 Nginx：$exe" }
if ($DryRun) {
    Write-PfmtInfo "Nginx 静态前端：http://127.0.0.1:$Port；后端：127.0.0.1:$BackendPort；默认先执行前端构建。"
    return
}
$listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
foreach ($listener in $listeners) {
    $owner = Get-Process -Id $listener.OwningProcess -ErrorAction Stop
    if ($owner.Path -ne $exe) { throw "端口 $Port 被 $($owner.ProcessName) 占用，请先停止该服务（包括旧 Vite）。" }
}
if (-not $SkipBuild) {
    Invoke-PfmtWebNative -Command npm -Arguments @('run', 'build') -WorkingDirectory (Join-Path $root 'web')
}
$dist = Join-Path $root 'web/dist'
if (-not (Test-Path -LiteralPath (Join-Path $dist 'index.html'))) { throw '缺少 web/dist/index.html，请先构建前端。' }
$config = (Get-Content -Raw -LiteralPath "$PSScriptRoot/nginx-pfmt.conf.template").Replace('{{PORT}}', [string]$Port).Replace('{{BACKEND_PORT}}', [string]$BackendPort).Replace('{{WEB_DIST}}', $dist.Replace('\', '/'))
$candidate = Join-Path $NginxRoot 'conf/pfmt-candidate.conf'
Set-Content -LiteralPath $candidate -Value $config -Encoding utf8NoBOM
$prefix = $NginxRoot.Replace('\', '/') + '/'
Invoke-PfmtNative -Command $exe -Arguments @('-p', $prefix, '-c', 'conf/pfmt-candidate.conf', '-t') -WorkingDirectory $NginxRoot
$active = Join-Path $NginxRoot 'conf/nginx.conf'
if (Test-Path -LiteralPath $active) {
    if ((Get-Content -Raw -LiteralPath $active) -ne (Get-Content -Raw -LiteralPath $candidate)) {
        Copy-Item -LiteralPath $active -Destination ($active + '.before-pfmt-' + (Get-Date -Format 'yyyyMMdd-HHmmssfff') + '.bak')
    }
}
Copy-Item -LiteralPath $candidate -Destination $active -Force
$master = $null
$pidPath = Join-Path $NginxRoot 'logs/nginx.pid'
if (Test-Path -LiteralPath $pidPath) {
    $master = Get-Process -Id ([int](Get-Content -Raw -LiteralPath $pidPath).Trim()) -ErrorAction SilentlyContinue
}
if ($null -ne $master -and $master.Path -eq $exe) {
    Invoke-PfmtNative -Command $exe -Arguments @('-p', $prefix, '-s', 'reload') -WorkingDirectory $NginxRoot
} else {
    Start-Process -FilePath $exe -ArgumentList @('-p', ('"' + $prefix + '"')) -WorkingDirectory $NginxRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $NginxRoot 'logs/startup.stdout.log') -RedirectStandardError (Join-Path $NginxRoot 'logs/startup.stderr.log')
}
$ready = $false
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    try {
        $response = Invoke-WebRequest "http://127.0.0.1:$Port/" -TimeoutSec 2 -NoProxy
        if ($response.StatusCode -eq 200 -and $response.Content -match '<title>PFMT</title>' -and $response.Headers.Server -contains 'nginx') { $ready = $true; break }
    } catch { }
    Start-Sleep -Milliseconds 250
}
if (-not $ready) { throw 'Nginx 页面就绪检查失败，请检查 logs/error.log。' }
Write-PfmtOk "Nginx 已就绪：http://127.0.0.1:$Port（dist 静态页面）"
