#Requires -Version 5.1
<#
.SYNOPSIS
  Per-user, reversible installation of the tkydive Companion native messaging host.
.DESCRIPTION
  Registers HKCU\Software\Google\Chrome\NativeMessagingHosts\com.tkydive.companion
  and/or HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.tkydive.companion
  for the current Windows user only. No machine-wide registry keys, browser
  settings or extension installation are changed by this script.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$ExtensionId,

    [ValidateSet('Chrome', 'Edge', 'Both')]
    [string]$Browser = 'Both',

    [string]$PythonExe = ''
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

function ConvertTo-JsonString {
    param([string]$Value)
    $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
    return '"' + $escaped + '"'
}

function ConvertTo-CSharpString {
    param([string]$Value)
    $escaped = $Value.Replace('\', '\\').Replace('"', '\"')
    return '"' + $escaped + '"'
}

function Write-Utf8NoBom {
    param([string]$Path, [string]$Content)
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $encoding)
}

function Get-RegistryDefault {
    param([string]$SubKey)
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($SubKey, $false)
    if ($null -eq $key) { return $null }
    try {
        return $key.GetValue('')
    }
    finally {
        $key.Close()
    }
}

function Find-Csc {
    $root = $env:SystemRoot
    if ([string]::IsNullOrWhiteSpace($root)) { throw 'SystemRoot is not available.' }
    $candidates = @(
        (Join-Path $root 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'),
        (Join-Path $root 'Microsoft.NET\Framework\v4.0.30319\csc.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return $candidate
        }
    }
    throw 'C# compiler csc.exe (.NET Framework 4.x) was not found; cannot build the native host launcher.'
}

if ($ExtensionId -notmatch '^[a-p]{32}$') {
    throw 'ExtensionId must be exactly 32 lowercase letters a-p (the Chrome/Edge extension ID).'
}
if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
    throw 'LOCALAPPDATA is not available.'
}
$localAppData = [System.IO.Path]::GetFullPath($env:LOCALAPPDATA).TrimEnd('\')
$baseDir = [System.IO.Path]::GetFullPath((Join-Path $localAppData 'tkydive\companion'))
if (-not $baseDir.StartsWith($localAppData + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Companion install directory must stay under the current user LOCALAPPDATA.'
}

$projectRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$hostSource = Join-Path $projectRoot 'src\tkydive\companion_host.py'
if (-not (Test-Path -LiteralPath $hostSource -PathType Leaf)) {
    throw 'Project root does not contain src\tkydive\companion_host.py.'
}
if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $PythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
}
if (-not [System.IO.Path]::IsPathRooted($PythonExe)) {
    throw 'PythonExe must be an absolute path.'
}
$PythonExe = [System.IO.Path]::GetFullPath($PythonExe)
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw 'PythonExe does not exist or is not a file.'
}
if ([System.IO.Path]::GetFileName($PythonExe) -ne 'python.exe') {
    throw 'PythonExe must point to python.exe.'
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

# Refuse to overwrite an unrelated registration.
foreach ($subKey in $registryKeys) {
    $existing = Get-RegistryDefault -SubKey $subKey
    if ($null -ne $existing -and -not [string]::IsNullOrWhiteSpace([string]$existing)) {
        if (-not ([string]$existing).Equals($manifest, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Existing native host registration at HKCU\$subKey points elsewhere; refusing to overwrite."
        }
    }
}

# Refuse to overwrite an unrelated directory or manifest.
if (Test-Path -LiteralPath $baseDir -PathType Container) {
    if (Test-Path -LiteralPath $marker -PathType Leaf) {
        try {
            $markerObject = Get-Content -LiteralPath $marker -Raw | ConvertFrom-Json
        }
        catch {
            throw 'Existing install.json is not valid JSON; refusing to overwrite.'
        }
        $markerName = Get-JsonProperty $markerObject 'name'
        $markerVersion = Get-JsonProperty $markerObject 'version'
        $markerDir = Get-JsonProperty $markerObject 'installDir'
        if ($markerName -ne $HostName -or [int]$markerVersion -ne 1 -or
            -not ([string]$markerDir).Equals($baseDir, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw 'Existing install.json does not describe this tkydive companion install; refusing to overwrite.'
        }
    }
    else {
        $existingItems = @(Get-ChildItem -LiteralPath $baseDir -Force -ErrorAction Stop)
        if ($existingItems.Count -gt 0) {
            throw 'Install directory exists without a tkydive marker; refusing to overwrite unrelated files.'
        }
    }
}
if (Test-Path -LiteralPath $manifest -PathType Leaf) {
    try {
        $existingManifest = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
    }
    catch {
        throw 'Existing native host manifest is not valid JSON; refusing to overwrite.'
    }
    if ((Get-JsonProperty $existingManifest 'name') -ne $HostName -or
        (Get-JsonProperty $existingManifest 'type') -ne 'stdio' -or
        -not ([string](Get-JsonProperty $existingManifest 'path')).Equals($launcher, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw 'Existing native host manifest is unrelated; refusing to overwrite.'
    }
}
if (Test-Path -LiteralPath $config -PathType Leaf) {
    try {
        $existingConfig = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
    }
    catch {
        throw 'Existing host.json is not valid JSON; refusing to overwrite.'
    }
    $existingIds = Get-JsonProperty $existingConfig 'allowed_extension_ids'
    if ((Get-JsonProperty $existingConfig 'v') -ne 1 -or $null -eq $existingIds) {
        throw 'Existing host.json is unrelated; refusing to overwrite.'
    }
}

New-Item -ItemType Directory -Path $binDir -Force | Out-Null

$cs = @"
using System;
using System.Diagnostics;
using System.Text;

internal static class Program
{
    private static string Quote(string value)
    {
        if (value.Length == 0) return "\"\"";
        var sb = new StringBuilder();
        sb.Append('"');
        int backslashes = 0;
        foreach (char c in value)
        {
            if (c == '\\') { backslashes++; continue; }
            if (c == '"')
            {
                sb.Append('\\', backslashes * 2 + 1);
                sb.Append('"');
                backslashes = 0;
                continue;
            }
            if (backslashes > 0) { sb.Append('\\', backslashes); backslashes = 0; }
            sb.Append(c);
        }
        if (backslashes > 0) sb.Append('\\', backslashes * 2);
        sb.Append('"');
        return sb.ToString();
    }

    private static int Main(string[] args)
    {
        try
        {
            var psi = new ProcessStartInfo();
            psi.FileName = $(ConvertTo-CSharpString $PythonExe);
            var arguments = new StringBuilder("-m tkydive.companion_host");
            foreach (var arg in args)
            {
                arguments.Append(' ');
                arguments.Append(Quote(arg));
            }
            psi.Arguments = arguments.ToString();
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.WorkingDirectory = $(ConvertTo-CSharpString $projectRoot);
            var srcPath = $(ConvertTo-CSharpString (Join-Path $projectRoot 'src'));
            var existingPythonPath = psi.EnvironmentVariables["PYTHONPATH"];
            psi.EnvironmentVariables["PYTHONPATH"] = string.IsNullOrEmpty(existingPythonPath)
                ? srcPath
                : srcPath + ";" + existingPythonPath;
            psi.EnvironmentVariables["TKYDIVE_COMPANION_CONFIG"] = $(ConvertTo-CSharpString $config);
            using (var process = Process.Start(psi))
            {
                if (process == null)
                {
                    Console.Error.WriteLine("tkydive native host launcher could not start python");
                    return 1;
                }
                process.WaitForExit();
                return process.ExitCode;
            }
        }
        catch (Exception ex)
        {
            Console.Error.WriteLine("tkydive native host launcher error: " + ex.Message);
            return 1;
        }
    }
}
"@
$markerExisted = Test-Path -LiteralPath $marker -PathType Leaf
$tempLauncher = Join-Path $binDir ('.tkydive-native-host.' + $PID + '.exe')
try {
    Write-Utf8NoBom -Path $launcherSource -Content $cs

    $csc = Find-Csc
    & $csc /nologo /target:exe "/out:$tempLauncher" $launcherSource
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $tempLauncher -PathType Leaf)) {
        throw 'Failed to compile the native host launcher.'
    }
    Move-Item -LiteralPath $tempLauncher -Destination $launcher -Force

    $configJson = "{`n  `"v`": 1,`n  `"allowed_extension_ids`": [`n    $(ConvertTo-JsonString $ExtensionId)`n  ]`n}`n"
    Write-Utf8NoBom -Path $config -Content $configJson

    $manifestJson = "{`n  `"name`": $(ConvertTo-JsonString $HostName),`n  `"description`": `"tkydive Companion native messaging host`",`n  `"path`": $(ConvertTo-JsonString $launcher),`n  `"type`": `"stdio`",`n  `"allowed_origins`": [`n    $(ConvertTo-JsonString ("chrome-extension://$ExtensionId/"))`n  ]`n}`n"
    Write-Utf8NoBom -Path $manifest -Content $manifestJson

    $markerJson = "{`n  `"name`": $(ConvertTo-JsonString $HostName),`n  `"version`": 1,`n  `"installDir`": $(ConvertTo-JsonString $baseDir),`n  `"extensionId`": $(ConvertTo-JsonString $ExtensionId)`n}`n"
    Write-Utf8NoBom -Path $marker -Content $markerJson
}
catch {
    if (Test-Path -LiteralPath $tempLauncher -PathType Leaf) {
        Remove-Item -LiteralPath $tempLauncher -Force -ErrorAction SilentlyContinue
    }
    if (-not $markerExisted) {
        foreach ($file in @($launcher, $launcherSource, $manifest, $config, $marker)) {
            if (Test-Path -LiteralPath $file -PathType Leaf) {
                Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
            }
        }
        foreach ($dir in @($binDir, $baseDir)) {
            if (Test-Path -LiteralPath $dir -PathType Container) {
                $items = @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)
                if ($items.Count -eq 0) {
                    Remove-Item -LiteralPath $dir -Force -ErrorAction SilentlyContinue
                }
            }
        }
    }
    throw
}

foreach ($subKey in $registryKeys) {
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($subKey)
    if ($null -eq $key) { throw "Failed to create HKCU\$subKey." }
    try {
        $key.SetValue('', $manifest, [Microsoft.Win32.RegistryValueKind]::String)
    }
    finally {
        $key.Close()
    }
}

Write-Host "tkydive Companion native host installed for current user."
Write-Host "Manifest: $manifest"
Write-Host "Launcher: $launcher"
Write-Host "Extension ID: $ExtensionId"
Write-Host "Registered: $($registryKeys -join ', ')"
