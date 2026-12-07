<#
.SYNOPSIS
Install or uninstall the WecomBridge Antigravity Desktop Sidecar adapter.

.DESCRIPTION
Validates sidecar/wecom_bridge_sidecar/main.mjs with `node --check`, copies
sidecar.json and main.mjs into $env:USERPROFILE\.gemini\config\sidecars\wecom_bridge_sidecar\,
and inspects (or optionally updates with -RegisterInConfig) config.json using UTF-8 without BOM.

.EXAMPLE
.\scripts\install_antigravity_sidecar.ps1
.\scripts\install_antigravity_sidecar.ps1 -RegisterInConfig
.\scripts\install_antigravity_sidecar.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$RegisterInConfig,
    [switch]$Uninstall,
    [string]$ConfigDir = (Join-Path $env:USERPROFILE ".gemini\config")
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$SidecarId = "wecom_bridge_sidecar"
$SidecarSrcDir = Join-Path $RepoRoot "sidecar\$SidecarId"
$SidecarDestDir = Join-Path $ConfigDir "sidecars\$SidecarId"
$ConfigJsonPath = Join-Path $ConfigDir "config.json"
$ConfigBackupPath = Join-Path $ConfigDir "config.json.bak.wecom"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Read-Utf8Json {
    param([Parameter(Mandatory = $true)][string]$Path)
    $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    if ([string]::IsNullOrWhiteSpace($raw)) {
        return [PSCustomObject]@{}
    }
    return ($raw | ConvertFrom-Json)
}

function Write-Utf8NoBomJson {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Object
    )
    $json = ($Object | ConvertTo-Json -Depth 20) + "`n"
    [System.IO.File]::WriteAllText($Path, $json, $Utf8NoBom)
}

function Ensure-ConfigBackup {
    param(
        [Parameter(Mandatory = $true)][string]$SourcePath,
        [Parameter(Mandatory = $true)][string]$BackupPath
    )
    if (-not (Test-Path -LiteralPath $BackupPath -PathType Leaf)) {
        Copy-Item -LiteralPath $SourcePath -Destination $BackupPath -Force
        Write-Host "Backed up config.json to '$BackupPath'."
    } else {
        Write-Host "Existing config backup preserved at '$BackupPath'."
    }
}

if ($Uninstall) {
    Write-Host "Uninstalling WecomBridge Antigravity sidecar..."
    if (Test-Path -LiteralPath $SidecarDestDir -PathType Container) {
        Remove-Item -LiteralPath $SidecarDestDir -Recurse -Force
        Write-Host "Removed sidecar directory '$SidecarDestDir'."
    } else {
        Write-Host "Sidecar directory not present: '$SidecarDestDir'."
    }

    if (Test-Path -LiteralPath $ConfigJsonPath -PathType Leaf) {
        $configObj = Read-Utf8Json -Path $ConfigJsonPath
        if ($configObj -and ($configObj.PSObject.Properties.Name -contains "sidecars") -and $configObj.sidecars) {
            if ($configObj.sidecars.PSObject.Properties.Name -contains $SidecarId) {
                Ensure-ConfigBackup -SourcePath $ConfigJsonPath -BackupPath $ConfigBackupPath
                $configObj.sidecars.PSObject.Properties.Remove($SidecarId) | Out-Null
                Write-Utf8NoBomJson -Path $ConfigJsonPath -Object $configObj
                Write-Host "Removed '$SidecarId' entry from '$ConfigJsonPath'."
            } else {
                Write-Host "No '$SidecarId' entry found in '$ConfigJsonPath'."
            }
        }
    }

    Write-Host ""
    Write-Host "Uninstall complete. Restart Antigravity Desktop if the sidecar was running."
    exit 0
}

$SrcManifest = Join-Path $SidecarSrcDir "sidecar.json"
$SrcMain = Join-Path $SidecarSrcDir "main.mjs"

if (-not (Test-Path -LiteralPath $SrcManifest -PathType Leaf)) {
    throw "Missing sidecar manifest: $SrcManifest"
}
if (-not (Test-Path -LiteralPath $SrcMain -PathType Leaf)) {
    throw "Missing sidecar entrypoint: $SrcMain"
}

