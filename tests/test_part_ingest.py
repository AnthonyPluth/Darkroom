import contextlib
import dataclasses
import io
import json
import os
import sqlite3
import sys
import threading
import unittest
import zipfile
from pathlib import Path
from typing import get_args
from unittest import mock

from collections import Counter

from sqlalchemy import event, func, inspect, select
from sqlalchemy.exc import OperationalError

from darkroom.domain import dedupe, exports, media
from darkroom.domain.ingest import metadata, part_ingest, part_pairing, part_reader, place, run
from darkroom.server import contract
from darkroom.storage import db, paths
from darkroom.providers import exiftool
from darkroom.storage.models import (
    INGEST_FAILURES, INGEST_REFUSALS, Alert, DedupeDecision, DuplicateRemoval, Event, Export, ExportPart, MediaItem, Person, ReviewItem, TakeoutEntry,
    TakeoutSidecar,
)
from tests.exiftool_memo import memoized
from tests.import_world import DAY, NOW, World, tree
from tests.shared import on_postgres, write_elsewhere
from tests.privacy import no_leaks
from tests.fixtures import media as fixtures
from tests.takeout_fixtures import GOOGLE_PHOTOS, TakeoutBuilder

PREFIX = f"{GOOGLE_PHOTOS}/"
TRASH = "Trash"


class Crash(BaseException):
    pass


def short(name):
    return name.removeprefix(PREFIX)


class PartWorld(World):
    def create(self, build, parts=3, seed=7, status="downloading", google_id="google-123", created=NOW - DAY, queue=True):
        inbox = self.photos.inbox(self.people[0]) / google_id
        builder = TakeoutBuilder(inbox, seed=seed, parts=parts, stamp=f"2026010{len(google_id) % 9 + 1}T000000Z")
        build(builder)
        zips = builder.build().parts
        self.index_all()
        export = Export(account_id=self.account, kind="initial", google_id=google_id, created_at=created, ready_at=NOW, expires_at=NOW + 7 * DAY,
                        part_count=len(zips), status=status, inbox_dir=str(inbox))
        self.opened.add(export)
        self.opened.flush()
        self.opened.add_all(ExportPart(export_id=export.id, number=number, filename=path.name, bytes=path.stat().st_size, status="done",
                                       ingest_state="queued" if queue else "not_queued", ingest_queued_at=NOW if queue else None)
                            for number, path in enumerate(zips, start=1))
        self.opened.commit()
        return export

    def part(self, export, number):
        return self.opened.execute(select(ExportPart).where(ExportPart.export_id == export.id, ExportPart.number == number)).scalar_one()

    def ingest(self, export, number, at=NOW, tools=None):
        self.opened.expire_all()
        found = self.opened.get(Export, export.id)
        return part_ingest.ingest_part(self.opened, self.settings, found, self.part(found, number), at, tools or self.tools)

    def ingest_all(self, export, numbers=(1, 2, 3)):
        return [self.ingest(export, number) for number in numbers]

    def entry(self, name):
        self.opened.expire_all()
        return self.opened.execute(select(TakeoutEntry).where(TakeoutEntry.name == f"{PREFIX}{name}").order_by(TakeoutEntry.id)).scalars().first()

    def ledger(self):
        self.opened.expire_all()
        names = {row.id: short(row.name) for row in self.opened.execute(select(TakeoutEntry)).scalars()}
        tiers = {row.id: row.tier for row in self.opened.execute(select(DedupeDecision)).scalars()}
        items = {row.id: row.path for row in self.opened.execute(select(MediaItem)).scalars()}
        rows = self.opened.execute(select(TakeoutEntry).order_by(TakeoutEntry.id)).scalars()
        return [(row.part_number, short(row.name), row.kind, row.outcome, row.sha1, names.get(row.sidecar_entry_id), names.get(row.copy_of_id),
                 tiers.get(row.decision_id), items.get(row.item_id), row.metadata_pending, row.is_edited) for row in rows]

    def outcomes(self):
        return {name: outcome for _, name, kind, outcome, *_ in self.ledger() if kind == "media"}

    def decisions(self):
        self.opened.expire_all()
        paths_of = {row.id: row.path for row in self.opened.execute(select(MediaItem)).scalars()}
        rows = self.opened.execute(select(DedupeDecision).order_by(DedupeDecision.source_path)).scalars()
        return [(short(row.source_path), row.tier, row.person_id, paths_of.get(row.matched_item_id), paths_of.get(row.takeout_item_id), row.decided_by)
                for row in rows]

    def files(self):
        return {key: value for key, value in tree(self.root, "manual", "google-123", "parts", "google-456").items()}

    def state(self):
        self.opened.expire_all()
        reviews = [(row.status, row.hold_path, row.hold_sha1) for row in self.opened.execute(select(ReviewItem).order_by(ReviewItem.id)).scalars()]
        return {"ledger": self.ledger(), "decisions": self.decisions(), "files": self.files(), "reviews": reviews,
                "items": [(row.person_id, row.source, row.path, row.sha1, row.confirmed_in_google, row.lat, row.lon, row.sidecar_json)
                          for row in self.opened.execute(select(MediaItem).order_by(MediaItem.path)).scalars()]}

    def scenario(self, builder):
        exact = builder.image_bytes(".JPG")
        self.original("jo", "IMG_1001.JPG", exact)
        builder.photo("IMG_1001.JPG", data=exact, gps=None, part=0)
        late = builder.image_bytes(".JPG")
        self.original("sam", "2019/IMG_1002.JPG", late)
        builder.photo("IMG_1002.JPG", data=late, part=0, sidecar_part=2, gps=(46.0, 11.0), description="a late description")
        moment = {"taken": "2019:07:04 08:30:15", "offset": "+02:00", "make": "Apple", "model": "iPhone 11"}
        self.original("jo", "IMG_1003.JPG", self.scratch_jpeg("t2a.jpg", colour=(10, 120, 30), **moment))
        builder.photo("IMG_1003.JPG", data=self.scratch_jpeg("t2b.jpg", colour=(12, 118, 33), **moment), gps=None, taken=1562221815, part=1)
        edited_of = builder.image_bytes(".JPG")
        self.original("sam", "IMG_1004.JPG", edited_of)
        builder.photo("IMG_1004.JPG", data=edited_of, part=1)
        builder.add("IMG_1004-edited.JPG", builder.image_bytes(".JPG"), "Photos from 2019", 2, None, None, None, "")
        near = {"offset": "+02:00", "make": "Apple", "model": "iPhone 11", "colour": (90, 90, 200)}
        self.original("jo", "IMG_1005.JPG", self.scratch_jpeg("t4a.jpg", taken="2019:08:01 10:00:00", **near))
        builder.photo("IMG_1005.JPG", data=self.scratch_jpeg("t4b.jpg", taken="2019:08:01 10:00:01", **near), gps=None, part=2)
        builder.photo("IMG_2001.JPG", gps=(45.4, 12.3), description="A made-up canal", part=0)
        builder.photo("IMG_2002.JPG", gps=(47.0, 12.0), part=1, sidecar_part=2)
        builder.photo("IMG_2003.JPG", form=None, part=1)
        never = builder.image_bytes(".JPG")
        self.original("jo", "IMG_4001.JPG", never)
        builder.photo("IMG_4001.JPG", data=never, form=None, part=1)

    def whole_export_twin(self):
        twin = PartWorld(self.test)
        export = twin.create(twin.scenario, status="downloaded", queue=False)
        twin.run_import(export)
        return twin

    def google_only(self):
        return {key for key in self.files() if "/google-only/" in f"/{key}" and not key.endswith(".xmp")}

    def xmp_of(self, key):
        return self.root / f"{key}.xmp"


class ThreePartTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)

    def test_parts_ingest_one_by_one_and_hold_what_waits_for_something_later(self):
        reports = self.world.ingest_all(self.export)
        self.assertEqual([report.ingested for report in reports], [True, True, True])
        self.assertEqual(self.world.outcomes(), {
            "Photos from 2019/IMG_1001.JPG": "skipped", "Photos from 2019/IMG_1002.JPG": "skipped", "Photos from 2019/IMG_1003.JPG": "waiting_export",
            "Photos from 2019/IMG_1004.JPG": "skipped", "Photos from 2019/IMG_1004-edited.JPG": "waiting_export", "Photos from 2019/IMG_1005.JPG": "review",
            "Photos from 2019/IMG_2001.JPG": "placed", "Photos from 2019/IMG_2002.JPG": "placed", "Photos from 2019/IMG_2003.JPG": "waiting_sidecar",
            "Photos from 2019/IMG_4001.JPG": "skipped",
        })
        self.assertEqual({(name, tier) for name, tier, *_ in self.world.decisions()},
                         {(f"Photos from 2019/{name}", tier) for name, tier in (("IMG_1001.JPG", 1), ("IMG_1002.JPG", 1), ("IMG_1004.JPG", 1), ("IMG_1005.JPG", 4),
                                                                              ("IMG_2001.JPG", 5), ("IMG_2002.JPG", 5), ("IMG_4001.JPG", 1))})
        self.assertEqual({key.rsplit("/", 1)[-1] for key in self.world.google_only()}, {"IMG_2001.JPG", "IMG_2002.JPG"})
        review = self.world.opened.execute(select(ReviewItem)).scalar_one()
        self.assertEqual((review.status, review.hold_path), ("pending", "_inbox/jo/review/export-1/IMG_1005.JPG"))

    def test_held_entries_keep_their_rows_and_their_bytes_stay_in_the_zip(self):
        self.world.ingest_all(self.export)
        for name in ("IMG_1003.JPG", "IMG_1004-edited.JPG", "IMG_2003.JPG"):
            row = self.world.entry(f"Photos from 2019/{name}")
            self.assertIsNotNone(row.sha1)
            self.assertIsNone(row.decision_id)
            self.assertIsNone(row.item_id)
            zipped = Path(self.export.inbox_dir) / self.world.part(self.export, row.part_number).filename
            with zipfile.ZipFile(zipped) as archive:
                self.assertEqual(len(archive.read(row.name)), row.bytes)
        placed = {key for key in self.world.files() if "/originals/" not in f"/{key}"}
        self.assertEqual({key for key in placed if "IMG_2003" in key or "IMG_1003" in key or "-edited" in key}, set())

    def test_each_part_records_its_state_and_counts(self):
        self.assertEqual([self.world.part(self.export, n).ingest_state for n in (1, 2, 3)], ["queued"] * 3)
        self.world.ingest(self.export, 1, at=NOW + 5)
        first = self.world.part(self.export, 1)
        self.assertEqual((first.ingest_state, first.ingest_queued_at, first.ingested_at, first.entries_done, first.held, first.failed_items),
                         ("ingested", NOW, NOW + 5, first.entries, 0, 0))
        self.assertEqual(self.world.part(self.export, 2).ingest_state, "queued")
        self.world.ingest(self.export, 2)
        self.world.ingest(self.export, 3)
        self.assertEqual([(p.ingest_state, p.entries_done, p.held) for p in (self.world.part(self.export, n) for n in (1, 2, 3))],
                         [("ingested", self.world.part(self.export, n).entries, held) for n, held in ((1, 0), (2, 2), (3, 1))])
        self.assertEqual(self.export.status, "downloading")

    def test_the_export_stays_downloading_and_no_run_is_created(self):
        self.world.ingest_all(self.export)
        self.assertEqual(self.world.opened.get(Export, self.export.id).status, "downloading")
        self.assertEqual(self.world.count(run.ImportRun), 0)

    def test_nothing_is_left_in_the_scratch_folder(self):
        self.world.ingest_all(self.export)
        scratch = self.world.photos.scratch("jo", f"export-{self.export.id}")
        self.assertEqual(list(scratch.glob("*")) if scratch.exists() else [], [])

    def test_a_tier_1_entry_whose_sidecar_comes_later_waits_and_is_filled_when_it_arrives(self):
        original = "sam/originals/2019/IMG_1002.JPG"
        self.world.ingest(self.export, 1)
        self.assertTrue(self.world.entry("Photos from 2019/IMG_1002.JPG").metadata_pending)
        self.assertFalse(self.world.xmp_of(original).exists())
        self.world.ingest(self.export, 2)
        self.assertFalse(self.world.xmp_of(original).exists())
        self.world.ingest(self.export, 3)
        row = self.world.entry("Photos from 2019/IMG_1002.JPG")
        self.assertFalse(row.metadata_pending)
        self.assertIn("a late description", self.world.xmp_of(original).read_text())

    def test_a_tier_1_entry_whose_sidecar_never_comes_is_never_filled(self):
        self.world.ingest_all(self.export)
        row = self.world.entry("Photos from 2019/IMG_4001.JPG")
        self.assertEqual((row.outcome, row.metadata_pending, row.sidecar_entry_id), ("skipped", True, None))
        self.assertFalse(self.world.xmp_of("jo/originals/IMG_4001.JPG").exists())

    def test_a_sidecar_that_arrives_later_pairs_with_held_media_and_it_is_decided_on_arrival(self):
        self.world.ingest(self.export, 1)
        self.world.ingest(self.export, 2)
        self.assertEqual(self.world.entry("Photos from 2019/IMG_2002.JPG").outcome, "waiting_sidecar")
        self.assertEqual({key.rsplit("/", 1)[-1] for key in self.world.google_only()}, {"IMG_2001.JPG"})
        self.world.ingest(self.export, 3)
        row = self.world.entry("Photos from 2019/IMG_2002.JPG")
        self.assertEqual(row.outcome, "placed")
        placed = self.world.opened.get(MediaItem, row.item_id)
        self.assertEqual((placed.lat, placed.lon, placed.gps_source), (47.0, 12.0, "google"))
        self.assertEqual(self.world.part(self.export, 2).held, 3 - 1)

    def test_what_is_decided_equals_whole_export_ingest(self):
        self.world.ingest_all(self.export)
        twin = self.world.whole_export_twin()
        per_part, whole = self.world.state(), twin.state()
        self.assertEqual(set(per_part["decisions"]) - set(whole["decisions"]), set())
        self.assertEqual({name for name, *_ in whole["decisions"]} - {name for name, *_ in per_part["decisions"]},
                         {"Photos from 2019/IMG_1003.JPG", "Photos from 2019/IMG_1004-edited.JPG", "Photos from 2019/IMG_2003.JPG"})
        left = {key: value for key, value in per_part["files"].items() if "/scratch/" not in key}
        right = {key: value for key, value in whole["files"].items() if "/staging/" not in key}
        self.assertEqual({key: value for key, value in left.items() if key in right and right[key] != value}, {})
        self.assertEqual(set(left) - set(right), set())
        self.assertEqual({key.rsplit("/", 1)[-1] for key in set(right) - set(left) if "/google-only/" in f"/{key}"}, {"IMG_2003.JPG"})
        self.assertEqual(set(per_part["reviews"]), set(whole["reviews"]))
        self.assertEqual({row for row in per_part["items"] if row[1] == "takeout"} - {row for row in whole["items"] if row[1] == "takeout"}, set())

    def test_the_parts_ingest_in_any_order_to_the_same_decisions(self):
        self.world.ingest_all(self.export, (3, 1, 2))
        other = PartWorld(self)
        export = other.create(other.scenario)
        other.ingest_all(export)
        self.assertEqual(self.world.decisions(), other.decisions())
        self.assertEqual(self.world.outcomes(), other.outcomes())
        self.assertEqual({key: value for key, value in self.world.files().items() if "/scratch/" not in key},
                         {key: value for key, value in other.files().items() if "/scratch/" not in key})


class CopyAndHoldTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)

    def test_an_album_copy_in_a_later_part_attaches_to_its_item_and_places_nothing(self):
        def build(builder):
            data = builder.image_bytes(".JPG")
            builder.add("IMG_5001.JPG", data, "Photos from 2019", 0, "json", None, (45.4, 12.3), "")
            builder.add("IMG_5001.JPG", data, "Holiday", 1, "json", None, (45.4, 12.3), "")

        export = self.world.create(build, parts=2)
        self.world.ingest_all(export, (1, 2))
        ledger = {(part, name): (outcome, copy_of) for part, name, kind, outcome, _, _, copy_of, *_ in self.world.ledger() if kind == "media"}
        self.assertEqual(ledger, {(1, "Photos from 2019/IMG_5001.JPG"): ("placed", None),
                                  (2, "Holiday/IMG_5001.JPG"): ("copy", "Photos from 2019/IMG_5001.JPG")})
        self.assertEqual(len(self.world.decisions()), 1)
        self.assertEqual(len(self.world.google_only()), 1)

    def test_a_copy_arriving_after_its_item_was_removed_is_never_placed_again(self):
        def build(builder):
            data = builder.image_bytes(".JPG")
            builder.add("IMG_5002.JPG", data, "Photos from 2019", 0, "json", None, (45.4, 12.3), "")
            builder.add("IMG_5002.JPG", data, "Holiday", 1, "json", None, (45.4, 12.3), "")

        export = self.world.create(build, parts=2)
        self.world.ingest(export, 1)
        decision = self.world.opened.execute(select(DedupeDecision)).scalar_one()
        item = self.world.opened.get(MediaItem, decision.takeout_item_id)
        self.world.opened.add(DuplicateRemoval(person_id=item.person_id, decision_id=decision.id, kept_item_id=None, removed_item_id=item.id,
                                               kept_path="x", kept_sha1="a" * 40, removed_path=item.path, removed_sha1=item.sha1,
                                               removed_source="takeout", rule="identical", tier=1, state="removed", created_at=NOW))
        self.world.opened.commit()
        (self.world.root / item.path).unlink()
        before = self.world.files()
        self.world.ingest(export, 2)
        self.assertEqual(self.world.files(), before)
        self.assertEqual(len(self.world.decisions()), 1)
        self.assertEqual(self.world.outcomes()["Holiday/IMG_5002.JPG"], "copy")

    def test_a_trashed_item_waits_for_the_export(self):
        def build(builder):
            data = builder.image_bytes(".JPG")
            builder.add("IMG_5003.JPG", data, TRASH, 0, "json", None, (45.4, 12.3), "")

        export = self.world.create(build, parts=1)
        self.world.ingest(export, 1)
        self.assertEqual(self.world.outcomes(), {f"{TRASH}/IMG_5003.JPG": "waiting_export"})
        self.assertEqual(self.world.decisions(), [])
        self.assertEqual(self.world.google_only(), set())

    def test_a_live_photo_video_without_its_own_sidecar_waits_and_borrows_nothing(self):
        def build(builder):
            builder.live_photo("IMG_6001", part=0, video_sidecar=False)

        export = self.world.create(build, parts=2)
        self.world.ingest_all(export, (1, 2))
        outcomes = self.world.outcomes()
        self.assertEqual((outcomes["Photos from 2019/IMG_6001.HEIC"], outcomes["Photos from 2019/IMG_6001.MOV"]), ("placed", "waiting_sidecar"))
        self.assertEqual(len(self.world.decisions()), 1)


class HeldAcrossPartsTests(unittest.TestCase):
    def test_a_burst_whose_rival_is_in_another_part_is_held_by_both_until_the_export_finishes(self):
        world = PartWorld(self)
        moment = {"taken": "2019:09:09 09:09:09", "offset": "+02:00", "make": "Apple", "model": "iPhone 11"}

        def build(builder):
            world.original("jo", "IMG_1006.JPG", world.scratch_jpeg("b0.jpg", colour=(200, 10, 10), **moment))
            builder.photo("IMG_1006.JPG", data=world.scratch_jpeg("b1.jpg", colour=(201, 12, 10), **moment), gps=None, part=0)
            builder.photo("IMG_1007.JPG", data=world.scratch_jpeg("b2.jpg", colour=(202, 14, 12), **moment), gps=None, part=1)

        export = world.create(build, parts=2)
        world.ingest_all(export, (1, 2))
        self.assertEqual(world.outcomes(), {"Photos from 2019/IMG_1006.JPG": "waiting_export", "Photos from 2019/IMG_1007.JPG": "waiting_export"})
        self.assertEqual(world.decisions(), [])
        self.assertEqual(world.opened.execute(select(ReviewItem)).first(), None)
        self.assertEqual(world.google_only(), set())


class ExportsApiFieldTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)

    def view(self):
        self.world.opened.expire_all()
        return exports.as_dict(self.world.opened, self.world.opened.get(Export, self.export.id), NOW)

    def ledger_held(self, number):
        rows = self.world.opened.execute(select(TakeoutEntry).where(TakeoutEntry.part_number == number)).scalars()
        counts = [row.outcome for row in rows]
        return counts.count("waiting_sidecar"), counts.count("waiting_export")

    def test_before_any_part_ingests_every_part_is_queued_with_zeros(self):
        export = self.view()
        self.assertEqual((export["parts_ingested"], export["held_waiting_sidecar"], export["held_waiting_export"], export["bytes_freed"]), (0, 0, 0, 0))
        self.assertEqual([(part["ingest_state"], part["entries"], part["held"], part["held_waiting_sidecar"], part["held_waiting_export"], part["kept_reason"])
                          for part in export["parts"]], [("queued", 0, 0, 0, 0, None)] * 3)

    def test_the_view_matches_the_ledger_after_each_part(self):
        self.world.ingest_all(self.export)
        export = self.view()
        self.assertEqual(export["parts_ingested"], 3)
        for part in export["parts"]:
            row = self.world.part(self.export, part["number"])
            sidecar, held_export = self.ledger_held(part["number"])
            self.assertEqual((part["ingest_state"], part["entries"], part["entries_done"], part["held"], part["failed_items"]),
                             (row.ingest_state, row.entries, row.entries_done, row.held, row.failed_items))
            self.assertEqual((part["held_waiting_sidecar"], part["held_waiting_export"]), (sidecar, held_export))
            self.assertEqual(part["held"], sidecar + held_export)
        self.assertEqual((export["held_waiting_sidecar"], export["held_waiting_export"]), (1, 2))
        self.assertEqual(sum(part["held_waiting_sidecar"] for part in export["parts"]), 1)

    def test_a_part_with_a_failed_item_is_kept_for_a_failed_item(self):
        real = place.place

        def broken(opened, photos, export, entries, *args, **kwargs):
            if any(entry.named is not None and entry.named.name == "IMG_2001.JPG" for entry in entries):
                raise place.PlaceFailed("both names are taken by other files")
            return real(opened, photos, export, entries, *args, **kwargs)

        with mock.patch.object(place, "place", side_effect=broken):
            self.world.ingest(self.export, 1)
        first = self.view()["parts"][0]
        self.assertEqual((first["ingest_state"], first["failed_items"], first["kept_reason"]), ("ingested", 1, "failed_item"))

    def test_a_refused_part_reports_the_readers_reason_and_no_entry_name(self):
        self.world.ingest(self.export, 1)
        row = self.world.part(self.export, 1)
        with zipfile.ZipFile(Path(self.export.inbox_dir) / row.filename, "w") as archive:
            archive.writestr(f"{PREFIX}Photos from 2019/OTHER_CANARY_NAME.JPG", b"other bytes")
        row.ingest_state = "queued"
        self.world.opened.commit()
        self.world.ingest(self.export, 1)
        self.assertEqual(self.world.part(self.export, 1).ingest_refusal, "listing_differs")
        first = self.view()["parts"][0]
        self.assertEqual((first["ingest_state"], first["kept_reason"]), ("refused", "listing_differs"))
        self.assertNotIn("CANARY", json.dumps(self.view()))

    def test_each_refusal_reason_is_stored_on_the_part_and_reported_as_its_kept_reason(self):
        for number, reason in enumerate(get_args(part_reader.Refusal)):
            with self.subTest(reason=reason):
                row = self.world.part(self.export, 1)
                row.ingest_state, row.ingest_refusal = "queued", None
                self.world.opened.commit()
                refused = part_reader.PartRefused(reason, f"part 1 was refused CANARY_PUBLIC_{number}")
                with mock.patch.object(part_reader, "read_part", side_effect=refused):
                    report = self.world.ingest(self.export, 1)
                self.assertTrue(report.refused)
                row = self.world.part(self.export, 1)
                self.assertEqual((row.ingest_state, row.ingest_refusal), ("refused", reason))
                first = self.view()["parts"][0]
                self.assertEqual((first["ingest_state"], first["kept_reason"]), ("refused", reason))
                self.assertNotIn("CANARY", json.dumps(self.view()))

    def test_a_part_read_again_after_a_refusal_no_longer_reports_it(self):
        row = self.world.part(self.export, 1)
        row.ingest_state, row.ingest_refusal = "queued", "damaged"
        self.world.opened.commit()
        self.world.ingest(self.export, 1)
        row = self.world.part(self.export, 1)
        self.assertEqual((row.ingest_state, row.ingest_refusal), ("ingested", None))
        self.assertEqual(self.view()["parts"][0]["kept_reason"], None)

    def test_parts_never_refused_have_no_refusal(self):
        self.world.ingest_all(self.export)
        self.assertEqual([self.world.part(self.export, number).ingest_refusal for number in (1, 2, 3)], [None, None, None])
        self.assertEqual([part["kept_reason"] for part in self.view()["parts"]],
                         ["failed_item" if self.world.part(self.export, number).failed_items else None for number in (1, 2, 3)])

    def test_the_stored_refusals_and_the_contract_name_every_reason_the_reader_gives(self):
        self.assertEqual(INGEST_REFUSALS, get_args(part_reader.Refusal))
        self.assertEqual(get_args(contract.KeptReason), (exports.FAILED_ITEM, *get_args(part_reader.Refusal)))

    def test_no_entry_name_or_sidecar_text_reaches_the_view(self):
        self.world.ingest_all(self.export)
        text = json.dumps(self.view())
        for canary in ("IMG_", "canal", "late description", "Photos from 2019", ".JPG", ".json"):
            self.assertNotIn(canary, text)
        with no_leaks(self, "IMG_2003.JPG", "A made-up canal", "a late description", replies=[text.encode()]):
            pass


class FailureTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)

    def test_an_item_that_cannot_be_measured_is_failed_counted_and_the_part_is_still_ingested(self):
        real = metadata.candidate

        def candidate(item, *args, **kwargs):
            if item.path.name == "IMG_2001.JPG":
                raise ValueError("IMG_2001.JPG-is-private")
            return real(item, *args, **kwargs)

        with mock.patch.object(metadata, "candidate", side_effect=candidate), no_leaks(self, "IMG_2001.JPG-is-private", database=self.world.engine):
            self.world.ingest(self.export, 1)
        part = self.world.part(self.export, 1)
        self.assertEqual((part.ingest_state, part.failed_items), ("ingested", 1))
        self.assertEqual(self.world.outcomes()["Photos from 2019/IMG_2001.JPG"], "failed")
        failed = [row for row in self.world.opened.execute(select(Event).where(Event.type == "import_item_failed")).scalars()]
        self.assertEqual([(row.subject, row.detail) for row in failed], [("export 1", "metadata: ValueError")])

    def test_an_item_that_cannot_be_placed_is_failed_and_the_rest_carry_on(self):
        real = place.place

        def broken(opened, photos, export, entries, *args, **kwargs):
            if any(entry.named is not None and entry.named.name == "IMG_2001.JPG" for entry in entries):
                raise place.PlaceFailed("both names are taken by other files")
            return real(opened, photos, export, entries, *args, **kwargs)

        with mock.patch.object(place, "place", side_effect=broken):
            self.world.ingest(self.export, 1)
        self.assertEqual(self.world.outcomes()["Photos from 2019/IMG_2001.JPG"], "failed")
        self.assertEqual(self.world.part(self.export, 1).failed_items, 1)
        self.assertEqual(self.world.part(self.export, 1).ingest_state, "ingested")
        self.assertEqual(self.world.outcomes()["Photos from 2019/IMG_1001.JPG"], "skipped")

    def test_a_part_the_reader_refuses_is_refused_writes_nothing_and_alerts(self):
        self.world.ingest(self.export, 1)
        before = self.world.state()
        row = self.world.part(self.export, 1)
        zipped = Path(self.export.inbox_dir) / row.filename
        with zipfile.ZipFile(zipped, "w") as archive:
            archive.writestr(f"{PREFIX}Photos from 2019/OTHER_CANARY_NAME.JPG", b"other bytes")
        row.ingest_state = "queued"
        self.world.opened.commit()
        with no_leaks(self, "OTHER_CANARY_NAME"):
            report = self.world.ingest(self.export, 1)
        self.assertEqual((report.ingested, report.refused), (False, True))
        self.assertEqual(self.world.part(self.export, 1).ingest_state, "refused")
        self.assertEqual({key: value for key, value in self.world.state().items() if key != "ledger"},
                         {key: value for key, value in before.items() if key != "ledger"})
        refused = self.world.opened.execute(select(Event).where(Event.type == "export_part_refused")).scalar_one()
        self.assertEqual((refused.subject, refused.detail), (f"export {self.export.id}", "part 1: part 1 doesn't match the part listed before"))
        (alert,) = self.world.opened.execute(select(Alert).where(Alert.kind == "failure")).scalars()
        self.assertNotIn("CANARY", alert.message)
        self.assertEqual(self.world.sent("Darkroom needs a look"), 1)


    def test_an_earlier_part_swapped_since_it_was_read_fails_its_waiting_item_before_writing_it(self):
        self.world.ingest_all(self.export, (1, 2))
        name = "Photos from 2019/IMG_2002.JPG"
        self.assertEqual(self.world.outcomes()[name], "waiting_sidecar")
        entry = self.world.entry(name)
        zipped = Path(self.export.inbox_dir) / self.world.part(self.export, 2).filename
        swapped = zipped.with_name("swapped.zip")
        with zipfile.ZipFile(zipped) as source, zipfile.ZipFile(swapped, "w") as target:
            for info in source.infolist():
                data = source.read(info)
                target.writestr(info, data + b"a longer made-up replacement" if info.filename == entry.name else data)
        swapped.replace(zipped)
        written = []
        real = paths.write_inbox_once

        def recording(photos, target, *args, **kwargs):
            written.append(target.name)
            return real(photos, target, *args, **kwargs)

        with mock.patch.object(paths, "write_inbox_once", side_effect=recording):
            self.world.ingest(self.export, 3)
        self.assertEqual(self.world.outcomes()[name], "failed")
        self.assertNotIn(part_reader.scratch_name(entry), written)
        self.assertEqual(self.world.part(self.export, 3).ingest_state, "ingested")
        self.assertIn((f"export {self.export.id}", "metadata: PartRefused"),
                      [(row.subject, row.detail) for row in self.world.opened.execute(select(Event).where(Event.type == "import_item_failed")).scalars()])
        self.assertEqual(list(self.world.photos.scratch("jo", f"export-{self.export.id}").glob("*")), [])

class RerunTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)

    def test_an_ingested_part_is_not_read_again(self):
        self.world.ingest(self.export, 1)
        before = self.world.state()
        with mock.patch.object(part_reader, "read_part") as read:
            report = self.world.ingest(self.export, 1)
        read.assert_not_called()
        self.assertEqual((report.ingested, report.refused), (False, False))
        self.assertEqual(self.world.state(), before)

    def test_a_part_ingested_twice_at_once_is_skipped_as_busy(self):
        with run.account_lock(self.world.settings, self.export.account_id):
            with self.assertRaises(run.Busy):
                self.world.ingest(self.export, 1)
        self.assertEqual(self.world.part(self.export, 1).ingest_state, "queued")
        self.assertEqual(self.world.count(TakeoutEntry), 0)

    def test_a_part_that_is_not_queued_is_not_ingested(self):
        other = PartWorld(self)
        export = other.create(other.scenario, queue=False)
        with self.assertRaises(run.NotReady):
            other.ingest(export, 1)
        self.assertEqual(other.count(TakeoutEntry), 0)

    def test_a_part_that_is_not_downloaded_is_not_ingested(self):
        self.world.part(self.export, 1).status = "downloading"
        self.world.opened.commit()
        with self.assertRaises(run.NotReady):
            self.world.ingest(self.export, 1)


@contextlib.contextmanager
def recording_writes(writes):
    real, real_publish = paths.write_once, paths.StagedPlacement.publish

    def recording(destination, chunks, *args, **kwargs):
        writes.append(str(destination))
        return real(destination, chunks, *args, **kwargs)

    def publishing(staged, destination):
        writes.append(str(destination))
        return real_publish(staged, destination)

    with mock.patch.object(paths, "write_once", side_effect=recording), mock.patch.object(paths.StagedPlacement, "publish", publishing):
        yield


def counting(counted):
    return mock.patch.object(part_ingest, "COMMIT_HOOK", lambda: counted.__setitem__(0, counted[0] + 1))


def crashing_at(target):
    seen = [0]

    def hook():
        seen[0] += 1
        if seen[0] == target:
            raise Crash

    return mock.patch.object(part_ingest, "COMMIT_HOOK", hook)


def commit_site():
    asked = sys._getframe(3)
    return asked.f_code.co_qualname, asked.f_lineno


def recording_sites(sites, module=part_ingest):
    return mock.patch.object(module, "COMMIT_HOOK", lambda: sites.append(commit_site()))


def crash_targets(sites_by_part):
    found, targets = set(), set()
    for number, sites in sites_by_part.items():
        targets.add((number, len(sites)))
        for target, site in enumerate(sites, start=1):
            if site not in found:
                found.add(site)
                targets.add((number, target))
    return sorted(targets)


