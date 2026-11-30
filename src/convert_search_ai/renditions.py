# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Write conversion renditions back into FileEngine as hidden children.

Per ``file_engine_core/design_documents/file_renditions.md``: a rendition is a
child file whose ``parent_uid`` is the source file's UID, created via the normal
gRPC calls (no special RPC). We name them ``<version>-<fmt>.<ext>`` so processing
is **idempotent** — a rendition for a given source version + format is written at
most once, and a new version produces new (superseding) names."""
from __future__ import annotations

import logging
import re
from typing import List, Optional, Tuple

from .linearize import linearized
from .plugins.base import Rendition

log = logging.getLogger("convert_search_ai.renditions")

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")

# The rendition fmt vocabulary (matches plugins' Rendition.fmt and the frontend's
# KNOWN allowlist). Used to recognize our own hidden children when pruning, so a
# non-rendition child can never be mistaken for one and removed.
# "chatlog" is the chat-provenance hidden child attached to AI-generated reports
# (see design_documents/CHAT_WITH_AI.md §4.6) — a rendition-shaped sidecar, so it
# inherits the parent's ACL + cascade delete for free.
_KNOWN_FMTS = frozenset({
    "thumbnail", "preview", "pdf", "poster", "model", "chatlog",
    # Written by plugins/xeokit3d.py but missing here until 2026-10-03, so every
    # superseded metamodel JSON was never pruned (MEDIA_SHARE.md §4.1). A test
    # now asserts every fmt any producer emits round-trips through
    # parse_rendition_name, which retires this class of leak.
    "metamodel",
    # Publish-grade media (MEDIA_SHARE.md §4.1), produced by the media worker.
    # `media_sd` / `audio_opus`, not the spec's original hyphenated names: the
    # fmt token must never contain "-" (parse_rendition_name splits on the LAST
    # one), and `media-sd` would parse as fmt "sd" and never be pruned.
    # Must be here: a 1 GB `media` rendition that the pruner cannot parse is a
    # storage incident on the first re-upload, not an untidy leftover.
    "media", "media_sd", "audio", "audio_opus", "emailposter",
    # The headless extraction cache (HEADLESS_RESEARCH_API.md §3.7): one JSON
    # sidecar per source version. Known, so a superseded version's cache is
    # pruned with its other renditions; the run records keep the history.
    "extract",
})

#: The marked-up extraction PDFs (EXTRACTION_PROMPT_SETS.md §5): one per source
#: version and prompt set, ``<version>-extractpdf_<set>.pdf``. A FAMILY of fmts
#: rather than one, so one version can hold several; recognised by this prefix,
#: and pruned with the version like the cache sidecar. Never ``markup``: the
#: frontend's user-made ``-markup.pdf`` copies are deliberately not pruned.
EXTRACT_PDF_PREFIX = "extractpdf_"
_EXTRACT_PDF_FMT = re.compile(r"extractpdf_[a-z0-9]{1,32}")


def extract_pdf_fmt(set_key: str) -> str:
    """The fmt for one prompt set's (or one raw schema's) marked-up PDF."""
    key = re.sub(r"[^a-z0-9]", "", (set_key or "").lower())[:32] or "x"
    return EXTRACT_PDF_PREFIX + key

#: Published media (MEDIA_SHARE.md §4.1). Recognised — so the orphan reaper
#: (§4.3.1) can find them and nothing is ever left unparseable — but EXEMPT from
#: version pruning: a media link pins the cut published when it was minted, and a
#: new upload must not delete what every live link and embed is serving (§6.2).
#: Their lifetime is the share's, not the source version's.
# RESERVED sibling namespace — NOT renditions (MEDIA_SHARE.md §8.1).
# share_service writes the audience sidecars as hidden children of a shared
# media file: ``audience.csv`` (the rollup) and ``audience-<link_uid>.csv``.
# parse_rendition_name returns None for both — the first has no '-', the second
# ends in a UUID group — so prune_old_versions and the reaper leave them alone.
# That holds only while no fmt is ever named "audience" or after a UUID group;
# tests/test_renditions.py asserts it.
AUDIENCE_SIDECAR_PREFIX = "audience"

PUBLISHED_FMTS = frozenset({"media", "media_sd", "audio", "audio_opus", "emailposter"})

#: RESERVED sibling namespace, never a rendition: `audience-<link_uid>.csv` and
#: `audience.csv` are the media-share audience sidecars (MEDIA_SHARE.md §8.1).
#: parse_rendition_name returns None for them because the trailing token is a
#: UUID / absent and is not in _KNOWN_FMTS. No fmt may ever be named after a
#: UUID or "audience" — a test pins that the sidecar names do not parse.


def _safe_version(version: str) -> str:
    return _UNSAFE.sub("_", (version or "0").strip()) or "0"


def rendition_name(version: str, fmt: str, ext: str) -> str:
    """``<version>-<fmt>.<ext>`` with the version sanitized for a filename."""
    return f"{_safe_version(version)}-{fmt}.{ext}"


def parse_rendition_name(name: str) -> Optional[Tuple[str, str, str]]:
    """``(version, fmt, ext)`` for a ``<version>-<fmt>.<ext>`` rendition child, or
    ``None`` if ``name`` isn't a recognized rendition. Parsed right-to-left so a
    version containing ``-`` is handled (the fmt token never contains one)."""
    dot = name.rfind(".")
    if dot <= 0:
        return None
    stem, ext = name[:dot], name[dot + 1:]
    dash = stem.rfind("-")
    if dash <= 0:
        return None
    version, fmt = stem[:dash], stem[dash + 1:]
    if not version or not ext or (fmt not in _KNOWN_FMTS
                                  and not _EXTRACT_PDF_FMT.fullmatch(fmt)):
        return None
    return version, fmt, ext


class RenditionWriter:
    """Writes renditions as hidden children using an agent-bound ManagedFiles."""

    def __init__(self, mf):
        self.mf = mf

    def existing_names(self, file_uid: str, tenant: str) -> set:
        # A targeted listing of a file's UID returns its hidden children
        # (renditions) — the core's documented behavior; dir(file_uid) is the
        # direct call (equivalent to ManagedFiles.list_renditions()).
        entries = self.mf.dir(file_uid, tenant=tenant)
        if not entries:
            return set()
        return {e.name for e in entries}

    def names_for_version(self, file_uid: str, version: str, tenant: str) -> List[str]:
        """All rendition child names already present for ``(file_uid, version)`` —
        used to report the full current set on an on-demand (re)generate, even
        when this call wrote nothing new (renditions already existed)."""
        prefix = f"{_safe_version(version)}-"
        return sorted(n for n in self.existing_names(file_uid, tenant) if n.startswith(prefix))

    def write(self, file_uid: str, version: str, renditions: List[Rendition], tenant: str) -> List[str]:
        """Idempotently write ``renditions`` for ``(file_uid, version)``.

        Returns the names actually created this call (skips ones already present)."""
        existing = self.existing_names(file_uid, tenant)
        written: List[str] = []
        for r in renditions:
            name = rendition_name(version, r.fmt, r.ext)
            if name in existing:
                continue
            # touch + put raise on failure (e.g. WriteUnavailableError while the
            # core is read-only during a failover) — propagated so the caller can
            # retry/reconcile rather than silently dropping the rendition.
            rend_uid = self.mf.touch(file_uid, name, tenant=tenant)
            # put_stream, not put: a rendition can be large (an XKT for a big
            # IFC model, a rasterised PDF) and put() sends it in ONE gRPC
            # message, which the 64 MiB channel limit refuses outright. The
            # payload is already in memory here, so this bounds the wire rather
            # than the heap -- making the producers stream is separate work.
            # r.chunks() streams from wherever the payload lives -- memory for
            # a thumbnail, the converter's output file for a PDF or an XKT --
            # so a large rendition is never held whole on the way out.
            # A PDF goes out linearized ("fast web view"), so a viewer reading
            # it by byte ranges draws page 1 from the first chunk. Best-effort:
            # without qpdf, or if it fails, the PDF is written as produced.
            lin = linearized(r)
            try:
                self.mf.put_stream(rend_uid, (lin or r).chunks(), tenant=tenant)
            finally:
                if lin is not None:
                    lin.release()
            written.append(name)
            existing.add(name)
        return written

    def prune_old_versions(self, file_uid: str, keep_version: str, tenant: str) -> List[str]:
        """Remove rendition children belonging to *other* (superseded) source
        versions, across all formats, keeping only ``keep_version``'s.

        Call after the current version's renditions are written, so a viewable set
        always exists. Best-effort: a failed delete is logged, not raised, so
        cleanup never fails the conversion. Returns the names removed."""
        keep = _safe_version(keep_version)
        entries = self.mf.dir(file_uid, tenant=tenant) or []
        removed: List[str] = []
        for e in entries:
            parsed = parse_rendition_name(e.name)
            if not parsed:
                continue                       # not one of our renditions — leave it
            version, fmt, _ext = parsed
            if version == keep:
                continue                       # current version's rendition — keep
            if fmt in PUBLISHED_FMTS:
                continue                       # a published cut — the share decides
            try:
                self.mf.remove(e.uid, tenant=tenant)
                removed.append(e.name)
            except Exception:
                log.warning("could not prune stale rendition %s (%s) of %s",
                            e.name, e.uid, file_uid, exc_info=True)
        return removed
