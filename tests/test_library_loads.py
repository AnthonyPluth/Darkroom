import random
import tempfile
import unittest
from collections import Counter, defaultdict
from pathlib import Path
from unittest import mock

from sqlalchemy import event, select, update

from darkroom.domain import backfill, backfill_live, index, media
from darkroom.domain.ingest import pairing
from darkroom.storage import db
from darkroom.storage.models import DedupeDecision, Export, ExportPart, GoogleAccount, MediaItem, Person, TakeoutEntry
from darkroom.storage.paths import Photos
from tests.fixtures import media as fixtures
from tests.shared import add_person, own_database
from tests.test_backfill import NOW, BackfillWorld, live_only
from tests.test_backfill_held_halves import held, hold

GOOGLE = "Takeout/Google Photos"
FOLDERS = (f"{GOOGLE}/Photos from 2019", f"{GOOGLE}/Album", f"{GOOGLE}/Trash", f"{GOOGLE}/Bin", f"{GOOGLE}/Album/Trash")
STEMS = ("IMG_1", "img_1", "IMG_2", "PXL_3", "PXL_3.MP", "pxl_3.mp", "IMG_4(1)", *(f"IMG_{number}" for number in range(5, 12)))
SUFFIXES = (".JPG", ".jpg", ".HEIC", ".dng", ".MOV", ".mov", ".mp4", ".MP", ".mp", ".txt", "")
TIMES = (None, 1_500_000_000.0, 1_500_000_000.95, 1_500_000_001.05, 1_500_000_002.0, 1_500_000_009.5)
MOST_NAMES = 80


def some_names(rng):
    return sorted({f"{rng.choice(FOLDERS)}/{rng.choice(STEMS)}{rng.choice(SUFFIXES)}" for _ in range(rng.randint(1, MOST_NAMES))})


def groups_from_every_path(names):
    by_path = {path: pairing.TakeoutItem(path, "", (path,), None) for path in sorted({Path(name) for name in names})}
    stills = pairing.stills_by_stem(by_path)
    found = {path: list(pairing.live_candidates(item, stills)) for path, item in by_path.items() if path.suffix.lower() in media.VIDEO_SUFFIXES}
    return {video: matched for video, matched in found.items() if matched}


def recorded_from_every_path(opened, person_id, candidates, sources):
    eligible = select(DedupeDecision.export_id).where(DedupeDecision.takeout_item_id.in_(candidates), DedupeDecision.person_id == person_id)
    finished = sorted(opened.scalars(select(Export.id).where(Export.id.in_(eligible), Export.status == "imported")))
    proposals, holds, causes = defaultdict(set), {}, {}

    def hold_all(items, reason, cause):
        for item in items:
            holds[item], causes[item] = reason, cause

    for export in finished:
        rows = opened.scalars(select(DedupeDecision).where(DedupeDecision.export_id == export).execution_options(populate_existing=True))
        entries = {Path(row.source_path): row for row in rows if row.source_path is not None}
        names = {Path(name) for name in opened.scalars(select(TakeoutEntry.name).where(TakeoutEntry.export_id == export, TakeoutEntry.kind == "media"))}
        by_path = {path: pairing.TakeoutItem(path, "", (path,), None) for path in sorted(entries.keys() | names) if pairing.special_of(path.parent) != "trash"}
        roles = {path: row.takeout_item_id for path, row in entries.items()
                 if row.reversed_at is None and row.person_id == person_id and path in by_path and row.takeout_item_id in sources}
        stills_of = pairing.stills_by_stem(by_path)
        claims = defaultdict(list)
        for path, video in by_path.items():
            if path.suffix.lower() in media.VIDEO_SUFFIXES:
                stills = pairing.live_candidates(video, stills_of)
                if len(stills) > 1:
                    hold_all([roles[one] for one in (*stills, path) if one in roles], "live_ambiguous", backfill_live.SEVERAL_STILLS)
                for still in stills:
                    claims[still].append(path)
        for still, videos in claims.items():
            ids = [roles[path] for path in (still, *videos) if path in roles]
            if len(videos) != 1:
                hold_all(ids, "live_ambiguous", backfill_live.SEVERAL_VIDEOS)
            elif len(ids) == 2 and ids[0] != ids[1]:
                for item in ids:
                    proposals[item].add(backfill_live.Pair(*ids, export))
            elif len(ids) < 2 and still in entries and videos[0] in entries:
                hold_all([item for item in ids if item not in holds], "live_partial", backfill_live.OTHER_HALF_NOT_A_SOURCE)
    hold_all([item for item, pairs in proposals.items() if len({pair.items for pair in pairs}) != 1], "live_ambiguous", backfill_live.CONFLICTING_PAIRS)
    first = {item: min(pairs, key=lambda pair: pair.export) for item, pairs in proposals.items()}
    return backfill_live.Groups({item: pair for item, pair in first.items() if all(holds.get(half) != "live_ambiguous" for half in pair.items)}, holds, causes)


