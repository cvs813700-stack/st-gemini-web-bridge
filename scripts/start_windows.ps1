#requires -Version 5.1
param(
    [switch]$NoTunnel,
    [string]$PythonPath = ''
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}

$rootDir = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $rootDir

function Resolve-Python {
    if ($PythonPath) {
        if (Test-Path -LiteralPath $PythonPath) { return $PythonPath }
        throw "指定的 Python 不存在: $PythonPath"
    }
    $venvPy = Join-Path $rootDir '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venvPy) { return $venvPy }

    $roots = @("$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles\Python")
    $found = @()
    foreach ($r in $roots) {
        if (Test-Path -LiteralPath $r) {
            $found += @(Get-ChildItem -LiteralPath $r -Filter 'python.exe' -Recurse -Depth 2 -ErrorAction SilentlyContinue |
                        Where-Object { $_.FullName -match '\\Python3\d+\\python\.exe$' })
        }
    }
    if ($found.Count -gt 0) {
        return ($found | Sort-Object FullName -Descending | Select-Object -First 1).FullName
    }

    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $exe = & $pyLauncher.Source -3 -c "import sys;print(sys.executable)" 2>$null
            if ($exe -and (Test-Path -LiteralPath ([string]$exe).Trim())) { return ([string]$exe).Trim() }
        } catch {}
    }

    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    throw "未找到 Python 3.10+，请先安装 Python 3。"
}

function Resolve-Cloudflared {
    $cmd = Get-Command cloudflared.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $localBin = Join-Path $rootDir 'bin\cloudflared.exe'
    if (Test-Path -LiteralPath $localBin) { return $localBin }
    return $null
}

$py = Resolve-Python
Write-Host "[start] Python: $py" -ForegroundColor Cyan

$needSetup = (-not (Test-Path -LiteralPath (Join-Path $rootDir 'config\bridge.token'))) -or
             (-not (Test-Path -LiteralPath (Join-Path $rootDir 'config\mcp.key'))) -or
             (-not (Test-Path -LiteralPath (Join-Path $rootDir 'chrome_ext\config.js')))
if ($needSetup) {
    Write-Host "[start] 首次运行，正在执行 setup.py 生成本地密钥与扩展配置..." -ForegroundColor Yellow
    & $py (Join-Path $rootDir 'setup.py')
}

$settings = Get-Content -LiteralPath (Join-Path $rootDir 'config\settings.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$mcpPort = if ($settings.mcp_port) { [int]$settings.mcp_port } else { 3007 }
$mcpKey = (Get-Content -LiteralPath (Join-Path $rootDir 'config\mcp.key') -Raw -Encoding UTF8).Trim()

$cfProc = $null
try {
    if (-not $NoTunnel) {
        $cf = Resolve-Cloudflared
        if ($cf) {
            $logDir = Join-Path $rootDir 'logs'
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
            $cfOut = Join-Path $logDir 'cloudflared.out.log'
            $cfErr = Join-Path $logDir 'cloudflared.err.log'
            '' | Set-Content -LiteralPath $cfOut -Encoding UTF8
            '' | Set-Content -LiteralPath $cfErr -Encoding UTF8

            Write-Host "[tunnel] 正在启动 Cloudflare Quick Tunnel (转发 127.0.0.1:$mcpPort)..." -ForegroundColor Yellow
            $cfProc = Start-Process -FilePath $cf `
                -ArgumentList @('tunnel', '--no-autoupdate', '--url', "http://127.0.0.1:$mcpPort") `
                -WorkingDirectory $rootDir -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput $cfOut -RedirectStandardError $cfErr

            $publicUrl = ''
            for ($i = 0; $i -lt 40; $i++) {
                Start-Sleep -Milliseconds 500
                if ($cfProc.HasExited) { break }
                $txt = (Get-Content -LiteralPath $cfErr -Raw -ErrorAction SilentlyContinue) + "`n" +
                       (Get-Content -LiteralPath $cfOut -Raw -ErrorAction SilentlyContinue)
                if ($txt -match 'https://[a-zA-Z0-9-]+\.trycloudflare\.com') {
                    $publicUrl = $Matches[0]
                    break
                }
            }
            if ($publicUrl) {
                Write-Host ''
                Write-Host '====================================================================' -ForegroundColor Green
                Write-Host '  Gemini DevMode MCP 连接地址（请复制填入，勿外传）：' -ForegroundColor Green
                Write-Host "  $publicUrl/mcp/$mcpKey" -ForegroundColor Yellow
                Write-Host '====================================================================' -ForegroundColor Green
                Write-Host ''
            } else {
                Write-Host "[warn] 20 秒内未获取到 trycloudflare 地址，请检查 $cfErr" -ForegroundColor DarkYellow
            }
        } else {
            Write-Host '[warn] 未检测到 cloudflared，当前仅启动本地服务。' -ForegroundColor Yellow
            Write-Host '       安装命令: winget install Cloudflare.cloudflared' -ForegroundColor DarkGray
            Write-Host '       或将 cloudflared.exe 放到本项目的 bin\ 目录下后重试。' -ForegroundColor DarkGray
        }
    }

    & $py (Join-Path $rootDir 'server.py')
} finally {
    if ($cfProc -and -not $cfProc.HasExited) {
        Write-Host '[tunnel] 正在关闭 cloudflared 隧道...' -ForegroundColor DarkGray
        Stop-Process -Id $cfProc.Id -Force -ErrorAction SilentlyContinue
    }
}