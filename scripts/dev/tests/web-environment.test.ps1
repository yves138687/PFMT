#requires -Version 7.0
. "$PSScriptRoot/../pfmt-dev-common.ps1"

$fixture = Join-Path ([IO.Path]::GetTempPath()) ('pfmt-env-test-' + [guid]::NewGuid())
$saved = [Environment]::GetEnvironmentVariables('Process')
try {
    New-Item -ItemType Directory -Path $fixture | Out-Null
    Set-Content -LiteralPath (Join-Path $fixture '.env') -Value @'
PFMT_JWT_SECRET_KEY=fixture-secret
CODING_PLAN_KEY=fixture-token
VITE_API_BASE_URL="/fixture-api"
PFMT_WEB_PORT=5179
'@
    $policy = Get-Content -Raw -LiteralPath "$PSScriptRoot/../web-environment.json" | ConvertFrom-Json
    $env:PFMT_JWT_SECRET_KEY = 'parent-secret'
    $env:CODING_PLAN_KEY = 'parent-token'
    Import-PfmtDotEnv -Root $fixture -AllowedNames $policy.public
    if ($env:PFMT_JWT_SECRET_KEY -ne 'parent-secret' -or $env:CODING_PLAN_KEY -ne 'parent-token') { throw 'Frontend imported backend settings' }
    if ($env:VITE_API_BASE_URL -ne '/fixture-api' -or $env:PFMT_WEB_PORT -ne '5179') { throw 'Frontend settings not imported' }

    Invoke-PfmtWebNative -Command 'node' -Arguments @('-e', 'if (process.env.PFMT_JWT_SECRET_KEY || process.env.CODING_PLAN_KEY) process.exit(1); if (process.env.VITE_API_BASE_URL !== "/fixture-api") process.exit(2)') -WorkingDirectory $fixture
    if ($env:PFMT_JWT_SECRET_KEY -ne 'parent-secret') { throw 'Parent environment not restored' }
    $failed = $false
    try { Invoke-PfmtWebNative -Command 'node' -Arguments @('-e', 'process.exit(3)') -WorkingDirectory $fixture } catch { $failed = $true }
    if (-not $failed -or $env:CODING_PLAN_KEY -ne 'parent-token') { throw 'Failure did not restore parent environment' }

    Import-PfmtDotEnv -Root $fixture
    if ($env:PFMT_JWT_SECRET_KEY -ne 'fixture-secret') { throw 'Backend dotenv loading changed' }
    Write-PfmtOk '前端子进程隔离、失败恢复及后端配置兼容测试通过。'
}
finally {
    foreach ($name in @([Environment]::GetEnvironmentVariables('Process').Keys)) { [Environment]::SetEnvironmentVariable($name, $null, 'Process') }
    foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process') }
    # Verify the resolved disposable target before recursive cleanup on Windows.
    $tempRoot = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $resolvedFixture = [IO.Path]::GetFullPath($fixture)
    if (-not $resolvedFixture.StartsWith($tempRoot, [StringComparison]::OrdinalIgnoreCase) -or
        (Split-Path -Leaf $resolvedFixture) -notlike 'pfmt-env-test-*') { throw 'Unsafe fixture cleanup path' }
    if (Test-Path -LiteralPath $resolvedFixture) { Remove-Item -LiteralPath $resolvedFixture -Recurse -Force }
}
