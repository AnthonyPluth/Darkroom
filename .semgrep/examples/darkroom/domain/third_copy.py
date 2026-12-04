from darkroom.domain import third_copies
from darkroom.storage import paths
from darkroom.storage.paths import claim_third_copy, drop_third_copy, restore_third_copy, third_copy_contents


def drop_a_copy_by_hand(photos, person, item):
    # ruleid: darkroom-third-copy-one-caller
    claimed = paths.claim_third_copy(photos, person.slug, item.path, item.sha1, item.bytes)
    # ruleid: darkroom-third-copy-one-caller
    return paths.drop_third_copy(photos, person.slug, item.path, item.sha1, claimed, False)


def by_bare_name(photos, slug, item, claimed):
    # ruleid: darkroom-third-copy-one-caller
    claim_third_copy(photos, slug, item.path, item.sha1, item.bytes)
    # ruleid: darkroom-third-copy-one-caller
    drop_third_copy(photos, slug, item.path, item.sha1, claimed, True)
    # ruleid: darkroom-third-copy-one-caller
    restore_third_copy(photos, slug, item.path, item.sha1)


def through_the_module(opened, settings, photos, now):
    # ok: darkroom-third-copy-one-caller
    return third_copies.run_all(opened, settings, photos, now)


def reading_a_copy_is_fine(photos, slug, item):
    # ok: darkroom-third-copy-one-caller
    return third_copy_contents(photos, slug, item.path)
