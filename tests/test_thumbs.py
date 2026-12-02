import base64
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import ExifTags, Image, ImageOps

from darkroom.domain import thumbs
from darkroom.providers import exiftool
from darkroom.storage.models import DedupeDecision, MediaItem
from darkroom.storage.paths import Photos
from tests.fixtures import media as fixtures
from tests.import_world import tree
from tests.review_world import ReviewCase


def jpeg_bytes(size=(320, 200), colour=(10, 200, 90)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, colour).save(out, "JPEG")
    return out.getvalue()


def decoded(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def no_preview(path):
    raise AssertionError("only a video asks for a preview")


class ThumbnailTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "photos"
        self.root.mkdir()
        self.photos = Photos(self.root)
        self.photos.ensure_person_tree("jo")
        self.originals = self.root / "jo" / "originals"

    def test_a_jpeg_is_scaled_down_and_cached_under_the_persons_thumbs(self):
        source = fixtures.make_jpeg(self.originals / "big.jpg", size=(2000, 1000))
        data = thumbs.thumbnail(self.photos, "jo", source, no_preview)
        image = decoded(data)
        self.assertEqual((image.format, image.size), ("JPEG", (640, 320)))
        cached = list((self.root / "_inbox" / "jo" / ".thumbs").iterdir())
        self.assertEqual(len(cached), 1)
        self.assertEqual(cached[0].read_bytes(), data)
        with mock.patch.object(thumbs, "render", side_effect=AssertionError("the cache should answer")):
            self.assertEqual(thumbs.thumbnail(self.photos, "jo", source, no_preview), data)

    def test_a_changed_file_gets_a_new_thumbnail(self):
        source = fixtures.make_jpeg(self.originals / "a.jpg", size=(100, 50))
        first = thumbs.thumbnail(self.photos, "jo", source, no_preview)
        fixtures.make_jpeg(source, size=(50, 100))
        self.assertNotEqual(decoded(thumbs.thumbnail(self.photos, "jo", source, no_preview)).size, decoded(first).size)

    def test_a_heic_is_converted_to_jpeg(self):
        source = fixtures.make_heic(self.originals / "IMG_0001.HEIC", size=(64, 48))
        image = decoded(thumbs.thumbnail(self.photos, "jo", source, no_preview))
        self.assertEqual((image.format, image.size), ("JPEG", (64, 48)))

    def test_a_video_uses_its_embedded_preview(self):
        source = fixtures.make_video(self.originals / "clip.mov")
        image = decoded(thumbs.thumbnail(self.photos, "jo", source, lambda path: jpeg_bytes()))
        self.assertEqual(image.size, (320, 200))

    def test_a_video_without_a_preview_gets_the_placeholder(self):
        source = fixtures.make_video(self.originals / "clip.mp4")
        image = decoded(thumbs.thumbnail(self.photos, "jo", source, lambda path: None))
        self.assertEqual(image.size, thumbs.PLACEHOLDER_SIZE)
        self.assertEqual(decoded(thumbs.thumbnail(self.photos, "jo", fixtures.make_video(self.originals / "b.mov"), exiftool.embedded_preview)).size,
                         thumbs.PLACEHOLDER_SIZE)

    def test_a_video_whose_preview_cannot_be_read_gets_the_placeholder(self):
        source = fixtures.make_video(self.originals / "clip.mov")
        for preview in (lambda path: b"not an image", mock.Mock(side_effect=exiftool.Missing("no exiftool"))):
            with self.subTest(preview=preview):
                self.assertEqual(decoded(thumbs.render(source, preview)).size, thumbs.PLACEHOLDER_SIZE)

    def test_an_unreadable_photo_gets_the_placeholder(self):
        source = self.originals / "broken.jpg"
        source.write_bytes(b"not a jpeg at all")
        self.assertEqual(decoded(thumbs.thumbnail(self.photos, "jo", source, no_preview)).size, thumbs.PLACEHOLDER_SIZE)

    def test_a_cache_that_cannot_be_written_still_answers(self):
        source = fixtures.make_jpeg(self.originals / "a.jpg")
        with mock.patch.object(thumbs.paths, "write_inbox_once", side_effect=PermissionError("read-only")):
            self.assertEqual(decoded(thumbs.thumbnail(self.photos, "jo", source, no_preview)).size, (64, 48))

    def test_a_linked_thumbs_folder_is_never_read_or_written_through(self):
        source = fixtures.make_jpeg(self.originals / "a.jpg")
        thumbs.thumbnail(self.photos, "jo", source, no_preview)
        folder = self.root / "_inbox" / "jo" / ".thumbs"
        (name,) = [p.name for p in folder.iterdir()]
        planted = self.originals / name
        planted.write_bytes(b"not a thumbnail")
        for path in folder.iterdir():
            path.unlink()
        folder.rmdir()
        folder.symlink_to(self.originals, target_is_directory=True)
        before = sorted((p.name, p.read_bytes()) for p in self.originals.iterdir())
        self.assertEqual(decoded(thumbs.thumbnail(self.photos, "jo", source, no_preview)).size, (64, 48))
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.originals.iterdir()), before)

    def test_a_cache_file_swapped_for_a_hard_link_is_not_read(self):
        source = fixtures.make_jpeg(self.originals / "a.jpg")
        thumbs.thumbnail(self.photos, "jo", source, no_preview)
        (cached,) = (self.root / "_inbox" / "jo" / ".thumbs").iterdir()
        secret = self.originals / "secret.jpg"
        secret.write_bytes(b"not for the viewer")
        before = sorted((p.name, p.read_bytes()) for p in self.originals.iterdir())
        cached.unlink()
        os.link(secret, cached)
        self.assertNotEqual(thumbs.thumbnail(self.photos, "jo", source, no_preview), b"not for the viewer")
        self.assertEqual(sorted((p.name, p.read_bytes()) for p in self.originals.iterdir()), before)

    def test_a_cache_swapped_for_a_link_is_not_read(self):
        source = fixtures.make_jpeg(self.originals / "a.jpg")
        thumbs.thumbnail(self.photos, "jo", source, no_preview)
        (cached,) = (self.root / "_inbox" / "jo" / ".thumbs").iterdir()
        secret = self.root / "secret.jpg"
        secret.write_bytes(b"not for the viewer")
        cached.unlink()
        cached.symlink_to(secret)
        self.assertNotEqual(thumbs.thumbnail(self.photos, "jo", source, no_preview), b"not for the viewer")

    def test_files_outside_the_photo_root_or_links_are_refused(self):
        outside = fixtures.make_jpeg(self.root.parent / "outside.jpg")
        link = self.originals / "link.jpg"
        link.symlink_to(outside)
        for source in (outside, link, self.originals / "missing.jpg", self.originals):
            with self.subTest(source=source), self.assertRaises(thumbs.NotAPhoto):
                thumbs.thumbnail(self.photos, "jo", source, no_preview)
        self.assertFalse((self.root / "_inbox" / "jo" / ".thumbs").exists())


