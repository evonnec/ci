"""Command line entry point: fixture-pkg A B writes A + B to stdout."""

import argparse
import sys

from fixture_pkg import add


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fixture-pkg", description=__doc__)
    parser.add_argument("a", type=int)
    parser.add_argument("b", type=int)
    args = parser.parse_args(argv)
    sys.stdout.write(f"{add(args.a, args.b)}\n")
    return 0
