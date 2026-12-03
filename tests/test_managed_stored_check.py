import ast
import base64
import io
import json
import re
import types
import unittest
from pathlib import Path

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from darkroom.domain import managed_metadata, managed_upload
from darkroom.domain import xmp
from darkroom.domain.ingest import hold_readback
from darkroom.providers import immich
from darkroom.storage.models import ManagedImportReceipt
from tests.fakes.immich import FakeAsset, FakeImmich, FakePerson
from tests.shared import shared_database
from tests.test_immich_metadata import DESCRIBED, ROME, SUMMER, intend, photo
from tests.test_managed_ingest import ManagedWorld
from tests.test_immich_upload import ADMIN_KEY, DATA, EXISTING, FILENAME, GRANTS, NOW, OTHER, OTHER_KEY, OWNER, PERSON_KEY, TAKEN, seed_rows, sha1

WRONG = base64.b64encode(bytes(20)).decode()
BIG = bytes(range(256)) * 8192


def mutate(**values):
    def apply(asset, fake):
        for name, value in values.items():
            setattr(asset, name, value)
        fake.state.shared.add(asset.id)
    return apply


def slow(asset, fake):
    asset.exif, asset.ready_at = {}, 10 ** 12


def no_size(asset, fake):
    fake.state.omit_size = True


def outage(asset, fake):
    fake.mode("down")


def failing(asset, fake):
    fake.state.intercept = lambda method, path, slug: 500 if method == "GET" and re.fullmatch(r"/api/assets/[0-9a-f-]{36}", path) else None


def equal(asset, fake):
    return None


ANSWERS = (
    ("checksum and size equal", equal, "verified", "bytes_verified", None),
    ("checksum differs", mutate(checksum=WRONG), "unusable", "returned", "other_bytes"),
    ("size differs", mutate(reported_size=len(DATA) + 1), "pending", "returned", None),
    ("size missing", no_size, "pending", "returned", None),
    ("not extracted yet", slow, "pending", "returned", None),
    ("trashed", mutate(trashed=True), "unusable", "returned", "trashed"),
    ("offline", mutate(offline=True), "unusable", "returned", "offline"),
    ("external library", mutate(library_id="lib-jo"), "unusable", "returned", "external"),
    ("another owner", mutate(owner_id=OTHER), "unusable", "returned", "other_owner"),
    ("Immich down", outage, "pending", "returned", None),
    ("Immich failing", failing, "pending", "returned", None),
)


class StoredCheckCase(unittest.TestCase):
    def setUp(self):
        self.engine = shared_database(self, "managed-stored-check", seed_rows, migrate=True)
        self.fake = FakeImmich([FakePerson("jo", OWNER, "lib-jo", PERSON_KEY), FakePerson("sam", OTHER, "lib-sam", OTHER_KEY)], ADMIN_KEY).start()
        self.addCleanup(self.fake.stop)
        self.fake.state.version, self.fake.state.permissions = "v3.4.1", GRANTS
        self.reader = immich.ManagedReader(immich.Client(self.fake.url, ADMIN_KEY, timeout=5), PERSON_KEY, OWNER, access="import")
        self.opened = Session(self.engine, expire_on_commit=False)
        self.addCleanup(self.opened.close)
        self.paused = []

    def receipt(self, data=DATA, key="part/still", **values):
        with self.engine.begin() as connection:
            return connection.execute(insert(ManagedImportReceipt).values(
                intent_id=1, resource_key=key, compound_key=key, source_sha1=sha1(data), expected_bytes=len(data), expected_metadata="{}", updated_at=1.0,
                **values)).inserted_primary_key[0]

    def upload(self, receipt_id, data=DATA):
        def body():
            return immich.MultipartUpload(immich.UploadSource(io.BytesIO(data), len(data), sha1(data)), FILENAME, TAKEN, TAKEN)
        return managed_upload.upload_receipt(self.opened, self.reader, receipt_id, body, NOW, pause=self.paused.append)

    def row(self, receipt_id):
        receipt = ManagedImportReceipt
        with self.engine.connect() as connection:
            return tuple(connection.execute(select(receipt.state, receipt.metadata_hold, receipt.verified_sha1, receipt.verified_bytes, receipt.hold_facts)
                                            .where(receipt.id == receipt_id)).one())

    def assert_no_download(self):
        self.assertEqual((self.fake.downloads(), self.fake.bytes_served()), ([], 0))


