[CmdletBinding()]
param(
    [string]$EnvironmentFile = ".\\environment.yml",
    [string]$CondaEnvName = "wuwa-autoupdate"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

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

$scriptDir = Split-Path -Path $MyInvocation.MyCommand.Path -Parent
if ([System.IO.Path]::IsPathRooted($EnvironmentFile)) {
    $resolvedEnvironmentFile = [System.IO.Path]::GetFullPath($EnvironmentFile)
} else {
    $resolvedEnvironmentFile = [System.IO.Path]::GetFullPath((Join-Path $scriptDir $EnvironmentFile))
}

if (-not (Test-Path -LiteralPath $resolvedEnvironmentFile)) {
    throw "Could not find environment file at $resolvedEnvironmentFile"
}

$condaCommand = Resolve-CondaCommand
& $condaCommand env update --name $CondaEnvName --file $resolvedEnvironmentFile --prune
if ($LASTEXITCODE -ne 0) {
    throw "Conda environment update failed with exit code $LASTEXITCODE"
}

Write-Host "Conda environment '$CondaEnvName' is ready."
Write-Host "Conda command: $condaCommand"
Write-Host "Environment file: $resolvedEnvironmentFile"
