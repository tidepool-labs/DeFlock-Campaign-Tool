"""Read the county list of agencies, data/agencies/<country>-<state>.json (schema schemas/agency-seed.schema.json).

Every entry is an unverified suggestion that a person reviews before any request is sent; none claims that an agency
operates ALPR. Nothing here touches the network.
"""
import json
from pathlib import Path

from . import law

RESOURCE_ROOT = Path(__file__).resolve().parent / "_resources"
SEED_DIR = RESOURCE_ROOT / "data" / "agencies"
SEED_SCHEMA = RESOURCE_ROOT / "schemas" / "agency-seed.schema.json"


def seed_path(jurisdiction, base=None):
    if not law.JURISDICTION_PATTERN.match(str(jurisdiction)):
        raise ValueError(f"Jurisdiction must look like 'us-ca', got {jurisdiction!r}")
    return Path(base or SEED_DIR) / (jurisdiction + ".json")


def load_seed(jurisdiction, base=None):
    """Read and schema-validate the agency seed for ``jurisdiction``."""
    path = seed_path(jurisdiction, base)
    if not path.is_file():
        raise ValueError(f"No agency seed at {path}")
    try:
        seed = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from None
    law.validate(seed, json.loads(SEED_SCHEMA.read_text(encoding="utf-8")))
    if seed["jurisdiction"] != jurisdiction:
        raise ValueError(f"{path}: jurisdiction {seed['jurisdiction']!r} != {jurisdiction!r}")
    return seed
