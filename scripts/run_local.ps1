# One-command local start for Windows: installs uv if needed, prepares .env, syncs deps, runs the server.
$ErrorActionPreference = "Stop"

Set-Location (Join-Path $PSScriptRoot "..")

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "uv not found, installing with the official installer..."
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    # The installer puts uv here; the current session's PATH does not know yet.
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
}

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example (no keys needed: the rules agent runs the demo)."
}

uv sync

# google-genai obeys this variable; a company Gemini proxy would receive the demo's AI Studio key and fail.
Remove-Item Env:GOOGLE_GEMINI_BASE_URL -ErrorAction SilentlyContinue
# The app never overrides a variable the shell already has; the key written in .env for this demo wins.
if (Select-String -Path .env -Pattern '^GEMINI_API_KEY=.+' -Quiet) {
    Remove-Item Env:GEMINI_API_KEY -ErrorAction SilentlyContinue
}

# The port the server listens on is the one the app is told about: a shell PORT wins, then PORT in .env.
$port = $env:PORT
if (-not $port) {
    $line = Select-String -Path ".env" -Pattern '^PORT=' | Select-Object -Last 1
    if ($line) { $port = $line.Line.Substring(5).Trim().Trim('"', "'") }
}
if (-not $port) { $port = "8000" }
$env:PORT = $port
Write-Host ""
Write-Host "nomad-mcp starting at http://localhost:$port"
Write-Host "Voice needs Chrome or Edge (Web Speech API, which needs internet). Firefox: use the text box."
Write-Host ""

# --no-access-log: request lines would put session credentials into the logs.
uv run uvicorn nomad_mcp.app:app --host 127.0.0.1 --port $port --no-access-log
