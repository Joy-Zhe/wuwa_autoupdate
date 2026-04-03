[CmdletBinding()]
param(
    [string]$ConfigPath = ".\\targets.json",
    [Alias("TaskName")]
    [string]$StartupItemName = "SteamAcfAutoSync.cmd",
    [int]$DelaySeconds = 90,
    [string]$CondaEnvName = "wuwa-autoupdate"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($DelaySeconds -lt 0) {
    throw "DelaySeconds must be greater than or equal to 0."
}

function Resolve-CondaCommand {
    foreach ($name in @("conda", "conda.exe", "conda.bat")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($command) {
            if ($command.Path) {
                return $command.Path
            }
            if ($command.Source) {
                return $command.Source
            }
            return $command.Name
        }
    }

    throw "Could not resolve conda from PATH. Please make sure 'conda' is available in your shell."
}

function Normalize-StartupFileName {
    param(
        [string]$Name
    )

    if ([string]::IsNullOrWhiteSpace($Name)) {
        throw "Startup item name must not be empty."
    }

    if ([System.IO.Path]::GetExtension($Name)) {
        return $Name
    }

    return "$Name.cmd"
}

$scriptDir = Split-Path -Path $MyInvocation.MyCommand.Path -Parent
if ([System.IO.Path]::IsPathRooted($ConfigPath)) {
    $resolvedConfigPath = [System.IO.Path]::GetFullPath($ConfigPath)
} else {
    $resolvedConfigPath = [System.IO.Path]::GetFullPath((Join-Path $scriptDir $ConfigPath))
}

$scriptPath = Join-Path $scriptDir "update_acf.py"
if (-not (Test-Path -LiteralPath $scriptPath)) {
    throw "Could not find update_acf.py at $scriptPath"
}
if (-not (Test-Path -LiteralPath $resolvedConfigPath)) {
    throw "Could not find targets config at $resolvedConfigPath"
}

$condaCommand = Resolve-CondaCommand
$logsDir = Join-Path $scriptDir "logs"
$startupDir = [Environment]::GetFolderPath("Startup")
$startupFile = Join-Path $startupDir (Normalize-StartupFileName -Name $StartupItemName)
$stdoutLog = Join-Path $logsDir "startup_runner.log"

$launcherContent = @(
    "@echo off",
    "setlocal",
    "if not exist `"$logsDir`" mkdir `"$logsDir`"",
    "timeout /t $DelaySeconds /nobreak >nul",
    "call `"$condaCommand`" run --no-capture-output -n `"$CondaEnvName`" python `"$scriptPath`" --config `"$resolvedConfigPath`" >> `"$stdoutLog`" 2>&1",
    "exit /b %errorlevel%"
) -join "`r`n"

[System.IO.File]::WriteAllText($startupFile, $launcherContent + "`r`n", [System.Text.UTF8Encoding]::new($false))

Write-Host "Registered startup item '$startupFile'."
Write-Host "Conda command: $condaCommand"
Write-Host "Conda env: $CondaEnvName"
Write-Host "Config: $resolvedConfigPath"
