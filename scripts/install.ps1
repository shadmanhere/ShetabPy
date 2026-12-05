[CmdletBinding()]
param(
    [string]$Version = $(if ($env:SHETABPY_VERSION) { $env:SHETABPY_VERSION } else { "latest" }),
    [string]$InstallDir = $(
        if ($env:SHETABPY_INSTALL_DIR) { $env:SHETABPY_INSTALL_DIR }
        else { Join-Path $env:LOCALAPPDATA "ShetabPy\bin" }
    )
)

$ErrorActionPreference = "Stop"
$Repo = "shadmanhere/ShetabPy"
$AssetName = "shetabpy-windows-x86_64.exe"

if ([Environment]::Is64BitOperatingSystem -eq $false) {
    throw "ShetabPy prebuilt binaries currently require 64-bit Windows."
}

if ($Version -eq "latest") {
    $BaseUrl = "https://github.com/$Repo/releases/latest/download"
} else {
    $Tag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
    $BaseUrl = "https://github.com/$Repo/releases/download/$Tag"
}

$TempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("shetabpy-install-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

try {
    $TempExe = Join-Path $TempDir $AssetName
    $TempSums = Join-Path $TempDir "SHA256SUMS.txt"

    Write-Host "Downloading $AssetName ($Version)..."
    Invoke-WebRequest -Uri "$BaseUrl/$AssetName" -OutFile $TempExe -UseBasicParsing
    Invoke-WebRequest -Uri "$BaseUrl/SHA256SUMS.txt" -OutFile $TempSums -UseBasicParsing

    $ExpectedLine = Get-Content -Path $TempSums | Where-Object { $_ -match "\s+\*?$([regex]::Escape($AssetName))$" } | Select-Object -First 1
    if (-not $ExpectedLine) {
        throw "Checksum entry for $AssetName not found in SHA256SUMS.txt."
    }
    $ExpectedHash = ($ExpectedLine -split "\s+")[0].Trim().ToLowerInvariant()
    $ActualHash = (Get-FileHash -Path $TempExe -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedHash) {
        throw "SHA-256 verification failed for $AssetName (expected $ExpectedHash, got $ActualHash)."
    }

    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    $TargetExe = Join-Path $InstallDir "shetabpy.exe"
    Move-Item -Path $TempExe -Destination $TargetExe -Force

    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $PathEntries = @()
    if ($UserPath) {
        $PathEntries = $UserPath -split ";" | Where-Object { $_ -and $_.Trim() -ne "" }
    }
    $NormalizedInstallDir = $InstallDir.TrimEnd("\").ToLowerInvariant()
    $AlreadyOnPath = $PathEntries | Where-Object { $_.TrimEnd("\").ToLowerInvariant() -eq $NormalizedInstallDir }
    if (-not $AlreadyOnPath) {
        $NewUserPath = if ($PathEntries.Count -gt 0) { ($PathEntries + $InstallDir) -join ";" } else { $InstallDir }
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        $env:Path = "$InstallDir;$env:Path"
        Write-Host "Added $InstallDir to your User PATH."
    }

    Write-Host "Installed ShetabPy CLI to $TargetExe"
    & $TargetExe --help | Select-Object -First 3
    Write-Host "Restart your terminal if 'shetabpy' is not immediately recognized."
}
finally {
    if (Test-Path $TempDir) {
        Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
