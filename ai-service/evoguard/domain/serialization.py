"""Stable JSON format shared by storage and skill fingerprints."""
import json


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def loads(text, default=None):
    try:
        return json.loads(text)
    except Exception:
        return default
