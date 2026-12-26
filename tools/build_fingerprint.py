"""Content keys for local build inputs and staged resources. No changes inside bundles."""

import argparse
import hashlib
import os
from pathlib import Path
import stat
import tempfile


def fingerprint(paths, *, ignore_ds_store=False, context=""):
    digest = hashlib.sha256()

    def visit(path, name):
        info = path.lstat()
        digest.update(os.fsencode(name) + b"\0")
        digest.update(str(info.st_mode).encode() + b"\0")
        if stat.S_ISLNK(info.st_mode):
            digest.update(os.fsencode(os.readlink(path)) + b"\0")
        elif stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                if not (ignore_ds_store and child.name == ".DS_Store"):
                    visit(child, name + "/" + child.name)
        elif stat.S_ISREG(info.st_mode):
            digest.update(str(info.st_size).encode() + b"\0")
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
        else:
            raise ValueError(f"Unexpected build entry: {path}")

    digest.update(os.fsencode(context) + b"\0")
    for index, path in enumerate(paths):
        # Absolute roots differ across build and staging directories.
        visit(path, str(index))
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ignore-ds-store", action="store_true")
    parser.add_argument("--context", default="")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", type=Path)
    mode.add_argument("--save", type=Path)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    if args.check and not args.check.is_file():
        return 1
    try:
        key = fingerprint(args.paths, ignore_ds_store=args.ignore_ds_store, context=args.context)
    except OSError:
        if args.check:
            return 1
        raise
    if args.check:
        return int(args.check.read_bytes() != (key + "\n").encode())
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=args.save.parent, delete=False) as out:
            out.write(key + "\n")
        os.replace(out.name, args.save)
    else:
        print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
