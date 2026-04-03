[CmdletBinding()]
param(
    [Alias("TaskName")]
    [string]$StartupItemName = "SteamAcfAutoSync.cmd"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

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

$startupDir = [Environment]::GetFolderPath("Startup")
$startupFile = Join-Path $startupDir (Normalize-StartupFileName -Name $StartupItemName)

if (Test-Path -LiteralPath $startupFile) {
    Remove-Item -LiteralPath $startupFile -Force
    Write-Host "Removed startup item '$startupFile'."
} else {
    Write-Host "Startup item not found: $startupFile"
}