class CrashTests(unittest.TestCase):
    def crash_at(self, world, export, number, target):
        commits = [0]

        def hook():
            commits[0] += 1
            if commits[0] == target:
                raise Crash

        writes = []
        with mock.patch.object(part_ingest, "COMMIT_HOOK", hook), recording_writes(writes):
            try:
                world.ingest(export, number)
            except Crash:
                world.opened.rollback()
        return commits[0], writes

    def uninterrupted(self):
        world = memoized(PartWorld(self))
        export = world.create(world.scenario)
        sites_by_part = {}
        for number in (1, 2, 3):
            sites_by_part[number] = []
            with recording_sites(sites_by_part[number]):
                world.ingest(export, number)
        return world.state(), sites_by_part

    def resume(self, world, export, number):
        resumed = []
        with recording_writes(resumed):
            for later in range(number, 4):
                world.ingest(export, later)
        return resumed

    def test_a_crash_after_each_kind_of_commit_resumes_to_the_same_result_and_writes_no_file_twice(self):
        expected, sites_by_part = self.uninterrupted()
        targets = crash_targets(sites_by_part)
        self.assertGreaterEqual(len({site for sites in sites_by_part.values() for site in sites}), 8)
        self.assertLess(len(targets), sum(len(sites) for sites in sites_by_part.values()))
        for number, target in targets:
            with self.subTest(part=number, commit=target):
                world = memoized(PartWorld(self))
                export = world.create(world.scenario)
                for earlier in range(1, number):
                    world.ingest(export, earlier)
                reached, writes = self.crash_at(world, export, number, target)
                self.assertEqual(reached, target)
                self.assertNotEqual(world.part(export, number).ingest_state, "ingested")
                resumed = self.resume(world, export, number)
                self.assertEqual(set(writes) & set(resumed), set())
                self.assertEqual(len(writes + resumed), len(set(writes + resumed)))
                self.assertEqual(world.state(), expected)

    def crashing_after(self, point):
        if point == "ingesting":
            return mock.patch.object(part_ingest, "Ingest", side_effect=Crash)
        real = getattr(part_reader, point)

        def then_crash(*args, **kwargs):
            real(*args, **kwargs)
            raise Crash

        return mock.patch.object(part_reader, point, side_effect=then_crash)

    def test_a_crash_after_the_readers_commits_or_the_ingesting_state_resumes_to_the_same_result(self):
        expected, _ = self.uninterrupted()
        for number in (1, 3):
            for point in ("ingesting", "record_listing", "stream_batch"):
                with self.subTest(part=number, after=point):
                    world = memoized(PartWorld(self))
                    export = world.create(world.scenario)
                    for earlier in range(1, number):
                        world.ingest(export, earlier)
                    writes = []
                    with self.crashing_after(point), recording_writes(writes), self.assertRaises(Crash):
                        world.ingest(export, number)
                    world.opened.rollback()
                    self.assertEqual(world.part(export, number).ingest_state, "ingesting")
                    resumed = self.resume(world, export, number)
                    self.assertEqual(set(writes) & set(resumed), set())
                    self.assertEqual(world.state(), expected)

class BoundedScratchTests(unittest.TestCase):
    def test_a_late_part_that_unblocks_many_entries_restreams_them_in_bounded_batches(self):
        world = PartWorld(self)

        def build(builder):
            for number in range(5):
                builder.photo(f"IMG_80{number}.JPG", part=0, sidecar_part=2, gps=(45.0 + number, 12.0))
            builder.photo("IMG_8100.JPG", part=1, form=None)

        export = world.create(build)
        world.ingest_all(export, (1, 2))
        held = [name for name, outcome in world.outcomes().items() if outcome == "waiting_sidecar"]
        self.assertEqual(len(held), 6)
        scratch = world.photos.scratch("jo", f"export-{export.id}")
        high, sweeps = [0], []
        real_stream, real_sweep = part_reader.stream_one, part_reader.sweep_part_scratch

        def stream(*args, **kwargs):
            streamed = real_stream(*args, **kwargs)
            high[0] = max(high[0], len(list(scratch.glob("*"))))
            return streamed

        def sweep(*args, **kwargs):
            sweeps.append(len(list(scratch.glob("*"))))
            return real_sweep(*args, **kwargs)

        with (mock.patch.object(part_reader, "BATCH_FILES", 2), mock.patch.object(part_reader, "stream_one", side_effect=stream),
              mock.patch.object(part_reader, "sweep_part_scratch", side_effect=sweep)):
            world.ingest(export, 3)
        self.assertEqual(sum(1 for outcome in world.outcomes().values() if outcome == "placed"), 5)
        self.assertLessEqual(high[0], 2)
        self.assertGreaterEqual(len(sweeps), 3)
        self.assertEqual(list(scratch.glob("*")), [])

    def test_the_bytes_bound_also_splits_a_late_parts_entries(self):
        world = PartWorld(self)

        def build(builder):
            for number in range(3):
                builder.photo(f"IMG_81{number}.JPG", part=0, sidecar_part=1, gps=(45.0 + number, 12.0))

        export = world.create(build, parts=2)
        world.ingest(export, 1)
        scratch = world.photos.scratch("jo", f"export-{export.id}")
        high = [0]
        real_stream = part_reader.stream_one

        def stream(*args, **kwargs):
            streamed = real_stream(*args, **kwargs)
            high[0] = max(high[0], len(list(scratch.glob("*"))))
            return streamed

        with mock.patch.object(part_reader, "BATCH_BYTES", 1), mock.patch.object(part_reader, "stream_one", side_effect=stream):
            world.ingest(export, 2)
        self.assertEqual((high[0], sum(1 for outcome in world.outcomes().values() if outcome == "placed")), (1, 3))


class RescanCrashTests(unittest.TestCase):
    def ready(self):
        world = memoized(PartWorld(self))
        export = world.create(world.scenario)
        world.ingest(export, 1, at=NOW - 100, tools=world.immich_tools())
        world.ingest(export, 2, at=NOW - 100, tools=world.immich_tools())
        return world, export

    def sites(self):
        world, export = self.ready()
        sites = []
        with recording_sites(sites):
            world.ingest(export, 3, at=NOW + 10, tools=world.immich_tools())
        return sites

    def test_owners_changed_before_a_crash_are_rescanned_when_the_part_resumes(self):
        sites = self.sites()
        for _, target in crash_targets({3: sites}):
            with self.subTest(commit=target):
                world, export = self.ready()
                with crashing_at(target):
                    try:
                        world.ingest(export, 3, at=NOW + 10, tools=world.immich_tools())
                    except Crash:
                        world.opened.rollback()
                before = len(world.scanned())
                world.ingest(export, 3, at=NOW + 20, tools=world.immich_tools())
                self.assertEqual(sorted(set(world.scanned()[before:])), ["lib-jo", "lib-sam"])


class ReversalTests(unittest.TestCase):
    def reversing(self, world, method, wanted):
        real = getattr(part_ingest.Ingest, method)
        done = []

        def reverse_first(ingest, entry, *args, **kwargs):
            if wanted(entry) and not done:
                done.append(entry.name)
                with db.session(world.engine, writing=True) as other:
                    row = dedupe.stored_decision(other, entry.export_id, entry.name) if method == "place_decided" else other.get(
                        DedupeDecision, entry.decision_id)
                    dedupe.reverse(other, row.id, NOW, "owner")
            return real(ingest, entry, *args, **kwargs)

        return mock.patch.object(part_ingest.Ingest, method, reverse_first), done

    def test_a_reversal_that_arrives_before_a_placement_stops_it(self):
        world = PartWorld(self)
        export = world.create(world.scenario)
        patched, done = self.reversing(world, "place_decided", lambda entry: entry.name.endswith("IMG_2001.JPG"))
        with patched:
            world.ingest(export, 1)
        self.assertEqual(len(done), 1)
        self.assertEqual({key.rsplit("/", 1)[-1] for key in world.google_only()}, set())
        self.assertEqual(world.outcomes()["Photos from 2019/IMG_2001.JPG"], "skipped")
        decision = world.opened.execute(select(DedupeDecision).where(DedupeDecision.source_path.endswith("IMG_2001.JPG"))).scalar_one()
        self.assertIsNotNone(decision.reversed_at)

    def test_a_reversal_that_arrives_before_a_late_xmp_fill_stops_it(self):
        world = PartWorld(self)
        export = world.create(world.scenario)
        world.ingest(export, 1)
        world.ingest(export, 2)
        patched, done = self.reversing(world, "fill", lambda entry: entry.name.endswith("IMG_1002.JPG"))
        with patched:
            world.ingest(export, 3)
        self.assertEqual(len(done), 1)
        self.assertFalse(world.xmp_of("sam/originals/2019/IMG_1002.JPG").exists())

    def test_a_reversal_that_arrives_before_a_review_hold_stops_the_hold(self):
        world = PartWorld(self)
        export = world.create(world.scenario)
        world.ingest(export, 1)
        world.ingest(export, 2)
        patched, done = self.reversing(world, "place_decided", lambda entry: entry.name.endswith("IMG_1005.JPG"))
        with patched:
            world.ingest(export, 3)
        self.assertEqual(len(done), 1)
        self.assertEqual([path for path in world.files() if "/review/" in f"/{path}"], [])


class IdentityMapTests(unittest.TestCase):
    def locked_sizes(self, photos, batch):
        world = PartWorld(self)

        def build(builder):
            for number in range(photos):
                builder.photo(f"IMG_9{number:03d}.JPG", part=0, gps=(45.0 + number / 100, 12.0))

        export = world.create(build, parts=1)
        sizes, real_lock = [], part_ingest.Ingest.lock

        def lock(ingest):
            real_lock(ingest)
            sizes.append(len(ingest.opened.identity_map))

        with mock.patch.object(part_reader, "BATCH_FILES", batch), mock.patch.object(part_ingest.Ingest, "lock", lock):
            world.ingest(export, 1)
        self.assertEqual(sum(1 for outcome in world.outcomes().values() if outcome == "placed"), photos)
        return sizes

    def test_what_the_write_lock_expires_does_not_grow_with_the_photos_in_the_part(self):
        few, many = self.locked_sizes(6, 3), self.locked_sizes(24, 3)
        self.assertGreaterEqual(len(many), 24)
        self.assertLessEqual(max(many), max(few))
        self.assertLessEqual(max(many), 3 * 3 + 12)


class FreshAfterLockTests(unittest.TestCase):
    def ingested(self, around):
        world = PartWorld(self)
        export = world.create(world.scenario)
        real_lock = part_ingest.Ingest.lock

        def lock(ingest):
            around(world, ingest, real_lock)

        with mock.patch.object(part_ingest.Ingest, "lock", lock):
            world.ingest(export, 1)
        return world

    def test_every_object_the_session_holds_is_expired_once_the_write_lock_is_taken(self):
        loaded, held = [], []

        def around(world, ingest, real_lock):
            held.append(len(ingest.opened.identity_map))
            real_lock(ingest)
            loaded.append([name for found in list(ingest.opened.identity_map.values()) for name in inspect(found).dict if not name.startswith("_")])

        self.ingested(around)
        self.assertGreater(len(loaded), 5)
        self.assertGreater(max(held), 3)
        self.assertEqual([names for names in loaded if names], [])

    def test_a_row_changed_on_another_connection_after_it_was_read_is_read_again_once_the_lock_is_taken(self):
        seen = []

        def around(world, ingest, real_lock):
            if not seen:
                found = ingest.opened.execute(select(TakeoutEntry).where(TakeoutEntry.part_number == 1, TakeoutEntry.kind == "media")).scalars().first()
                before = found.listed_at
                with db.session(world.engine, writing=True) as other:
                    other.get(TakeoutEntry, found.id).listed_at = 12345.5
                self.assertEqual(found.listed_at, before)
                real_lock(ingest)
                seen.append(found.listed_at)
                return
            real_lock(ingest)

        self.ingested(around)
        self.assertEqual(seen, [12345.5])