def live_photo_among_others(builder):
    live_only(builder)
    for number in range(5010, 5016):
        builder.photo(f"IMG_{number}.JPG", gps=(45.4, 12.3), part=0)


def queries_during(test, engine, work):
    seen = []

    def note(_connection, _cursor, statement, *_rest):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    try:
        found = work()
    finally:
        event.remove(engine, "before_cursor_execute", note)
    test.assertTrue(seen)
    return found, seen


def photos_loaded_during(work):
    seen = set()

    def note(item, _context):
        seen.add(item.path)

    event.listen(MediaItem, "load", note)
    try:
        found = work()
    finally:
        event.remove(MediaItem, "load", note)
    return found, seen


class Library:
    def __init__(self, test, opened, seed=11):
        self.opened, self.rng, self.made = opened, random.Random(seed), 0
        self.jo, self.sam = (add_person(opened, slug) for slug in ("jo", "sam"))
        account = GoogleAccount(email="jo@example.com", default_person_id=self.jo, created=NOW)
        opened.add(account)
        opened.flush()
        self.account = account.id
        test.addCleanup(opened.rollback)

    def person(self):
        return self.opened.get(Person, self.jo)

    def item(self, export, **changed):
        self.made += 1
        folder, name = f"jo/google-only/2019/{self.rng.randint(1, 3):02d}", f"{self.rng.choice(STEMS)}-{self.made}{self.rng.choice(SUFFIXES)}"
        if self.rng.random() < 0.5:
            folder, name = f"jo/google-only/{self.made // 6}", f"{self.rng.choice(STEMS)}{self.rng.choice(SUFFIXES)}"
        fields = {"person_id": self.jo, "source": "takeout", "path": f"{folder}/{name}", "sha1": f"{self.made:040d}", "bytes": 1, "indexed_at": NOW,
                  "export_id": export, "captured_utc": self.rng.choice(TIMES), "sidecar_json": "{}", "sidecar_from_still": self.rng.random() < 0.05}
        if self.opened.scalar(select(MediaItem.id).where(MediaItem.path == fields["path"])) is not None:
            fields["path"] = f"{folder}/{self.made}-{name}"
        made = MediaItem(**fields | changed)
        self.opened.add(made)
        self.opened.flush()
        return made

    def export(self, status="imported"):
        made = Export(account_id=self.account, kind="manual", status=status)
        self.opened.add(made)
        self.opened.flush()
        self.opened.add(ExportPart(export_id=made.id, number=1))
        self.opened.flush()
        return made.id

    def decide(self, export, source, item, **changed):
        fields = {"tier": 5, "reason": "made up", "decided_by": "auto", "decided_at": NOW, "person_id": self.jo, "takeout_item_id": item}
        made = DedupeDecision(export_id=export, account_id=self.account, source_path=source, **fields | changed)
        self.opened.add(made)
        self.opened.flush()
        return made

    def enter(self, export, name, item=None, decision=None):
        self.opened.add(TakeoutEntry(export_id=export, part_number=1, name=name, kind="media", bytes=1, crc32=0, listed_at=NOW, item_id=item, decision_id=decision,
                                     captured_utc=self.rng.choice(TIMES)))

    def fill(self):
        exports = [self.export("imported" if self.rng.random() < 0.9 else "expired") for _ in range(self.rng.randint(1, 3))]
        items = [self.item(self.rng.choice([*exports, None])).id for _ in range(self.rng.randint(2, 20))]
        phone = self.item(None, source="phone").id
        for export in exports:
            for name in some_names(self.rng):
                item, decision = self.rng.choice([*items, *items, None]), None
                if self.rng.random() < 0.85:
                    decision = self.decide(export, None if self.rng.random() < 0.05 else name, item, reversed_at=NOW if self.rng.random() < 0.1 else None,
                                           person_id=self.sam if self.rng.random() < 0.1 else self.jo, tier=self.rng.choice([1, 5, 5, 5]),
                                           matched_item_id=phone if self.rng.random() < 0.1 else None).id
                if self.rng.random() < 0.85:
                    self.enter(export, name, self.rng.choice([item, phone, None]), decision)
            for name in some_names(self.rng)[:5]:
                self.enter(export, name.replace(GOOGLE, f"{GOOGLE}//More"))
        self.opened.commit()
        return items


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.engine = own_database(self)
        opened = db.session(self.engine)
        self.opened = opened.__enter__()
        self.addCleanup(opened.__exit__, None, None, None)
        self.library = Library(self, self.opened)

    def test_the_pairs_holds_and_causes_are_those_of_comparing_every_path(self):
        rng, seen = random.Random(3), Counter()
        for trial in range(120):
            items = self.library.fill()
            sources = set(items if rng.random() < 0.7 else rng.sample(items, rng.randint(1, len(items))))
            candidates = set(rng.sample(items, rng.randint(1, len(items))))
            with self.subTest(trial=trial):
                found = backfill_live.recorded(self.opened, self.library.jo, candidates, sources)
                self.assertEqual(found, recorded_from_every_path(self.opened, self.library.jo, candidates, sources))
            seen.update(found.causes.values())
            seen["pairs"] += len(found.pairs)
        self.assertEqual(set(seen), {"pairs", backfill_live.SEVERAL_STILLS, backfill_live.SEVERAL_VIDEOS, backfill_live.CONFLICTING_PAIRS,
                                     backfill_live.OTHER_HALF_NOT_A_SOURCE})
        self.assertGreater(min(seen.values()), 10)

    def test_halves_and_their_represented_companions_are_those_of_remembering_every_name_and_time(self):
        rng, seen = random.Random(5), Counter()
        ways = (backfill.REPRESENTED_BY, (backfill.BY_PHONE,), (backfill.BY_PHONE_MATCH,))
        for trial in range(60):
            self.library.fill()
            sources = backfill.takeout_sources(self.opened, self.library.person())
            candidates = rng.sample(sources, rng.randint(1, min(8, len(sources))))

            def ask(some=candidates, every=sources):
                return [backfill.live_halves(self.opened, self.library.person(), every, some),
                        *(backfill.represented_companions(self.opened, some, by) for by in ways)]

            with self.subTest(trial=trial):
                found = ask()
                with mock.patch.object(backfill, "companions_for", lambda *_: backfill.Companions()):
                    self.assertEqual(found, ask())
            seen.update({"halves": len(found[0]), "not halves": len(candidates) - len(found[0]), "represented": len(found[1]), "by phone": len(found[2])})
        self.assertGreater(min(seen.values()), 10)

    def test_a_decision_reversed_elsewhere_or_not_yet_committed_is_read_as_the_database_has_it(self):
        export = self.library.export()
        still, video = (self.library.item(export).id for _ in range(2))
        kept = self.library.decide(export, f"{FOLDERS[0]}/IMG_1.JPG", still)
        self.library.decide(export, f"{FOLDERS[0]}/IMG_1.MOV", video)
        self.opened.commit()

        def pairs():
            return backfill_live.recorded(self.opened, self.library.jo, {still, video}, {still, video}).pairs.keys()

        self.assertEqual(pairs(), {still, video})
        self.opened.commit()
        with db.session(self.engine) as other:
            other.execute(update(DedupeDecision).where(DedupeDecision.id == kept.id).values(reversed_at=NOW))
        self.assertIsNone(kept.reversed_at)
        self.assertEqual(pairs(), set())
        self.opened.refresh(kept)
        kept.reversed_at = None
        self.assertEqual(pairs(), {still, video})

    def test_a_photo_changed_elsewhere_or_not_yet_committed_is_read_as_the_database_has_it(self):
        photo = self.library.item(None)
        self.opened.commit()
        photo.captured_utc = 5.0
        self.assertEqual([source.captured_utc for source in backfill.takeout_sources(self.opened, self.library.person())], [5.0])
        self.opened.commit()
        with db.session(self.engine) as other:
            other.execute(update(MediaItem).where(MediaItem.id == photo.id).values(captured_utc=6.0))
        self.assertEqual([source.captured_utc for source in backfill.takeout_sources(self.opened, self.library.person())], [6.0])

    def test_whole_library_reads_leave_googles_json_in_the_database(self):
        self.library.fill()
        person = self.library.person()
        photo = self.opened.scalars(select(MediaItem).where(MediaItem.source == "takeout").order_by(MediaItem.id)).first()

        def read():
            sources = backfill.takeout_sources(self.opened, person)
            halves = backfill.live_halves(self.opened, person, sources, sources)
            backfill_live.recorded(self.opened, person.id, halves, {source.id for source in sources})
            backfill.represented_companions(self.opened, sources)
            backfill.paired(self.opened, person, photo)
            backfill.live_of(self.opened, [(person, photo)])
            index.phone_items(self.opened, person)

        _found, seen = queries_during(self, self.engine, read)
        self.assertEqual([statement for statement in seen if "sidecar_json" in statement], [])


