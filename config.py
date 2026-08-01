"""Configuration loaded from environment (.env)."""
import os
from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


API_ID = _int("API_ID")
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "amf.db").strip() or "amf.db"

# Use persistent data directory if available (Railway volumes, Docker mounts)
DATA_DIR = os.getenv("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(DATA_DIR, DB_PATH) if not os.path.isabs(DB_PATH) else DB_PATH

# Optional allow-list of Telegram user IDs. Empty => everyone allowed.
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x
}


def validate() -> None:
    missing = [n for n, v in (("API_ID", API_ID), ("API_HASH", API_HASH), ("BOT_TOKEN", BOT_TOKEN)) if not v]
    if missing:
        raise SystemExit(
            "Missing required config: " + ", ".join(missing) +
            "\nCopy .env.example to .env and fill it in."
        )


def is_allowed(user_id: int) -> bool:
    return not ADMIN_IDS or user_id in ADMIN_IDS
