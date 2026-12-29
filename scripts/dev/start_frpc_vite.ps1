#requires -Version 7.0
# 兼容旧入口：现在仅启动指向 Nginx 的 PFMT 穿透。
param(
    [string]$FrpcExe = 'D:\software\frp_0.62.1_windows_amd64\frpc.exe',
    [string]$Config = 'D:\software\frp_0.62.1_windows_amd64\frpc-pfmt-vite.toml'
)
& "$PSScriptRoot/start_frpc.ps1" @PSBoundParameters
