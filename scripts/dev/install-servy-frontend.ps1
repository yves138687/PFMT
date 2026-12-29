#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$root = 'D:\workSpace\project\PFMT'
$base = 'D:\software\servy-11.1-net48-x64-portable'
$cli = Join-Path $base 'servy-cli.exe'
$config = Join-Path $base 'service-configs\PFMT-Frontend.json'
$bin = Join-Path $env:ProgramFiles 'PFMT-Frontend'
$ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$hook = Join-Path $bin 'PreLaunch.ps1'
$taskName = 'PFMT-Frontend-Build'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$log = Join-Path $base 'service-configs\PFMT-logs\PFMT-Frontend.setup.log'
function Write-Step([string]$Message) {
    Add-Content -LiteralPath $log -Value "$(Get-Date -Format s) $Message" -Encoding UTF8
}
function Invoke-ServyConfig([string]$Action, [string]$File) {
    $ErrorActionPreference = 'Continue'
    if ($Action -eq 'export') { $output = & $cli export -n PFMT-Frontend -c json -p $File -q 2>&1 }
    else { $output = & $cli import -c json -p $File -q 2>&1 }
    if ($LASTEXITCODE -ne 0) { throw "Servy $Action failed ($LASTEXITCODE) $output" }
}
try {
    Write-Step 'Starting configuration'
    Set-Location $base
    New-Item -ItemType Directory -Path $bin -Force | Out-Null
    $archive = Join-Path $base "service-configs\PFMT-Frontend-$stamp"
    New-Item -ItemType Directory -Path $archive | Out-Null
    & icacls.exe $archive /inheritance:r /grant:r '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to secure backup folder' }
    $backup = Join-Path $archive 'original.json'
    Invoke-ServyConfig export $backup
    $live = Get-Content -LiteralPath $backup -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($live.Name -ne 'PFMT-Frontend' -or $live.ExecutablePath -ne 'D:\software\nginx-1.28.3\nginx.exe' -or
        $live.Parameters -notlike '*PFMT-nginx.conf*' -or $live.PreLaunchExecutablePath -notin @($live.ExecutablePath, $ps)) {
        throw 'Unexpected live Servy configuration, stopped before import'
    }
    Write-Step "Live backup: $backup"
    Copy-Item -LiteralPath $config -Destination "$config.$stamp.bak"
    Copy-Item -LiteralPath "$PSScriptRoot\servy-frontend-prelaunch.ps1" -Destination $hook -Force
    $action = New-ScheduledTaskAction -Execute 'D:\software\nodejs\node.exe' -Argument 'scripts/servy-build.mjs' -WorkingDirectory "$root\web"
    $principal = New-ScheduledTaskPrincipal -UserId 'S-1-5-19' -LogonType ServiceAccount -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 17) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $taskName -Action $action -Principal $principal -Settings $settings -Force | Out-Null
    Write-Step 'Testing LocalService build and nginx -t'
    $ErrorActionPreference = 'Continue'
    $testOutput = & $ps -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $hook 2>&1
    $ErrorActionPreference = 'Stop'
    if ($LASTEXITCODE -ne 0) { throw "Prelaunch failed: $((Get-ScheduledTaskInfo -TaskName $taskName).LastTaskResult) $testOutput" }
    $live.PreLaunchExecutablePath = $ps
    $live.PreLaunchStartupDirectory = $bin
    $live.PreLaunchParameters = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $hook + '"'
    $live.PreLaunchTimeoutSeconds = 1080
    $live.PreLaunchIgnoreFailure = $false
    $live.StartTimeout = 1140
    $pending = Join-Path $archive 'pending.json'
    $live | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $pending -Encoding UTF8
    try {
        Invoke-ServyConfig import $pending
        $check = Join-Path $archive 'verified.json'
        Invoke-ServyConfig export $check
        $saved = Get-Content -LiteralPath $check -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($saved.PreLaunchParameters -ne $live.PreLaunchParameters -or $saved.PreLaunchTimeoutSeconds -ne 1080 -or
            $saved.PreLaunchExecutablePath -ne $ps -or $saved.Parameters -ne $live.Parameters) { throw 'Servy verification failed' }
        Copy-Item -LiteralPath $check -Destination $config -Force
    } catch {
        Invoke-ServyConfig import $backup
        throw
    }
    Write-Step 'SUCCESS: live configuration verified. Effective on next service start.'
} catch {
    Write-Step "ERROR: $($_.Exception.Message) line $($_.InvocationInfo.ScriptLineNumber)"
    exit 1
}
