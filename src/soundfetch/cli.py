"""soundfetch CLI — spec-driven click wrapper over the soundfetch API.

Commands are generated from a small per-provider ``ProviderSpec``, so
adding a source is one spec entry instead of a copy-pasted command group.
Provider imports stay inside the ``build`` callables so
``soundfetch --help`` never imports requests / yt-dlp.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import click

from . import __version__

log = logging.getLogger(__name__)

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


# ---------------------------------------------------------------------------
# ProviderSpec — declarative per-provider config for the CLI factory
# ---------------------------------------------------------------------------

_DOWNLOAD_CONTROL = ("resume", "overwrite", "rate_delay", "rate", "workers", "fail_fast")


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    help: str
    default_outdir: str
    # Lazy provider factory: **opts → Provider (imports happen inside).
    build: Callable[..., Any]
    # Generic filter flags this provider supports (subset of common set).
    filters: tuple[str, ...] = ("license",)
    # Extra flags present only on `search` (e.g. sort, with_descriptors).
    search_only: tuple[str, ...] = ()
    # Extra flags present only on `download` (e.g. mode, quality, format).
    download_only: tuple[str, ...] = ()
    # Restrict --license to a Choice; None → free-form string.
    license_choices: tuple[str, ...] | None = None
    # Status display config.
    status_labels: dict[str, str] = field(default_factory=dict)
    status_missing_hint: dict[str, str] = field(default_factory=dict)
    status_hint: str = ""
    # Extra click commands attached to this provider group (e.g. auth).
    extra_commands: dict[str, click.Command] = field(default_factory=dict)
    # Optional help overrides.
    search_help: str | None = None
    download_help: str = (
        "Download sounds: from a QUERY, or from --manifest FILE."
    )
    license_help: str | None = None


# ---------------------------------------------------------------------------
# Central option definitions (name → click.Option kwargs)
# ---------------------------------------------------------------------------

OPTION_DEFS: dict[str, dict[str, Any]] = {
    "license": {"multiple": True, "help": "License short code (repeatable)."},
    "duration": {"help": "Raw Solr range, e.g. '[1 TO 30]'."},
    "tag": {"multiple": True, "help": "Require this tag (repeatable)."},
    "category": {"multiple": True, "help": "Media category (repeatable)."},
    "source": {"multiple": True, "help": "Upstream source (repeatable)."},
    "extension": {"multiple": True, "help": "File extension (repeatable)."},
    "length": {
        "multiple": True,
        "type": click.Choice(["shortest", "short", "medium", "long"]),
        "help": "Openverse duration bucket (repeatable).",
    },
    "gen_ai": {
        "type": click.Choice(["allow", "deny", "unspecified", "any"]),
        "help": "Filter by Freesound gen_ai_preference.",
    },
    "raw_filter": {"help": "Pass-through filter clause (advanced)."},
    "sort": {"help": "Sort order (provider-specific)."},
    "page_size": {
        "default": 50,
        "show_default": True,
        "type": click.INT,
        "help": "Results per page.",
    },
    "max_results": {
        "default": None,
        "type": click.IntRange(min=1),
        "help": "Stop after N results (default: all pages).",
    },
    "manifest": {
        "type": click.Path(),
        "help": "Download from this manifest file instead of a QUERY.",
    },
    "provider_id": {
        "flags": ["--provider-id"],
        "multiple": True,
        "help": "Download only this provider id from --manifest (repeatable).",
    },
    "resume": {
        "flags": ["--resume/--no-resume"],
        "is_flag": True,
        "default": True,
        "show_default": True,
        "help": "Skip sounds already downloaded in the manifest.",
    },
    "overwrite": {"is_flag": True, "help": "Re-download even if present."},
    "rate_delay": {
        "default": 0.5,
        "show_default": True,
        "type": click.FLOAT,
        "help": "Seconds between requests.",
    },
    "rate": {
        "default": None,
        "type": click.FLOAT,
        "help": "Max requests/sec via token-bucket pacing (overrides --rate-delay).",
    },
    "workers": {
        "default": 1,
        "show_default": True,
        "type": click.INT,
        "help": "Parallel download threads (default 1 = sequential).",
    },
    "fail_fast": {"is_flag": True, "help": "Stop at the first download error."},
    "mode": {
        "type": click.Choice(["preview", "original"]),
        "default": "preview",
        "show_default": True,
        "help": "Download previews or OAuth2-only originals.",
    },
    "quality": {
        "type": click.Choice(["hq", "lq"]),
        "default": "hq",
        "show_default": True,
        "help": "Preview quality.",
    },
    "format": {
        "type": click.Choice(["mp3", "ogg"]),
        "default": "mp3",
        "show_default": True,
        "help": "Preview format.",
    },
    "with_descriptors": {
        "help": "Comma list, e.g. bpm,pitch,spectral_centroid.",
    },
    "json": {"is_flag": True, "help": "Emit JSON on stdout."},
}


# ---------------------------------------------------------------------------
# Provider build functions (lazy imports inside each)
# ---------------------------------------------------------------------------


def _build_freesound(**opts: Any):
    from .providers.freesound.provider import FreesoundProvider

    return FreesoundProvider(
        mode=opts.get("mode", "preview"),
        preview_quality=opts.get("quality", "hq"),
        preview_format=opts.get("format", "mp3"),
    )


def _build_archive(**opts: Any):
    from .providers.archive.provider import ArchiveProvider

    return ArchiveProvider()


def _build_video(**opts: Any):
    from .providers.video.provider import VideoProvider

    return VideoProvider()


def _build_openverse(**opts: Any):
    from .providers.openverse.provider import OpenverseProvider

    return OpenverseProvider()


# ---------------------------------------------------------------------------
# Freesound-only auth command (genuinely provider-specific)
# ---------------------------------------------------------------------------


@click.command("auth", help="Run the Freesound OAuth2 browser flow (needed for original downloads).")
@click.option("--client-id", "client_id", default=None, envvar="FREESOUND_CLIENT_ID")
@click.option("--client-secret", "client_secret", default=None, envvar="FREESOUND_CLIENT_SECRET")
@click.option("--redirect-uri", "redirect_uri", default="http://localhost:8765/callback", show_default=True)
@click.option("--refresh", is_flag=True, help="Force token refresh (ignore cached token).")
@click.option("--json", "json_mode", is_flag=True, help="Emit JSON on stdout.")
@click.pass_context
def freesound_auth(
    ctx: click.Context,
    client_id: str | None,
    client_secret: str | None,
    redirect_uri: str,
    refresh: bool,
    json_mode: bool,
) -> None:
    from .providers.freesound.auth import AuthError, OAuthClient, TokenStore, DEFAULT_CONFIG_DIR

    if not client_id or not client_secret:
        raise click.UsageError(
            "FREESOUND_CLIENT_ID and FREESOUND_CLIENT_SECRET are required. "
            "Set them as env vars, in .env, or via --client-id/--client-secret."
        )
    config_dir = Path(os.environ.get("SOUNDFETCH_CONFIG_DIR", DEFAULT_CONFIG_DIR))
    store = TokenStore(config_dir / "freesound.json")
    client = OAuthClient(client_id, client_secret, redirect_uri=redirect_uri, store=store)
    json_mode = json_mode or bool((ctx.find_root().obj or {}).get("json"))
    try:
        if json_mode:
            # The browser flow prints progress; keep stdout for the JSON.
            with contextlib.redirect_stdout(sys.stderr):
                token = client.get_token(refresh=True) if refresh else client.run_code_flow()
        elif refresh:
            client.get_token(refresh=True)
            click.echo(f"token refreshed and cached at {store.path}")
        else:
            token = client.run_code_flow()
            click.echo(f"authorized; token cached at {store.path} (expires in ~{max(0, int(token.expires_at - time.time()))}s)")
    except AuthError as exc:
        if json_mode:
            _json_error(exc)
        raise click.ClickException(str(exc))
    if json_mode:
        _emit_json(
            {
                "ok": True,
                "action": "refresh" if refresh else "authorize",
                "token_path": str(store.path),
                "expires_in": max(0, int(token.expires_at - time.time())),
            }
        )


# ---------------------------------------------------------------------------
# ProviderSpec instances
# ---------------------------------------------------------------------------

SPECS: dict[str, ProviderSpec] = {
    "freesound": ProviderSpec(
        name="freesound",
        help="Freesound.org source.",
        default_outdir="./freesound-out",
        build=_build_freesound,
        filters=("license", "duration", "tag", "gen_ai", "raw_filter"),
        search_only=("sort", "with_descriptors"),
        download_only=("mode", "quality", "format"),
        license_choices=("cc0", "cc-by", "cc-by-sa", "cc-by-nc", "any"),
        search_help="Search Freesound and write a manifest (no downloads).",
        status_labels={
            "api_key": "api_key",
            "client_id": "client_id",
            "client_secret": "client_secret",
            "oauth_token": "oauth_token",
            "oauth_token_expired": "oauth_token",
        },
        status_missing_hint={
            "oauth_token_expired": "cached token is expired — run `soundfetch freesound auth --refresh`",
        },
        extra_commands={"auth": freesound_auth},
    ),
    "archive": ProviderSpec(
        name="archive",
        help="Internet Archive source.",
        default_outdir="./archive-out",
        build=_build_archive,
        filters=("license", "tag", "raw_filter"),
        search_only=("sort",),
        license_choices=("cc0", "cc-by", "cc-by-sa", "cc-by-nc", "any"),
        search_help="Search Internet Archive and write a manifest (no downloads).",
        status_hint="no configuration required (Internet Archive downloads need no auth)",
    ),
    "openverse": ProviderSpec(
        name="openverse",
        help="Openverse openly licensed audio index.",
        default_outdir="./openverse-out",
        build=_build_openverse,
        filters=("license", "category", "source", "extension", "length"),
        license_choices=(
            "cc0", "cc-by", "cc-by-sa", "cc-by-nc", "cc-by-nd",
            "cc-by-nc-sa", "cc-by-nc-nd", "pdm", "any",
        ),
        search_help="Search Openverse audio and write a manifest (no downloads).",
        status_hint=(
            "no configuration required; anonymous API limit is currently "
            "20 requests/minute and 200 requests/day"
        ),
    ),
    "video": ProviderSpec(
        name="video",
        help="Video source (yt-dlp-based) — audio-only extraction from a URL or search.",
        default_outdir="./video-out",
        build=_build_video,
        filters=("license",),
        license_choices=("cc-by", "any"),
        search_help=(
            "Search or resolve videos and write a manifest (no downloads).\n\n"
            "QUERY is either a search term (searched on YouTube) or a video, "
            "playlist, or channel URL."
        ),
        license_help=(
            "Best-effort only: YouTube's license field is free text, not an enum, "
            "so only 'cc-by' is actually checked."
        ),
        status_labels={"yt_dlp_installed": "yt_dlp"},
        status_missing_hint={
            "yt_dlp_installed": 'run `pip install "soundfetch[video]"`'
        },
    ),
}


# ---------------------------------------------------------------------------
# Click option / argument factories
# ---------------------------------------------------------------------------


def _opt(spec: ProviderSpec, name: str) -> click.Option:
    defs = dict(OPTION_DEFS[name])
    flags: list[str] = defs.pop("flags", [f"--{name.replace('_', '-')}"])
    # Per-spec overrides.
    if name == "license":
        if spec.license_choices:
            defs["type"] = click.Choice(spec.license_choices)
        if spec.license_help:
            defs["help"] = spec.license_help
    return click.Option(flags, **defs)


def _make_params(spec: ProviderSpec, kind: str) -> list[click.Parameter]:
    params: list[click.Parameter] = [
        click.Argument(
            ["query"],
            required=(kind == "search"),
            metavar="QUERY",
        ),
        click.Option(
            ["-o", "--outdir"],
            default=spec.default_outdir,
            show_default=True,
            type=click.Path(),
            help="Output directory.",
        ),
    ]
    if kind == "download":
        params.append(_opt(spec, "manifest"))
        params.append(_opt(spec, "provider_id"))
    # Generic filter flags.
    for fname in spec.filters:
        params.append(_opt(spec, fname))
    # Provider-specific extra flags.
    if kind == "search":
        for fname in spec.search_only:
            params.append(_opt(spec, fname))
    else:
        for fname in spec.download_only:
            params.append(_opt(spec, fname))
        for fname in _DOWNLOAD_CONTROL:
            params.append(_opt(spec, fname))
    # Common paging options (order: page_size then max_results for search,
    # reversed for download to match historical CLI feel).
    if kind == "search":
        params.append(_opt(spec, "page_size"))
        params.append(_opt(spec, "max_results"))
        # Machine-readable output — search only (download stays human).
        params.append(_opt(spec, "json"))
    else:
        params.append(_opt(spec, "max_results"))
        params.append(_opt(spec, "page_size"))
        params.append(_opt(spec, "json"))
    return params


# ---------------------------------------------------------------------------
# Generic command bodies (shared by every provider)
# ---------------------------------------------------------------------------


def _json_enabled(ctx: click.Context | None, opts: dict[str, Any]) -> bool:
    """True when --json was given on the subcommand or the root group."""
    return bool(opts.get("json")) or bool(ctx and ctx.obj.get("json"))


def _emit_json(payload: dict[str, Any]) -> None:
    click.echo(json.dumps(payload, indent=2, default=str))


def _error_payload(error_type: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"type": error_type, "message": message}}


def _json_error(exc: BaseException) -> None:
    """Emit a ``{"ok": false, "error": {...}}`` payload and exit nonzero."""
    click.echo(json.dumps(_error_payload(type(exc).__name__, str(exc)), indent=2))
    sys.exit(getattr(exc, "exit_code", 1))


def _args_want_json(args: list[str]) -> bool:
    """True when ``--json`` appears among *args* before any ``--`` separator.

    Usage errors can fire before Click has parsed ``--json`` into a param
    (or on a command that doesn't define it), so the raw tokens decide.
    """
    if "--" in args:
        args = args[: args.index("--")]
    return "--json" in args


class _JsonUsageError(click.UsageError):
    """A usage error that Click's standalone handler shows as the JSON envelope."""

    def __init__(self, original: click.UsageError) -> None:
        super().__init__(original.message, original.ctx)  # exit_code stays 2
        self.original = original

    def show(self, file: Any = None) -> None:
        payload = _error_payload(type(self.original).__name__, self.original.format_message())
        click.echo(json.dumps(payload, indent=2))


# Click >= 8.2 raises this to print help for a bare group; keep that as help.
_NO_ARGS_IS_HELP = getattr(click.exceptions, "NoArgsIsHelpError", ())


class _JsonAwareGroup(click.Group):
    """Root group: with ``--json``, Click usage errors become the JSON envelope.

    Exit code stays 2; without ``--json`` Click's own text output is untouched.
    """

    _META_KEY = "soundfetch.json_args"

    @staticmethod
    def _convert(exc: click.UsageError, wants_json: bool) -> click.UsageError:
        if not wants_json or isinstance(exc, (_JsonUsageError, _NO_ARGS_IS_HELP)):
            return exc
        return _JsonUsageError(exc)

    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: click.Context | None = None,
        **extra: Any,
    ) -> click.Context:
        wants_json = _args_want_json(list(args))
        try:
            ctx = super().make_context(info_name, args, parent=parent, **extra)
        except click.UsageError as exc:
            converted = self._convert(exc, wants_json)
            if converted is exc:
                raise
            raise converted from exc
        ctx.meta[self._META_KEY] = wants_json
        return ctx

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except click.UsageError as exc:
            wants_json = bool(ctx.meta.get(self._META_KEY)) or bool((ctx.obj or {}).get("json"))
            converted = self._convert(exc, wants_json)
            if converted is exc:
                raise
            raise converted from exc


