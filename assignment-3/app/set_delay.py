#!/usr/bin/env python3
"""
Adds a fixed delay to ONE replica (for the least-request experiment).

    python set_delay.py B 200      # replica B waits 200 ms before answering test calls
    python set_delay.py clear      # remove every delay
    python set_delay.py show

It edits a small JSON file on the shared volume that every replica re-reads
about twice a second, so there is nothing to restart. In Docker run it with:

    docker exec a3-app-1 python set_delay.py B 200
"""
import json
import os
import sys

PATH = os.environ.get("DELAY_FILE", "/data/delay.json")


def load():
    try:
        with open(PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(data):
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, PATH)  # atomic: a replica never reads a half-written file


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["clear"]:
        save({})
    elif args[:1] == ["show"]:
        pass
    elif len(args) == 2:
        data = load()
        data[args[0].upper()] = float(args[1])
        save(data)
    else:
        sys.exit(__doc__)
    print("delays (ms per replica):", load() or "none")