class WriteLockTests(unittest.TestCase):
    def test_entries_restreamed_from_earlier_parts_are_measured_before_the_write_lock_is_taken(self):
        world = PartWorld(self)
        export = world.create(world.scenario)
        world.ingest_all(export, (1, 2))
        held, measured = [False], []
        real_lock, real_commit, real_measure = part_ingest.Ingest.lock, part_ingest.Ingest.commit, part_ingest.Ingest.measure

        def lock(ingest):
            real_lock(ingest)
            held[0] = True

        def commit(ingest):
            real_commit(ingest)
            held[0] = False

        def measure(ingest, targets):
            measured.append((held[0], sorted(short(target.entry.name) for target in targets)))
            return real_measure(ingest, targets)

        with (mock.patch.object(part_ingest.Ingest, "lock", lock), mock.patch.object(part_ingest.Ingest, "commit", commit),
              mock.patch.object(part_ingest.Ingest, "measure", measure)):
            world.ingest(export, 3)
        self.assertIn("Photos from 2019/IMG_2002.JPG", [name for _, names in measured for name in names])
        self.assertEqual([names for locked, names in measured if locked], [])
        self.assertEqual(world.outcomes()["Photos from 2019/IMG_2002.JPG"], "placed")

class CopyAheadTests(unittest.TestCase):
    NEW = "Photos from 2019/IMG_2001.JPG"

    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)
        self.stage = self.world.root / "_inbox/jo" / f"export-{self.export.id}" / paths.PLACEMENTS

    def baseline(self):
        twin = PartWorld(self)
        export = twin.create(twin.scenario)
        twin.ingest(export, 1)
        return twin

    def between_copy_and_lock(self, then):
        real, seen = paths.staged_placement, []

        @contextlib.contextmanager
        def staged(photos, person, export, chunks, sha1):
            with real(photos, person, export, chunks, sha1) as ahead:
                if not seen:
                    seen.append(then(sha1))
                yield ahead

        return mock.patch.object(paths, "staged_placement", staged), seen

    def name_of(self, sha1):
        with db.session(self.world.engine) as other:
            entry = other.execute(select(TakeoutEntry).where(TakeoutEntry.export_id == self.export.id, TakeoutEntry.sha1 == sha1)).scalars().first()
            return short(entry.name)

    def reverse(self, sha1):
        name = self.name_of(sha1)
        with db.session(self.world.engine, writing=True) as other:
            row = dedupe.stored_decision(other, self.export.id, f"{PREFIX}{name}")
            dedupe.reverse(other, row.id, NOW, "owner")
        return name

    def basenames(self):
        return {key.rsplit("/", 1)[-1] for key in self.world.google_only()}

    def test_the_copy_is_made_without_the_write_lock_and_moved_into_place_under_it(self):
        held, seen = [False], []
        real_lock, real_commit = part_ingest.Ingest.lock, part_ingest.Ingest.commit
        real_write, real_publish = paths.write_all, paths.StagedPlacement.publish

        def lock(ingest):
            real_lock(ingest)
            held[0] = True

        def commit(ingest):
            real_commit(ingest)
            held[0] = False

        def write(fd, chunk):
            seen.append(("copy", held[0]))
            return real_write(fd, chunk)

        def publish(staged, destination):
            seen.append(("rename", held[0]))
            return real_publish(staged, destination)

        with (mock.patch.object(part_ingest.Ingest, "lock", lock), mock.patch.object(part_ingest.Ingest, "commit", commit),
              mock.patch.object(paths, "write_all", side_effect=write), mock.patch.object(paths.StagedPlacement, "publish", publish)):
            self.world.ingest(self.export, 1)
        self.assertIn(("rename", True), seen)
        self.assertEqual({held for step, held in seen if step == "copy"}, {False})
        self.assertEqual({held for step, held in seen if step == "rename"}, {True})
        self.assertEqual(self.world.outcomes()[self.NEW], "placed")
        self.assertEqual(self.world.state(), self.baseline().state())
        self.assertFalse(self.stage.exists())

    def test_another_connection_writes_while_a_placement_is_copied(self):
        statement = f"UPDATE {Person.__tablename__} SET name = name"
        patched, seen = self.between_copy_and_lock(lambda sha1: write_elsewhere(self, self.world.engine, statement))
        with patched:
            self.world.ingest(self.export, 1)
        self.assertEqual(seen, ["committed"])
        self.assertEqual(self.world.outcomes()[self.NEW], "placed")

    def test_a_reversal_between_the_copy_and_the_lock_places_nothing_and_leaves_no_copy(self):
        patched, seen = self.between_copy_and_lock(self.reverse)
        with patched:
            self.world.ingest(self.export, 1)
        self.assertEqual(len(seen), 1)
        stem = Path(seen[0]).stem
        self.assertEqual([key for key in self.world.google_only() if stem in key], [])
        self.assertEqual(self.world.outcomes()[seen[0]], "skipped")
        self.assertIsNotNone(self.world.opened.execute(select(DedupeDecision.reversed_at).where(
            DedupeDecision.source_path == f"{PREFIX}{seen[0]}")).scalar_one())
        self.assertFalse(self.stage.exists())
        self.assertEqual([key for key in tree(self.world.root) if "/.placements/" in f"/{key}"], [])

    def test_a_copy_of_bytes_that_changed_is_refused_fails_the_item_and_leaves_no_copy(self):
        with mock.patch.object(place, "staged_chunks", side_effect=lambda photos, source: iter([b"other bytes"])):
            self.world.ingest(self.export, 1)
        self.assertEqual(self.world.outcomes()[self.NEW], "failed")
        self.assertNotIn("IMG_2001.JPG", self.basenames())
        self.assertFalse(self.stage.exists())

    def test_a_crash_during_the_copy_leaves_no_copy_and_resumes_to_the_uninterrupted_result(self):
        real = paths.write_all

        def crashing(fd, chunk):
            real(fd, chunk)
            raise Crash

        with mock.patch.object(paths, "write_all", side_effect=crashing), self.assertRaises(Crash):
            self.world.ingest(self.export, 1)
        self.world.opened.rollback()
        self.assertFalse(self.stage.exists())
        self.assertNotIn("IMG_2001.JPG", self.basenames())
        self.world.ingest(self.export, 1)
        self.assertEqual(self.world.state(), self.baseline().state())

    def test_a_crash_after_the_rename_resumes_to_the_uninterrupted_result_without_a_second_copy(self):
        real, published = paths.StagedPlacement.publish, []

        def publish_then_crash(staged, destination):
            published.append(real(staged, destination))
            raise Crash

        with mock.patch.object(paths.StagedPlacement, "publish", publish_then_crash), self.assertRaises(Crash):
            self.world.ingest(self.export, 1)
        self.world.opened.rollback()
        self.assertEqual(len(published), 1)
        self.assertFalse(self.stage.exists())
        resumed = []
        with recording_writes(resumed):
            self.world.ingest(self.export, 1)
        self.assertEqual([path for path in resumed if "IMG_2001" in path], [])
        self.assertEqual(self.world.state(), self.baseline().state())

    def test_a_stray_copy_left_by_a_crash_is_swept_and_nothing_else_in_the_folder_is_touched(self):
        self.stage.mkdir(mode=0o700, parents=True)
        (self.stage / "abcdef0123456789.copy").write_bytes(b"left by a crash")
        (self.stage / "notes.txt").write_bytes(b"not a placement copy")
        self.world.ingest(self.export, 1)
        self.assertEqual(sorted(os.listdir(self.stage)), ["notes.txt"])
        self.assertEqual((self.stage / "notes.txt").read_bytes(), b"not a placement copy")
        self.assertEqual(self.world.outcomes()[self.NEW], "placed")

    def test_a_placement_folder_that_is_a_link_fails_the_item_and_writes_nothing_through_it(self):
        elsewhere = self.world.base / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        self.stage.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(elsewhere, self.stage)
        self.world.ingest(self.export, 1)
        self.assertEqual(self.world.outcomes()[self.NEW], "failed")
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertNotIn("IMG_2001.JPG", self.basenames())

    def test_a_name_taken_by_another_file_is_never_replaced(self):
        placed = [key for key in self.baseline().google_only() if key.endswith("IMG_2001.JPG")]
        self.assertEqual(len(placed), 1)
        taken = self.world.root / placed[0]
        taken.parent.mkdir(parents=True, exist_ok=True)
        taken.write_bytes(b"someone else's file")
        self.world.ingest(self.export, 1)
        self.assertEqual(taken.read_bytes(), b"someone else's file")
        self.assertEqual(self.world.outcomes()[self.NEW], "placed")
        self.assertEqual(len([name for name in self.basenames() if name.startswith("IMG_2001~")]), 1)
        self.assertFalse(self.stage.exists())

    def test_an_identical_file_already_at_the_name_is_adopted_and_the_copy_removed(self):
        twin = self.baseline()
        placed = [key for key in twin.google_only() if key.endswith("IMG_2001.JPG")]
        there = self.world.root / placed[0]
        there.parent.mkdir(parents=True, exist_ok=True)
        there.write_bytes((twin.root / placed[0]).read_bytes())
        self.world.ingest(self.export, 1)
        self.assertEqual(self.world.outcomes()[self.NEW], "placed")
        self.assertEqual([name for name in self.basenames() if name.startswith("IMG_2001")], ["IMG_2001.JPG"])
        self.assertFalse(self.stage.exists())

    def test_a_lock_timeout_after_the_copy_fails_the_part_to_be_retried_not_the_item(self):
        copied, real_lock = [], part_ingest.Ingest.lock
        busy = OperationalError("SELECT pg_advisory_xact_lock(1)", {}, sqlite3.OperationalError("database is locked"))

        def lock(ingest):
            if copied and len(copied) == 1:
                copied.append("timed out")
                raise busy
            real_lock(ingest)

        for number in (2, 3):
            self.world.part(self.export, number).ingest_state = "not_queued"
        self.world.opened.commit()
        patched, _ = self.between_copy_and_lock(lambda sha1: copied.append(sha1))
        with patched, mock.patch.object(part_ingest.Ingest, "lock", lock):
            ran = part_ingest.run_queued(self.world.opened, self.world.settings, NOW, self.world.tools)
        self.assertEqual(ran, [])
        self.assertEqual(copied[1:], ["timed out"])
        self.assertEqual(self.world.part(self.export, 1).ingest_state, "failed")
        self.assertNotEqual(self.world.outcomes()[self.NEW], "failed")
        self.assertNotIn("IMG_2001.JPG", self.basenames())
        self.assertFalse(self.stage.exists())
        self.world.part(self.export, 1).ingest_state = "queued"
        self.world.opened.commit()
        self.world.ingest(self.export, 1)
        self.assertEqual(self.world.state(), self.baseline().state())

    if on_postgres():
        def test_the_lock_check_sees_a_write_held_off_while_the_lock_is_held(self):
            statement, seen = f"UPDATE {Person.__tablename__} SET name = name", []
            real = self.world.tools.write

            def write(path, tags):
                if not seen:
                    seen.append(write_elsewhere(self, self.world.engine, statement))
                return real(path, tags)

            self.world.ingest(self.export, 1, tools=dataclasses.replace(self.world.tools, write=write))
            self.assertEqual(seen, ["locked"])


class QueueingTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)

    def run_queued(self, at=NOW):
        self.world.opened.expire_all()
        return part_ingest.run_queued(self.world.opened, self.world.settings, at, self.world.tools)

    def test_run_queued_ingests_queued_parts_in_order(self):
        export = self.world.create(self.world.scenario)
        self.assertEqual(self.run_queued(), [(export.id, 1), (export.id, 2), (export.id, 3)])
        self.assertEqual(self.run_queued(), [])
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["ingested"] * 3)

    def test_a_part_of_a_later_export_waits_for_every_earlier_export_of_the_account(self):
        first = self.world.create(self.world.scenario, google_id="google-123", created=NOW - 2 * DAY, queue=False)
        second = self.world.create(lambda builder: builder.photo("IMG_9001.JPG", part=0), parts=1, google_id="google-456", created=NOW - DAY)
        for status in ("downloading", "downloaded", "unpacking", "importing", "announced"):
            with self.subTest(status=status):
                self.world.opened.get(Export, first.id).status = status
                self.world.opened.commit()
                self.assertEqual(self.run_queued(), [])
                self.assertEqual(self.world.part(second, 1).ingest_state, "queued")
        for status in ("imported", "failed", "expired"):
            other = PartWorld(self)
            one = other.create(other.scenario, google_id="google-123", created=NOW - 2 * DAY, queue=False, status=status)
            two = other.create(lambda builder: builder.photo("IMG_9001.JPG", part=0), parts=1, google_id="google-456", created=NOW - DAY)
            with self.subTest(status=status):
                self.assertEqual(part_ingest.run_queued(other.opened, other.settings, NOW, other.tools), [(two.id, 1)])
                self.assertEqual(one.status, status)

    def test_an_earlier_export_of_another_account_does_not_hold_a_part_back(self):
        export = self.world.create(lambda builder: builder.photo("IMG_9001.JPG", part=0), parts=1)
        self.assertEqual(self.run_queued(), [(export.id, 1)])

    def test_a_busy_account_leaves_its_parts_queued(self):
        export = self.world.create(self.world.scenario)
        with run.account_lock(self.world.settings, export.account_id):
            self.assertEqual(self.run_queued(), [])
        self.assertEqual(self.world.part(export, 1).ingest_state, "queued")

    def test_a_part_that_raises_is_failed_logged_and_alerted_once(self):
        export = self.world.create(self.world.scenario)
        with mock.patch.object(part_ingest, "ingest_part", side_effect=RuntimeError("IMG_secret_name")):
            with no_leaks(self, "IMG_secret_name"):
                self.assertEqual(self.run_queued(), [])
        failed = self.world.opened.execute(select(Event).where(Event.type == "export_part_ingest_failed")).scalars().all()
        self.assertEqual({(row.subject, row.detail) for row in failed}, {(f"export {export.id}", f"part {n}: RuntimeError") for n in (1, 2, 3)})
        self.assertEqual(len(self.world.opened.execute(select(Alert).where(Alert.kind == "failure")).scalars().all()), 3)
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["failed"] * 3)

    def test_a_part_adopted_mid_download_is_read_from_the_export_folder_and_ingested(self):
        export = self.world.create(self.world.scenario, status="downloading", queue=False)
        folder = self.world.photos.export_tree("jo", f"export-{export.id}")
        folder.parent.mkdir(parents=True, exist_ok=True)
        (self.world.photos.inbox("jo") / "google-123").rename(folder)
        found = self.world.opened.get(Export, export.id)
        found.inbox_dir = None
        self.world.opened.commit()
        self.assertEqual(run.route_pending(self.world.opened, self.world.settings, NOW), [export.id])
        self.assertIsNone(self.world.opened.get(Export, export.id).inbox_dir)
        self.assertEqual(self.run_queued(), [(export.id, 1), (export.id, 2), (export.id, 3)])
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["ingested"] * 3)

    def fail_every_part(self):
        with mock.patch.object(part_ingest, "ingest_part", side_effect=RuntimeError("boom")):
            self.run_queued()

    def request(self, export, at=NOW):
        run.request_import(self.world.opened, export.id, self.world.photos, at)
        self.world.opened.commit()

    def test_an_explicit_import_request_requeues_failed_parts_and_they_ingest(self):
        export = self.world.create(self.world.scenario, status="downloaded")
        self.fail_every_part()
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["failed"] * 3)
        self.assertEqual(self.run_queued(), [])
        self.request(export, NOW + 5)
        self.assertEqual([(self.world.part(export, n).ingest_state, self.world.part(export, n).ingest_queued_at) for n in (1, 2, 3)], [("queued", NOW + 5)] * 3)
        self.assertEqual(self.run_queued(NOW + 6), [(export.id, 1), (export.id, 2), (export.id, 3)])
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["ingested"] * 3)

    def test_an_explicit_import_request_requeues_only_the_failed_parts_and_leaves_a_refused_part_refused(self):
        export = self.world.create(self.world.scenario, status="downloaded")
        self.fail_every_part()
        found = self.world.part(export, 2)
        found.ingest_state, found.ingest_refusal = "refused", "not_a_zip"
        self.world.opened.commit()
        self.request(export, NOW + 5)
        self.assertEqual([(self.world.part(export, n).ingest_state, self.world.part(export, n).ingest_queued_at, self.world.part(export, n).ingest_refusal)
                          for n in (1, 2, 3)], [("queued", NOW + 5, None), ("refused", NOW, "not_a_zip"), ("queued", NOW + 5, None)])

    def refused_part(self, status):
        export = self.world.create(self.world.scenario, status=status)
        zipped = Path(export.inbox_dir) / self.world.part(export, 2).filename
        kept = zipped.read_bytes()
        zipped.write_bytes(b"not a zip")
        self.assertTrue(self.world.ingest(export, 2).refused)
        self.assertEqual((self.world.part(export, 2).ingest_state, self.world.part(export, 2).ingest_refusal), ("refused", "not_a_zip"))
        return export, zipped, kept

    def kept_reasons(self, export):
        self.world.opened.expire_all()
        return [exports.kept_reason(self.world.part(export, n)) for n in (1, 2, 3)]

    def test_a_refused_part_is_not_requeued_by_an_explicit_request_and_its_refusal_stays_recorded(self):
        export, zipped, kept = self.refused_part("downloaded")
        zipped.write_bytes(kept)
        self.assertEqual(self.run_queued(), [(export.id, 1), (export.id, 3)])
        self.assertEqual(self.world.part(export, 2).ingest_state, "refused")
        self.assertEqual(self.kept_reasons(export)[1], "not_a_zip")
        self.request(export, NOW + 5)
        self.assertEqual((self.world.part(export, 2).ingest_state, self.world.part(export, 2).ingest_queued_at, self.world.part(export, 2).ingest_refusal),
                         ("refused", NOW, "not_a_zip"))
        self.assertEqual(self.kept_reasons(export), [None, "not_a_zip", None])
        self.assertEqual(self.run_queued(NOW + 6), [])
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["ingested", "refused", "ingested"])
        refused = self.world.opened.execute(select(Event).where(Event.type == "export_part_refused")).scalars().all()
        self.assertEqual([row.subject for row in refused], [f"export {export.id}"])

    def test_a_refused_part_of_an_export_still_downloading_is_not_requeued_and_nothing_changes(self):
        export, zipped, kept = self.refused_part("downloading")
        zipped.write_bytes(kept)
        with self.assertRaises(run.NotReady):
            run.request_import(self.world.opened, export.id, self.world.photos, NOW + 5)
        self.world.opened.rollback()
        self.world.opened.expire_all()
        found = self.world.opened.get(Export, export.id)
        self.assertEqual((found.status, found.stage, run.latest_run(self.world.opened, export.id)), ("downloading", None, None))
        self.assertEqual([(self.world.part(export, n).ingest_state, self.world.part(export, n).ingest_refusal) for n in (1, 2, 3)],
                         [("queued", None), ("refused", "not_a_zip"), ("queued", None)])
        self.assertEqual(self.run_queued(NOW + 6), [(export.id, 1), (export.id, 3)])

    def test_a_refused_part_keeps_its_refusal_and_its_file_after_an_explicit_request(self):
        export, zipped, _ = self.refused_part("downloaded")
        self.request(export, NOW + 5)
        self.assertEqual((self.world.part(export, 2).ingest_refusal, self.kept_reasons(export)[1]), ("not_a_zip", "not_a_zip"))
        self.run_queued(NOW + 6)
        self.assertEqual((self.world.part(export, 2).ingest_state, self.world.part(export, 2).ingest_refusal), ("refused", "not_a_zip"))
        self.assertEqual(self.kept_reasons(export)[1], "not_a_zip")
        self.assertEqual(zipped.read_bytes(), b"not a zip")

    def test_an_export_still_downloading_with_nothing_stopped_is_not_ready_as_before(self):
        export = self.world.create(self.world.scenario, status="downloading")
        with self.assertRaises(run.NotReady):
            run.request_import(self.world.opened, export.id, self.world.photos, NOW)
        self.world.opened.rollback()
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["queued"] * 3)

    def test_a_later_export_is_not_held_back_once_the_failed_part_is_retried(self):
        from darkroom.domain.ingest import finish_export

        first = self.world.create(self.world.scenario, google_id="google-123", created=NOW - 2 * DAY, status="downloaded")
        second = self.world.create(lambda builder: builder.photo("IMG_9001.JPG", part=0), parts=1, google_id="google-456", created=NOW - DAY)
        with mock.patch.object(part_ingest, "ingest_part", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_queued(), [])
        self.assertEqual(self.world.part(second, 1).ingest_state, "queued")
        self.request(first)
        self.assertEqual(self.run_queued(), [(first.id, 1), (first.id, 2), (first.id, 3)])
        self.assertEqual(finish_export.finish_ready(self.world.opened, self.world.settings, NOW, self.world.tools), [first.id])
        self.assertEqual(self.run_queued(), [(second.id, 1)])

    def test_the_import_tick_runs_queued_parts(self):
        from darkroom.server import jobs

        export = self.world.create(self.world.scenario)
        scheduler = jobs.build(self.world.settings, self.world.engine, NOW)
        scheduler.run_one("imports", NOW)
        self.assertEqual(self.world.part(export, 1).ingest_state, "ingested")

    def test_an_import_tick_whose_zip_freeing_raises_still_ingests_queued_parts(self):
        from darkroom.domain.ingest import part_free
        from darkroom.server import jobs

        export = self.world.create(self.world.scenario)
        scheduler = jobs.build(self.world.settings, self.world.engine, NOW)
        with (mock.patch.object(part_free, "free_ready", side_effect=RuntimeError("IMG_secret_freeing")),
              mock.patch.object(jobs.monitoring, "log", wraps=jobs.monitoring.log) as logged,
              no_leaks(self, "IMG_secret_freeing", database=self.world.engine)):
            scheduler.run_one("imports", NOW)
        self.assertEqual([self.world.part(export, n).ingest_state for n in (1, 2, 3)], ["ingested"] * 3)
        self.assertIn(mock.call("zip freeing skipped this tick", error="RuntimeError"), logged.call_args_list)


class RescanTests(unittest.TestCase):
    def setUp(self):
        self.world = PartWorld(self)
        self.export = self.world.create(self.world.scenario)
        self.tools = self.world.immich_tools()

    def test_each_part_that_changed_something_rescans_those_libraries(self):
        self.world.ingest(self.export, 1, tools=self.tools)
        self.assertEqual(sorted(self.world.scanned()), ["lib-jo"])
        self.world.ingest(self.export, 2, tools=self.tools)
        self.assertEqual(sorted(self.world.scanned()), ["lib-jo", "lib-sam"])
        self.world.ingest(self.export, 3, tools=self.tools)
        self.assertEqual(sorted(self.world.scanned()), ["lib-jo", "lib-jo", "lib-sam", "lib-sam"])

    def test_a_part_that_changed_nothing_rescans_nothing(self):
        other = PartWorld(self)
        export = other.create(lambda builder: builder.photo("IMG_9002.JPG", form=None, part=0), parts=1)
        other.ingest(export, 1, tools=other.immich_tools())
        self.assertEqual(other.scanned(), [])


