"""Tests for the spec-driven CLI (soundfetch.cli).

Monkeypatch seams use ``monkeypatch.setitem(cli_module.SPECS, ...)``
so command callbacks resolve the patched spec at call time (not import time).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
from click.testing import CliRunner

import soundfetch.cli as cli_module
from soundfetch.cli import main, SPECS
from soundfetch.core.downloader import stream_to_file
from soundfetch.core.manifest import append_record, iter_latest
from soundfetch.core.model import DownloadResult, SearchPage

from ..fakes import FakeProvider, make_ref


def test_sources_lists_registered_providers():
    result = CliRunner().invoke(main, ["sources"])
    assert result.exit_code == 0
    assert "archive" in result.output
    assert "freesound" in result.output
    assert "openverse" in result.output


def test_openverse_cli_exposes_approved_structured_filters():
    result = CliRunner().invoke(main, ["openverse", "search", "--help"])
    assert result.exit_code == 0
    for option in ("--category", "--source", "--extension", "--length"):
        assert option in result.output
    assert "--tag" not in result.output
    assert "--raw-filter" not in result.output


def test_openverse_status_documents_anonymous_limits():
    result = CliRunner().invoke(main, ["openverse", "status"])
    assert result.exit_code == 0
    assert "20 requests/minute" in result.output
    assert "200 requests/day" in result.output


def test_package_module_entry_point_runs_cli(tmp_path: Path):
    """The installed package must support PluginForge's exact invocation form."""
    result = subprocess.run(
        [sys.executable, "-m", "soundfetch", "sources", "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert {row["name"] for row in payload["sources"]} >= {"archive", "freesound"}


def test_load_dotenv_reads_the_process_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FREESOUND_API_KEY", raising=False)
    (tmp_path / ".env").write_text("FREESOUND_API_KEY=cwd-specific-key\n")

    cli_module._load_dotenv()

    assert os.environ["FREESOUND_API_KEY"] == "cwd-specific-key"


# ---------------------------------------------------------------------------
# Archive CLI
# ---------------------------------------------------------------------------


class TestArchiveCli:
    def _patch_spec(self, monkeypatch, fake: FakeProvider):
        original = SPECS["archive"]
        patched = replace(original, build=lambda **kw: fake)
        monkeypatch.setitem(cli_module.SPECS, "archive", patched)

    def test_search_writes_manifest(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        page = SearchPage(results=[make_ref("1", name="rain")], total=1, has_more=False)
        fake = FakeProvider(pages=[page])
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        result = CliRunner().invoke(main, ["archive", "search", "rain", "-o", str(outdir)])

        assert result.exit_code == 0, result.output
        assert (outdir / "manifest.jsonl").exists()

    def test_search_reports_metadata_progress_on_stderr(self, tmp_path, monkeypatch):
        class ProgressProvider(FakeProvider):
            def search(self, params, *, progress=None):
                if progress is not None:
                    progress(1, 2)
                    progress(2, 2)
                return super().search(params, progress=progress)

        fake = ProgressProvider(
            pages=[
                SearchPage(
                    results=[replace(make_ref("1"), provider="archive")],
                    total=1,
                    has_more=False,
                )
            ]
        )
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main, ["archive", "search", "rain", "-o", str(tmp_path / "out")]
        )

        assert result.exit_code == 0, result.output
        assert "archive metadata: 1/2" in result.stderr
        assert "archive metadata: 2/2" in result.stderr

    def test_json_search_keeps_stdout_parseable_and_progress_on_stderr(
        self, tmp_path, monkeypatch
    ):
        import json

        class ProgressProvider(FakeProvider):
            def search(self, params, *, progress=None):
                if progress is not None:
                    progress(1, 1)
                return super().search(params, progress=progress)

        fake = ProgressProvider(
            pages=[SearchPage(results=[make_ref("1")], total=1, has_more=False)]
        )
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main,
            ["archive", "search", "rain", "--json", "-o", str(tmp_path / "out")],
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["ok"] is True
        assert "archive metadata: 1/1" in result.stderr

    def test_query_download_reports_metadata_progress_on_stderr(
        self, tmp_path, monkeypatch
    ):
        class ProgressProvider(FakeProvider):
            def search(self, params, *, progress=None):
                if progress is not None:
                    progress(1, 1)
                return super().search(params, progress=progress)

        fake = ProgressProvider(
            pages=[
                SearchPage(
                    results=[replace(make_ref("1"), provider="archive")],
                    total=1,
                    has_more=False,
                )
            ]
        )
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main,
            ["archive", "download", "rain", "-o", str(tmp_path / "out")],
        )

        assert result.exit_code == 0, result.output
        assert "archive metadata: 1/1" in result.stderr
        assert fake.download_calls == ["1"]

    def test_download_from_manifest_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "archive",
                "provider_id": "1",
                "name": "rain",
                "file_format": "wav",
                "status": "listed",
            },
        )

        result = CliRunner().invoke(
            main, ["archive", "download", "--manifest", str(manifest), "-o", str(outdir)]
        )

        assert result.exit_code == 0, result.output
        assert fake.download_calls == ["1"]
        assert "downloaded=1" in result.output

    def test_manifest_resume_is_reported_by_the_engine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)
        outdir = tmp_path / "out"
        outdir.mkdir()
        manifest = outdir / "manifest.jsonl"
        (outdir / "rain.wav").write_bytes(b"cached")
        append_record(
            manifest,
            {
                "provider": "archive",
                "provider_id": "1",
                "name": "rain",
                "file_format": "wav",
                "status": "downloaded",
                "local_file": "rain.wav",
            },
        )

        result = CliRunner().invoke(
            main,
            ["archive", "download", "--manifest", str(manifest), "--json", "-o", str(outdir)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["items"][0]["status"] == "skipped"
        assert fake.download_calls == []

    def test_json_download_filters_manifest_by_provider_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        for provider_id in ("1", "2", "3"):
            append_record(
                manifest,
                {
                    "provider": "archive",
                    "provider_id": provider_id,
                    "name": f"rain-{provider_id}",
                    "file_format": "wav",
                    "status": "listed",
                },
            )

        result = CliRunner().invoke(
            main,
            [
                "archive", "download", "--manifest", str(manifest),
                "--provider-id", "2", "--json", "-o", str(outdir),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["command"] == "download"
        assert payload["provider"] == "archive"
        assert payload["manifest"] == str(manifest)
        assert [item["provider_id"] for item in payload["items"]] == ["2"]
        assert payload["items"][0]["local_path"].endswith("rain-2.wav")
        assert fake.download_calls == ["2"]

    def test_json_resumed_download_reports_completed_size(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requests_mock
    ):
        outdir = tmp_path / "out"
        outdir.mkdir()
        manifest = outdir / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "archive",
                "provider_id": "1",
                "name": "rain",
                "download_url": "https://example.test/rain.wav",
                "file_format": "wav",
                "status": "listed",
            },
        )
        part = outdir / "rain.wav.part"
        part.write_bytes(b"HELLO")

        def remaining_bytes(request, context):
            assert request.headers["Range"] == "bytes=5-"
            context.status_code = 206
            return b" WORLD"

        requests_mock.get("https://example.test/rain.wav", content=remaining_bytes)

        def download_fn(ref, _dest_dir, target):
            completed_size = stream_to_file(ref.download_url, target)
            return DownloadResult(target, bytes=completed_size, status="downloaded")

        fake = FakeProvider(download_fn=download_fn)
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main,
            [
                "archive", "download", "--manifest", str(manifest),
                "--json", "-o", str(outdir),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["items"][0]["bytes"] == len(b"HELLO WORLD")
        assert (outdir / "rain.wav").read_bytes() == b"HELLO WORLD"
        latest = list(iter_latest(manifest))
        assert latest[0]["bytes"] == len(b"HELLO WORLD")

    def test_json_download_accepts_repeated_provider_ids_in_manifest_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)
        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        for provider_id in ("1", "2", "3"):
            append_record(
                manifest,
                {
                    "provider": "archive",
                    "provider_id": provider_id,
                    "name": f"rain-{provider_id}",
                    "file_format": "wav",
                    "status": "listed",
                },
            )

        result = CliRunner().invoke(
            main,
            [
                "archive", "download", "--manifest", str(manifest),
                "--provider-id", "3", "--provider-id", "1",
                "--json", "-o", str(outdir),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert [item["provider_id"] for item in payload["items"]] == ["1", "3"]
        assert fake.download_calls == ["1", "3"]

    def test_json_download_reports_missing_provider_id_without_downloading(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)
        manifest = tmp_path / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "archive",
                "provider_id": "1",
                "name": "rain",
                "file_format": "wav",
                "status": "listed",
            },
        )

        result = CliRunner().invoke(
            main,
            [
                "archive", "download", "--manifest", str(manifest),
                "--provider-id", "missing", "--json", "-o", str(tmp_path / "out"),
            ],
        )

        assert result.exit_code != 0
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"]["type"] == "ClickException"
        assert "missing" in payload["error"]["message"]
        assert fake.download_calls == []

    def test_provider_id_requires_manifest_in_json_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main,
            [
                "archive", "download", "rain", "--provider-id", "1",
                "--json", "-o", str(tmp_path / "out"),
            ],
        )

        assert result.exit_code != 0
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert "requires --manifest" in payload["error"]["message"]
        assert fake.download_calls == []

    def test_download_with_workers_parallel(self, tmp_path, monkeypatch):
        """--workers > 1 downloads every ref (completion order is parallel)."""
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        for i in range(4):
            append_record(
                manifest,
                {
                    "provider": "archive",
                    "provider_id": str(i),
                    "name": f"rain-{i}",
                    "file_format": "wav",
                    "status": "listed",
                },
            )

        result = CliRunner().invoke(
            main,
            [
                "archive", "download",
                "--manifest", str(manifest), "-o", str(outdir),
                "--workers", "2",
            ],
        )

        assert result.exit_code == 0, result.output
        assert sorted(fake.download_calls) == ["0", "1", "2", "3"]
        assert "downloaded=4" in result.output

    def test_download_with_rate_pacing(self, tmp_path, monkeypatch):
        """--rate wires a token-bucket Pacing into the download run."""
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "archive",
                "provider_id": "1",
                "name": "rain",
                "file_format": "wav",
                "status": "listed",
            },
        )

        result = CliRunner().invoke(
            main,
            [
                "archive", "download",
                "--manifest", str(manifest), "-o", str(outdir),
                "--rate", "10",
            ],
        )

        assert result.exit_code == 0, result.output
        assert fake.download_calls == ["1"]
        assert "downloaded=1" in result.output

    def test_status_reports_no_auth_required(self):
        result = CliRunner().invoke(main, ["archive", "status"])
        assert result.exit_code == 0
        assert "no configuration required" in result.output


