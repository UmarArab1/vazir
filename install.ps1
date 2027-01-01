param(
    [switch]$Uninstall,
    [switch]$Purge
)

$ErrorActionPreference = "Stop"
$Repo = "UmarArab1/vazir"
$Asset = "vazir-windows-x64.zip"
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\vazir"

function Show-VazirBanner {
    Write-Host ""
    Write-Host "  ██╗   ██╗ █████╗ ███████╗██╗██████╗ " -ForegroundColor Cyan
    Write-Host "  ██║   ██║██╔══██╗╚══███╔╝██║██╔══██╗" -ForegroundColor Cyan
    Write-Host "  ██║   ██║███████║  ███╔╝ ██║██████╔╝" -ForegroundColor Cyan
    Write-Host "  ╚██╗ ██╔╝██╔══██║ ███╔╝  ██║██╔══██╗" -ForegroundColor DarkCyan
    Write-Host "   ╚████╔╝ ██║  ██║███████╗██║██║  ██║" -ForegroundColor DarkCyan
    Write-Host "    ╚═══╝  ╚═╝  ╚═╝╚══════╝╚═╝╚═╝  ╚═╝" -ForegroundColor DarkCyan
    Write-Host "    Autonomous Local Coding Agent · CLI & Web UI" -ForegroundColor Gray
    Write-Host ""
}

function Remove-FromUserPath([string]$TargetDir) {
    $Norm = $TargetDir.TrimEnd("\")
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $UserPath) { return }
    $Filtered = ($UserPath -split ";") | Where-Object { $_ -and ($_.TrimEnd("\") -ine $Norm) }
    [Environment]::SetEnvironmentVariable("Path", ($Filtered -join ";"), "User")
}

Show-VazirBanner

if ($Uninstall) {
    Write-Host "[1/2] Removing vazir installation..." -ForegroundColor Yellow
    if (Test-Path $InstallDir) {
        Remove-Item -Path $InstallDir -Recurse -Force
        Write-Host "  Removed $InstallDir" -ForegroundColor Green
    } else {
        Write-Host "  Install directory not found: $InstallDir" -ForegroundColor DarkGray
    }
    Remove-FromUserPath $InstallDir
    Write-Host "  Cleaned User PATH." -ForegroundColor Green
    if ($Purge) {
        $CfgDir = Join-Path $HOME ".config\vazir"
        $DataDir = Join-Path $HOME ".vazir"
        foreach ($d in @($CfgDir, $DataDir)) {
            if (Test-Path $d) {
                Remove-Item -Path $d -Recurse -Force
                Write-Host "  Purged $d" -ForegroundColor Green
            }
        }
    }
    Write-Host "[2/2] Done. Restart your terminal." -ForegroundColor Cyan
    return
}

Write-Host "[1/4] Fetching latest vazir release..." -ForegroundColor Cyan
$Release = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers @{ "User-Agent" = "vazir-installer" }
$Tag = $Release.tag_name
$ZipAsset = $Release.assets | Where-Object { $_.name -eq $Asset } | Select-Object -First 1
$SumAsset = $Release.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" } | Select-Object -First 1

if (-not $ZipAsset) {
    throw "Asset '$Asset' not found in release $Tag"
}

$Tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("vazir_install_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $Tmp | Out-Null
try {
    $ZipPath = Join-Path $Tmp $Asset
    $SizeMb = if ($ZipAsset.size) { [math]::Round($ZipAsset.size / 1MB, 1) } else { "?" }
    Write-Host "[2/4] Downloading $Tag ($Asset, $SizeMb MB)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $ZipAsset.browser_download_url -OutFile $ZipPath

    if ($SumAsset) {
        $SumPath = Join-Path $Tmp "SHA256SUMS.txt"
        Invoke-WebRequest -Uri $SumAsset.browser_download_url -OutFile $SumPath
        $Expected = (Get-Content $SumPath | Where-Object { $_ -match $Asset } | Select-Object -First 1) -split "\s+" | Select-Object -First 1
        $Actual = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLower()
        if ($Expected -and $Actual -ne $Expected.ToLower()) {
            throw "SHA-256 verification failed! Expected $Expected, got $Actual"
        }
        Write-Host "  [ok] SHA-256 verified." -ForegroundColor Green
    }

    Write-Host "[3/4] Installing to $InstallDir..." -ForegroundColor Cyan
    $ExtractDir = Join-Path $Tmp "extract"
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force

    if (Test-Path $InstallDir) {
        Remove-Item -Path $InstallDir -Recurse -Force
    }
    $SrcDir = Join-Path $ExtractDir "vazir"
    if (-not (Test-Path $SrcDir)) { $SrcDir = $ExtractDir }
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Copy-Item -Path (Join-Path $SrcDir "*") -Destination $InstallDir -Recurse -Force

    Write-Host "[4/4] Configuring PATH..." -ForegroundColor Cyan
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not ($UserPath -split ";" | Where-Object { $_.TrimEnd("\") -ieq $InstallDir.TrimEnd("\") })) {
        $NewPath = if ($UserPath) { "$UserPath;$InstallDir" } else { $InstallDir }
        [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
        $env:Path = "$env:Path;$InstallDir"
        Write-Host "  [ok] Added $InstallDir to User PATH." -ForegroundColor Green
    } else {
        Write-Host "  [ok] PATH already configured." -ForegroundColor DarkGray
    }

    Write-Host ""
    Write-Host "  ✓ vazir $Tag installed successfully!" -ForegroundColor Green
    Write-Host "  Quick start (restart terminal first if PATH changed):" -ForegroundColor White
    Write-Host "    vazir setup           Configure API keys & defaults" -ForegroundColor Cyan
    Write-Host "    vazir                 Start interactive CLI" -ForegroundColor Cyan
    Write-Host "    vazir web             Launch Web UI" -ForegroundColor Cyan
    Write-Host "    vazir doctor --ping   Verify models & environment" -ForegroundColor Cyan
    Write-Host "    vazir uninstall       Remove Vazir CLI" -ForegroundColor DarkGray
    Write-Host ""
} finally {
    Remove-Item -Path $Tmp -Recurse -Force -ErrorAction SilentlyContinue
}
