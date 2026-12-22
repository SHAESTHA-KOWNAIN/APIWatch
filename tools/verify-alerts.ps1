param(
    [ValidateSet('alert-crash', 'alerts')]
    [string]$Mode = 'alert-crash'
)

$ErrorActionPreference = 'Stop'
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    $inbox = docker run --detach --rm -p 127.0.0.1:11025:1025 -p 127.0.0.1:18025:8025 axllent/mailpit:v1.27.8
    if ($LASTEXITCODE -ne 0 -or $inbox -notmatch '^[a-f0-9]{64}$') {
        throw 'Disposable Mailpit startup failed. Check ports 11025 and 18025.'
    }
    try {
        wsl.exe -d Ubuntu -- bash -lc "cd /mnt/c/Users/minha/Projects/APIWatch/backend && source ~/.venvs/apiwatch/bin/activate && python -u ../tools/verify-engine.py --$Mode"
        if ($LASTEXITCODE -ne 0) { throw "Verification failed for $Mode" }
    } finally {
        docker stop $inbox
        if ($LASTEXITCODE -ne 0) { throw "Check disposable Mailpit cleanup for $inbox" }
    }
} finally {
    Pop-Location
}
