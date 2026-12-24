#Requires -Version 5.1
<#
.SYNOPSIS
  Per-user, reversible removal of the tkydive Companion native messaging host.
.DESCRIPTION
  Removes only HKCU native-host registrations that point to this script's
  manifest path and only the known files of a marked tkydive Companion install.
  It never removes the unpacked browser extension or unrelated registry values.
#>
[CmdletBinding()]
param(
    [string]$ExtensionId = '',

    [ValidateSet('Chrome', 'Edge', 'Both')]
    [string]$Browser = 'Both'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$HostName = 'com.tkydive.companion'
$ManifestName = 'com.tkydive.companion.json'

function Get-JsonProperty {
    param($Object, [string]$Name)
    if ($null -eq $Object) { return $null }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    return $property.Value
}

if (-not [string]::IsNullOrWhiteSpace($ExtensionId) -and $ExtensionId -notmatch '^[a-p]{32}$') {
    throw 'ExtensionId must be exactly 32 lowercase letters a-p when provided.'
}
if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    throw 'LOCALAPPDATA is not available.'
}
$localAppData = [System.IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd('\')
$baseDir = [System.IO.Path]::GetFullPath((Join-Path $localAppData 'tkydive\companion'))
if (-not $baseDir.StartsWith($localAppData + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Companion install directory must stay under the current user LOCALAPPDATA.'
}

$binDir = Join-Path $baseDir 'bin'
$launcher = Join-Path $binDir 'tkydive-native-host.exe'
$launcherSource = Join-Path $binDir 'tkydive-native-host.cs'
$manifest = Join-Path $baseDir $ManifestName
$config = Join-Path $baseDir 'host.json'
$marker = Join-Path $baseDir 'install.json'

$registryKeys = @()
if ($Browser -eq 'Chrome' -or $Browser -eq 'Both') {
    $registryKeys += 'Software\Google\Chrome\NativeMessagingHosts\com.tkydive.companion'
}
if ($Browser -eq 'Edge' -or $Browser -eq 'Both') {
    $registryKeys += 'Software\Microsoft\Edge\NativeMessagingHosts\com.tkydive.companion'
}

foreach ($subKey in $registryKeys) {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($subKey, $true)
    if ($null -eq $key) { continue }
    try {
        $existing = $key.GetValue('')
        if ($null -ne $existing -and ([string]$existing).Equals($manifest, [System.StringComparison]::OrdinalIgnoreCase)) {
            $key.DeleteValue('', $false)
            Write-Host "Removed HKCU\$subKey"
        }
        elseif ($null -ne $existing -and -not [string]::IsNullOrWhiteSpace([string]$existing)) {
            Write-Warning "Left HKCU\$subKey unchanged because it points elsewhere."
        }
    }
    finally {
        $key.Close()
    }
    # Remove the subkey only when it is now empty.
    $checkKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($subKey, $false)
    if ($null -ne $checkKey) {
        $empty = ($checkKey.ValueCount -eq 0 -and $checkKey.SubKeyCount -eq 0)
        $checkKey.Close()
        if ($empty) {
            [Microsoft.Win32.Registry]::CurrentUser.DeleteSubKey($subKey, $false)
        }
    }
}

if (Test-Path -LiteralPath $baseDir -PathType Container) {
    $markerOk = $false
    if (Test-Path -LiteralPath $marker -PathType Leaf) {
        try {
            $markerObject = Get-Content -LiteralPath $marker -Raw | ConvertFrom-Json
            $markerName = Get-JsonProperty $markerObject 'name'
            $markerVersion = Get-JsonProperty $markerObject 'version'
            $markerDir = Get-JsonProperty $markerObject 'installDir'
            if ($markerName -eq $HostName -and [int]$markerVersion -eq 1 -and
                ([string]$markerDir).Equals($baseDir, [System.StringComparison]::OrdinalIgnoreCase)) {
                $markerOk = $true
            }
        }
        catch {
            $markerOk = $false
        }
    }
    if ($markerOk) {
        foreach ($file in @($launcher, $launcherSource, $manifest, $config, $marker)) {
            if (Test-Path -LiteralPath $file -PathType Leaf) {
                Remove-Item -LiteralPath $file -Force
            }
        }
        if (Test-Path -LiteralPath $binDir -PathType Container) {
            $binItems = @(Get-ChildItem -LiteralPath $binDir -Force -ErrorAction Stop)
            if ($binItems.Count -eq 0) {
                Remove-Item -LiteralPath $binDir -Force
            }
        }
        $baseItems = @(Get-ChildItem -LiteralPath $baseDir -Force -ErrorAction Stop)
        if ($baseItems.Count -eq 0) {
            Remove-Item -LiteralPath $baseDir -Force
        }
        Write-Host "Removed tkydive Companion files under $baseDir"
    }
    else {
        Write-Warning "Left $baseDir unchanged because install.json is missing or unrelated. Remove it manually if it is yours."
    }
}

Write-Host 'tkydive Companion native host uninstall finished. Remove the unpacked extension manually in the browser if desired.'