class ReceiptStatesTimesImmichAnswers(StoredCheckCase):
    def test_a_returned_receipt_meets_every_answer_without_a_download(self):
        for label, change, outcome, state, kind in ANSWERS:
            with self.subTest(label):
                self.setUp()
                asset = self.fake.add_asset(FakeAsset(EXISTING, OWNER, DATA, exif={"description": None}))
                receipt = self.receipt(state="returned", asset_id=EXISTING, upload_outcome="duplicate")
                change(asset, self.fake)
                report = self.upload(receipt)
                stored, hold, verified_sha1, verified_bytes, facts = self.row(receipt)
                self.assertEqual((report.outcome, stored, hold, None if facts is None else json.loads(facts)),
                                 (outcome, state, None if kind is None else "declined" if kind == "trashed" else "unusable", None if kind is None else {"kind": kind}))
                self.assertEqual((verified_sha1, verified_bytes), (sha1(DATA), len(DATA)) if outcome == "verified" else (None, None))
                self.assertEqual(len(self.fake.state.assets), 1)
                self.assert_no_download()
                self.assertEqual(self.fake.requests().count(("POST", "/api/assets")), 0)

    def test_a_size_that_is_never_reported_keeps_the_receipt_returned_and_is_read_again_without_sending(self):
        asset = self.fake.add_asset(FakeAsset(EXISTING, OWNER, DATA, exif={}))
        asset.ready_at = 10 ** 12
        receipt = self.receipt(state="returned", asset_id=EXISTING, upload_outcome="duplicate")
        report = self.upload(receipt)
        self.assertEqual((report.outcome, report.reason, self.row(receipt)[0]), ("pending", managed_upload.NOT_EXTRACTED, "returned"))
        self.assertEqual(self.paused, [managed_upload.POLL_SECONDS] * (managed_upload.POLLS - 1))
        asset.ready_at = 0.0
        self.assertEqual((self.upload(receipt).outcome, self.row(receipt)[0]), ("verified", "bytes_verified"))
        self.assertEqual(self.fake.requests().count(("POST", "/api/assets")), 0)
        self.assert_no_download()

    def test_a_receipt_that_is_already_verified_asks_immich_nothing(self):
        for state in ("bytes_verified", "metadata_verified", "committed"):
            with self.subTest(state):
                self.setUp()
                self.fake.add_asset(FakeAsset(EXISTING, OWNER, DATA, exif={}))
                receipt = self.receipt(state=state, asset_id=EXISTING, upload_outcome="duplicate", verified_sha1=sha1(DATA), verified_bytes=len(DATA), bytes_verified_at=1.0,
                                       **({} if state == "bytes_verified" else {"metadata_evidence": "{}", "metadata_verified_at": 1.0}),
                                       **({"committed_at": 1.0} if state == "committed" else {}))
                self.assertEqual(self.upload(receipt).outcome, "verified")
                self.assertEqual(self.fake.requests(), [])

    def test_a_new_upload_and_a_known_duplicate_and_a_recovered_one_are_verified_without_a_download(self):
        data = BIG
        receipt = self.receipt(data)
        self.assertEqual(self.upload(receipt, data).outcome, "verified")
        self.assertEqual(self.row(receipt)[:1], ("bytes_verified",))
        self.assert_no_download()
        again = self.receipt(data, key="part/again")
        self.assertEqual(self.upload(again, data).outcome, "verified")
        self.assertEqual(len(self.fake.state.assets), 1)
        self.assert_no_download()
        lost = self.receipt(b"recovered " + data, key="part/recovered", state="outcome_unknown", send_attempts=1)
        self.fake.add_asset(FakeAsset("77777777-7777-4777-8777-777777777777", OWNER, b"recovered " + data, exif={}))
        self.assertEqual(self.upload(lost, b"recovered " + data).outcome, "verified")
        self.assertEqual(self.row(lost)[0], "bytes_verified")
        self.assert_no_download()
        self.assertGreater(len(data), 2_000_000)

    def test_an_upload_that_is_lost_in_flight_is_recovered_by_checksum_and_never_downloaded(self):
        self.fake.state.lose_uploads = 1
        receipt = self.receipt()
        self.assertEqual(self.upload(receipt).outcome, "verified")
        self.assertEqual(self.fake.requests().count(("POST", "/api/assets")), 1)
        self.assert_no_download()

    def test_the_transfer_saving_is_the_whole_original(self):
        receipts = [self.receipt(BIG + bytes([number]), key=f"part/{number}") for number in range(3)]
        for number, receipt in enumerate(receipts):
            self.assertEqual(self.upload(receipt, BIG + bytes([number])).outcome, "verified")
        sent = sum(len(asset.data) for asset in self.fake.state.assets)
        self.assertGreater(sent, 6_000_000)
        self.assertEqual(self.fake.bytes_served(), 0)


