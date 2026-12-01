from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import requests

from soundfetch.core.downloader import ChecksumMismatch, DownloadError, stream_to_file


class TestStreamToFile:
    def test_writes_dest_and_removes_part_file(self, tmp_path: Path, session: requests.Session, requests_mock):
        dest = tmp_path / "sound.mp3"
        requests_mock.get("https://example.test/file", content=b"hello world")

        written = stream_to_file("https://example.test/file", dest, session=session)

        assert written == len(b"hello world")
        assert dest.read_bytes() == b"hello world"
        assert not dest.with_name(dest.name + ".part").exists()

    def test_range_resume_appends_to_existing_part(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "sound.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"HELLO")
        remaining = b" WORLD"

        def callback(request, context):
            assert request.headers.get("Range") == "bytes=5-"
            context.status_code = 206
            return remaining

        requests_mock.get("https://example.test/file", content=callback)

        written = stream_to_file("https://example.test/file", dest, session=session)

        assert written == len(b"HELLO WORLD")
        assert dest.read_bytes() == b"HELLO WORLD"
        assert not part.exists()

    def test_range_resume_verifies_checksum_of_complete_file(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "sound.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"HELLO")
        remaining = b" WORLD"
        checksum = hashlib.md5(b"HELLO WORLD").hexdigest()

        def callback(request, context):
            assert request.headers.get("Range") == "bytes=5-"
            context.status_code = 206
            return remaining

        requests_mock.get("https://example.test/file", content=callback)

        written = stream_to_file(
            "https://example.test/file",
            dest,
            session=session,
            checksum=checksum,
        )

        assert written == len(b"HELLO WORLD")
        assert dest.read_bytes() == b"HELLO WORLD"
        assert not part.exists()

    def test_checksum_match_succeeds(self, tmp_path: Path, session: requests.Session, requests_mock):
        dest = tmp_path / "sound.mp3"
        content = b"lossless bytes"
        checksum = hashlib.md5(content).hexdigest()
        requests_mock.get("https://example.test/file", content=content)

        written = stream_to_file(
            "https://example.test/file", dest, session=session, checksum=checksum
        )

        assert written == len(content)
        assert dest.read_bytes() == content

    def test_checksum_mismatch_raises_and_cleans_up_part(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "sound.mp3"
        requests_mock.get("https://example.test/file", content=b"corrupted bytes")

        with pytest.raises(ChecksumMismatch):
            stream_to_file(
                "https://example.test/file",
                dest,
                session=session,
                checksum="0" * 32,
            )

        assert not dest.exists()
        assert not dest.with_name(dest.name + ".part").exists()

    def test_non_retryable_http_error_raises_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "sound.mp3"
        requests_mock.get("https://example.test/file", status_code=404, text="not found")

        with pytest.raises(DownloadError):
            stream_to_file("https://example.test/file", dest, session=session)

    def test_timeout_is_wrapped_as_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "sound.mp3"
        timeout = requests.Timeout("timed out")
        requests_mock.get("https://example.test/file", exc=timeout)

        with pytest.raises(DownloadError) as caught:
            stream_to_file(
                "https://example.test/file",
                dest,
                session=session,
                attempts=1,
            )

        assert caught.value.__cause__ is timeout

    def test_retries_5xx_then_succeeds(
        self, tmp_path: Path, session: requests.Session, requests_mock, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr("soundfetch.core.downloader.time.sleep", lambda s: None)
        dest = tmp_path / "sound.mp3"
        requests_mock.get(
            "https://example.test/file",
            [
                {"status_code": 503, "text": "busy"},
                {"content": b"hello world", "status_code": 200},
            ],
        )

        written = stream_to_file("https://example.test/file", dest, session=session, attempts=3)

        assert written == len(b"hello world")
        assert dest.read_bytes() == b"hello world"


class TestCompletePartRangeNotSatisfiable:
    """SF-03: a .part holding every byte must not fail with 416 forever."""

    URL = "https://example.test/file"
    DATA = b"0123456789"

    def _serve(self, requests_mock, data: bytes):
        calls: list[str | None] = []

        def callback(request, context):
            rng = request.headers.get("Range")
            calls.append(rng)
            if rng:
                start = int(rng.split("=")[1].rstrip("-"))
                if start >= len(data):
                    context.status_code = 416
                    context.headers["Content-Range"] = f"bytes */{len(data)}"
                    return b"Range Not Satisfiable"
                context.status_code = 206
                return data[start:]
            context.status_code = 200
            return data

        requests_mock.get(self.URL, content=callback)
        return calls

    def test_complete_part_is_finalized_on_416(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(self.DATA)
        calls = self._serve(requests_mock, self.DATA)

        written = stream_to_file(
            self.URL, dest, session=session,
            checksum=hashlib.md5(self.DATA).hexdigest(),
        )

        assert written == len(self.DATA)
        assert dest.read_bytes() == self.DATA
        assert not part.exists()
        assert calls == ["bytes=10-"]

    def test_complete_part_without_checksum_is_finalized_on_416(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(self.DATA)
        self._serve(requests_mock, self.DATA)

        assert stream_to_file(self.URL, dest, session=session) == len(self.DATA)
        assert dest.read_bytes() == self.DATA
        assert not part.exists()

    def test_part_with_wrong_checksum_restarts_without_range(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"XXXXXXXXXX")  # right size, wrong bytes
        calls = self._serve(requests_mock, self.DATA)

        written = stream_to_file(
            self.URL, dest, session=session, attempts=1,
            checksum=hashlib.md5(self.DATA).hexdigest(),
        )

        assert written == len(self.DATA)
        assert dest.read_bytes() == self.DATA
        assert not part.exists()
        assert calls == ["bytes=10-", None]

    def test_oversized_part_restarts_without_range(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(b"stale partial from something longer")
        calls = self._serve(requests_mock, self.DATA[:5])

        written = stream_to_file(self.URL, dest, session=session, attempts=1)

        assert written == 5
        assert dest.read_bytes() == self.DATA[:5]
        assert not part.exists()
        assert calls == ["bytes=35-", None]

    def test_416_restart_happens_only_once(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        part = dest.with_name(dest.name + ".part")
        part.write_bytes(self.DATA)
        requests_mock.get(
            self.URL, status_code=416, headers={"Content-Range": "bytes */99"}
        )

        with pytest.raises(DownloadError):
            stream_to_file(self.URL, dest, session=session, attempts=3)

        assert requests_mock.call_count == 2
        assert not dest.exists()


class TestNonDownloadErrorsAreWrapped:
    """SF-05: unrecoverable per-item failures must surface as DownloadError."""

    URL = "https://example.test/file"

    def test_oserror_on_replace_is_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        dest = tmp_path / "a.mp3"
        requests_mock.get(self.URL, content=b"hello")
        boom = OSError(28, "No space left on device")

        def fail_replace(src, dst):
            raise boom

        monkeypatch.setattr("soundfetch.core.downloader.os.replace", fail_replace)

        with pytest.raises(DownloadError) as caught:
            stream_to_file(self.URL, dest, session=session)
        assert caught.value.__cause__ is boom
        # the completed partial is kept so a later run can finalize it
        assert dest.with_name(dest.name + ".part").read_bytes() == b"hello"

    def test_oserror_on_write_is_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        # A directory where the .part file should go makes open() fail.
        dest.with_name(dest.name + ".part").mkdir()
        requests_mock.get(self.URL, content=b"hello")

        with pytest.raises(DownloadError) as caught:
            stream_to_file(self.URL, dest, session=session)
        assert isinstance(caught.value.__cause__, OSError)

    def test_bad_content_length_is_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        requests_mock.get(
            self.URL, content=b"hello", headers={"Content-Length": "not-a-number"}
        )

        with pytest.raises(DownloadError) as caught:
            stream_to_file(self.URL, dest, session=session)
        assert isinstance(caught.value.__cause__, ValueError)

    def test_non_dict_json_error_body_is_download_error(
        self, tmp_path: Path, session: requests.Session, requests_mock
    ):
        dest = tmp_path / "a.mp3"
        requests_mock.get(self.URL, status_code=404, json=["nope"])

        with pytest.raises(DownloadError) as caught:
            stream_to_file(self.URL, dest, session=session)
        assert "404" in str(caught.value)
