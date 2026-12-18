from __future__ import annotations

import contextlib
import sys
import unittest
from collections.abc import Iterator, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPLIT_FROM = 50


class DiscoveryFailed(Exception):
    pass


def cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from cases(test)
        elif isinstance(test, unittest.TestCase):
            yield test


def discover(root: Path = ROOT) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    with contextlib.redirect_stdout(sys.stderr):
        suite = loader.discover(str(root / "tests"), top_level_dir=str(root))
    if loader.errors:
        raise DiscoveryFailed("\n".join(str(error) for error in loader.errors))
    return suite


def class_name(test: unittest.TestCase) -> str:
    kind = type(test)
    return f"{kind.__module__}.{kind.__qualname__}"


def classes(suite: unittest.TestSuite) -> dict[str, list[str]]:
    found: dict[str, set[str]] = {}
    for test in cases(suite):
        name = class_name(test)
        found.setdefault(name, set()).add(test.id().removeprefix(f"{name}."))
    return {name: sorted(methods) for name, methods in sorted(found.items())}


def units(found: dict[str, list[str]]) -> list[str]:
    dealt: list[str] = []
    for name, methods in found.items():
        if len(methods) >= SPLIT_FROM:
            dealt += [f"*{name}.{method}" for method in methods]
        else:
            dealt.append(f"{name}.*")
    return dealt


def patterns(found: dict[str, list[str]], index: int, count: int) -> list[str]:
    if not 1 <= index <= count:
        raise ValueError(f"shard {index} of {count}")
    picked = units(found)[index - 1::count]
    if not picked:
        raise ValueError(f"shard {index} of {count} has no tests")
    return picked


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2 or not all(arg.isdigit() for arg in argv) or not 1 <= int(argv[0]) <= int(argv[1]):
        print("usage: ci_shard.py INDEX COUNT, with 1 <= INDEX <= COUNT", file=sys.stderr)
        return 2
    try:
        picked = patterns(classes(discover()), int(argv[0]), int(argv[1]))
    except (DiscoveryFailed, ValueError) as error:
        print(f"ci_shard.py: {error}", file=sys.stderr)
        return 1
    print("\n".join(picked))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