def preview_answer(**tags):
    entry = {"SourceFile": "/x/clip.mov", **{name: "base64:" + base64.b64encode(data).decode() for name, data in tags.items()}}
    return subprocess.CompletedProcess([], 0, json.dumps([entry]).encode(), b"")


class EmbeddedPreviewTests(unittest.TestCase):
    def test_the_first_tag_holding_an_image_is_returned_from_one_call(self):
        image = jpeg_bytes()
        answers = [preview_answer(PreviewImage=b"not an image", ThumbnailImage=image, CoverArt=jpeg_bytes(colour=(1, 2, 3)))]
        with mock.patch("shutil.which", return_value="/usr/bin/exiftool"), mock.patch.object(exiftool, "run_binary", side_effect=answers) as run:
            self.assertEqual(exiftool.embedded_preview(Path("/x/clip.mov")), image)
        (call,) = run.call_args_list
        self.assertEqual([each for each in call.args[0] if each.lstrip("-") in exiftool.PREVIEW_TAGS], ["-PreviewImage", "-ThumbnailImage", "-CoverArt"])

    def test_the_tags_are_preferred_in_order(self):
        first, second, third = jpeg_bytes(colour=(1, 1, 1)), jpeg_bytes(colour=(2, 2, 2)), jpeg_bytes(colour=(3, 3, 3))
        cases = [({"PreviewImage": first, "ThumbnailImage": second, "CoverArt": third}, first), ({"CoverArt": third, "ThumbnailImage": second}, second),
                 ({"CoverArt": third}, third)]
        for tags, expected in cases:
            with self.subTest(tags=sorted(tags)), mock.patch("shutil.which", return_value="/usr/bin/exiftool"), \
                    mock.patch.object(exiftool, "run_binary", return_value=preview_answer(**tags)):
                self.assertEqual(exiftool.embedded_preview(Path("/x/clip.mov")), expected)

    def test_a_real_embedded_thumbnail_is_the_one_a_call_per_tag_returned(self):
        with tempfile.TemporaryDirectory() as folder:
            small, photo = Path(folder) / "small.jpg", Path(folder) / "photo.jpg"
            small.write_bytes(jpeg_bytes((64, 48)))
            photo.write_bytes(jpeg_bytes((400, 300)))
            subprocess.run([exiftool.executable(), "-q", "-overwrite_original", f"-ThumbnailImage<={small}", str(photo)], check=True)
            alone = subprocess.run([exiftool.executable(), "-b", "-ThumbnailImage", str(photo)], check=True, capture_output=True).stdout
            self.assertTrue(alone.startswith(exiftool.IMAGE_MAGIC))
            self.assertEqual(exiftool.embedded_preview(photo), alone)
            self.assertIsNone(exiftool.embedded_preview(small))

    def test_a_preview_that_takes_too_long_gives_the_placeholder(self):
        with tempfile.TemporaryDirectory() as folder:
            source = fixtures.make_video(Path(folder) / "slow.mov")
            with mock.patch("shutil.which", return_value="/usr/bin/exiftool"), \
                    mock.patch.object(exiftool, "run_binary", side_effect=subprocess.TimeoutExpired(["exiftool"], exiftool.PREVIEW_TIMEOUT)) as run:
                self.assertEqual(decoded(thumbs.render(source, exiftool.embedded_preview)).size, thumbs.PLACEHOLDER_SIZE)
            self.assertEqual(run.call_count, 1)

    def test_no_image_in_any_tag_is_none(self):
        answers = (subprocess.CompletedProcess([], 1, b"junk", b""), subprocess.CompletedProcess([], 0, b"junk", b""), subprocess.CompletedProcess([], 0, b"[]", b""),
                   subprocess.CompletedProcess([], 0, b'[{"PreviewImage": "base64:!!", "CoverArt": "text"}]', b""), preview_answer(PreviewImage=b"plain bytes"))
        for answer in answers:
            with self.subTest(answer=answer.stdout), mock.patch("shutil.which", return_value="/usr/bin/exiftool"), \
                    mock.patch.object(exiftool, "run_binary", return_value=answer):
                self.assertIsNone(exiftool.embedded_preview(Path("/x/clip.mov")))


