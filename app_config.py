"""Local configuration for the project catalogue (no third-party dependencies)."""
from dataclasses import dataclass
from pathlib import Path
import json
import os

BASE = Path(__file__).resolve().parent

@dataclass(frozen=True)
class Settings:
    books_root: Path
    games_root: Path
    port: int
    speech_service_url: str


def default_values():
    return {
        'books_root': '~/Documents/stories/books',
        'games_root': '~/Development/games',
        'port': 8765,
        'speech_service_url': 'http://127.0.0.1:8766',
    }


def load_settings(path=None):
    file = Path(path) if path is not None else BASE / 'config.local.json'
    try:
        values = json.loads(file.read_text(encoding='utf-8')) if file.exists() else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'Cannot read configuration {file}: {exc}') from exc
    return validate_settings(values)


def validate_settings(values):
    if not isinstance(values, dict):
        raise ValueError('Configuration must be a JSON object')
    defaults = default_values()
    unknown = set(values) - set(defaults)
    if unknown:
        raise ValueError('Unknown configuration keys: ' + ', '.join(sorted(unknown)))
    data = defaults | values
    for key in ('books_root', 'games_root'):
        if not isinstance(data[key], str) or not data[key].strip():
            raise ValueError(f'{key} must be a non-empty path')
        candidate = Path(os.path.expanduser(data[key]))
        data[key] = Path(os.path.abspath(candidate if candidate.is_absolute() else BASE / candidate))
    if type(data['port']) is not int or data['port'] <= 0 or data['port'] > 65535:
        raise ValueError('port must be a positive integer up to 65535')
    # The service address is stored without a trailing slash so paths can be appended as is.
    if not isinstance(data['speech_service_url'], str) or not data['speech_service_url'].strip():
        raise ValueError('speech_service_url must be a non-empty URL')
    service_url = data['speech_service_url'].strip().rstrip('/')
    if not service_url.startswith(('http://', 'https://')) or not service_url.split('://', 1)[1]:
        raise ValueError('speech_service_url must start with http:// or https://')
    data['speech_service_url'] = service_url
    return Settings(**data)


# A single immutable configuration shared by the HTTP server and job service.
SETTINGS = load_settings()
