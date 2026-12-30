# Launch ops_runner.py as a detached process (Win32_Process.Create)
# so an SSH disconnect cannot kill it or cause a duplicate rerun.
# ASCII only + CRLF: Korean in the command line breaks .env loading.
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("daily", "intraday", "close")]
    [string]$Job
)
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot "ops_runner.py"
if (-not (Test-Path $runner)) {
    Write-Output "MISSING ops_runner.py - sync project files first"
    exit 2
}
$logDir = Join-Path $PSScriptRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$cmd = "cmd /c cd /d $root && py agent\ops_runner.py $Job >> agent\logs\runner.log 2>&1"
$result = Invoke-CimMethod Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd }
if ($result.ReturnValue -ne 0) {
    Write-Output ("LAUNCH_FAILED return=" + $result.ReturnValue)
    exit 1
}
Write-Output ("LAUNCHED job=" + $Job + " pid=" + $result.ProcessId)
