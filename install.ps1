$ErrorActionPreference = "Stop"
$Repo = "UmarArab1/vazir"
$Asset = "vazir-windows-x64.zip"
$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\vazir"

Write-Host "Fetching latest vazir release..." -ForegroundColor Cyan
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
    Write-Host "Downloading $Tag ($Asset)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $ZipAsset.browser_download_url -OutFile $ZipPath

    if ($SumAsset) {
        $SumPath = Join-Path $Tmp "SHA256SUMS.txt"
        Invoke-WebRequest -Uri $SumAsset.browser_download_url -OutFile $SumPath
        $Expected = (Get-Content $SumPath | Where-Object { $_ -match $Asset } | Select-Object -First 1) -split "\s+" | Select-Object -First 1
        $Actual = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLower()
        if ($Expected -and $Actual -ne $Expected.ToLower()) {
            throw "SHA-256 verification failed! Expected $Expected, got $Actual"
        }
        Write-Host "SHA-256 verified." -ForegroundColor Green
    }

    $ExtractDir = Join-Path $Tmp "extract"
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force

    if (Test-Path $InstallDir) {
        Remove-Item -Path $InstallDir -Recurse -Force
    }
    $SrcDir = Join-Path $ExtractDir "vazir"
    if (-not (Test-Path $SrcDir)) { $SrcDir = $ExtractDir }
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    Copy-Item -Path (Join-Path $SrcDir "*") -Destination $InstallDir -Recurse -Force

    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not ($UserPath -split ";" | Where-Object { $_.TrimEnd("\") -ieq $InstallDir.TrimEnd("\") })) {
        $NewPath = if ($UserPath) { "$UserPath;$InstallDir" } else { $InstallDir }
        [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
        $env:Path = "$env:Path;$InstallDir"
        Write-Host "Added $InstallDir to User PATH." -ForegroundColor Green
    }

    Write-Host "vazir $Tag installed to $InstallDir" -ForegroundColor Green
    Write-Host "Restart your terminal and run: vazir" -ForegroundColor Cyan
} finally {
    Remove-Item -Path $Tmp -Recurse -Force -ErrorAction SilentlyContinue
}
