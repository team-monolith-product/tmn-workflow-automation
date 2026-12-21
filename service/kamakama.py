import json
import os

from slack_sdk import WebClient


def get_client() -> WebClient:
    return WebClient(token=os.environ["KAMAKAMA_BOT_TOKEN"])


def admin_user_id() -> str:
    return os.environ["KAMAKAMA_DM_USER"]


def business_channels() -> dict[str, str]:
    raw = os.environ["KAMAKAMA_CHANNELS"]
    channels = {}
    for pair in raw.split(","):
        if not pair.strip():
            continue
        name, channel = pair.split("=", 1)
        channels[name.strip()] = channel.strip()
    return channels


def budget_sheets() -> list[dict]:
    return json.loads(os.environ["KAMAKAMA_BUDGET_SHEETS"])


def close_channel() -> str:
    return os.environ["KAMAKAMA_CLOSE_CHANNEL"]