class LiveGroupTests(unittest.TestCase):
    def test_each_video_has_the_stills_comparing_every_path_gives_it_in_the_same_order(self):
        rng = random.Random(9)
        for trial in range(500):
            names = [name.replace("Album/", rng.choice(["Album/", "Album//", "Album/./"])) for name in some_names(rng)]
            rng.shuffle(names)
            with self.subTest(trial=trial):
                found, expected = pairing.live_groups(names), groups_from_every_path(names)
                self.assertEqual(list(found.items()), list(expected.items()))


class BatchTests(unittest.TestCase):
    def test_a_batch_loads_only_the_photos_it_sends_and_the_other_halves_of_their_pairs(self):
        world = BackfillWorld.ran(self, live_photo_among_others, 1)[0]
        still, video = world.google_only_item("IMG_3001.HEIC"), world.google_only_item("IMG_3001.MOV")
        jo = world.jo()
        jo.managed_backfill = backfill.ON
        world.opened.commit()
        wanted = {still.path, video.path}
        world.opened.expunge(still)
        world.opened.expunge(video)
        summary, loaded = photos_loaded_during(lambda: backfill.run_person(world.opened, world.settings, world.photos, jo, NOW + 100, limit=1))
        self.assertEqual((summary.handled, summary.mapped, loaded), (1, 2, wanted))

    def test_counting_the_held_halves_loads_only_the_held_photos(self):
        world = BackfillWorld.ran(self, live_only, 1)[0]
        still, video = world.google_only_item("IMG_3001.HEIC"), world.google_only_item("IMG_3001.MOV")
        hold(world, [still])
        wanted = {still.path}
        world.opened.expunge(still)
        world.opened.expunge(video)
        found, loaded = photos_loaded_during(lambda: held(self, world))
        self.assertEqual((found, loaded), ({"items": 1, "live_partial__takeout__still__paired_not_retried": 1}, wanted))


class IndexLoadTests(unittest.TestCase):
    def test_an_index_run_loads_only_the_photos_whose_files_changed(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        photos, engine = Photos(root), own_database(self)
        with db.session(engine) as opened:
            add_person(opened, "jo")
        originals = photos.ensure_person_tree("jo")[0]
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            fixtures.make_jpeg(originals / name)

        def run(now):
            with db.session(engine) as opened:
                report = index.index_person(opened, photos, opened.query(Person).one(), now)
                return report.new, report.changed, report.unchanged

        self.assertEqual(photos_loaded_during(lambda: run(100.0)), ((3, 0, 0), set()))
        self.assertEqual(photos_loaded_during(lambda: run(200.0)), ((0, 0, 3), set()))
        fixtures.make_jpeg(originals / "b.jpg", colour=(1, 2, 3), taken="2020:01:02 03:04:05")
        with mock.patch.object(index, "ROWS", 1):
            self.assertEqual(photos_loaded_during(lambda: run(300.0)), ((0, 1, 2), {"jo/originals/b.jpg"}))
