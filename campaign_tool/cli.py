"""Start a campaign folder and manage reviewed Instagram cards."""
import argparse
import json
import os
import re
import sys
import tomllib
from pathlib import Path

USAGE = """python3 -m campaign_tool init --directory DIR --name NAME --county COUNTY --state ST
       python3 -m campaign_tool social-instagram --directory DIR --input FILE --batch NAME [--png]
       python3 -m campaign_tool social-publish [--state-dir DIR] ACTION
The starter kit's other commands ended in December 2026. The last version that has them is the tag archive-starter-1221 (see README.md)."""

ENGINE_MESSAGE = ("Campaign directory must be outside the engine checkout; choose a sibling directory such as "
                  "../my-campaign. Nothing was written.")


def engine_checkout_root():
    """Source root of the running engine (campaign_tool/cli.py plus the project's pyproject.toml), else None."""
    try:
        root = Path(__file__).resolve().parent.parent
        if not (root / "campaign_tool" / "cli.py").is_file():
            return None
        with (root / "pyproject.toml").open("rb") as handle:
            if tomllib.load(handle).get("project", {}).get("name") != "deflock-campaign-tool":
                return None
        return root
    except (OSError, ValueError):  # tomllib.TOMLDecodeError is a ValueError
        return None


def _inside(path, root):
    return path == root or root in path.parents


def refuse_engine_directory(directory):
    """Raise ValueError before anything is written when directory is the engine checkout or inside it."""
    engine = engine_checkout_root()
    if engine is None:
        return
    try:
        resolved = Path(directory).resolve(strict=False)
        engine = engine.resolve(strict=False)
    except (OSError, RuntimeError):
        raise ValueError(ENGINE_MESSAGE) from None
    if _inside(resolved, engine):
        raise ValueError(ENGINE_MESSAGE)


def read_config(root):
    cfg = json.loads((root / "campaign.json").read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or cfg.get("schema_version") != 1:
        raise ValueError("Unsupported campaign schema version")
    for key in ("name", "county", "state"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            raise ValueError("Missing campaign field: " + key)
    if not re.fullmatch(r"[A-Z]{2}", cfg["state"]):
        raise ValueError("Use a two-letter state code; jurisdiction is not auto-verified")
    return cfg


def initialize(args, root):
    for field in ('name', 'county'):
        if not getattr(args, field).strip():
            raise ValueError('Missing campaign field: ' + field)
    refuse_engine_directory(root)
    root.mkdir(parents=True, exist_ok=True)
    cfg = {"schema_version": 1, "name": args.name, "county": args.county,
           "state": args.state.upper()}
    if not re.fullmatch(r"[A-Z]{2}", cfg["state"]):
        raise ValueError("State must be a two-letter code")
    with (root / "campaign.json").open("x", encoding="utf-8") as out:
        json.dump(cfg, out, indent=2)
        out.write("\n")
    (root / "private").mkdir(mode=0o700, exist_ok=True)
    print("Campaign initialized. No accounts created, messages sent, or laws verified.")


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="campaign_tool", usage=USAGE)
    commands = parser.add_subparsers(dest="command", required=True, prog="campaign_tool")
    init = commands.add_parser("init")
    for flag in ("--directory", "--name", "--county", "--state"):
        init.add_argument(flag, required=True)
    instagram = commands.add_parser("social-instagram", help="Render a private Instagram review batch; posts nothing")
    for flag in ("--directory", "--input", "--batch"):
        instagram.add_argument(flag, required=True)
    instagram.add_argument("--png", action="store_true",
                           help="Also draw PNG files for manual posting (needs an installed Chrome or Chromium)")
    from . import social_publish
    social_publish.add_parser(commands)
    args = parser.parse_args(argv)
    if args.command == "social-publish":
        sys.exit(social_publish.command(args))
    root = Path(args.directory).expanduser().resolve()
    try:
        if args.command == "init":
            initialize(args, root)
        else:
            from .social_instagram import build_instagram
            count = build_instagram(root, Path(args.input).expanduser(), args.batch, png=args.png)
            print(f"{count} Instagram drafts rendered in kit/instagram/{args.batch} (not posted).")
    except (OSError, ValueError) as exc:
        print("Stopped: " + "".join(c if c == "\n" or c.isprintable() else ascii(c)[1:-1] for c in str(exc)), file=sys.stderr)
        sys.exit(1)