class PrivacyTests(unittest.TestCase):
    def test_events_logs_and_alerts_carry_counts_and_ids_only(self):
        world = PartWorld(self)
        names = ("beach-canary-name-5521.JPG", "late-canary-name-5522.JPG", "tier1-canary-name-5523.JPG")
        text = "sidecar-canary-words-5524"

        def build(builder):
            builder.photo(names[0], part=0, gps=(45.4, 12.3), description=text)
            builder.photo(names[1], part=0, sidecar_part=1, description=text)
            exact = builder.image_bytes(".JPG")
            world.original("jo", names[2], exact)
            builder.photo(names[2], data=exact, part=1, description=text)

        export = world.create(build, parts=2)
        with no_leaks(self, *names, text):
            world.ingest_all(export, (1, 2))
        for row in world.opened.execute(select(Event)).scalars():
            self.assertFalse(any(canary in f"{row.type} {row.subject} {row.detail}" for canary in (*names, text)), row.type)
        for row in world.opened.execute(select(Alert)).scalars():
            self.assertFalse(any(canary in f"{row.subject} {row.message}" for canary in (*names, text)))
        done = world.opened.execute(select(Event).where(Event.type == "export_part_ingested")).scalars().all()
        self.assertEqual([row.detail.startswith("part ") for row in done], [True, True])


class FailureReasonTests(unittest.TestCase):
    CANARY_PATH = "/photos/jo/Takeout/Google Photos/Canary Trip 4417/IMG_canary_4417.JPG"

    def setUp(self):
        self.world = PartWorld(self)

    def run_queued(self, at=NOW):
        self.world.opened.expire_all()
        return part_ingest.run_queued(self.world.opened, self.world.settings, at, self.world.tools)

    def fail_with(self, error):
        with mock.patch.object(part_ingest, "ingest_part", side_effect=error):
            self.run_queued()

    def view(self, export):
        self.world.opened.expire_all()
        return exports.as_dict(self.world.opened, self.world.opened.get(Export, export.id), NOW)

    def reasons(self, export):
        self.world.opened.expire_all()
        return [(part.ingest_state, part.ingest_failure, part.ingest_failure_type) for part in exports.parts_of(self.world.opened, export.id)]

    def test_each_error_gets_a_fixed_code_from_its_class(self):
        cases = [(FileNotFoundError(self.CANARY_PATH), "files"), (paths.ChangedWhileCopied(self.CANARY_PATH), "files"),
                 (OperationalError(self.CANARY_PATH, {}, Exception()), "database"), (exiftool.Unreadable(self.CANARY_PATH), "metadata"),
                 (exiftool.Missing(), "metadata"), (exiftool.WriteFailed(self.CANARY_PATH), "metadata"), (place.PlaceFailed(self.CANARY_PATH), "placing"),
                 (MemoryError(), "memory"), (ValueError(self.CANARY_PATH), "unexpected"), (RuntimeError(), "unexpected")]
        for error, code in cases:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(part_ingest.failure_code(error), code)
                self.assertIn(code, INGEST_FAILURES)
                self.assertEqual(part_ingest.failure_type(error), type(error).__name__)

    def test_an_error_class_whose_name_is_not_a_plain_identifier_is_recorded_as_exception(self):
        for name in ("IMG_canary 4417.JPG", "/photos/jo/canary", "Ünïcode", "E" * 65, ""):
            with self.subTest(name=name):
                self.assertEqual(part_ingest.failure_type(type(name, (Exception,), {})()), "Exception")
        self.assertEqual(part_ingest.failure_type(type("E" * 64, (Exception,), {})()), "E" * 64)

    def test_a_failed_part_stores_and_shows_only_the_code_and_class_name(self):
        export = self.world.create(self.world.scenario)
        with no_leaks(self, self.CANARY_PATH, "IMG_canary_4417", "Canary Trip 4417", database=self.world.engine):
            self.fail_with(FileNotFoundError(2, "No such file", self.CANARY_PATH))
        self.assertEqual(self.reasons(export), [("failed", "files", "FileNotFoundError")] * 3)
        shown = self.view(export)
        self.assertEqual([part["import_failure"] for part in shown["parts"]], [{"code": "files", "error": "FileNotFoundError"}] * 3)
        self.assertTrue(shown["import_retry_allowed"])
        self.assertNotIn("canary", json.dumps(shown).lower())

    def test_a_requeued_part_loses_its_reason_and_an_ingested_one_has_none(self):
        export = self.world.create(self.world.scenario, status="downloaded")
        self.fail_with(OSError("disk"))
        run.request_import(self.world.opened, export.id, self.world.photos, NOW + 5)
        self.world.opened.commit()
        self.assertEqual(self.reasons(export), [("queued", None, None)] * 3)
        shown = self.view(export)
        self.assertEqual([part["import_failure"] for part in shown["parts"]], [None] * 3)
        self.assertFalse(shown["import_retry_allowed"])
        self.assertEqual(self.run_queued(NOW + 6), [(export.id, 1), (export.id, 2), (export.id, 3)])
        self.assertEqual(self.reasons(export), [("ingested", None, None)] * 3)

    def test_a_reason_left_on_a_part_that_is_not_failed_is_cleared_when_it_ingests_and_never_shown(self):
        export = self.world.create(self.world.scenario)
        part = self.world.part(export, 1)
        part.ingest_failure, part.ingest_failure_type = "files", "OSError"
        self.world.opened.commit()
        self.assertIsNone(self.view(export)["parts"][0]["import_failure"])
        self.world.ingest(export, 1)
        self.assertEqual(self.reasons(export)[0], ("ingested", None, None))

    def test_a_part_failed_before_reasons_were_stored_shows_none(self):
        export = self.world.create(self.world.scenario)
        self.fail_with(OSError("disk"))
        for number in (1, 2, 3):
            self.world.part(export, number).ingest_failure, self.world.part(export, number).ingest_failure_type = None, None
        self.world.opened.commit()
        shown = self.view(export)
        self.assertEqual([part["import_failure"] for part in shown["parts"]], [None] * 3)
        self.assertTrue(shown["import_retry_allowed"])

    def test_retry_import_is_offered_only_when_a_part_failed_or_a_downloaded_export_failed_to_import(self):
        export = self.world.create(self.world.scenario)
        self.assertFalse(self.view(export)["import_retry_allowed"])
        part = self.world.part(export, 2)
        part.ingest_state = "refused"
        self.world.opened.commit()
        self.assertFalse(self.view(export)["import_retry_allowed"])
        part.ingest_state = "failed"
        self.world.opened.commit()
        for status, allowed in (("downloading", True), ("downloaded", True), ("unpacking", True), ("importing", True), ("imported", False), ("expired", False),
                                ("announced", False)):
            with self.subTest(status=status):
                self.world.opened.get(Export, export.id).status = status
                self.world.opened.commit()
                self.assertEqual(self.view(export)["import_retry_allowed"], allowed)
        found = self.world.opened.get(Export, export.id)
        found.status = "failed"
        self.world.opened.commit()
        self.assertTrue(self.view(export)["import_retry_allowed"])
        found.inbox_dir = None
        self.world.opened.commit()
        self.assertFalse(self.view(export)["import_retry_allowed"])


SMALL_SIZES = ((806, 604), (604, 806), (800, 600), (410, 308), (320, 240), (200, 134))


class ParallelFingerprintTests(unittest.TestCase):
    def photos(self, world):
        def build(builder):
            world.scenario(builder)
            for seed in range(6):
                picture = io.BytesIO()
                fixtures.photo(seed, SMALL_SIZES[seed % len(SMALL_SIZES)]).save(picture, format="JPEG", quality=80)
                builder.photo(f"PXL_{seed}.JPG", data=picture.getvalue(), gps=(44.0 + seed, 11.0), part=seed % 3)
        return build

    def ingested_with(self, workers):
        world = memoized(PartWorld(self))
        export = world.create(self.photos(world))
        with mock.patch.object(part_ingest, "fingerprint_workers", return_value=workers):
            world.ingest_all(export)
        world.opened.expire_all()
        entries = [(row.part_number, row.name, row.outcome, row.sha1, row.phash, row.captured_utc, row.captured_local, row.width, row.height,
                    row.duration_ms, row.make, row.model, row.is_video, row.is_edited, row.done_at)
                   for row in world.opened.execute(select(TakeoutEntry).order_by(TakeoutEntry.id)).scalars()]
        items = [(row.id, row.person_id, row.source, row.path, row.sha1, row.bytes, row.phash, row.dhash, row.captured_utc, row.captured_local,
                  row.offset_minutes, row.time_source, row.width, row.height, row.lat, row.lon, row.gps_source)
                 for row in world.opened.execute(select(MediaItem).order_by(MediaItem.id)).scalars()]
        decisions = [(row.id, row.source_path, row.person_id, row.tier, row.reason, row.decided_by, row.matched_item_id, row.takeout_item_id)
                     for row in world.opened.execute(select(DedupeDecision).order_by(DedupeDecision.id)).scalars()]
        return world.state(), entries, items, decisions

    def test_the_full_pool_gives_the_one_thread_ledger_items_decisions_and_files_in_the_same_order(self):
        serial, parallel = self.ingested_with(1), self.ingested_with(part_ingest.FINGERPRINT_WORKERS)
        self.assertEqual(parallel, serial)
        self.assertEqual(sum(1 for entry in serial[1] if entry[1].endswith(".JPG") and "PXL_" in entry[1] and entry[4] is not None), 6)

    def test_the_workers_are_capped_at_twelve_and_at_the_machines_cores(self):
        for cores, workers in ((1, 1), (2, 2), (4, 4), (12, 12), (16, 12), (None, 1)):
            with self.subTest(cores=cores), mock.patch.object(part_ingest.os, "cpu_count", return_value=cores):
                self.assertEqual(part_ingest.fingerprint_workers(), workers)

    def test_at_most_twelve_files_are_decoded_at_once(self):
        world = memoized(PartWorld(self))
        export = world.create(self.photos(world))
        busy, high = [0], [0]
        real = media.perceptual_hashes
        guard = threading.Lock()

        def counted(*args, **kwargs):
            with guard:
                busy[0] += 1
                high[0] = max(high[0], busy[0])
            try:
                return real(*args, **kwargs)
            finally:
                with guard:
                    busy[0] -= 1

        with mock.patch.object(part_ingest.os, "cpu_count", return_value=16), mock.patch.object(media, "perceptual_hashes", side_effect=counted):
            world.ingest_all(export)
        self.assertGreaterEqual(high[0], 1)
        self.assertLessEqual(high[0], part_ingest.FINGERPRINT_WORKERS)

    def test_a_file_that_fails_while_fingerprinted_fails_alone_as_on_one_thread(self):
        real = media.perceptual_hashes

        def broken(path, named=None, *args, **kwargs):
            if named is not None and named.name == "IMG_2001.JPG":
                raise RuntimeError("IMG_2001.JPG-is-private")
            return real(path, named, *args, **kwargs)

        seen = []
        for workers in (1, part_ingest.FINGERPRINT_WORKERS):
            world = memoized(PartWorld(self))
            export = world.create(world.scenario)
            with (mock.patch.object(part_ingest, "fingerprint_workers", return_value=workers), mock.patch.object(media, "perceptual_hashes", side_effect=broken),
                  no_leaks(self, "IMG_2001.JPG-is-private", database=world.engine)):
                report = world.ingest(export, 1)
            failed = [(row.subject, row.detail) for row in world.opened.execute(select(Event).where(Event.type == "import_item_failed")).scalars()]
            part = world.part(export, 1)
            seen.append((report.ingested, world.outcomes(), failed, part.ingest_state, part.failed_items, part.entries_done))
        self.assertEqual(seen[1], seen[0])
        ingested, outcomes, failed, state, failed_items, _ = seen[0]
        self.assertEqual((ingested, state, failed_items), (True, "ingested", 1))
        self.assertEqual(outcomes["Photos from 2019/IMG_2001.JPG"], "failed")
        self.assertEqual((outcomes["Photos from 2019/IMG_1001.JPG"], outcomes["Photos from 2019/IMG_1002.JPG"]), ("skipped", "skipped"))
        self.assertEqual(failed, [("export 1", "metadata: RuntimeError")])


