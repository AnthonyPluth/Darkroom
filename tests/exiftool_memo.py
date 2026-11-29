"""A memo for the two exiftool calls a whole import makes (reading tags, writing an XMP sidecar), keyed by what is read or written.

The suites that run an import many times over the same few files (every part order, every crash point) would otherwise start exiftool for the
same bytes in every run; this makes the first run pay and the rest replay it. The files, the records and the sidecar bytes are the real ones.
"""
import dataclasses
import hashlib

from darkroom.domain import index
from darkroom.providers import exiftool
from darkroom.storage import paths
from darkroom.storage.models import Person
from tests.import_world import INDEXED


def digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest(), path.suffix.lower()
    except OSError:
        return None


class Memo:
    def __init__(self):
        self.tags = {}
        self.sidecars = {}

    def read(self, given):
        found, missing = {}, []
        for path in given:
            key = digest(path)
            if key is not None and key in self.tags:
                found[path] = dict(self.tags[key])
            else:
                missing.append((path, key))
        if missing:
            fresh = exiftool.read([path for path, _ in missing])
            for path, key in missing:
                if path in fresh:
                    found[path] = fresh[path]
                    if key is not None:
                        self.tags[key] = dict(fresh[path])
        return found

    def write(self, sidecar_path, fields):
        key = (tuple(sorted(fields.items())), digest(sidecar_path))
        made = self.sidecars.get(key)
        if made is None:
            written = exiftool.write_xmp(sidecar_path, fields)
            if written:
                self.sidecars[key] = sidecar_path.read_bytes()
            return written
        paths.write_sidecar(sidecar_path, lambda temp, source: temp.write_bytes(made))
        return True


MEMO = Memo()


def memoized(world):
    """Make a test world read tags and write sidecars through the memo: the indexing in its setup, the tools an import is given by default and
    the tools with a fake Immich client."""
    world.tools = dataclasses.replace(world.tools, read=MEMO.read, write=MEMO.write)

    def index_all(at=INDEXED):
        for slug in world.people:
            index.index_person(world.opened, world.photos, world.opened.get(Person, world.ids[slug]), at, read=MEMO.read)
        world.opened.commit()

    world.index_all = index_all
    if hasattr(world, "immich_tools"):
        with_immich = world.immich_tools
        world.immich_tools = lambda: dataclasses.replace(with_immich(), read=MEMO.read, write=MEMO.write)
    return world
