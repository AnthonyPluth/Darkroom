import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sqlalchemy import MetaData, select

import run
from darkroom import config
from darkroom.domain import reupload_candidates
from darkroom.domain.pixel_folder import GIGABYTE
from darkroom.storage import db
from darkroom.storage.models import (DedupeDecision, Export, ExportPart, GoogleAccount, ManagedAssetVersion, Person, Pixel, PixelCopy, PixelPerson, ReviewItem, TakeoutEntry,
                                     TakeoutSidecar, MediaItem)
from tests.privacy import no_leaks
from tests.shared import add_person

OWNER = "11111111-1111-4111-8111-111111111111"
OTHER_OWNER = "22222222-2222-4222-8222-222222222222"
CANARY = "VID-canary-holiday"
EMAIL = "canary.account@example.com"
BIG = 2 * GIGABYTE
SIDECAR = json.dumps({"title": "x", "googlePhotosOrigin": {"mobileUpload": {"deviceType": "ANDROID_PHONE"}}})


def sha(number):
    return f"{number:040x}"


def dump(engine):
    meta = MetaData()
    meta.reflect(engine)
    with engine.connect() as connection:
        return {table.name: sorted(map(tuple, connection.execute(select(table)))) for table in meta.sorted_tables}


class World(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        values = {"DARKROOM_PHOTOS_ROOT": str(self.root / "photos"), "DARKROOM_DATA_DIR": str(self.root / "data"), "DARKROOM_SECRET_KEY": "k",
                  "DARKROOM_PUBLIC_URL": "https://d.example"}
        patcher = mock.patch.dict(os.environ, values, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        with contextlib.redirect_stderr(io.StringIO()):
            run.migrate()
        self.engine = db.make_engine(db.database_url(config.load()))
        self.addCleanup(self.engine.dispose)
        self.serial = 0
        with db.session(self.engine) as opened:
            self.person_id = add_person(opened, "jo")
            self.other_id = add_person(opened, "sam")
            person, other = opened.get(Person, self.person_id), opened.get(Person, self.other_id)
            person.immich_user_id, other.immich_user_id = OWNER, OTHER_OWNER
            account = GoogleAccount(email=EMAIL, default_person_id=self.person_id, created=1.0)
            opened.add(account)
            opened.flush()
            self.account_id = account.id
            self.export_id = self.export(opened, "imported")
            pixel = Pixel(name="Pixel one", google_account_id=account.id, created=1.0)
            opened.add(pixel)
            opened.flush()
            self.pixel_id = pixel.id
            opened.add(PixelPerson(pixel_id=pixel.id, person_id=self.person_id))

    def export(self, opened, status, owner=None):
        export = Export(account_id=self.account_id, kind="initial", status=status, owner_person_id=owner)
        opened.add(export)
        opened.flush()
        opened.add(ExportPart(export_id=export.id, number=1))
        opened.flush()
        return export.id

    def video(self, name=f"Takeout/Google Photos/Photos from 2021/{CANARY}.mp4", size=BIG, number=None, export_id=None, sidecar=SIDECAR, outcome="recorded",
              in_immich=True, decided=True, version=None, **fields):
        self.serial += 1
        digest = sha(number or self.serial)
        with db.session(self.engine) as opened:
            export = export_id or self.export_id
            decision_id = None
            if decided:
                decision = DedupeDecision(export_id=export, account_id=self.account_id, source_path=f"{name}-{self.serial}", person_id=self.person_id, tier=5,
                                          reason="no match", decided_by="auto", decided_at=1.0)
                opened.add(decision)
                opened.flush()
                decision_id = decision.id
            entry = TakeoutEntry(export_id=export, part_number=1, name=name, kind="media", bytes=size, crc32=0, outcome=outcome, sha1=digest, is_video=True,
                                 decision_id=decision_id, captured_local="2021-07-04T10:00:00", duration_ms=754000, listed_at=1.0, **fields)
            opened.add(entry)
            opened.flush()
            if sidecar is not None:
                holder = TakeoutEntry(export_id=export, part_number=1, name=f"{name}.json", kind="sidecar", bytes=10, crc32=0, listed_at=1.0)
                opened.add(holder)
                opened.flush()
                opened.add(TakeoutSidecar(export_id=export, part_number=1, entry_id=holder.id, folder=str(Path(name).parent), name=Path(name).name + ".json",
                                          text=sidecar))
                entry.sidecar_entry_id = holder.id
            if in_immich:
                opened.add(ManagedAssetVersion(**({"person_id": self.person_id, "owner_id": OWNER, "asset_id": f"asset-{self.serial}", "sha1": digest, "bytes": size,
                                                   "kind": "VIDEO", "state": "bytes_verified", "metadata_snapshot": "{}", "seen_at": 1.0, "bytes_verified_at": 1.0}
                                                  | (version or {}))))
            return entry.id, digest

    def still(self, name):
        with db.session(self.engine) as opened:
            opened.add(TakeoutEntry(export_id=self.export_id, part_number=1, name=name, kind="media", bytes=100, crc32=0, outcome="recorded", sha1=sha(999_000 + self.serial),
                                    listed_at=1.0))
            self.serial += 1

    def reports(self, cap=50 * GIGABYTE):
        with db.session(self.engine) as opened:
            found = reupload_candidates.report(opened, opened.get(Person, self.person_id), cap)
            opened.rollback()
        return found

    def refused(self, cap=50 * GIGABYTE):
        return {code: ids for code, ids in self.reports(cap)[0].refused.items() if ids}

    def candidates(self, cap=50 * GIGABYTE):
        return [candidate.entry_id for candidate in self.reports(cap)[0].candidates]

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["reupload-candidates", *args])
        return code, out.getvalue(), err.getvalue()


class CandidateTests(World):
    def test_a_large_standalone_video_with_one_verified_original_is_a_candidate_on_the_pixel(self):
        entry_id, _ = self.video()
        reports = self.reports()
        self.assertEqual([candidate.entry_id for candidate in reports[0].candidates], [entry_id])
        self.assertEqual(reports[0].candidates[0].pixels, (self.pixel_id,))
        self.assertEqual(reports[0].candidates[0].taken, "2021-07-04")
        self.assertEqual(self.refused(), {})

    def test_candidates_are_sorted_largest_first(self):
        small, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", size=GIGABYTE)
        large, _ = self.video(name="Takeout/Google Photos/Photos from 2021/b.mov", size=3 * GIGABYTE)
        middle, _ = self.video(name="Takeout/Google Photos/Photos from 2021/c.mp4", size=2 * GIGABYTE)
        self.assertEqual(self.candidates(), [large, middle, small])

    def test_the_minimum_and_the_google_limit_are_inclusive_bounds(self):
        at_minimum, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", size=GIGABYTE)
        below, _ = self.video(name="Takeout/Google Photos/Photos from 2021/b.mp4", size=GIGABYTE - 1)
        at_limit, _ = self.video(name="Takeout/Google Photos/Photos from 2021/c.mp4", size=10 * 1000**3)
        above, _ = self.video(name="Takeout/Google Photos/Photos from 2021/d.mp4", size=10 * 1000**3 + 1)
        self.assertEqual(sorted(self.candidates(cap=100 * GIGABYTE)), sorted([at_minimum, at_limit]))
        self.assertEqual(self.refused(cap=100 * GIGABYTE), {"below_minimum": [below], "over_google_limit": [above]})


class RefusalTests(World):
    def expect(self, code, entry_id, cap=50 * GIGABYTE):
        self.assertEqual(self.candidates(cap), [])
        self.assertIn(entry_id, self.refused(cap).get(code, []), self.refused(cap))

    def test_an_unsupported_format(self):
        entry_id, _ = self.video(name="Takeout/Google Photos/Photos from 2021/clip.webm")
        self.expect("format", entry_id)

    def test_an_edited_copy_and_the_original_it_was_edited_from(self):
        original, _ = self.video(name="Takeout/Google Photos/Photos from 2021/clip.mp4")
        edited, _ = self.video(name="Takeout/Google Photos/Photos from 2021/clip-edited.mp4", is_edited=True)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(sorted(self.refused()["edited"]), sorted([original, edited]))

    def test_the_video_half_of_a_live_photo_in_the_takeout(self):
        entry_id, _ = self.video(name="Takeout/Google Photos/Photos from 2021/IMG_0001.MOV")
        self.still("Takeout/Google Photos/Photos from 2021/IMG_0001.HEIC")
        self.expect("live_photo", entry_id)

    def test_a_video_linked_to_a_still_in_immich(self):
        entry_id, _ = self.video()
        with db.session(self.engine) as opened:
            opened.add(ManagedAssetVersion(person_id=self.person_id, owner_id=OWNER, asset_id="still-asset", sha1=sha(77), bytes=10, kind="IMAGE", state="bytes_verified",
                                           linked_video_asset_id="asset-1", metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0))
        self.expect("live_photo", entry_id)

    def test_a_video_exported_from_trash_or_archive(self):
        entry_id, _ = self.video(name="Takeout/Google Photos/Trash/clip.mp4")
        self.expect("trash_or_archive", entry_id)

    def test_a_video_in_an_album_folder_and_its_year_folder_copy(self):
        home, digest = self.video(name="Takeout/Google Photos/Photos from 2021/clip.mp4")
        with db.session(self.engine) as opened:
            opened.add(TakeoutEntry(export_id=self.export_id, part_number=1, name="Takeout/Google Photos/Summer/clip.mp4", kind="media", bytes=BIG, crc32=0,
                                    outcome="copy", sha1=digest, is_video=True, listed_at=1.0))
        self.assertEqual(self.candidates(), [])
        self.assertEqual(len(self.refused()["album"]), 2)
        self.assertIn(home, self.refused()["album"])

    def test_shared_partner_and_unknown_origins(self):
        shared, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", sidecar=json.dumps({"googlePhotosOrigin": {"fromSharedAlbum": {}}}))
        partner, _ = self.video(name="Takeout/Google Photos/Photos from 2021/b.mp4", sidecar=json.dumps({"googlePhotosOrigin": {"fromPartnerSharing": {}}}))
        unknown, _ = self.video(name="Takeout/Google Photos/Photos from 2021/c.mp4", sidecar=json.dumps({"title": "c"}))
        broken, _ = self.video(name="Takeout/Google Photos/Photos from 2021/d.mp4", sidecar="not json")
        self.assertEqual(self.candidates(), [])
        self.assertEqual(sorted(self.refused()["shared"]), sorted([shared, partner, unknown, broken]))

    def test_no_sidecar(self):
        entry_id, _ = self.video(sidecar=None)
        self.expect("no_sidecar", entry_id)

    def test_unsettled_outcomes_metadata_and_decisions(self):
        waiting, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", outcome="waiting_export")
        review, _ = self.video(name="Takeout/Google Photos/Photos from 2021/b.mp4", outcome="review")
        failed, _ = self.video(name="Takeout/Google Photos/Photos from 2021/c.mp4", outcome="failed")
        pending_metadata, _ = self.video(name="Takeout/Google Photos/Photos from 2021/d.mp4", metadata_pending=True)
        undecided, _ = self.video(name="Takeout/Google Photos/Photos from 2021/e.mp4", decided=False)
        pending_review, _ = self.video(name="Takeout/Google Photos/Photos from 2021/f.mp4")
        with db.session(self.engine) as opened:
            decision = opened.get(TakeoutEntry, pending_review).decision_id
            opened.add(ReviewItem(decision_id=decision, status="pending"))
        self.assertEqual(self.candidates(), [])
        self.assertEqual(sorted(self.refused()["not_settled"]), sorted([waiting, review, failed, pending_metadata, undecided, pending_review]))

    def test_an_unhashed_video(self):
        with db.session(self.engine) as opened:
            entry = TakeoutEntry(export_id=self.export_id, part_number=1, name="Takeout/Google Photos/Photos from 2021/x.mp4", kind="media", bytes=BIG, crc32=0,
                                 outcome="recorded", is_video=True, listed_at=1.0)
            opened.add(entry)
            opened.flush()
            entry_id = entry.id
        self.expect("not_settled", entry_id)

    def test_two_google_items_with_the_same_bytes(self):
        first, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", number=5)
        second, _ = self.video(name="Takeout/Google Photos/Photos from 2022/a.mp4", number=5, in_immich=False)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(sorted(self.refused()["ambiguous"]), sorted([first, second]))

    def test_two_immich_assets_of_the_person_with_the_same_bytes(self):
        entry_id, digest = self.video()
        with db.session(self.engine) as opened:
            opened.add(ManagedAssetVersion(person_id=self.person_id, owner_id=OWNER, asset_id="second-asset", sha1=digest, bytes=BIG, kind="VIDEO", state="bytes_verified",
                                           metadata_snapshot="{}", seen_at=1.0, bytes_verified_at=1.0))
        self.expect("ambiguous", entry_id)

    def test_the_same_bytes_in_another_persons_library(self):
        entry_id, digest = self.video()
        with db.session(self.engine) as opened:
            opened.add(ManagedAssetVersion(person_id=self.other_id, owner_id=OTHER_OWNER, asset_id="their-asset", sha1=digest, bytes=BIG, kind="VIDEO", state="observed",
                                           metadata_snapshot="{}", seen_at=1.0))
        self.expect("other_person", entry_id)

    def test_no_verified_managed_original(self):
        missing, _ = self.video(name="Takeout/Google Photos/Photos from 2021/a.mp4", in_immich=False)
        observed, _ = self.video(name="Takeout/Google Photos/Photos from 2021/b.mp4", version={"state": "observed", "bytes_verified_at": None})
        external, _ = self.video(name="Takeout/Google Photos/Photos from 2021/c.mp4", version={"state": "external", "library_id": "lib", "bytes_verified_at": None})
        wrong_size, _ = self.video(name="Takeout/Google Photos/Photos from 2021/d.mp4", version={"bytes": BIG + 1})
        wrong_owner, _ = self.video(name="Takeout/Google Photos/Photos from 2021/e.mp4", version={"owner_id": OTHER_OWNER})
        image, _ = self.video(name="Takeout/Google Photos/Photos from 2021/f.mp4", version={"kind": "IMAGE"})
        self.assertEqual(self.candidates(), [])
        self.assertEqual(sorted(self.refused()["not_in_immich"]), sorted([missing, observed, external, wrong_size, wrong_owner, image]))

    def test_no_pixel_for_this_person_on_this_account(self):
        entry_id, _ = self.video()
        with db.session(self.engine) as opened:
            opened.query(PixelPerson).delete()
        self.expect("no_pixel", entry_id)

    def test_a_pixel_of_another_account_does_not_count(self):
        entry_id, _ = self.video()
        with db.session(self.engine) as opened:
            other = GoogleAccount(email="other.account@example.com", default_person_id=self.other_id, created=1.0)
            opened.add(other)
            opened.flush()
            opened.get(Pixel, self.pixel_id).google_account_id = other.id
        self.expect("no_pixel", entry_id)

    def test_a_video_larger_than_the_room_left_under_the_cap(self):
        entry_id, _ = self.video(size=3 * GIGABYTE)
        with db.session(self.engine) as opened:
            item = MediaItem(person_id=self.person_id, source="phone", path="jo/originals/x.jpg", sha1=sha(55), bytes=10, indexed_at=1.0)
            opened.add(item)
            opened.flush()
            opened.add(PixelCopy(pixel_id=self.pixel_id, item_id=item.id, person_id=self.person_id, state="placed", bytes=2 * GIGABYTE, sha1=sha(55), queued_at=1.0))
        self.expect("over_pixel_cap", entry_id, cap=4 * GIGABYTE)
        self.assertEqual(self.candidates(cap=5 * GIGABYTE), [entry_id])

    def test_exports_not_imported_are_not_considered_and_are_counted(self):
        with db.session(self.engine) as opened:
            export_id = self.export(opened, "importing")
        self.video(export_id=export_id)
        reports = self.reports()
        self.assertEqual(reports[0].candidates, [])
        self.assertEqual(reports[0].not_imported, 1)

    def test_another_persons_export_on_a_shared_account_is_not_this_persons(self):
        with db.session(self.engine) as opened:
            export_id = self.export(opened, "imported", owner=self.other_id)
        self.video(export_id=export_id)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.refused(), {})


