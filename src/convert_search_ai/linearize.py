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

"""Linearize ("fast web view") the PDFs this service writes.

A linearized PDF puts page 1 and what it needs at the front of the file, so a
viewer reading it by byte ranges can draw the first page from the first chunk
instead of fetching the trailer at the end first
(frontend design_documents/PDF_RANGE_STREAMING_PLAN.md §3.3).

Only renditions CSAI produces pass through here; a user's own PDF is never
rewritten. Best-effort: qpdf missing, failing, timing out or producing nothing
leaves the rendition exactly as it was.

Environment:
  CSAI_PDF_LINEARIZE          on (default) / off
  CSAI_QPDF_BIN               qpdf binary (default ``qpdf``)
  CSAI_QPDF_TIMEOUT_SECONDS   per file (default 120)
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from typing import Optional

from .plugins.base import Rendition

log = logging.getLogger("csai.linearize")

PDF_MIME = "application/pdf"
# qpdf exit codes: 0 success, 3 success with warnings (output written). 2 is an
# error, and anything else is not ours to trust.
_OK_CODES = (0, 3)


def _enabled() -> bool:
    return os.environ.get("CSAI_PDF_LINEARIZE", "on").strip().lower() not in (
        "0", "off", "false", "no")


def _timeout() -> int:
    try:
        return max(5, int(os.environ.get("CSAI_QPDF_TIMEOUT_SECONDS", "120")))
    except ValueError:
        return 120


def _qpdf() -> Optional[str]:
    return shutil.which(os.environ.get("CSAI_QPDF_BIN", "qpdf") or "qpdf")


def linearized(r: Rendition) -> Optional[Rendition]:
    """A linearized copy of PDF rendition ``r`` that owns its own temp file, or
    None to keep ``r`` as it is. The caller releases the copy; ``r`` stays owned
    by whoever owned it."""
    if r.mime != PDF_MIME or not _enabled() or r.size == 0:
        return None
    qpdf = _qpdf()
    if not qpdf:
        log.debug("qpdf not installed; PDF renditions are written unlinearized")
        return None
    holder = tempfile.mkdtemp(prefix="csai_lin_")
    keep = False
    try:
        src = r.path
        if src is None:
            src = os.path.join(holder, "in.pdf")
            with open(src, "wb") as f:
                for piece in r.chunks():
                    f.write(piece)
        out = os.path.join(holder, "out.pdf")
        try:
            proc = subprocess.run([qpdf, "--linearize", "--", src, out],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                  timeout=_timeout(), check=False)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("qpdf --linearize failed to run: %s", e)
            return None
        if proc.returncode not in _OK_CODES or not os.path.exists(out) or os.path.getsize(out) == 0:
            log.warning("qpdf --linearize exit %s: %s", proc.returncode,
                        (proc.stderr or b"")[:300].decode("utf-8", "replace").strip())
            return None
        # Done with the input copy (if we made one); the output is all we keep.
        if r.path is None:
            try:
                os.unlink(src)
            except OSError:
                pass
        keep = True
        return Rendition.from_path(r.fmt, r.ext, out, r.mime,
                                   cleanup=lambda: shutil.rmtree(holder, ignore_errors=True))
    finally:
        if not keep:
            shutil.rmtree(holder, ignore_errors=True)
