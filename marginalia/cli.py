# SPDX-License-Identifier: AGPL-3.0-only
import argparse
import sys

from .graphics import supported
from .review import Review
from .ui import Reader


def main():
    parser = argparse.ArgumentParser(description="Review a local PDF in your terminal.")
    parser.add_argument("pdf")
    parser.add_argument("--view", choices=["auto", "text", "kitty"], default="auto")
    parser.add_argument(
        "--export",
        action="store_true",
        help="Write annotated PDF and Markdown without opening the reader",
    )
    parser.add_argument(
        "--force", action="store_true", help="Replace existing annotated export"
    )
    args = parser.parse_args()
    try:
        r = Review(args.pdf)
        if args.export:
            r.save()
            print(f"{r.export(args.force)} open annotations → {r.output}")
        else:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.error("Interactive mode requires a terminal")
            Reader(
                r, supported() if args.view == "auto" else args.view == "kitty"
            ).run()
        print(r.md)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"marginalia: {exc}\n")


if __name__ == "__main__":
    main()