def _search_extra(spec: ProviderSpec, opts: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {"page": 1}
    desc = opts.get("with_descriptors")
    if desc:
        extra["with_descriptors"] = [
            d.strip() for d in desc.split(",") if d.strip()
        ]
    return extra


def _provider_progress(name: str):
    if name != "archive":
        return None
    return lambda completed, total: click.echo(
        f"archive metadata: {completed}/{total}", err=True
    )


def _run_search(name: str, ctx: click.Context | None, **opts: Any) -> None:
    from . import api

    spec = SPECS[name]
    outdir = Path(opts["outdir"])
    manifest = outdir / "manifest.jsonl"
    json_mode = _json_enabled(ctx, opts)

    try:
        provider = spec.build(**opts)
        refs = api.search(
            opts["query"],
            provider=spec.name,
            providers={spec.name: provider},
            license=opts.get("license"),
            duration=opts.get("duration"),
            tag=opts.get("tag"),
            category=opts.get("category"),
            source=opts.get("source"),
            extension=opts.get("extension"),
            length=opts.get("length"),
            gen_ai=opts.get("gen_ai"),
            raw_filter=opts.get("raw_filter"),
            sort=opts.get("sort"),
            page_size=opts["page_size"],
            max_results=opts["max_results"],
            extra=_search_extra(spec, opts),
            provider_progress=_provider_progress(spec.name),
            # Suppress the "page N:" progress lines in JSON mode — they'd
            # corrupt stdout.
            on_page=(
                None
                if json_mode
                else lambda result, page: click.echo(
                    f"page {page}: {len(result.results)} results (total {result.total})"
                )
            ),
        )
        api.save_search(refs, manifest)
    except click.ClickException as exc:
        if json_mode:
            _json_error(exc)
        raise
    except Exception as exc:
        if json_mode:
            _json_error(exc)
        raise click.ClickException(str(exc)) from exc

    payload: dict[str, Any] = {
        "ok": True,
        "command": "search",
        "provider": spec.name,
        "query": opts["query"],
        "manifest": str(manifest),
        "count": len(refs),
        "results": [asdict(r) for r in refs],
    }
    if json_mode:
        _emit_json(payload)
        return
    click.echo(f"wrote {len(refs)} sound references to {manifest}")


def _run_download(name: str, ctx: click.Context | None, **opts: Any) -> None:
    from . import api

    spec = SPECS[name]
    outdir = Path(opts["outdir"])
    manifest_arg: str | None = opts.get("manifest")
    manifest = Path(manifest_arg) if manifest_arg else outdir / "manifest.jsonl"
    query: str | None = opts.get("query")
    selected_ids = tuple(str(value) for value in opts.get("provider_id", ()))
    json_mode = _json_enabled(ctx, opts)

    if selected_ids and not manifest_arg:
        exc = click.UsageError("--provider-id requires --manifest")
        if json_mode:
            _json_error(exc)
        raise exc

    try:
        provider = spec.build(**opts)

        if query:
            refs = api.search(
                query,
                provider=spec.name,
                providers={spec.name: provider},
                license=opts.get("license"),
                duration=opts.get("duration"),
                tag=opts.get("tag"),
                category=opts.get("category"),
                source=opts.get("source"),
                extension=opts.get("extension"),
                length=opts.get("length"),
                gen_ai=opts.get("gen_ai"),
                raw_filter=opts.get("raw_filter"),
                page_size=opts["page_size"],
                max_results=opts["max_results"],
                extra=_search_extra(spec, opts),
                provider_progress=_provider_progress(spec.name),
            )
            if not manifest_arg:
                api.save_search(refs, manifest)
            if not json_mode:
                click.echo(f"found {len(refs)} sounds")
        elif manifest_arg:
            # Let the engine/provider decide whether the requested download
            # variant is already complete.  Prefiltering here cannot
            # distinguish, for example, a Freesound preview from an original.
            refs = api.refs_from_manifest(manifest, skip_downloaded=False)
            if selected_ids:
                wanted = set(selected_ids)
                refs = [ref for ref in refs if ref.provider_id in wanted]
                found = {ref.provider_id for ref in refs}
                missing = [value for value in selected_ids if value not in found]
                if missing:
                    raise click.ClickException(
                        "provider id(s) not found in manifest: " + ", ".join(missing)
                    )
            if not json_mode:
                click.echo(f"loaded {len(refs)} sounds from {manifest}")
        else:
            raise click.UsageError("provide a QUERY or --manifest FILE")

        pacing = None
        rate = opts.get("rate")
        if rate:
            from .core.pacing import Pacing

            pacing = Pacing(rates={spec.name: float(rate)})

        results = api.download(
            refs,
            dest_dir=outdir,
            manifest=manifest,
            resume=opts["resume"],
            overwrite=opts["overwrite"],
            fail_fast=opts["fail_fast"],
            rate_delay=opts["rate_delay"],
            workers=opts["workers"],
            pacing=pacing,
            providers={spec.name: provider},
        )
    except (click.ClickException, click.UsageError) as exc:
        if json_mode:
            _json_error(exc)
        raise
    except Exception as exc:
        if json_mode:
            _json_error(exc)
        raise click.ClickException(str(exc)) from exc

    if json_mode:
        _emit_json(
            {
                "ok": all(result.status != "error" for result in results),
                "command": "download",
                "provider": spec.name,
                "manifest": str(manifest),
                "items": [
                    {
                        "provider": ref.provider,
                        "provider_id": ref.provider_id,
                        "status": result.status,
                        "local_path": str(result.local_path),
                        "bytes": result.bytes,
                        "checksum": result.checksum,
                        "error": result.error,
                    }
                    for ref, result in zip(refs, results)
                ],
            }
        )
        if any(result.status == "error" for result in results):
            raise click.exceptions.Exit(1)
        return

    _report_downloads(results)


def _run_status(name: str, ctx: click.Context | None, **opts: Any) -> None:
    spec = SPECS[name]
    json_mode = _json_enabled(ctx, opts)

    try:
        if spec.status_hint:
            payload: dict[str, Any] = {
                "ok": True,
                "provider": name,
                "hint": spec.status_hint,
            }
            human = spec.status_hint
        else:
            provider = spec.build()
            status: dict[str, Any] = {}
            lines: list[str] = []
            for key, present in provider.status().items():
                label = spec.status_labels.get(key, key)
                entry = status.setdefault(label, {})
                if key.endswith("_expired"):
                    # Inverted signal: True means "bad". Shown as `expired`
                    # and merged into the base key's entry (which may share
                    # this label) rather than replacing it.
                    entry["expired"] = bool(present)
                    if present:
                        entry["configured"] = False
                        hint = spec.status_missing_hint.get(key)
                        if hint:
                            entry["hint"] = hint
                        lines.append(f"{label}: expired" + (f" ({hint})" if hint else ""))
                    continue
                entry["configured"] = bool(present) and not entry.get("expired", False)
                if present:
                    lines.append(f"{label}: configured")
                else:
                    hint = spec.status_missing_hint.get(key)
                    if hint:
                        entry["hint"] = hint
                    lines.append(f"{label}: missing" + (f" ({hint})" if hint else ""))
            payload = {"ok": True, "provider": name, "status": status}
            human = "\n".join(lines)
    except Exception as exc:
        if json_mode:
            _json_error(exc)
        raise click.ClickException(str(exc)) from exc

    if json_mode:
        _emit_json(payload)
    else:
        click.echo(human)


def _report_downloads(results) -> None:
    ok = sum(1 for r in results if r.status == "downloaded")
    skipped = sum(1 for r in results if r.status == "skipped")
    failed = sum(1 for r in results if r.status == "error")
    click.echo(f"downloaded={ok} skipped={skipped} failed={failed}")
    if failed:
        sys.exit(1)


# ---------------------------------------------------------------------------
# Group / command factory
# ---------------------------------------------------------------------------


def _make_group(spec: ProviderSpec) -> click.Group:
    group = click.Group(name=spec.name, help=spec.help)

    search_help = spec.search_help or (
        f"Search {spec.name} and write a manifest (no downloads)."
    )
    group.add_command(
        click.Command(
            name="search",
            params=_make_params(spec, "search"),
            # click.pass_context injects the subcommand context so a root-level
            # --json reaches _run_search even when the flag is placed before
            # the provider group (e.g. `soundfetch --json freesound search`).
            callback=click.pass_context(
                lambda ctx, _n=spec.name, **o: _run_search(_n, ctx, **o)
            ),
            help=search_help,
        )
    )
    group.add_command(
        click.Command(
            name="download",
            params=_make_params(spec, "download"),
            callback=click.pass_context(
                lambda ctx, _n=spec.name, **o: _run_download(_n, ctx, **o)
            ),
            help=spec.download_help,
        )
    )
    group.add_command(
        click.Command(
            name="status",
            params=[_opt(spec, "json")],
            callback=click.pass_context(
                lambda ctx, _n=spec.name, **o: _run_status(_n, ctx, **o)
            ),
            help="Show what's configured for this source.",
        )
    )
    for cmd_name, cmd in spec.extra_commands.items():
        group.add_command(cmd)
    return group


# ---------------------------------------------------------------------------
# Root CLI
# ---------------------------------------------------------------------------


def _load_dotenv() -> None:
    """Load .env from cwd if present (best-effort)."""
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=Path.cwd() / ".env")
    except ImportError:
        pass


