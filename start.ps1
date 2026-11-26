# Start Simple Photo Grid (creates the virtual env on first run).
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) {
    python -m venv .venv
}
do {
    # Installs anything new in requirements.txt (quick when everything is present).
    .\.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
    .\.venv\Scripts\python app.py
    # Exit code 3 means "restart": the app installed an update from the Settings page.
} while ($LASTEXITCODE -eq 3)
