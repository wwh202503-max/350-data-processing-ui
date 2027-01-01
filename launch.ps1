param([switch]$Check)
$ErrorActionPreference = 'Stop'
try {
    $configPath = Join-Path $PSScriptRoot 'config.json'
    $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $runtime = $config.python_executable
    if (!(Test-Path -LiteralPath $runtime -PathType Leaf)) {
        throw 'Configured Python executable does not exist. Update python_executable in config.json.'
    }
    if ($Check) {
        & $runtime -B -X utf8 -c "import tkinter,numpy,scipy,matplotlib,PIL"
        if ($LASTEXITCODE -ne 0) { throw 'Scientific Python dependencies are missing.' }
        exit 0
    }
    $windowless = Join-Path (Split-Path -Parent $runtime) 'pythonw.exe'
    if (Test-Path -LiteralPath $windowless -PathType Leaf) { $runtime = $windowless }
    $script = Join-Path $PSScriptRoot 'macs_hmi.pyw'
    Start-Process -FilePath $runtime -ArgumentList @('-B', '-X', 'utf8', ('"' + $script + '"')) -WindowStyle Hidden
} catch {
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($_.Exception.Message, 'MACS launch') | Out-Null
    exit 1
}
