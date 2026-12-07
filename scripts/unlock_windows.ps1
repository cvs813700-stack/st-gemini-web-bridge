#requires -Version 5.1
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$rootDir = Split-Path -Parent $PSScriptRoot
$roots = @("$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles\Python")
$found = @()
foreach ($r in $roots) {
    if (Test-Path -LiteralPath $r) {
        $found += @(Get-ChildItem -LiteralPath $r -Filter 'python.exe' -Recurse -Depth 2 -ErrorAction SilentlyContinue |
                    Where-Object { $_.FullName -match '\\Python3\d+\\python\.exe$' })
    }
}
$py = $null
if ($found.Count -gt 0) {
    $py = ($found | Sort-Object FullName -Descending | Select-Object -First 1).FullName
} else {
    $pyL = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyL) {
        try {
            $exe = & $pyL.Source -3 -c "import sys;print(sys.executable)" 2>$null
            if ($exe -and (Test-Path -LiteralPath ([string]$exe).Trim())) { $py = ([string]$exe).Trim() }
        } catch {}
    }
    if (-not $py) { $py = (Get-Command python.exe).Source }
}
& $py (Join-Path $rootDir 'unlock.py') @ExtraArgs