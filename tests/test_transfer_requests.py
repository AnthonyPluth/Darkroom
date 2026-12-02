import collections
import re
import sys
import unittest
from unittest import mock

from darkroom.domain import transfer_engine
from darkroom.providers import immich
from tests.test_transfer_engine import DELETE, JO_KEY, NO_PAUSE, NOW, SAM_KEY, TransferWorld

ASSET_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KEYS = {JO_KEY: "source", SAM_KEY: "target"}
STEPS = {"copy_over", "request", "trash"}
MOST_FOR_A_PHOTO = {"copy_over": 12, "request": 5, "trash": 9}
MOST_FOR_A_LIVE_PHOTO = {"copy_over": 22, "request": 10, "trash": 28}
ASSET = "/api/assets/{id}"
ME = "/api/users/me"
TRASH_OF_A_PHOTO = [
    ("source", "trash", "unless_trashed", "GET", ASSET),
    ("target", "copies_intact", "verify_stored", "GET", ASSET),
    ("source", "copies_intact", "get_asset", "GET", ASSET),
    ("source", "copies_intact", "unless_trashed", "GET", ME),
    ("source", "copies_intact", "unless_trashed", "GET", ASSET),
    ("source", "source_unchanged", "get_asset", "GET", ASSET),
    ("source", "trash", "transfer_trash", "GET", ME),
    ("source", "trash", "transfer_trash", *DELETE),
    ("source", "trash", "is_in_trash", "GET", ASSET),
]


def caller():
    frame, step, function, reader = sys._getframe(2), "-", "-", "-"
    while frame is not None:
        code = frame.f_code
        if code.co_qualname.startswith("ManagedReader.") and code.co_name != "guard":
            reader = code.co_name
        elif code.co_filename.endswith("transfer_engine.py"):
            if function == "-" and not code.co_name.startswith("<"):
                function = code.co_name
            if code.co_name in STEPS and frame.f_back is not None and frame.f_back.f_code.co_name == "advance":
                step = code.co_name
                break
        elif function == "-" and code.co_filename.endswith(("managed_metadata.py", "managed_upload.py")) and reader == "-":
            reader = code.co_name
        frame = frame.f_back
    return step, function, reader


class Traced:
    def __init__(self):
        self.seen = []
        self.original = immich.Client.open

    def __enter__(self):
        def opening(client, method, path, key, *args, **kwargs):
            step, function, reader = caller()
            self.seen.append((step, (KEYS.get(key, "admin"), function, reader, method, ASSET_ID.sub("{id}", path))))
            return self.original(client, method, path, key, *args, **kwargs)
        self.patch = mock.patch.object(immich.Client, "open", opening)
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()

    def by_step(self):
        found = collections.defaultdict(list)
        for step, request in self.seen:
            found[step].append(request)
        return found


class RequestTests(TransferWorld):
    def moved(self, source):
        self.plan(source)
        with Traced() as traced:
            transfer_engine.run_all(self.opened, self.settings, NOW, self.client, NO_PAUSE)
        self.assertEqual(self.states(), ["trashed"])
        return traced.by_step()

    def within(self, found, most):
        self.assertEqual(set(found), set(most))
        for step, limit in most.items():
            with self.subTest(step=step):
                self.assertLessEqual(len(found[step]), limit, found[step])

    def test_moving_a_photo_costs_no_more_immich_requests_than_recorded(self):
        found = self.moved(self.photo())
        self.within(found, MOST_FOR_A_PHOTO)
        self.assertEqual(sum(map(len, found.values())), sum(MOST_FOR_A_PHOTO.values()))

    def test_moving_a_live_photo_costs_no_more_immich_requests_than_recorded(self):
        found = self.moved(self.live()[0])
        self.within(found, MOST_FOR_A_LIVE_PHOTO)
        self.assertEqual(sum(map(len, found.values())), sum(MOST_FOR_A_LIVE_PHOTO.values()))

    def test_the_trash_of_a_photo_still_reads_the_copy_and_the_source_again_just_before_the_delete(self):
        self.assertEqual(self.moved(self.photo())["trash"], TRASH_OF_A_PHOTO)

    def test_both_halves_and_both_copies_are_read_again_before_each_delete_of_a_live_photo(self):
        trash = self.moved(self.live()[0])["trash"]
        deletes = [position for position, request in enumerate(trash) if request[3:] == DELETE]
        self.assertEqual(len(deletes), 2)
        start = 0
        for delete in deletes:
            before = trash[start:delete]
            self.assertEqual([request[2] for request in before if request[0] == "target"], ["verify_stored", "verify_stored"])
            self.assertEqual([request[1:3] for request in before if request[0] == "source" and request[4] == ASSET][-1], ("source_unchanged", "get_asset"))
            self.assertEqual(trash[delete + 1][1:4], ("trash", "is_in_trash", "GET"))
            start = delete + 1


if __name__ == "__main__":
    unittest.main()
