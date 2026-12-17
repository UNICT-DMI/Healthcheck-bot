"""Remembers the ongoing outages between one run and the next"""

import json
import os


def load_state(path: str) -> dict:
    try:
        with open(path, 'r', encoding='utf-8') as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f'Ignoring the unreadable state file {path}: {e}')
        return {}

    return state if isinstance(state, dict) else {}


def save_state(path: str, state: dict) -> None:
    tmp_path = f'{path}.tmp'
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2)
        # A run killed halfway must not leave a truncated state file
        os.replace(tmp_path, path)
    except OSError as e:
        print(f'Could not save the state file {path}: {e}')
