"""soundfetch: batch sound/data collection across the internet.

The public Python API lives in :mod:`soundfetch.api` and is re-exported
here for convenience::

    import soundfetch

    refs = soundfetch.search("piano", provider="freesound", license="cc0")
    soundfetch.save_search(refs, "out/manifest.jsonl")
    soundfetch.download(refs, dest_dir="out/")
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import (
        DownloadResult,
        Provider,
        SearchParams,
        SoundRef,
        download,
        iter_latest,
        latest_by_sound,
        provider_names,
        read_records,
        ref_record,
        refs_from_manifest,
        save_search,
        search,
    )

__version__ = "0.5.0"

__all__ = [
    # Types
    "SearchParams",
    "SoundRef",
    "DownloadResult",
    "Provider",
    "provider_names",
    # Functional API
    "search",
    "download",
    "save_search",
    "refs_from_manifest",
    # Manifest readers (dataset-index use case)
    "read_records",
    "iter_latest",
    "latest_by_sound",
    "ref_record",
    "__version__",
]

# The API names are resolved lazily (PEP 562) so ``import soundfetch.cli``
# — and therefore ``soundfetch --help`` — does not pull in soundfetch.api and
# with it requests and the core engine.
_LAZY_API = frozenset(__all__) - {"__version__"}


def __getattr__(name: str) -> Any:
    if name in _LAZY_API or name == "api":
        import importlib

        # Not ``from . import api``: that probes this __getattr__ for "api"
        # first and would recurse.
        api = importlib.import_module(f"{__name__}.api")
        return api if name == "api" else getattr(api, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_API | {"api"})
