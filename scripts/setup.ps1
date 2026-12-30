# NoteFactory public setup (PowerShell)
# Usage: scripts/setup.ps1

$ErrorActionPreference = "Stop"

$callerDir = (Get-Location).ProviderPath
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$rootDir = Split-Path -Parent $scriptDir
Set-Location -LiteralPath $rootDir

$python = @("python", "py", "python3") |
    Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } |
    Select-Object -First 1
if (-not $python) {
    throw "Python 3.10+ was not found. Install Python, then run this script again."
}

if (-not (Test-Path -LiteralPath ".venv")) {
    & $python -m venv .venv
}

$venvPython = Join-Path ".venv" "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    $venvPython = Join-Path ".venv" "bin/python"
}
if (-not (Test-Path -LiteralPath $venvPython)) {
    throw "Could not find Python inside .venv."
}

& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r requirements.txt

$rawNfHome = if ($null -ne $env:NOTEFACTORY_HOME) { $env:NOTEFACTORY_HOME.Trim() } else { "" }
$userHome = if ($null -ne $HOME) { ([string]$HOME).Trim() } else { "" }
$baseDir = if ($callerDir) { $callerDir } else { (Get-Location).ProviderPath }
if ($rawNfHome -eq "~") {
    if (-not $userHome) {
        Write-Error "HOME is not set; cannot expand '~' in NOTEFACTORY_HOME."
        exit 1
    }
    $nfHome = $userHome
} elseif ($rawNfHome -match '^~[/\\](.*)$') {
    if (-not $userHome) {
        Write-Error "HOME is not set; cannot expand '~/' in NOTEFACTORY_HOME."
        exit 1
    }
    $nfHome = Join-Path $userHome $Matches[1]
} elseif ($rawNfHome) {
    if ([System.IO.Path]::IsPathRooted($rawNfHome)) {
        $nfHome = $rawNfHome
    } else {
        $nfHome = [System.IO.Path]::GetFullPath([System.IO.Path]::Combine($baseDir, $rawNfHome))
    }
} else {
    if (-not $userHome) {
        Write-Error "HOME is not set; set HOME or NOTEFACTORY_HOME before running setup.ps1."
        exit 1
    }
    $nfHome = Join-Path $userHome ".notefactory"
}
$homeEnvFile = Join-Path $nfHome ".env.local"

if (Test-Path -LiteralPath $homeEnvFile -PathType Leaf) {
    if (Test-Path -LiteralPath ".env.local" -PathType Leaf) {
        Write-Host "Kept existing persistent config at $homeEnvFile and legacy .env.local in plugin folder (legacy .env.local currently takes precedence; compare both files manually, copy any needed keys into $homeEnvFile, then remove the legacy file to use $homeEnvFile)."
    } else {
        Write-Host "Reusing persistent config at $homeEnvFile (skipped copying .env.local into plugin folder)."
    }
} elseif (Test-Path -LiteralPath ".env.local" -PathType Leaf) {
    Write-Host "Kept existing legacy .env.local in plugin folder. Migrate it to $homeEnvFile with: python scripts/migrate_to_home.py --source . --execute"
} else {
    [System.IO.Directory]::CreateDirectory($nfHome) | Out-Null
    Copy-Item -LiteralPath ".env.example" -Destination $homeEnvFile
    Write-Host "Created $homeEnvFile from .env.example. Add GEMINI_API_KEY there so settings persist across plugin updates."
}

Write-Host "Setup complete. Run: .venv\Scripts\python.exe note_pipe.py <sipher.json> --out notes_out"
