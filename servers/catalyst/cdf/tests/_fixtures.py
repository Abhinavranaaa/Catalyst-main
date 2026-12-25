import json
from pathlib import Path

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


def load_valid_fixtures():
    out = []
    for path in sorted((FIXTURES_DIR / "valid").glob("*.json")):
        with open(path) as f:
            out.append((path.name, json.load(f)))
    return out


def load_invalid_fixtures():
    out = []
    for path in sorted((FIXTURES_DIR / "invalid").glob("*.json")):
        with open(path) as f:
            data = json.load(f)
        out.append((path.name, data["doc"], data["expect"]))
    return out


def load_valid_fixture(name):
    with open(FIXTURES_DIR / "valid" / name) as f:
        return json.load(f)
