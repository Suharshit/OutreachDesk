"""Start Outreach Desk:  python run.py   then open http://127.0.0.1:8000"""
import logging

import uvicorn

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    uvicorn.run("outreach.web:app", host="127.0.0.1", port=8000, log_level="info")
