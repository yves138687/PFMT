#requires -Version 7.0
param(
    [string]$FrpcExe = 'D:\software\frp_0.62.1_windows_amd64\frpc.exe',
    [string]$Config = 'D:\software\frp_0.62.1_windows_amd64\frpc-pfmt-vite.toml',
    [switch]$DryRun
)
. "$PSScriptRoot\pfmt-dev-common.ps1"
if (-not (Test-Path -LiteralPath $FrpcExe)) { throw "未找到 frpc：$FrpcExe" }
if (-not (Test-Path -LiteralPath $Config)) { throw "未找到 PFMT 穿透配置：$Config" }
if ($DryRun) { Write-PfmtInfo "PFMT 穿透配置：$Config；本机目标：Nginx 127.0.0.1:5173"; return }
$page = Invoke-WebRequest 'http://127.0.0.1:5173/' -TimeoutSec 5 -NoProxy
if ($page.StatusCode -ne 200 -or $page.Headers.Server -notcontains 'nginx' -or $page.Content -notmatch '<title>PFMT</title>') { throw '请先启动 PFMT Nginx，禁止将穿透连接到 Vite。' }
$existing = Get-CimInstance Win32_Process -Filter "Name='frpc.exe'" | Where-Object { $_.CommandLine -like "*$Config*" } | Select-Object -First 1
if ($existing) { Write-PfmtOk "PFMT 穿透已运行，PID：$($existing.ProcessId)"; return }
Invoke-PfmtNative -Command $FrpcExe -Arguments @('verify', '-c', $Config) -WorkingDirectory (Split-Path -Parent $Config)
$logDirectory = Split-Path -Parent $Config
$frpcProcess = Start-Process -FilePath $FrpcExe -ArgumentList @('-c', ('"' + $Config + '"')) -WorkingDirectory $logDirectory -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDirectory 'pfmt-frpc.stdout.log') -RedirectStandardError (Join-Path $logDirectory 'pfmt-frpc.stderr.log')
Start-Sleep -Milliseconds 500
if ($frpcProcess.HasExited) { throw 'frpc 启动后退出，请检查 pfmt-frpc.stderr.log 和 pfmt-frpc.stdout.log。' }
Write-PfmtOk '已启动 PFMT Nginx 内网穿透，连接结果见 pfmt-frpc.stdout.log。'
