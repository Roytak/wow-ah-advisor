"""Paths, region settings and secrets."""
import logging
import os
from pathlib import Path

REGION = os.environ.get("WOW_REGION", "eu")
LOCALE = os.environ.get("WOW_LOCALE", "en_GB")
HOME_REALM = os.environ.get("WOW_HOME_REALM", "draenor")

DATA_DIR = Path(os.environ.get("WOW_DATA_DIR", "/data"))
DB_PATH = DATA_DIR / "ah.duckdb"
RAW_DIR = DATA_DIR / "raw"  # one Parquet per Blizzard snapshot
SECRETS_DIR = Path(os.environ.get("WOW_SECRETS_DIR", "/run/secrets/wow-ah"))

# Blizzard API terms: max 30-day TTL for data obtained through the API.
RAW_RETENTION_DAYS = 30

AH_CUT = 0.05  # auction house takes 5% of the sale price
COPPER_PER_GOLD = 10_000

USER_AGENT = "wow-ah-advisor/0.1 (personal use)"


def secret(name: str) -> str:
    env = os.environ.get(name.upper())
    if env:
        return env.strip()
    return (SECRETS_DIR / name).read_text().strip()


def setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
