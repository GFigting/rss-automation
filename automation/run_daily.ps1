# 每日 08:00 跑完场景 1 + 场景 2
# 手动执行：pwsh -File automation/run_daily.ps1
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot

# 找 Python：环境变量 RSS_PY > 框架自带运行时 > PATH 里的 python
$candidates = @()
if ($env:RSS_PY) { $candidates += $env:RSS_PY }
$candidates += "C:\Users\LAS\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
$candidates += (Get-Command python -ErrorAction SilentlyContinue).Source

$py = $candidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $py) { Write-Error "找不到 Python，可设置环境变量 RSS_PY 指向 python.exe"; exit 1 }

# feedparser 缺失时自动装一次
& $py -c "import feedparser" 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { & $py -m pip install --disable-pip-version-check --quiet feedparser }

Write-Host "=== 场景 1：每日中文摘要日报 ==="
& $py (Join-Path $root "automation\scenario1_daily_digest.py") `
    --opml feeds/cn-essays.opml --hours 24

Write-Host ""
Write-Host "=== 场景 2：竞品 / 行业监控 ==="
& $py (Join-Path $root "automation\scenario2_competitor_monitor.py") `
    --opml feeds/en-startups.opml --rules automation/rules.json --max-age-hours 24

Write-Host ""
Write-Host "输出目录：$root\output\daily 与 $root\output\monitor"
