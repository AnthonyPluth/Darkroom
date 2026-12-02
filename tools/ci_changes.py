from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LISTED_AT_MOST = 3000

EVERYTHING = re.compile(r"^(\.github/|tools/ci_changes\.py$)")

IMAGE = re.compile(
    r"^("
    r"Dockerfile$|\.dockerignore$|pyproject\.toml$|poetry\.lock$"
    r"|frontend/(package\.json|package-lock\.json|\.npmrc)$"
    r"|deploy/(browser|single)/"
    r"|darkroom_init/|darkroom_browser/|tests/browser/|tests/__init__\.py$|run\.py$"
    r"|darkroom/[^/]+\.py$|darkroom/server/|darkroom/storage/|darkroom/providers/syncthing[^/]*\.py$"
    r"|darkroom/domain/(accounts|browser_jobs|index|people|pixel[^/]*|share_[^/]*|syncthing[^/]*|transport[^/]*|transfer_[^/]*)\.py$"
    r")"
)

DOCS = re.compile(r"^(docs/|[^/]+\.md$)")
NOT_DOCS = re.compile(r"^docs/(openapi\.json$|feature-map\.json$|screenshots/|design/web/)")

DOCS_TEST_WORDS = re.compile(r"docs|\.md\b")


def decide(event: str, paths: Sequence[str]) -> dict[str, bool]:
    if event != "pull_request" or not paths or len(paths) >= LISTED_AT_MOST or any(EVERYTHING.match(path) for path in paths):
        return {"image": True, "code": True, "docs_only": False}
    docs_only = all(DOCS.match(path) and not NOT_DOCS.match(path) for path in paths)
    return {"image": any(IMAGE.match(path) for path in paths), "code": not docs_only, "docs_only": docs_only}


def docs_tests(root: Path = ROOT) -> list[str]:
    found = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        if DOCS_TEST_WORDS.search(path.read_text(errors="ignore")):
            found.append(".".join(path.relative_to(root).with_suffix("").parts))
    return found


def main(argv: Sequence[str]) -> int:
    if len(argv) == 2 and argv[0] == "outputs":
        paths = [line for line in Path(argv[1]).read_text().splitlines() if line]
        for name, value in decide(os.environ.get("EVENT", ""), paths).items():
            print(f"{name}={'true' if value else 'false'}")
        return 0
    if len(argv) == 1 and argv[0] == "docs-tests":
        print(" ".join(docs_tests()))
        return 0
    print("usage: ci_changes.py outputs CHANGED_FILES | ci_changes.py docs-tests", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
