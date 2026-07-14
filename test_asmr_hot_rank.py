import io
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import asmr_hot_rank as target


class FakeResponse:
    def __init__(self, data: bytes, *, code: int = 200, headers=None):
        self._stream = io.BytesIO(data)
        self._code = code
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def getcode(self):
        return self._code

    def read(self, size=-1):
        return self._stream.read(size)


class DownloadTests(unittest.TestCase):
    def test_normalize_url_preserves_query_and_removes_fragment(self):
        url = "HTTPS://cdn.example/a.mp3?token=abc&expires=1#player"
        self.assertEqual(
            target.normalize_download_url(url),
            "https://cdn.example/a.mp3?token=abc&expires=1",
        )

    def test_manifest_key_is_stable_across_signed_urls(self):
        first = "https://cdn.example/a.mp3?token=first"
        second = "https://cdn.example/a.mp3?token=second"
        self.assertNotEqual(target.normalize_download_url(first), target.normalize_download_url(second))
        self.assertEqual(target.download_url_key(first), target.download_url_key(second))

    def test_new_file_does_not_send_head_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "audio.bin")
            response = FakeResponse(b"abcdef", headers={"Content-Length": "6"})
            with mock.patch.object(target.urllib.request, "urlopen", return_value=response) as opener:
                status = target.download_file("https://cdn.example/audio.bin", dest)

            self.assertEqual(status, "ok")
            with open(dest, "rb") as fp:
                self.assertEqual(fp.read(), b"abcdef")
            self.assertEqual(opener.call_args.args[0].method, "GET")

    def test_partial_file_is_resumed_with_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "audio.bin")
            with open(dest + ".part", "wb") as fp:
                fp.write(b"abc")
            response = FakeResponse(
                b"def",
                code=206,
                headers={"Content-Length": "3", "Content-Range": "bytes 3-5/6"},
            )
            with mock.patch.object(target.urllib.request, "urlopen", return_value=response) as opener:
                status = target.download_file(
                    "https://cdn.example/audio.bin?token=keep",
                    dest,
                    expected_size=6,
                )

            request = opener.call_args.args[0]
            self.assertEqual(request.get_header("Range"), "bytes=3-")
            self.assertEqual(request.full_url, "https://cdn.example/audio.bin?token=keep")
            self.assertEqual(status, "ok")
            with open(dest, "rb") as fp:
                self.assertEqual(fp.read(), b"abcdef")

    def test_full_response_replaces_partial_when_range_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "audio.bin")
            with open(dest + ".part", "wb") as fp:
                fp.write(b"abc")
            response = FakeResponse(b"abcdef", headers={"Content-Length": "6"})
            with mock.patch.object(target.urllib.request, "urlopen", return_value=response):
                status = target.download_file(
                    "https://cdn.example/audio.bin",
                    dest,
                    expected_size=6,
                )

            self.assertEqual(status, "ok")
            with open(dest, "rb") as fp:
                self.assertEqual(fp.read(), b"abcdef")

    def test_416_promotes_an_already_complete_partial_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = os.path.join(tmp, "audio.bin")
            with open(dest + ".part", "wb") as fp:
                fp.write(b"abcdef")
            error = urllib.error.HTTPError(
                "https://cdn.example/audio.bin",
                416,
                "range not satisfiable",
                {"Content-Range": "bytes */6"},
                None,
            )
            with mock.patch.object(target.urllib.request, "urlopen", side_effect=error):
                status = target.download_file("https://cdn.example/audio.bin", dest)

            self.assertEqual(status, "ok")
            self.assertFalse(os.path.exists(dest + ".part"))
            with open(dest, "rb") as fp:
                self.assertEqual(fp.read(), b"abcdef")


class StorageTests(unittest.TestCase):
    def test_manifest_is_saved_and_loaded_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = {"version": 1, "files": {"url": {"rel": "a.mp3", "size": 3}}}
            target.save_manifest(tmp, manifest)
            self.assertEqual(target.load_manifest(tmp), manifest)
            self.assertFalse(os.path.exists(os.path.join(tmp, target.MANIFEST_NAME + ".tmp")))

    def test_safe_path_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(target.safe_path_under(tmp, os.path.join("..", "outside.txt")))
            self.assertEqual(
                target.safe_path_under(tmp, os.path.join("folder", "inside.txt")),
                os.path.abspath(os.path.join(tmp, "folder", "inside.txt")),
            )


class WorkListTests(unittest.TestCase):
    def test_exclusion_file_ignores_comments_blanks_quotes_and_duplicates(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as fp:
            fp.write('# comment\n"RJ123",\n\nrj456 # existing\nRJ123\n')
            path = fp.name
        try:
            self.assertEqual(target.load_excluded_source_ids(path), {"RJ123", "RJ456"})
        finally:
            os.unlink(path)

    def test_excluded_works_are_filtered_and_limit_is_filled(self):
        pages = [
            {"works": [{"source_id": "RJ1"}, {"source_id": "rj2"}]},
            {"works": [{"sourceId": "RJ3"}, {"source_id": "RJ4"}]},
        ]
        with mock.patch.object(target, "fetch_popular", side_effect=pages) as fetch:
            works, _ = target.fetch_work_list_pages(
                "https://api.example",
                "token",
                source="popular",
                start_page=1,
                page_size=2,
                max_count=2,
                order="release",
                sort="desc",
                insecure_ssl=False,
                exclude_source_ids={"RJ1", "RJ2"},
            )

        self.assertEqual([target.normalized_source_id(w) for w in works], ["RJ3", "RJ4"])
        self.assertEqual(fetch.call_count, 2)


class TrackFilteringTests(unittest.TestCase):
    def test_wav_is_excluded_even_when_api_marks_it_as_audio(self):
        flat = [
            {"type": "audio", "title": "voice.wav", "url": "https://cdn.example/voice.wav"},
            {"type": "audio", "title": "voice.mp3", "url": "https://cdn.example/voice.mp3?token=x"},
        ]

        items = target.collect_download_items(flat, include_non_audio=True)

        self.assertEqual([item["title"] for item in items], ["voice.mp3"])

    def test_wav_cannot_bypass_filter_as_non_audio_attachment(self):
        flat = [
            {"type": "file", "title": "voice.wav", "url": "https://cdn.example/voice.wav"},
            {"type": "file", "title": "book.pdf", "url": "https://cdn.example/book.pdf"},
        ]

        items = target.collect_download_items(flat, include_non_audio=True)

        self.assertEqual([item["title"] for item in items], ["book.pdf"])


if __name__ == "__main__":
    unittest.main()
