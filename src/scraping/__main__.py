import argparse
import json
import logging
import os
from dataclasses import asdict

from dotenv import load_dotenv

from . import AutoStrategy, Settings


def main():
    parser = argparse.ArgumentParser(
        description="Fetch an explicitly authorized HTTPS resource"
    )
    parser.add_argument("url")
    args = parser.parse_args()
    load_dotenv(".env")
    logger = logging.getLogger("autobot.scraping")
    logger.addHandler(logging.StreamHandler())
    try:
        logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
        settings = Settings.from_env()
    except ValueError:
        parser.exit(2, "Invalid scraping configuration\n")
    result = AutoStrategy(settings).fetch(args.url)
    print(json.dumps(asdict(result)))
    return int(result.error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