class ReaderTests(StoredCheckCase):
    def verify(self, **changes):
        asset = self.fake.add_asset(FakeAsset(EXISTING, OWNER, DATA, exif={}))
        for name, value in changes.items():
            setattr(asset, name, value)
        return self.reader.verify_stored(EXISTING, sha1(DATA), len(DATA))

    def test_an_equal_checksum_and_size_pass(self):
        verified = self.verify()
        self.assertEqual((verified["id"], verified["checksum"]), (EXISTING, base64.b64encode(bytes.fromhex(sha1(DATA))).decode()))

    def test_a_missing_or_unusable_size_is_never_trusted(self):
        for label, size in (("zero", 0), ("negative", -3), ("bool", True), ("text", "31"), ("float", 31.0)):
            with self.subTest(label):
                self.setUp()
                asset = self.fake.add_asset(FakeAsset(EXISTING, OWNER, DATA, exif={}))
                original = asset.json

                def json(original=original, size=size):
                    shown = original()
                    shown["exifInfo"] = {**shown["exifInfo"], "fileSizeInByte": size}
                    return shown
                asset.json = json
                with self.assertRaises(immich.ImmichFailed) as raised:
                    self.reader.verify_stored(EXISTING, sha1(DATA), len(DATA))
                self.assertIsInstance(raised.exception, immich.SizeNotReported)

    def test_a_size_that_differs_is_a_checksum_mismatch_and_other_bytes_are_not_custody(self):
        with self.assertRaises(immich.ChecksumMismatch):
            self.verify(reported_size=len(DATA) - 1)
        self.setUp()
        with self.assertRaises(immich.NotCustody) as raised:
            self.verify(checksum=WRONG)
        self.assertEqual(raised.exception.kind, "other_bytes")

    def test_a_recorded_source_that_is_not_a_checksum_and_size_is_refused_before_asking_immich(self):
        for sha, size in (("", 1), ("A" * 40, 1), (sha1(DATA), 0), (sha1(DATA), True), (sha1(DATA), "3")):
            with self.subTest(sha=sha[:3], size=size), self.assertRaises(immich.ImmichFailed):
                self.reader.verify_stored(EXISTING, sha, size)
        self.assertEqual(self.fake.requests(), [])

    def test_the_download_route_stays_allowed_for_the_parity_audit(self):
        immich.require_allowed_request("GET", f"/api/assets/{EXISTING}/original?edited=false")


class HoldReadbackTests(StoredCheckCase):
    def inspect(self, action, change=equal, hold=None):
        data, tags = photo("held", "2019:07:04 14:30:15", "+02:00", ROME)
        asset = self.fake.add_asset(FakeAsset(EXISTING, OWNER, data, exif={"description": None}))
        change(asset, self.fake)
        receipt = types.SimpleNamespace(asset_id=EXISTING, source_sha1=sha1(data), expected_bytes=len(data), metadata_hold=hold, hold_facts=None, upload_outcome="duplicate")
        intended = intend(tags, xmp.GoogleMetadata(*ROME, SUMMER, DESCRIBED), "IMAGE")
        return hold_readback.inspect(self.reader, receipt, intended, action, self.paused.append), asset

    def test_a_size_immich_does_not_report_leaves_the_hold_alone_for_a_later_tick(self):
        for action, hold in (("accept", "mismatch"), ("recheck", "mismatch"), ("recheck", managed_upload.UNUSABLE)):
            with self.subTest(action=action, hold=hold):
                self.setUp()
                self.assertIsNone(self.inspect(action, no_size, hold)[0])
                self.assert_no_download()
        self.assertEqual(self.paused, [managed_upload.POLL_SECONDS] * (managed_upload.POLLS - 1))

    def test_a_size_that_is_reported_late_is_waited_for_by_a_recheck(self):
        result, _ = self.inspect("recheck", slow)
        self.assertIsNone(result)
        self.assertEqual(self.paused, [managed_upload.POLL_SECONDS] * (managed_upload.POLLS - 1))
        self.assert_no_download()

    def test_other_bytes_and_a_different_size_are_still_unusable_without_a_download(self):
        for change in (mutate(checksum=WRONG), mutate(reported_size=1)):
            self.setUp()
            result, _ = self.inspect("recheck", change)
            self.assertEqual((result.code, result.hold, json.loads(result.facts)), ("still_unusable", managed_upload.UNUSABLE, {"kind": "other_bytes"}))
            self.assert_no_download()


class UploadPathsNeverDownloadTests(unittest.TestCase):
    FORBIDDEN = {"verify_original", "original_chunks"}

    def test_the_upload_and_hold_readback_modules_never_call_or_name_a_download(self):
        for module in (managed_upload, managed_metadata, hold_readback):
            with self.subTest(module=module.__name__):
                nodes = list(ast.walk(ast.parse(Path(module.__file__).read_text())))
                names = {node.attr for node in nodes if isinstance(node, ast.Attribute)} | {node.id for node in nodes if isinstance(node, ast.Name)}
                self.assertEqual(names & self.FORBIDDEN, set())
                self.assertFalse([node for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/original" in node.value])

    def test_the_parity_module_is_the_one_domain_module_that_still_verifies_a_download_for_the_audit(self):
        from darkroom.domain import managed_parity
        source = Path(managed_parity.__file__).read_text()
        self.assertIn("reader.verify_original(", source)


class ImportPathTests(unittest.TestCase):
    def test_a_managed_import_uploads_every_photo_and_downloads_none(self):
        world = ManagedWorld.ran(self)[0]
        uploaded = [asset for asset in world.fake.state.assets if asset.owner_id == OWNER]
        self.assertTrue(uploaded)
        self.assertEqual((world.fake.downloads(), world.fake.bytes_served()), ([], 0))
        self.assertEqual(sorted(state[:2] for state in world.receipts().values()), [("committed", "created"), ("committed", "created"), ("prepared", None)])