Write-Host "Validating Node.js syntax via 'node --check'..."
& node --check $SrcMain
if ($LASTEXITCODE -ne 0) {
    throw "node --check failed for '$SrcMain' with exit code $LASTEXITCODE"
}
Write-Host "Syntax check passed."

if (-not (Test-Path -LiteralPath $SidecarDestDir -PathType Container)) {
    New-Item -ItemType Directory -Path $SidecarDestDir -Force | Out-Null
}

Copy-Item -LiteralPath $SrcManifest -Destination (Join-Path $SidecarDestDir "sidecar.json") -Force
Copy-Item -LiteralPath $SrcMain -Destination (Join-Path $SidecarDestDir "main.mjs") -Force
Write-Host "Installed sidecar files to '$SidecarDestDir'."

$ConfigRegistered = $false
if (Test-Path -LiteralPath $ConfigJsonPath -PathType Leaf) {
    $configObj = Read-Utf8Json -Path $ConfigJsonPath
    if (-not $configObj) {
        throw "Failed to parse JSON from '$ConfigJsonPath'."
    }

    $hasSidecarsProp = $configObj.PSObject.Properties.Name -contains "sidecars"
    $hasEntry = $hasSidecarsProp -and $configObj.sidecars -and ($configObj.sidecars.PSObject.Properties.Name -contains $SidecarId)

    if ($RegisterInConfig) {
        Ensure-ConfigBackup -SourcePath $ConfigJsonPath -BackupPath $ConfigBackupPath
        if (-not $hasSidecarsProp -or $null -eq $configObj.sidecars) {
            $configObj | Add-Member -MemberType NoteProperty -Name "sidecars" -Value ([PSCustomObject]@{}) -Force
        }
        if (-not ($configObj.sidecars.PSObject.Properties.Name -contains $SidecarId)) {
            $entry = [PSCustomObject]@{
                enabled             = $true
                resolvedPermissions = [PSCustomObject]@{}
                schemaVersion       = 1
            }
            $configObj.sidecars | Add-Member -MemberType NoteProperty -Name $SidecarId -Value $entry -Force
            Write-Utf8NoBomJson -Path $ConfigJsonPath -Object $configObj
            Write-Host "Registered '$SidecarId' (enabled=true) in '$ConfigJsonPath' (UTF-8 without BOM)."
        } else {
            $existing = $configObj.sidecars.$SidecarId
            if (-not ($existing.PSObject.Properties.Name -contains "enabled") -or (-not $existing.enabled)) {
                $existing | Add-Member -MemberType NoteProperty -Name "enabled" -Value $true -Force
                Write-Utf8NoBomJson -Path $ConfigJsonPath -Object $configObj
                Write-Host "Enabled existing '$SidecarId' entry in '$ConfigJsonPath' (UTF-8 without BOM)."
            } else {
                Write-Host "Preserved existing enabled '$SidecarId' entry in '$ConfigJsonPath'."
            }
        }
        $ConfigRegistered = $true
    } else {
        $ConfigRegistered = $hasEntry
        Write-Host "Checked '$ConfigJsonPath' (valid JSON; config.json unchanged because -RegisterInConfig was not specified)."
    }
} else {
    Write-Host "Config file not found at '$ConfigJsonPath'; skipping config.json check."
}

$ExpectedDiscoveryPath = Join-Path $env:USERPROFILE ".gemini\antigravity\sidecar_data\$SidecarId\bridge_endpoint.json"
Write-Host ""
Write-Host "--- Installation Summary ---"
Write-Host "Sidecar path      : $SidecarDestDir"
Write-Host "Config registered : $ConfigRegistered"
Write-Host "Endpoint file     : $ExpectedDiscoveryPath"
Write-Host "Next steps:"
Write-Host "  1. Restart Antigravity Desktop so it discovers and launches '$SidecarId'."
Write-Host "  2. Confirm '$ExpectedDiscoveryPath' is created once Antigravity starts the sidecar."
Write-Host "  3. If Antigravity does not auto-discover from sidecars\, re-run with -RegisterInConfig."
