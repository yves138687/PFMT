#requires -Version 7.0
param(
    [string]$NginxRoot = 'D:\software\nginx-1.28.3',
    [switch]$NoFrpc,
    [switch]$SkipBuild,
    [switch]$DryRun
)
. "$PSScriptRoot\pfmt-dev-common.ps1"
$root = Get-PfmtRoot
if ($DryRun) {
    Write-PfmtInfo '启动顺序：后端 127.0.0.1:8000 → 构建 dist → Nginx 127.0.0.1:5173 → PFMT 内网穿透；不启动 Vite。'
    & "$PSScriptRoot/start_nginx.ps1" -NginxRoot $NginxRoot -DryRun
    if (-not $NoFrpc) { & "$PSScriptRoot/start_frpc.ps1" -DryRun }
    return
}
function Test-PfmtBackend {
    try {
        $response = Invoke-RestMethod 'http://127.0.0.1:8000/health' -TimeoutSec 2 -NoProxy
        return $response.status -eq 'ok'
    } catch { return $false }
}
if (-not (Test-PfmtBackend)) {
    if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { throw '8000 端口已占用但 PFMT 健康检查失败，停止启动。' }
    $backendScript = Join-Path $PSScriptRoot 'start_server.ps1'
    $backendProcess = Start-Process -FilePath (Get-Command pwsh).Source -ArgumentList @('-NoProfile', '-File', ('"' + $backendScript + '"'), '-NoReload') -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $NginxRoot 'logs/pfmt-backend.stdout.log') -RedirectStandardError (Join-Path $NginxRoot 'logs/pfmt-backend.stderr.log')
    $backendReady = $false
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        if (Test-PfmtBackend) { $backendReady = $true; break }
        if ($backendProcess.HasExited) { break }
        Start-Sleep -Milliseconds 500
    }
    if (-not $backendReady) { throw '后端启动失败或超时，请检查 Nginx logs/pfmt-backend.*.log。' }
}
Write-PfmtOk '后端健康检查通过：127.0.0.1:8000'
& "$PSScriptRoot/start_nginx.ps1" -NginxRoot $NginxRoot -SkipBuild:$SkipBuild
$api = Invoke-WebRequest 'http://127.0.0.1:5173/api/auth/me' -SkipHttpErrorCheck -TimeoutSec 5 -NoProxy
if ($api.StatusCode -ne 401 -or $api.Headers.'Content-Type' -notmatch 'application/json') { throw 'Nginx API 代理验证失败，未启动穿透。' }
Write-PfmtOk '页面和 API 代理已就绪：http://127.0.0.1:5173'
if (-not $NoFrpc) { & "$PSScriptRoot/start_frpc.ps1" } else { Write-PfmtInfo '已按参数跳过内网穿透。' }
