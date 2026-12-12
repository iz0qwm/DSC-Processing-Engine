param(
    [string]$InnoSetup = "$env:ProgramFiles\Inno Setup 7\ISCC.exe"
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = (Resolve-Path (Join-Path $root '.venv-build\Scripts\python.exe')).Path
$inno = (Resolve-Path -LiteralPath $InnoSetup).Path
$work = Join-Path $root ("build\full-" + [Guid]::NewGuid().ToString('N'))
$oldPath = $env:PATH
$oldCache = $env:PYINSTALLER_CONFIG_DIR
Push-Location $root
try {
    New-Item -ItemType Directory -Path $work | Out-Null
    $env:PATH = "$env:SystemRoot\System32;$env:SystemRoot"
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $work 'cache'
    & $python -I -B -m PyInstaller --clean --noconfirm --distpath "$work\bundle" --workpath "$work\pyi" "$PSScriptRoot\DSCProcessingEngine.spec"
    if ($LASTEXITCODE -ne 0) { throw 'Raccolta del runtime non riuscita.' }
    & $python -I -B "$PSScriptRoot\package.py" $work $inno
    if ($LASTEXITCODE -ne 0) { throw "Verifica o confezionamento non riusciti. Controllare $work." }
    Get-ChildItem -LiteralPath "$work\installer" | Select-Object FullName, Length
} finally {
    $env:PATH = $oldPath
    $env:PYINSTALLER_CONFIG_DIR = $oldCache
    Pop-Location
}
