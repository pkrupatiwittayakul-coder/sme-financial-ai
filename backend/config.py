import os
from pathlib import Path
from tempfile import gettempdir
from dotenv import load_dotenv

load_dotenv()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
_temp = Path(gettempdir())
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{(_temp / 'sme_financial.db').as_posix()}")
UPLOAD_DIR = os.getenv("UPLOAD_DIR", str(_temp / "sme_uploads"))
REPORT_DIR = os.getenv("REPORT_DIR", str(_temp / "sme_reports"))
LLM_MODEL = os.getenv("LLM_MODEL", "claude-haiku-4-5-20251001")

os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(REPORT_DIR, exist_ok=True)