def oriented_jpeg(size, orientation):
    image = Image.new("RGB", size, (20, 40, 220))
    image.paste((230, 20, 20), (0, 0, size[0] // 2, size[1] // 2))
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = orientation
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif.tobytes(), quality=90)
    return out.getvalue()


def old_scaled(data):
    with Image.open(io.BytesIO(data)) as image:
        upright = ImageOps.exif_transpose(image)
        upright.thumbnail((thumbs.SIZE, thumbs.SIZE))
        return upright.convert("RGB")


class ScaledTests(unittest.TestCase):
    def test_the_size_and_orientation_are_those_of_a_thumbnail_of_the_upright_picture(self):
        for size in ((2600, 1999), (2561, 2560), (1999, 2600), (3000, 7), (900, 700), (300, 200)):
            for orientation in range(1, 9):
                with self.subTest(size=size, orientation=orientation):
                    data = oriented_jpeg(size, orientation)
                    before = old_scaled(data)
                    with Image.open(io.BytesIO(data)) as image:
                        after = decoded(thumbs.scaled(image))
                    self.assertEqual(after.size, before.size)
                    width, height = after.size
                    if min(width, height) > 8:
                        for x, y in ((2, 2), (width - 3, 2), (2, height - 3), (width - 3, height - 3)):
                            self.assertLess(max(abs(a - b) for a, b in zip(after.getpixel((x, y)), before.getpixel((x, y)), strict=True)), 60)

    def test_a_large_jpeg_is_decoded_at_a_reduced_scale(self):
        data = oriented_jpeg((2600, 2600), 6)
        with Image.open(io.BytesIO(data)) as image, mock.patch.object(ImageOps, "exif_transpose", wraps=ImageOps.exif_transpose) as transpose:
            thumbs.scaled(image)
        self.assertEqual(transpose.call_args.args[0].size, (1300, 1300))

    def test_fitted_is_the_size_pillow_makes_a_thumbnail(self):
        for width in range(1, 3000, 97):
            for height in range(1, 3000, 89):
                image = Image.new("1", (width, height))
                image.thumbnail((thumbs.SIZE, thumbs.SIZE))
                self.assertEqual(thumbs.fitted(width, height), image.size, (width, height))


class ThumbRouteTests(ReviewCase):
    def test_both_sides_of_a_pair_answer_a_jpeg(self):
        review_id = self.pending().id
        for side in ("library", "export"):
            with self.subTest(side=side):
                status, data = self.call("GET", f"/api/review/{review_id}/thumb/{side}")
                self.assertEqual(status, 200)
                self.assertEqual(decoded(data).format, "JPEG")

    def test_a_library_path_outside_the_root_is_404(self):
        row = self.pending()
        opened = self.opened
        matched = opened.get(MediaItem, self.decision_of("IMG_1005.JPG").matched_item_id)
        fixtures.make_jpeg(self.world.base / "secret.jpg")
        for path in ("../secret.jpg", "jo/originals/../../../secret.jpg", "sam/originals/IMG_1004.JPG"):
            with self.subTest(path=path):
                matched.path = path
                opened.commit()
                self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/library"), (404, {"error": "no such picture"}))

    def test_a_linked_original_is_404(self):
        row = self.pending()
        secret = fixtures.make_jpeg(self.world.base / "secret.jpg")
        original = self.world.root / "jo" / "originals" / "IMG_1005.JPG"
        original.unlink()
        original.symlink_to(secret)
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/library"), (404, {"error": "no such picture"}))

    def test_a_link_to_another_file_in_the_persons_folder_is_404(self):
        row = self.pending()
        original = self.world.root / "jo" / "originals" / "IMG_1005.JPG"
        other = self.world.root / "jo" / "originals" / "IMG_1001.JPG"
        self.assertTrue(other.is_file())
        original.unlink()
        original.symlink_to(other)
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/library"), (404, {"error": "no such picture"}))
        folder = self.world.root / "jo" / "originals" / "linked"
        folder.symlink_to(self.world.root / "jo" / "originals")
        opened = self.opened
        opened.get(MediaItem, self.decision_of("IMG_1005.JPG").matched_item_id).path = "jo/originals/linked/IMG_1001.JPG"
        opened.commit()
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/library"), (404, {"error": "no such picture"}))

    def secret_jpeg(self):
        secret = fixtures.make_jpeg(self.world.root / "jo" / "originals" / "secret.jpg", size=(37, 23))
        return secret, tree(self.world.root, "_inbox")

    def assert_no_picture_and_originals_kept(self, row, before):
        status, reply = self.call("GET", f"/api/review/{row.id}/thumb/export")
        self.assertEqual((status, reply), (404, {"error": "no such picture"}))
        self.assertEqual(tree(self.world.root, "_inbox"), before)

    def test_a_hold_replaced_by_a_hard_link_is_404(self):
        row = self.pending()
        secret, before = self.secret_jpeg()
        hold = self.hold()
        hold.unlink()
        os.link(secret, hold)
        self.assert_no_picture_and_originals_kept(row, before)

    def test_a_hold_swapped_for_a_link_after_it_was_checked_is_never_rendered(self):
        row = self.pending()
        secret, before = self.secret_jpeg()
        real = thumbs.checked

        def checked_then_swapped(photos, source):
            found = real(photos, source)
            if "review" in source.parts:
                source.unlink()
                source.symlink_to(secret)
            return found

        with mock.patch.object(thumbs, "checked", side_effect=checked_then_swapped):
            self.assert_no_picture_and_originals_kept(row, before)

    def test_a_missing_hold_or_side_is_404(self):
        row = self.pending()
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/middle"), (404, {"error": "no such picture"}))
        self.hold().unlink()
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/export"), (404, {"error": "no such picture"}))

    def test_a_pair_without_a_library_item_is_404(self):
        row = self.pending()
        opened = self.opened
        opened.get(DedupeDecision, self.decision_of("IMG_1005.JPG").id).matched_item_id = None
        opened.commit()
        self.assertEqual(self.call("GET", f"/api/review/{row.id}/thumb/library"), (404, {"error": "no such picture"}))
        detail = self.call("GET", f"/api/review/{row.id}")[1]
        self.assertEqual((detail["library"], detail["phash_distance"], detail["review"]["library_name"]), (None, None, None))


if __name__ == "__main__":
    unittest.main()
