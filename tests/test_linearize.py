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

"""PDF renditions are written linearized, best-effort (PDF_RANGE_STREAMING_PLAN §3.3)."""
import os
import shutil
import stat
import subprocess

import pytest

from convert_search_ai.linearize import linearized
from convert_search_ai.plugins.base import Rendition
from convert_search_ai.renditions import RenditionWriter
from fakes import FakeMF


def _fake_qpdf(tmp_path, body):
    p = tmp_path / "qpdf"
    p.write_text("#!/bin/sh\n" + body + "\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


# A stand-in qpdf: "--linearize -- IN OUT" -> OUT = "LIN:" + IN.
GOOD = 'in="$3"; out="$4"; { printf "LIN:"; cat "$in"; } > "$out"'


def test_a_pdf_rendition_is_written_linearized(tmp_path, monkeypatch):
    monkeypatch.setenv("CSAI_QPDF_BIN", _fake_qpdf(tmp_path, GOOD))
    mf = FakeMF()
    mf.add_file("f1", "report.docx", version="v1")
    RenditionWriter(mf).write("f1", "v1", [
        Rendition("pdf", "pdf", b"%PDF-1.7 body", "application/pdf"),
        Rendition("preview", "png", b"PNG", "image/png"),
    ], "default")
    by_name = {name: dict(mf.puts)[uid] for name, uid in mf.renditions["f1"].items()}
    assert by_name["v1-pdf.pdf"] == b"LIN:%PDF-1.7 body"
    assert by_name["v1-preview.png"] == b"PNG"          # only PDFs are touched


def test_a_file_backed_pdf_is_read_from_its_path_and_left_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("CSAI_QPDF_BIN", _fake_qpdf(tmp_path, GOOD))
    src = tmp_path / "conv.pdf"
    src.write_bytes(b"%PDF on disk")
    r = Rendition.from_path("pdf", "pdf", str(src), "application/pdf")
    lin = linearized(r)
    assert lin is not None and lin.read() == b"LIN:%PDF on disk"
    out_dir = os.path.dirname(lin.path)
    lin.release()
    assert not os.path.exists(out_dir)          # the copy cleans up after itself
    assert src.read_bytes() == b"%PDF on disk"  # the original is untouched


@pytest.mark.parametrize("body", [
    "exit 2",                                   # qpdf error
    'exit 0',                                   # "success" but no output
    'printf "" > "$4"; exit 0',                 # empty output
    'sleep 30',                                 # hangs past the timeout
])
def test_any_failure_keeps_the_pdf_as_produced(tmp_path, monkeypatch, body):
    monkeypatch.setenv("CSAI_QPDF_BIN", _fake_qpdf(tmp_path, body))
    monkeypatch.setenv("CSAI_QPDF_TIMEOUT_SECONDS", "5")
    before = set(os.listdir(os.environ.get("TMPDIR", "/tmp")))
    assert linearized(Rendition("pdf", "pdf", b"%PDF x", "application/pdf")) is None
    leaked = {d for d in set(os.listdir(os.environ.get("TMPDIR", "/tmp"))) - before
              if d.startswith("csai_lin_")}
    assert not leaked


def test_warnings_exit_code_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("CSAI_QPDF_BIN", _fake_qpdf(tmp_path, GOOD + "; exit 3"))
    lin = linearized(Rendition("pdf", "pdf", b"%PDF x", "application/pdf"))
    assert lin is not None and lin.read() == b"LIN:%PDF x"
    lin.release()


def test_no_qpdf_or_switched_off_or_not_a_pdf_is_a_no_op(tmp_path, monkeypatch):
    monkeypatch.setenv("CSAI_QPDF_BIN", str(tmp_path / "missing-qpdf"))
    assert linearized(Rendition("pdf", "pdf", b"%PDF x", "application/pdf")) is None
    monkeypatch.setenv("CSAI_QPDF_BIN", _fake_qpdf(tmp_path, GOOD))
    assert linearized(Rendition("preview", "png", b"PNG", "image/png")) is None
    monkeypatch.setenv("CSAI_PDF_LINEARIZE", "off")
    assert linearized(Rendition("pdf", "pdf", b"%PDF x", "application/pdf")) is None


def _real_pdf(path):
    # A minimal 2-page PDF, built by hand (no external tools).
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << >> >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << >> >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, x)
    path.write_bytes(bytes(out))


@pytest.mark.skipif(not shutil.which("qpdf"), reason="qpdf not installed (it is in the image)")
def test_real_qpdf_produces_a_linearized_pdf(tmp_path, monkeypatch):
    monkeypatch.delenv("CSAI_QPDF_BIN", raising=False)
    src = tmp_path / "two.pdf"
    _real_pdf(src)
    def check(path):
        return subprocess.run(["qpdf", "--check-linearization", path],
                              capture_output=True, text=True)
    # qpdf exits 0 either way; what it says is the answer.
    assert "is not linearized" in check(str(src)).stdout     # not linearized to begin with
    lin = linearized(Rendition.from_path("pdf", "pdf", str(src), "application/pdf"))
    assert lin is not None
    r = check(lin.path)
    assert r.returncode == 0 and "is not linearized" not in r.stdout, r.stdout + r.stderr
    assert "no linearization errors" in r.stdout, r.stdout
    lin.release()
