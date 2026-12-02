"""Vercel entrypoint. Vercel finds the FastAPI `app` here.
Locally, use `python run.py` instead."""
from outreach.web import app

__all__ = ["app"]
