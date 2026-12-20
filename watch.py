#!/usr/bin/env python3
"""Topic Watch — generic keyword/topic monitoring engine.

Usage:
  python watch.py --mode collect
  python watch.py --mode alerts --send-telegram
  python watch.py --mode digest --window-hours 6 --send-telegram

  # Use a custom config file:
  python watch.py --config topics/climate.yaml --mode collect
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_env(path: Path) -> dict[str, str]:
    """Load .env from the project root into os.environ (setdefault — never overwrites)."""
    env: dict[str, str] = dict(os.environ)
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            val = v.strip().strip('"').strip("'")
            env.setdefault(k.strip(), val)
            os.environ.setdefault(k.strip(), val)
    return env


# Load env early — some imports (e.g. curl_cffi) may read env vars at import time
_env = _load_env(ROOT / ".env")

import requests  # noqa: E402 — after env load

from engine import config as cfg_mod  # noqa: E402
from engine import collect as coll_mod  # noqa: E402
from engine import db  # noqa: E402
from engine import notify  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Topic Watch — generic keyword/topic monitoring engine",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Modes:
  collect  Fetch all sources, filter, deduplicate, store new items.
  alerts   Send all undelivered items to configured channels (Telegram/WhatsApp).
  digest   Print a summary of undelivered items in the last --window-hours hours.

Environment variables (set in .env or environment):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID     — Telegram bot
  GREEN_API_INSTANCE, GREEN_API_TOKEN,
    GREEN_API_CHAT_ID                       — WhatsApp via Green API
  TOPIC_WATCH_X_PROVIDER=blipbird           — opt in to X search and timelines with BLIPBIRD_API_KEY
  SEARX_BASE                                — SearXNG base URL (default: http://127.0.0.1:8889)
  GRAFANA_LOKI_URL, GRAFANA_LOKI_USER,
    GRAFANA_CLOUD_TOKEN                     — Grafana Loki (optional)
  CRON_OUTPUT_DIR                           — Override digest output directory
        """,
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to topic YAML config (default: config.yaml)",
    )
    parser.add_argument(
        "--mode",
        choices=["collect", "alerts", "digest"],
        default="collect",
        help="Operation mode (default: collect)",
    )
    parser.add_argument(
        "--window-hours",
        type=int,
        default=6,
        help="Digest window in hours (default: 6)",
    )
    parser.add_argument("--send-telegram",  action="store_true", help="Send alerts via Telegram")
    parser.add_argument("--send-whatsapp",  action="store_true", help="Send alerts via WhatsApp (Green API)")
    parser.add_argument("--push-loki",      action="store_true", help="Push items to Grafana Loki")
    parser.add_argument("--push-xo",        action="store_true", help="Push items to local OTLP collector (port 4318)")
    args = parser.parse_args()

    # Resolve config path
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = ROOT / config_path
    if not config_path.exists():
        sys.exit(f"ERROR: config file not found: {config_path}")

    cfg = cfg_mod.load(config_path)
    env = _env  # already loaded at module level

    data_dir   = ROOT / "data"
    output_dir = ROOT / "output"
    db_path    = data_dir / f"{cfg['project_slug']}.db"
    cron_dir   = Path(env.get("CRON_OUTPUT_DIR", str(output_dir / "cron")))

    conn = db.connect(db_path)

    if args.mode == "collect":
        session = requests.Session()
        items = coll_mod.collect(session, cfg, env)
        new_items, total = db.upsert_items(conn, items, output_dir, cfg["project_slug"])
        print(f"Collect: {len(new_items)} new / {total} total")
        return 0

    if args.mode == "alerts":
        result = notify.alert_mode(
            conn,
            env,
            cfg,
            send_telegram=args.send_telegram,
            send_whatsapp=args.send_whatsapp,
            push_loki_flag=args.push_loki,
            push_xo_flag=args.push_xo,
        )
        print(result)
        return 0

    if args.mode == "digest":
        result = notify.digest_mode(conn, args.window_hours, cfg, cron_dir)
        print(result)
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
