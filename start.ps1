# Start Simple Photo Grid (creates the virtual env on first run).
Set-Location $PSScriptRoot
if (-not (Test-Path .venv)) {
    python -m venv .venv
}
# Installs anything new in requirements.txt (quick when everything is present).
.\.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
.\.venv\Scripts\python app.py
