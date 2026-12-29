$ErrorActionPreference = 'Stop'
$taskName = 'PFMT-Frontend-Build'
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$task = $service.GetFolder('\').GetTask($taskName)
$previous = $task.LastRunTime
$null = $task.Run($null)
$deadline = [DateTime]::UtcNow.AddMinutes(17)
do {
    if ([DateTime]::UtcNow -gt $deadline) { throw 'PFMT frontend build timed out' }
    Start-Sleep -Milliseconds 500
    $task = $service.GetFolder('\').GetTask($taskName)
} while ($task.State -in 2, 4 -or $task.LastRunTime -eq $previous)
if ($task.LastTaskResult -ne 0) {
    throw "PFMT build failed ($($task.LastTaskResult)). See web\.pfmt-servy.log"
}
Set-Location 'D:\software\nginx-1.28.3'
& '.\nginx.exe' -p 'D:/software/nginx-1.28.3/' -c 'D:/software/servy-11.1-net48-x64-portable/service-configs/PFMT-nginx.conf' -t
exit $LASTEXITCODE
