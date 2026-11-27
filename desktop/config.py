import json
import os
import sys

# When frozen by PyInstaller, write config next to the .exe, not in the temp bundle dir
if getattr(sys, 'frozen', False):
    _BASE = os.path.dirname(sys.executable)
else:
    _BASE = os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(_BASE, 'config.json')

DEFAULT_CONFIG = {
    'timer_minutes': 30,
    'roblox_timer_minutes': 30,
    'password': 'parent123',
    'auto_close_seconds': 30,
    'roblox_warning_seconds': 60,  # save-your-progress warning before Roblox is force-closed
    'enforcement_interval_secs': 30,  # safety-net poll: kill Chrome/Roblox if used while expired
    # YouTube (see youtube_guard.py). Built-in word/channel lists live in code;
    # these two lists ADD to them, so future builds can still improve defaults.
    'youtube_block_shorts': True,
    'youtube_restricted_mode': True,
    'youtube_extra_blocked_words': [],
    'youtube_extra_blocked_channels': [],
    'supabase_url': '',
    'supabase_key': '',
    'gemini_api_key': '',
}


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, 'r') as f:
            config = json.load(f)
        for key, val in DEFAULT_CONFIG.items():
            if key not in config:
                config[key] = val
        return config
    return DEFAULT_CONFIG.copy()


def save_config(config):
    with open(CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)
