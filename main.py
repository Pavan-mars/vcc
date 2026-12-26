"""Vercel entry point: Vercel looks for a FastAPI instance named app in main.py at the project root."""
from backend.service.api import app  # noqa: F401