@click.group(cls=_JsonAwareGroup, context_settings=CONTEXT_SETTINGS)
@click.version_option(version=__version__)
@click.option("--verbose", is_flag=True, help="Debug logging.")
@click.option("--json", "json_mode", is_flag=True, help="Emit JSON on stdout.")
@click.pass_context
def main(ctx: click.Context, verbose: bool, json_mode: bool) -> None:
    """soundfetch: batch sound/data collection across the internet."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    ctx.ensure_object(dict)
    _load_dotenv()
    ctx.obj["verbose"] = verbose
    ctx.obj["json"] = json_mode


@main.group("manifest")
def manifest_group() -> None:
    """Inspect append-only Soundfetch manifests."""


@manifest_group.command("report")
@click.argument(
    "manifest",
    type=click.Path(dir_okay=False, path_type=Path),
)
@click.option(
    "--dest-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Base directory for downloaded files (default: manifest directory).",
)
@click.option("--json", "json_mode", is_flag=True, help="Emit JSON on stdout.")
@click.pass_context
def manifest_report(
    ctx: click.Context,
    manifest: Path,
    dest_dir: Path | None,
    json_mode: bool,
) -> None:
    """Report dataset health and provenance gaps for MANIFEST."""
    from .report import build_manifest_report

    json_mode = json_mode or bool(ctx.find_root().obj.get("json"))
    try:
        report = build_manifest_report(manifest, dest_dir=dest_dir)
    except Exception as exc:
        if json_mode:
            _json_error(exc)
        raise click.ClickException(str(exc)) from exc

    payload = {
        "ok": True,
        "command": "manifest-report",
        "manifest": str(manifest),
        **report,
    }
    if json_mode:
        _emit_json(payload)
        return

    records = report["records"]
    downloads = report["downloads"]
    provenance = report["provenance"]
    click.echo(
        "records: "
        f"effective={records['effective']} valid={records['valid']} "
        f"superseded={records['superseded']} invalid={records['invalid']}"
    )
    click.echo(f"status: {_format_counts(report['status_counts'])}")
    click.echo(f"providers: {_format_counts(report['provider_counts'])}")
    click.echo(f"licenses: {_format_counts(report['license_counts'])}")
    click.echo(
        "downloads: "
        f"count={downloads['count']} bytes={downloads['bytes']} "
        f"duration_seconds={downloads['duration_seconds']} "
        f"duration_known={downloads['duration_known']} "
        f"duration_unknown={downloads['duration_unknown']}"
    )
    click.echo(
        "gaps: "
        f"missing_local_files={downloads['missing_local_files']} "
        f"missing_checksums={downloads['missing_checksums']} "
        f"missing_license={provenance['missing_license']} "
        f"missing_source_url={provenance['missing_source_url']}"
    )


def _format_counts(counts: dict[str, int]) -> str:
    return ", ".join(f"{key}={value}" for key, value in counts.items()) or "none"


@main.command("sources")
@click.option("--json", "json_mode", is_flag=True, help="Emit JSON on stdout.")
@click.pass_context
def sources(ctx: click.Context, json_mode: bool) -> None:
    """List registered providers."""
    from .core.provider import provider_names as _provider_names

    json_mode = json_mode or bool(ctx.obj.get("json"))
    sources = [
        {"name": name, "help": SPECS[name].help if name in SPECS else ""}
        for name in _provider_names()
    ]
    if json_mode:
        _emit_json({"ok": True, "sources": sources})
        return
    for source in sources:
        click.echo(f"{source['name']} — {source['help']}" if source["help"] else source["name"])


@main.command("mcp")
def mcp() -> None:
    """Run the soundfetch MCP server over stdio.

    Exposes ``search_sounds``, ``download_manifest``, ``check_provider_status``,
    and ``list_sources`` as Model Context Protocol tools for agents.
    Requires ``pip install "soundfetch[mcp]"``.
    """
    try:
        from .mcp import run
    except ImportError as exc:
        raise click.ClickException(
            'the MCP server requires the "mcp" package — '
            'install it with `pip install "soundfetch[mcp]"`'
        ) from exc
    from .mcp import MCP_SDK_MISSING

    try:
        run()
    except ImportError as exc:
        # create_server() imports the mcp SDK lazily, so a missing extra
        # surfaces here rather than at module import. Any other ImportError
        # is a real bug and must keep its traceback.
        if not str(exc).startswith(MCP_SDK_MISSING):
            raise
        raise click.ClickException(
            'the MCP server requires the "mcp" package — '
            'install it with `pip install "soundfetch[mcp]"`'
        ) from exc


# Register provider groups.
for _name, _spec in SPECS.items():
    main.add_command(_make_group(_spec))

if __name__ == "__main__":
    main()
