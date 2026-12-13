# register_v4_task.ps1 — register + run a DSH_V4_* task XML from an unconfined
# shell (the DSH pwsh tool), wait for the task to finish, then clean up.
# Usage: powershell -File register_v4_task.ps1 -XmlPath <path> -TaskName <name>
param(
    [Parameter(Mandatory = $true)][string]$XmlPath,
    [Parameter(Mandatory = $true)][string]$TaskName
)
$ErrorActionPreference = 'Stop'
Write-Host "registering $TaskName from $XmlPath"
schtasks /Create /TN $TaskName /XML $XmlPath /F
if ($LASTEXITCODE -ne 0) { throw "schtasks create failed ($LASTEXITCODE)" }
$existing = schtasks /Query /TN $TaskName /FO CSV /NH 2>$null | Out-String
if ($existing -notmatch 'Running') {
    schtasks /Run /TN $TaskName
    if ($LASTEXITCODE -ne 0) { throw "schtasks run failed ($LASTEXITCODE)" }
}
Start-Sleep -Seconds 5
$deadline = (Get-Date).AddHours(6)
$registrationDeadline = (Get-Date).AddSeconds(120)
$started = $false
$finished = $false
while ((Get-Date) -lt $deadline) {
    $raw = schtasks /Query /TN $TaskName /FO CSV /NH 2>&1 | Out-String
    if ($raw -match 'Running') {
        $started = $true
    } elseif ($started) {
        $finished = $true
        break
    } elseif ((Get-Date) -ge $registrationDeadline) {
        throw "task $TaskName did not enter Running state within 120 seconds: $($raw.Trim())"
    }
    Start-Sleep -Seconds 15
}
if (-not $finished -and -not $started) { throw "task $TaskName exceeded the 6 hour wait deadline" }
schtasks /Delete /TN $TaskName /F 2>$null
Remove-Item $XmlPath -Force -ErrorAction SilentlyContinue
Write-Host "register done (started=$started)"