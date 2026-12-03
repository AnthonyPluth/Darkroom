from darkroom.storage import paths
from darkroom.storage.paths import write_inbox_once


def hold_for_review_without_fsync(photos, hold, chunks, sha1):
    # ruleid: darkroom-non-durable-write-only-scratch
    return paths.write_inbox_once(photos, hold, chunks, sha1, durable=False)


def held_copy_by_name(photos, target, chunks, sha1):
    # ruleid: darkroom-non-durable-write-only-scratch
    return write_inbox_once(photos, target, chunks, sha1, durable=False)


def passed_on(photos, target, chunks, quick):
    # ruleid: darkroom-non-durable-write-only-scratch
    return paths.write_inbox_once(photos, target, chunks, durable=quick)


def hold_for_review(photos, hold, chunks, sha1):
    # ok: darkroom-non-durable-write-only-scratch
    return paths.write_inbox_once(photos, hold, chunks, sha1)