class ReadOnlyTests(World):
    def test_the_report_writes_nothing_opens_no_connection_and_touches_no_file(self):
        self.video()
        self.video(name="Takeout/Google Photos/Photos from 2021/small.mp4", size=10)
        (self.root / "photos").mkdir(exist_ok=True)
        files = sorted(self.root.rglob("*"))
        before = dump(self.engine)
        with mock.patch.object(socket, "socket", side_effect=AssertionError("no connection may be opened")):
            code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("Candidates, largest first: 1", out)
        self.assertEqual(dump(self.engine), before)
        self.assertEqual(sorted(self.root.rglob("*")), files)

    def test_the_output_names_no_file_and_no_account_address(self):
        self.video()
        self.video(name=f"Takeout/Google Photos/Summer/{CANARY}-album.mp4")
        with no_leaks(self, CANARY, EMAIL):
            self.assertEqual(run.main(["reupload-candidates", "--person", "jo"]), 0)

    def test_the_output_lists_positions_reasons_and_caps_each_list(self):
        for index in range(12):
            self.video(name=f"Takeout/Google Photos/Photos from 2021/s{index}.mp4", size=10)
        code, out, _ = self.call("--person", "jo")
        self.assertEqual(code, 0)
        self.assertIn("below_minimum 12: smaller than the 1 GiB minimum", out)
        self.assertIn("and 2 more", out)
        self.assertIn("Not candidates: 12", out)


