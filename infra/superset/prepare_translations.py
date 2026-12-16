#!/usr/bin/env python3
"""Blank broken translated strings so Babel can compile the remaining catalog."""

import argparse
from pathlib import Path

from babel.messages.pofile import read_po, write_po

SUPPLEMENTAL_RU = {
    "Filters and controls": "Фильтры и настройки",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()

    with args.source.open(encoding="utf-8") as source:
        catalog = read_po(source, locale="ru")

    invalid = catalog.check()
    removed = 0
    for message, _errors in invalid:
        if message.string:
            message.string = None
            removed += 1

    for message in catalog:
        if message.id in SUPPLEMENTAL_RU:
            message.string = SUPPLEMENTAL_RU[message.id]
            message.flags.discard("fuzzy")

    with args.destination.open("wb") as destination:
        write_po(destination, catalog)

    print(f"Blanked {removed} invalid translations; applied {len(SUPPLEMENTAL_RU)} local overrides")


if __name__ == "__main__":
    main()
