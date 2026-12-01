# Changelog

Soundfetch follows semantic versioning for its public CLI, Python API, manifest,
and machine-readable tool contracts.

## Unreleased

### Fixed

- `soundfetch freesound auth` uses PKCE (`S256`), which Freesound now
  requires. Before this, the flow failed with `invalid_request` (#30).
- Authorization errors include Freesound's `error_description`.
- `soundfetch freesound auth --refresh` now uses the cached refresh token
  instead of always failing.
- A refresh response without a new `refresh_token` keeps the cached one
  instead of dropping it.
- The `auth` success message shows the seconds until the token expires,
  not a raw timestamp.

### Removed

- The warning when `FREESOUND_CLIENT_SECRET` matches `FREESOUND_API_KEY`.
  Freesound uses one "Client secret/Api key" value for both.

### Security

- The OAuth flow sends a random `state` and rejects callbacks where it is
  missing or does not match.
- The localhost callback page escapes text from the callback query.

## 0.5.0 - 2026-10-17

### Breaking

- MCP tools return native structured objects instead of JSON-encoded strings.
  Clients that called `json.loads()` on a tool result must stop doing so.
- `search_sounds` and `check_provider_status` default to credential-free
  Openverse instead of Freesound. Pass `provider="freesound"` explicitly to
  keep the previous default behavior.

### Added

- `report_manifest` exposes read-only dataset health to MCP clients.
- `download_manifest` accepts reviewed provider IDs for selected downloads.
- `search_sounds` exposes the shared license, duration, tag, category,
  source, extension, length, generative-AI preference, and sort filters.

### Changed

- `search_sounds` returns a concise, selection-oriented result by default;
  pass `include_metadata=true` for the complete provider metadata mapping.

## 0.4.0 - 2026-09-01

- First tagged public-beta candidate with Openverse, Freesound, Internet
  Archive, and optional video providers.
- Added append-only manifest reporting, resumable downloads, structured CLI
  output, Python and MCP interfaces, attribution export, and WebDataset export.