# ---------------------------------------------------------------------------
# Freesound CLI
# ---------------------------------------------------------------------------


class TestFreesoundCli:
    def _patch_spec(self, monkeypatch, fake: FakeProvider):
        original = SPECS["freesound"]
        patched = replace(original, build=lambda **kw: fake)
        monkeypatch.setitem(cli_module.SPECS, "freesound", patched)

    def test_download_from_manifest_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "freesound",
                "provider_id": "1",
                "name": "rain",
                "file_format": "wav",
                "status": "listed",
            },
        )

        result = CliRunner().invoke(
            main, ["freesound", "download", "--manifest", str(manifest), "-o", str(outdir)]
        )

        assert result.exit_code == 0, result.output
        assert fake.download_calls == ["1"]

    def test_status_reports_missing_without_env(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("FREESOUND_API_KEY", raising=False)
        monkeypatch.delenv("FREESOUND_CLIENT_ID", raising=False)
        monkeypatch.delenv("FREESOUND_CLIENT_SECRET", raising=False)
        # Prevent the repo-root .env from being loaded during the test.
        monkeypatch.setattr("soundfetch.cli._load_dotenv", lambda: None)

        result = CliRunner().invoke(main, ["freesound", "status"])

        assert result.exit_code == 0
        assert "api_key: missing" in result.output

    def test_download_requires_query_or_manifest(self):
        result = CliRunner().invoke(main, ["freesound", "download"])
        assert result.exit_code != 0
        assert "QUERY or --manifest" in result.output

    @pytest.mark.parametrize(
        ("token", "expired", "expected"),
        [
            (True, False, {"configured": True, "expired": False}),
            (
                True,
                True,
                {
                    "configured": False,
                    "expired": True,
                    "hint": SPECS["freesound"].status_missing_hint["oauth_token_expired"],
                },
            ),
            (False, False, {"configured": False, "expired": False}),
        ],
        ids=["valid", "expired", "missing"],
    )
    def test_json_status_reports_oauth_token_configured_and_expired(
        self, monkeypatch: pytest.MonkeyPatch, token, expired, expected
    ):
        # SF-16: `oauth_token_expired` must merge into, not replace, the
        # `oauth_token` entry.
        raw = {
            "api_key": True,
            "client_id": True,
            "client_secret": True,
            "oauth_token": token and not expired,
            "oauth_token_expired": token and expired,
        }

        class StatusProvider(FakeProvider):
            def status(self):
                return dict(raw)

        self._patch_spec(monkeypatch, StatusProvider())

        result = CliRunner().invoke(main, ["freesound", "status", "--json"])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["status"]["oauth_token"] == expected
        assert payload["status"]["api_key"] == {"configured": True}

    def _patch_failing_build(self, monkeypatch):
        def build(**kw):
            raise RuntimeError("FREESOUND_API_KEY is not set.")

        original = SPECS["freesound"]
        monkeypatch.setitem(cli_module.SPECS, "freesound", replace(original, build=build))

    @pytest.mark.parametrize(
        "args",
        [["search", "x"], ["download", "x"], ["status"]],
        ids=["search", "download", "status"],
    )
    def test_errors_without_json_exit_cleanly(self, tmp_path, monkeypatch, args):
        # SF-08: no traceback; a Click "Error:" line and exit 1.
        self._patch_failing_build(monkeypatch)
        if args[0] != "status":
            args = [*args, "-o", str(tmp_path / "out")]

        result = CliRunner().invoke(main, ["freesound", *args])

        assert result.exit_code == 1
        assert isinstance(result.exception, SystemExit), result.exception
        assert "Error: FREESOUND_API_KEY is not set." in result.output

    def test_errors_in_json_mode_keep_json_shape(self, tmp_path, monkeypatch):
        self._patch_failing_build(monkeypatch)

        result = CliRunner().invoke(
            main, ["freesound", "search", "x", "-o", str(tmp_path), "--json"]
        )

        assert result.exit_code == 1
        assert json.loads(result.output) == {
            "ok": False,
            "error": {"type": "RuntimeError", "message": "FREESOUND_API_KEY is not set."},
        }

    @pytest.mark.parametrize("command", ["search", "download"])
    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_non_positive_max_results_is_a_usage_error(
        self, tmp_path, monkeypatch, command, value
    ):
        # SF-17
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        result = CliRunner().invoke(
            main,
            ["freesound", command, "x", "--max-results", value, "-o", str(tmp_path)],
        )

        assert result.exit_code == 2
        assert "--max-results" in result.output
        assert fake.search_calls == []


def test_mcp_command_without_mcp_extra_is_a_clean_error(monkeypatch):
    # SF-08: create_server() raises ImportError lazily, after the module import.
    import soundfetch.mcp as mcp_module

    def run():
        raise ImportError("MCP server requires the 'mcp' package.")

    monkeypatch.setattr(mcp_module, "run", run)

    result = CliRunner().invoke(main, ["mcp"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "soundfetch[mcp]" in result.output


def test_mcp_command_does_not_mask_unrelated_import_errors(monkeypatch):
    import soundfetch.mcp as mcp_module

    def run():
        raise ImportError("cannot import name 'thing' from 'somewhere'")

    monkeypatch.setattr(mcp_module, "run", run)

    result = CliRunner().invoke(main, ["mcp"])

    assert isinstance(result.exception, ImportError)
    assert "somewhere" in str(result.exception)


# ---------------------------------------------------------------------------
# Video CLI
# ---------------------------------------------------------------------------


class TestVideoCli:
    def _patch_spec(self, monkeypatch, fake: FakeProvider):
        original = SPECS["video"]
        patched = replace(original, build=lambda **kw: fake)
        monkeypatch.setitem(cli_module.SPECS, "video", patched)

    def test_search_writes_manifest(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        page = SearchPage(results=[make_ref("abc", name="Rain")], total=1, has_more=False)
        fake = FakeProvider(pages=[page])
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        result = CliRunner().invoke(main, ["video", "search", "rain ambience", "-o", str(outdir)])

        assert result.exit_code == 0, result.output
        assert (outdir / "manifest.jsonl").exists()

    def test_download_from_manifest_end_to_end(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        fake = FakeProvider()
        self._patch_spec(monkeypatch, fake)

        outdir = tmp_path / "out"
        manifest = outdir / "manifest.jsonl"
        append_record(
            manifest,
            {
                "provider": "video",
                "provider_id": "abc",
                "name": "Rain",
                "file_format": "m4a",
                "status": "listed",
            },
        )

        result = CliRunner().invoke(
            main, ["video", "download", "--manifest", str(manifest), "-o", str(outdir)]
        )

        assert result.exit_code == 0, result.output
        assert fake.download_calls == ["abc"]

    def test_status_reports_yt_dlp_installed_or_missing(self):
        result = CliRunner().invoke(main, ["video", "status"])
        assert result.exit_code == 0
        assert "yt_dlp:" in result.output


class TestFreesoundAuthCommand:
    def _invoke(self, tmp_path, monkeypatch, *, secret: str = "secret"):
        from soundfetch.providers.freesound.auth import OAuthClient, Token

        monkeypatch.setenv("SOUNDFETCH_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(
            OAuthClient, "run_code_flow", lambda self, **kw: Token("AT", "RT", time.time() + 86399)
        )
        return CliRunner().invoke(
            main, ["freesound", "auth", "--client-id", "cid", "--client-secret", secret]
        )

    def test_expiry_message_is_relative_seconds(self, tmp_path, monkeypatch):
        result = self._invoke(tmp_path, monkeypatch)

        assert result.exit_code == 0, result.output
        seconds = int(result.output.split("expires in ~")[1].split("s")[0])
        assert 86000 <= seconds <= 86400

    def test_no_warning_when_secret_equals_api_key(self, tmp_path, monkeypatch):
        # Freesound documents a single "Client secret/Api key" value (issue #30).
        monkeypatch.setenv("FREESOUND_API_KEY", "same")

        result = self._invoke(tmp_path, monkeypatch, secret="same")

        assert result.exit_code == 0, result.output
        assert "FREESOUND_CLIENT_SECRET looks identical" not in result.output
        assert not result.output.startswith("warning")


# ---------------------------------------------------------------------------
# Import cost: `soundfetch --help` must not pull in the network stack (SF-30a)
# ---------------------------------------------------------------------------


def _run_python(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )


def test_importing_cli_does_not_import_requests():
    proc = _run_python(
        "import sys, soundfetch.cli; "
        "heavy = sorted({'requests', 'yt_dlp', 'soundfetch.api'} & set(sys.modules)); "
        "assert not heavy, heavy"
    )
    assert proc.returncode == 0, proc.stderr


def test_lazy_package_still_exposes_public_api():
    proc = _run_python(
        "import soundfetch; "
        "assert soundfetch.__version__; "
        "missing = [n for n in soundfetch.__all__ if not hasattr(soundfetch, n)]; "
        "assert not missing, missing; "
        "assert 'freesound' in soundfetch.provider_names(); "
        "from soundfetch import search, SoundRef, refs_from_manifest; "
        "import soundfetch.api as api; assert soundfetch.search is api.search; "
        "assert set(soundfetch.__all__) <= set(dir(soundfetch))"
    )
    assert proc.returncode == 0, proc.stderr


def test_lazy_package_raises_attribute_error_for_unknown_names():
    import soundfetch

    with pytest.raises(AttributeError, match="no_such_name"):
        soundfetch.no_such_name  # noqa: B018


# ---------------------------------------------------------------------------
# --json covers Click usage errors and `freesound auth` (SF-29)
# ---------------------------------------------------------------------------


def _json_usage_error(args: list[str]) -> dict:
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2, (result.stdout, result.stderr)
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert set(payload["error"]) == {"type", "message"}
    return payload["error"]


@pytest.mark.parametrize(
    "args, err_type, needle",
    [
        (["--json", "freesound", "search"], "MissingParameter", "Missing argument 'QUERY'"),
        (["--json", "freesound", "search", "x", "--bogus"], "NoSuchOption", "--bogus"),
        (["freesound", "search", "x", "--json", "--bogus"], "NoSuchOption", "--bogus"),
        (["--json", "freesound", "search", "x", "--license", "nope"], "BadParameter", "--license"),
        (["--json", "nosuch"], "UsageError", "No such command 'nosuch'"),
        (["--json", "--bogus"], "NoSuchOption", "--bogus"),
        (["--json"], "UsageError", "Missing command"),
        (["mcp", "--json"], "NoSuchOption", "--json"),
    ],
)
def test_json_mode_reports_usage_errors_as_json(args, err_type, needle):
    error = _json_usage_error(args)

    # Exact subclass names vary by Click version (8.5 adds NoSuchCommand).
    import click

    raised = getattr(click.exceptions, error["type"])
    assert issubclass(raised, getattr(click.exceptions, err_type))
    assert needle in error["message"]


def test_usage_errors_without_json_are_unchanged():
    result = CliRunner().invoke(main, ["freesound", "search"])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == (
        "Usage: main freesound search [OPTIONS] QUERY\n"
        "Try 'main freesound search --help' for help.\n\n"
        "Error: Missing argument 'QUERY'.\n"
    )


def test_json_after_double_dash_is_not_json_mode():
    result = CliRunner().invoke(main, ["nosuch", "--", "--json"])

    assert result.exit_code == 2
    assert result.stdout == ""
    assert "No such command" in result.stderr


class TestFreesoundAuthJson:
    def _invoke(self, tmp_path, monkeypatch, args, *, flow=None):
        from soundfetch.providers.freesound.auth import OAuthClient, Token

        def default_flow(self, **kw):
            print("Opening your browser to authorize soundfetch:")  # like the real flow
            return Token("AT", "RT", time.time() + 86399)

        monkeypatch.setenv("SOUNDFETCH_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(OAuthClient, "run_code_flow", flow or default_flow)
        return CliRunner().invoke(main, args)

    @pytest.mark.parametrize(
        "args",
        [
            ["--json", "freesound", "auth", "--client-id", "c", "--client-secret", "s"],
            ["freesound", "auth", "--client-id", "c", "--client-secret", "s", "--json"],
        ],
    )
    def test_success_is_a_json_envelope(self, tmp_path, monkeypatch, args):
        result = self._invoke(tmp_path, monkeypatch, args)

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["action"] == "authorize"
        assert payload["token_path"] == str(tmp_path / "freesound.json")
        assert 86000 <= payload["expires_in"] <= 86400
        # The flow's progress chatter goes to stderr, not into the JSON.
        assert "Opening your browser" in result.stderr

    def test_refresh_success_is_a_json_envelope(self, tmp_path, monkeypatch):
        from soundfetch.providers.freesound.auth import OAuthClient, Token

        monkeypatch.setattr(
            OAuthClient, "get_token", lambda self, **kw: Token("AT", "RT", time.time() + 100)
        )
        result = self._invoke(
            tmp_path,
            monkeypatch,
            ["--json", "freesound", "auth", "--client-id", "c", "--client-secret", "s", "--refresh"],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["action"] == "refresh"
        assert payload["token_path"] == str(tmp_path / "freesound.json")

    def test_auth_failure_is_a_json_error(self, tmp_path, monkeypatch):
        from soundfetch.providers.freesound.auth import AuthError

        def boom(self, **kw):
            raise AuthError("authorization failed: access_denied")

        result = self._invoke(
            tmp_path,
            monkeypatch,
            ["--json", "freesound", "auth", "--client-id", "c", "--client-secret", "s"],
            flow=boom,
        )

        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "ok": False,
            "error": {"type": "AuthError", "message": "authorization failed: access_denied"},
        }

    def test_missing_credentials_is_a_json_usage_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FREESOUND_CLIENT_ID", raising=False)
        monkeypatch.delenv("FREESOUND_CLIENT_SECRET", raising=False)
        monkeypatch.chdir(tmp_path)  # no stray .env

        error = _json_usage_error(["--json", "freesound", "auth"])

        assert error["type"] == "UsageError"
        assert "FREESOUND_CLIENT_ID" in error["message"]

    def test_text_output_is_unchanged_without_json(self, tmp_path, monkeypatch):
        result = self._invoke(
            tmp_path, monkeypatch, ["freesound", "auth", "--client-id", "c", "--client-secret", "s"]
        )

        assert result.exit_code == 0
        assert result.stdout.startswith("Opening your browser to authorize soundfetch:\n")
        assert f"authorized; token cached at {tmp_path / 'freesound.json'}" in result.stdout
