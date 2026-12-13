# run_v4_launch.ps1 — register + run a DSH_V4_* task, or run the task's inner
# command directly when invoked as the task action (-RunInner).
#
# Register mode (from an unconfined shell, e.g. the DSH pwsh tool):
#   powershell -File run_v4_launch.ps1 -XmlPath <path> -TaskName <name>
# RunInner mode (the task's own action, spawned unconfined by the scheduler):
#   powershell -File run_v4_launch.ps1 -RunInner -InnerCommand "<python args>"
param(
    [Parameter(Mandatory = $true)][string]$XmlPath,
    [Parameter(Mandatory = $true)][string]$TaskName,
    [string]$InnerCommand = '',
    [switch]$RunInner
)
$ErrorActionPreference = 'Stop'
if ($RunInner) {
    if (-not $InnerCommand) { throw 'RunInner requires -InnerCommand' }
    # InnerCommand is "<exe> <args...>" with quoted paths. Split on whitespace
    # outside quotes, then launch via ArgumentList (no cmd.exe, no % expansion).
    $tokens = [System.Collections.Generic.List[string]]::new()
    $current = ''
    $inQuote = $false
    foreach ($ch in $InnerCommand.ToCharArray()) {
        if ($ch -eq '"') { $inQuote = -not $inQuote; continue }
        if (-not $inQuote -and ($ch -eq ' ' -or $ch -eq "`t")) {
            if ($current) { $tokens.Add($current); $current = '' }
            continue
        }
        $current += $ch
    }
    if ($current) { $tokens.Add($current) }
    if ($tokens.Count -lt 1) { throw 'InnerCommand parsed to zero tokens' }
    $psi = [System.Diagnostics.ProcessStartInfo]::new()
    $psi.FileName = $tokens[0]
    $psi.Arguments = $tokens[1..($tokens.Count - 1)] -join ' '
    $psi.UseShellExecute = $false
    $proc = [System.Diagnostics.Process]::Start($psi)
    $proc.WaitForExit()
    Write-Host "inner exit=$($proc.ExitCode)"
    exit $proc.ExitCode
}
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
Write-Host "wrapper done (started=$started)"