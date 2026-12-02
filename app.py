"""Vercel entrypoint. Vercel finds the FastAPI `app` here.
Locally, use `python run.py` instead."""
import logging

from outreach.web import app

logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

__all__ = ["app"]
