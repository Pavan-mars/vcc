# Starts the AEO Delivery Console on http://localhost:8765
if (-not (Test-Path .venv)) { python -m venv .venv; .\.venv\Scripts\python -m pip install -r requirements.txt }
.\.venv\Scripts\python -m uvicorn backend.app:app --port 8765
