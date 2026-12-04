from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TextIO

from tools.spikes.compare_hashes import CHUNK, sha1_stream

LARGE_FIXTURES = {"live": "red", "trash": "green", "quota": "blue"}
SMALL_FIXTURES = {"restore": "orange", "purge": "magenta", "control": "cyan"}
VIDEO_BIT_RATE = "8M"
API_KEY_VARIABLE = "SYNCTHING_API_KEY"
SYNC_TIMEOUT = 10.0


class SpikeFailed(Exception):
    pass


def encode(encoder: str, destination: Path, seconds: int, seed: int, color: str) -> None:
    source = (
        f"testsrc2=size=640x360:rate=24,noise=alls=15:allf=t+u:all_seed={seed},"
        f"drawbox=x=16:y=16:w=160:h=120:color={color}:t=fill"
    )
    command = [
        encoder, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
        "-f", "lavfi", "-i", source, "-t", str(seconds), "-an", "-c:v", "libx264",
        "-threads", "2", "-preset", "ultrafast", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
        "-b:v", VIDEO_BIT_RATE, "-minrate", VIDEO_BIT_RATE, "-maxrate", VIDEO_BIT_RATE,
        "-bufsize", VIDEO_BIT_RATE, "-x264-params", "nal-hrd=cbr", "-movflags", "+faststart",
        str(destination.absolute()),
    ]
    try:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise SpikeFailed("FFmpeg could not generate a fixture. Check for libx264 and available disk space.") from None


def prepare(destination: Path, target_mb: int) -> dict[str, object]:
    if not 1 <= target_mb <= 512:
        raise SpikeFailed("Choose a target size between 1 and 512 MB.")
    encoder = shutil.which("ffmpeg")
    if encoder is None:
        raise SpikeFailed("Install FFmpeg with the libx264 encoder to generate fixtures.")
    try:
        destination.mkdir()
    except FileExistsError:
        raise SpikeFailed("Choose a new output directory.") from None

    run_id = secrets.token_hex(6)
    seed = secrets.randbits(30)
    videos = {}
    for index, (role, color) in enumerate((LARGE_FIXTURES | SMALL_FIXTURES).items()):
        name = f"darkroom-spike-{run_id}-{role}.mp4"
        path = destination / name
        encode(encoder, path, target_mb if role in LARGE_FIXTURES else 2, seed + index, color)
        with path.open("rb") as video:
            sha1 = sha1_stream(video)
            size = video.tell()
        if not size:
            raise SpikeFailed("FFmpeg produced an empty fixture.")
        videos[role] = {"file": name, "bytes": size, "sha1": sha1}
    return {"fixture_set": run_id, "videos": videos}


def compare(fixture: Path, observed: Path) -> tuple[bool, int, int]:
    if not fixture.is_file() or not observed.is_file():
        raise SpikeFailed("Compare needs two readable files.")
    with fixture.open("rb") as expected, observed.open("rb") as found:
        identical = True
        while True:
            left = expected.read(CHUNK)
            right = found.read(CHUNK)
            if not left and not right:
                break
            identical &= left == right
        fixture_bytes, observed_bytes = expected.tell(), found.tell()
    return identical and fixture_bytes > 0, fixture_bytes, observed_bytes


def syncthing_get(address: str, path: str, query: dict[str, str], key: str) -> dict[str, object] | None:
    url = f"{address.rstrip('/')}{path}?{urllib.parse.urlencode(query)}"
    request = urllib.request.Request(url, method="GET", headers={"X-API-Key": key})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=SYNC_TIMEOUT) as reply:
            found = json.loads(reply.read())
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 404:
            return None
        raise SpikeFailed(f"Syncthing answered {error.code}. Check the address and the API key.") from None
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise SpikeFailed("Syncthing could not be reached or did not answer with JSON.") from None
    if not isinstance(found, dict):
        raise SpikeFailed("Syncthing did not answer with an object.")
    return found


def section(found: dict[str, object], name: str) -> dict[str, object]:
    value = found.get(name)
    return value if isinstance(value, dict) else {}


def sync_check(address: str, folder: str, relative: str, device: str, expected_bytes: int | None) -> dict[str, object]:
    key = os.environ.get(API_KEY_VARIABLE, "").strip()
    if not key:
        raise SpikeFailed(f"Set {API_KEY_VARIABLE} to the Syncthing API key shown under Actions, Settings, GUI.")
    file = syncthing_get(address, "/rest/db/file", {"folder": folder, "file": relative}, key)
    completion = syncthing_get(address, "/rest/db/completion", {"folder": folder, "device": device}, key) or {}
    if file is None:
        return {"indexed": False, "passed": False, "missing": ["indexed"]}
    local, wanted = section(file, "local"), section(file, "global")
    available = file.get("availability")
    holders = [entry for entry in available if isinstance(entry, dict)] if isinstance(available, list) else []
    checks = {
        "indexed": True,
        "local_matches_global": bool(wanted) and local.get("version") == wanted.get("version") and local.get("blocksHash") == wanted.get("blocksHash"),
        "not_deleted": wanted.get("deleted") is False,
        "size_matches": expected_bytes is None or wanted.get("size") == expected_bytes,
        "device_has_this_version": any(entry.get("id") == device and entry.get("fromTemporary") is False for entry in holders),
        "folder_complete": completion.get("completion") == 100 and completion.get("needItems") == 0 and completion.get("needDeletes") == 0,
    }
    return {**checks, "global_size": wanted.get("size"), "completion": completion.get("completion"), "need_items": completion.get("needItems"),
            "need_deletes": completion.get("needDeletes"), "passed": all(checks.values()), "missing": [name for name, held in checks.items() if not held]}


def main(argv: list[str] | None = None, out: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare generated Pixel re-upload fixtures, compare two local files exactly, or read one file's Syncthing state.")
    commands = parser.add_subparsers(dest="mode", required=True)
    generator = commands.add_parser("prepare")
    generator.add_argument("--out", type=Path, required=True, help="new directory for the generated MP4 files")
    generator.add_argument("--target-mb", type=int, default=128, metavar="1..512")
    verifier = commands.add_parser("compare")
    verifier.add_argument("fixture", type=Path)
    verifier.add_argument("observed", type=Path)
    checker = commands.add_parser("sync-check", description="Read-only: asks a Syncthing you run for one file's index entry and one device's completion.")
    checker.add_argument("--address", default="http://127.0.0.1:8384", help="the Syncthing GUI address")
    checker.add_argument("--folder", required=True, help="the Syncthing folder ID")
    checker.add_argument("--file", required=True, help="the file's path inside the folder")
    checker.add_argument("--device", required=True, help="the Pixel's Syncthing device ID")
    checker.add_argument("--bytes", type=int, help="the fixture's size from prepare")
    args = parser.parse_args(argv)
    out = out or sys.stdout
    try:
        if args.mode == "prepare":
            print(json.dumps(prepare(args.out, args.target_mb), indent=2), file=out)
            return 0
        if args.mode == "sync-check":
            checked = sync_check(args.address, args.folder, args.file, args.device, args.bytes)
            print(json.dumps(checked, indent=2), file=out)
            return 0 if checked["passed"] else 1
        identical, fixture_bytes, observed_bytes = compare(args.fixture, args.observed)
        print(json.dumps({"exact_match": identical, "fixture_bytes": fixture_bytes, "observed_bytes": observed_bytes}), file=out)
        return 0 if identical else 1
    except SpikeFailed as error:
        print(f"Stopped. {error}", file=out)
    except OSError:
        print("Stopped. Could not read or write a local file.", file=out)
    return 2


if __name__ == "__main__":
    sys.exit(main())