class ExactProgressTests(unittest.TestCase):
    ITEMS, BATCH = 12, 5

    def test_the_count_shown_is_every_finished_item_after_each_one_and_never_more(self):
        world = memoized(PartWorld(self))

        def build(builder):
            for number in range(self.ITEMS):
                data = builder.image_bytes(".JPG")
                world.original("jo", f"IMG_{5000 + number}.JPG", data)
                builder.photo(f"IMG_{5000 + number}.JPG", data=data, form=None, part=0)

        export = world.create(build, parts=1)
        seen = []

        def hook():
            part = world.part(export, 1)
            finished = world.opened.execute(select(func.count()).where(TakeoutEntry.export_id == export.id, TakeoutEntry.part_number == 1,
                                                                       TakeoutEntry.outcome != "listed")).scalar_one()
            seen.append((part.entries_done, finished))

        with mock.patch.object(part_ingest, "COMMIT_HOOK", hook), mock.patch.object(part_reader, "BATCH_FILES", self.BATCH):
            world.ingest(export, 1)
        self.assertEqual([shown for shown, finished in seen if shown != finished], [])
        self.assertEqual(sorted({shown for shown, _ in seen} - {0}), list(range(1, self.ITEMS + 1)))
        part = world.part(export, 1)
        self.assertEqual((part.ingest_state, part.entries, part.entries_done), ("ingested", self.ITEMS, self.ITEMS))
        self.assertEqual(set(world.outcomes().values()), {"skipped"})


@contextlib.contextmanager
def per_call_costs(world, owner, name, found):
    real = getattr(owner, name)
    loads, statements, active = [0], [0], [False]

    def loaded(*args):
        if active[0]:
            loads[0] += 1

    def executed(*args):
        if active[0]:
            statements[0] += 1

    def measured(*args, **kwargs):
        loads[0] = statements[0] = 0
        active[0] = True
        try:
            return real(*args, **kwargs)
        finally:
            active[0] = False
            found.append((statements[0], loads[0]))

    hooks = [(model, kind, loaded) for model in (TakeoutEntry, TakeoutSidecar) for kind in ("load", "refresh")]
    hooks.append((world.engine, "before_cursor_execute", executed))
    for target, kind, hook in hooks:
        event.listen(target, kind, hook)
    try:
        with mock.patch.object(owner, name, measured):
            yield
    finally:
        for target, kind, hook in hooks:
            event.remove(target, kind, hook)


class BatchCostTests(unittest.TestCase):
    BATCH, LATE = 2, 6

    def batch_costs(self, earlier):
        world = memoized(PartWorld(self))

        def build(builder):
            for number in range(earlier):
                builder.photo(f"IMG_7{number:03d}.JPG", part=0, gps=(45.0 + number / 100, 12.0))
            for number in range(self.LATE):
                builder.photo(f"IMG_8{number:03d}.JPG", year=2020, part=1, gps=(46.0 + number / 100, 12.0))

        export = world.create(build, parts=2)
        world.ingest(export, 1)
        found = []
        with mock.patch.object(part_reader, "BATCH_FILES", self.BATCH), per_call_costs(world, part_ingest.Ingest, "process", found):
            world.ingest(export, 2)
        self.assertEqual(sum(1 for outcome in world.outcomes().values() if outcome == "placed"), earlier + self.LATE)
        return found

    def test_the_statements_and_rows_each_batch_reads_do_not_grow_with_the_export(self):
        small, large = self.batch_costs(3), self.batch_costs(30)
        self.assertEqual(len(small), self.LATE // self.BATCH + 1)
        self.assertEqual([statements for statements, _ in large], [statements for statements, _ in small])
        self.assertEqual([loads for _, loads in large], [loads for _, loads in small])
        self.assertLessEqual(max(loads for _, loads in large), 8 * self.BATCH)


class SamePairingTests(unittest.TestCase):
    def build(self, world):
        def build(builder):
            world.scenario(builder)
            data = builder.image_bytes(".JPG")
            builder.add("IMG_5101.JPG", data, "Photos from 2019", 0, "json", 2, (45.4, 12.3), "")
            builder.add("IMG_5101.JPG", data, "Holiday", 1, "json", None, (45.4, 12.3), "")
            builder.add("IMG_5101.JPG", data, "Trip", 2, "json", 0, (45.4, 12.3), "")
            again = builder.image_bytes(".JPG")
            builder.add("IMG_5102.JPG", again, "Holiday", 2, "json", 1, (45.5, 12.3), "")
            builder.add("IMG_5102.JPG", again, "Photos from 2019", 0, "json", 2, (45.5, 12.3), "")
            builder.add("IMG_5103.JPG", builder.image_bytes(".JPG"), TRASH, 1, "json", 0, (45.4, 12.3), "")
            builder.live_photo("IMG_6101", part=2, video_sidecar=False)
            builder.photo("IMG_5104.JPG", part=1, sidecar_part=0)

        return world.create(build)

    def whole_pairing(self, world, export, number, index, real):
        with db.session(world.engine) as other:
            entries = list(other.execute(select(TakeoutEntry).where(TakeoutEntry.export_id == export.id)).scalars())
            sidecars = list(other.execute(select(TakeoutSidecar).where(TakeoutSidecar.export_id == export.id)).scalars())
            with mock.patch.object(part_pairing, "pair_chosen", real):
                result = part_pairing.pair_part(entries, sidecars, number, index)
            fields = {row.id: (row.outcome, row.copy_of_id, row.sidecar_entry_id, row.metadata_pending) for row in entries if row.kind == "media"}
            found = ([row.id for row in result.ready], [row.id for row in result.metadata_due], fields)
            other.rollback()
        return found

    def paired(self, order):
        world = memoized(PartWorld(self))
        export = self.build(world)
        seen = []
        real = part_pairing.pair_chosen

        def pairing(entries, chosen, texts, number, index):
            expected = self.whole_pairing(world, export, number, index, real)
            result = real(entries, chosen, texts, number, index)
            world.opened.flush()
            rows = world.opened.execute(select(TakeoutEntry.id, TakeoutEntry.outcome, TakeoutEntry.copy_of_id, TakeoutEntry.sidecar_entry_id,
                                               TakeoutEntry.metadata_pending).where(TakeoutEntry.export_id == export.id, TakeoutEntry.kind == "media"))
            fields = {row_id: tuple(values) for row_id, *values in rows}
            seen.append(([row.id for row in result.ready], [row.id for row in result.metadata_due], fields) == expected)
            return result

        with mock.patch.object(part_reader, "BATCH_FILES", 2), mock.patch.object(part_pairing, "pair_chosen", pairing):
            for number in order:
                world.ingest(export, number)
        return seen, world.ledger()

    def test_each_batch_pairs_exactly_as_pairing_the_whole_export_would(self):
        for order in ((1, 2, 3), (3, 1, 2), (2, 3, 1)):
            with self.subTest(order=order):
                seen, ledger = self.paired(order)
                self.assertGreaterEqual(len(seen), 9)
                self.assertEqual(set(seen), {True})
                copies = {(part, name) for part, name, kind, *_, copy_of, _, _, _, _ in ledger if kind == "media" and copy_of is not None}
                self.assertEqual(len(copies), 3)


class ProgressCountTests(unittest.TestCase):
    ITEMS, BATCH, BATCHES = 12, 5, 3

    def world_of(self):
        world = memoized(PartWorld(self))

        def build(builder):
            for number in range(self.ITEMS):
                data = builder.image_bytes(".JPG")
                world.original("jo", f"IMG_{5200 + number}.JPG", data)
                builder.photo(f"IMG_{5200 + number}.JPG", data=data, form=None, part=0)

        return world, world.create(build, parts=1)

    def exact(self, world, export, seen):
        def hook():
            part = world.part(export, 1)
            outcomes = Counter(world.opened.execute(select(TakeoutEntry.outcome).where(TakeoutEntry.export_id == export.id,
                                                                                         TakeoutEntry.part_number == 1)).scalars())
            seen.append(((part.entries_done, part.held, part.failed_items),
                         (sum(count for outcome, count in outcomes.items() if outcome != "listed"),
                          outcomes["waiting_sidecar"] + outcomes["waiting_export"], outcomes["failed"])))

        return mock.patch.object(part_ingest, "COMMIT_HOOK", hook)

    def test_the_part_is_counted_once_per_batch_not_after_every_item(self):
        world, export = self.world_of()
        counts = []

        def executed(connection, cursor, statement, *args):
            if "GROUP BY takeout_entries.outcome" in statement:
                counts.append(statement)

        event.listen(world.engine, "before_cursor_execute", executed)
        try:
            with mock.patch.object(part_reader, "BATCH_FILES", self.BATCH):
                world.ingest(export, 1)
        finally:
            event.remove(world.engine, "before_cursor_execute", executed)
        self.assertEqual(set(world.outcomes().values()), {"skipped"})
        self.assertEqual(len(counts), self.BATCHES + 1)

    def test_the_counts_shown_stay_exact_through_a_crash_and_the_resume(self):
        world, export = self.world_of()
        seen, commits = [], [0]

        def crash():
            commits[0] += 1
            if commits[0] == 7:
                raise Crash

        with mock.patch.object(part_reader, "BATCH_FILES", self.BATCH):
            with mock.patch.object(part_ingest, "COMMIT_HOOK", crash), self.assertRaises(Crash):
                world.ingest(export, 1)
            world.opened.rollback()
            part = world.part(export, 1)
            self.assertEqual(part.ingest_state, "ingesting")
            self.assertGreater(part.entries_done, 0)
            with self.exact(world, export, seen):
                world.ingest(export, 1)
        self.assertGreater(len(seen), self.ITEMS // 2)
        self.assertEqual([shown for shown, found in seen if shown != found], [])
        part = world.part(export, 1)
        self.assertEqual((part.ingest_state, part.entries_done, part.held, part.failed_items), ("ingested", self.ITEMS, 0, 0))

    def test_the_counts_shown_stay_exact_when_items_fail_and_others_wait(self):
        world = memoized(PartWorld(self))

        def build(builder):
            for number in range(4):
                builder.photo(f"IMG_53{number:02d}.JPG", part=0, gps=(45.0 + number, 12.0))
            for number in range(3):
                builder.photo(f"IMG_54{number:02d}.JPG", part=0, sidecar_part=1, gps=(45.0 + number, 12.0))

        export = world.create(build, parts=2)
        seen = []
        real_place = place.place

        def place_or_fail(opened, photos, export_row, entries, *args, **kwargs):
            if any(entry.named is not None and entry.named.name == "IMG_5301.JPG" for entry in entries):
                raise place.PlaceFailed("made up")
            return real_place(opened, photos, export_row, entries, *args, **kwargs)

        with mock.patch.object(part_reader, "BATCH_FILES", 2), mock.patch.object(place, "place", place_or_fail), self.exact(world, export, seen):
            world.ingest(export, 1)
        self.assertEqual([shown for shown, found in seen if shown != found], [])
        part = world.part(export, 1)
        self.assertEqual((part.entries_done, part.held, part.failed_items), (part.entries, 3, 1))


if __name__ == "__main__":
    unittest.main()