class CommandTests(World):
    def test_a_candidate_line_gives_position_date_size_length_and_pixel(self):
        entry_id, _ = self.video()
        code, out, err = self.call("--person", "jo", "--account", EMAIL)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"t{entry_id}  2021-07-04  2.00 GiB ({BIG} bytes)  0:12:34  fits Pixel {self.pixel_id}", out)

    def test_missing_person_unknown_person_and_foreign_account_are_refused(self):
        self.assertEqual(self.call()[0], 2)
        code, _, err = self.call("--person", "nobody")
        self.assertEqual(code, 2)
        self.assertIn("no person called nobody", err)
        code, _, err = self.call("--person", "sam", "--account", EMAIL)
        self.assertEqual(code, 2)
        self.assertIn("no Google account", err)
        self.assertEqual(self.call("--person", "jo", "--account", "missing@example.com")[0], 2)

    def test_a_person_with_no_account(self):
        code, out, _ = self.call("--person", "sam")
        self.assertEqual(code, 0)
        self.assertIn("No Google account has Takeout exports for this person.", out)

    def test_an_unknown_length_and_date(self):
        entry_id, _ = self.video()
        with db.session(self.engine) as opened:
            row = opened.get(TakeoutEntry, entry_id)
            row.duration_ms, row.captured_local = None, None
        self.assertIn(f"t{entry_id}  date unknown  2.00 GiB ({BIG} bytes)  length unknown", self.call("--person", "jo")[1])


if __name__ == "__main__":
    unittest.main()
