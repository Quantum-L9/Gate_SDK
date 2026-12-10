"""scripts/pip_audit_gated.sh: the suppression expiry governs active suppressions only.

An expired list that still waives findings fails closed. An empty list waives
nothing, so its EXPIRES date has nothing to govern and the audit runs with no
``--ignore-vuln`` flags. Real findings are pip-audit's own exit code either way.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "pip_audit_gated.sh"
PAST = "2000-01-01"
FUTURE = "2999-01-01"


def _stub_pip_audit(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "pip-audit"
    stub.write_text('#!/usr/bin/env bash\necho "STUB-ARGS: $*"\n', encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return bin_dir


def _run(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    ignore = tmp_path / "pip-audit-ignore.txt"
    ignore.write_text(body, encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{_stub_pip_audit(tmp_path)}{os.pathsep}{os.environ['PATH']}",
        "PIP_AUDIT_IGNORE_FILE": str(ignore),
    }
    return subprocess.run(
        ["bash", str(WRAPPER)], capture_output=True, text=True, env=env, check=False
    )


def test_expired_list_with_suppressions_fails_closed(tmp_path: Path) -> None:
    proc = _run(tmp_path, f"# EXPIRES: {PAST}\n# why\nPYSEC-0000-1\n")
    assert proc.returncode == 1
    assert f"suppressions expired on {PAST}" in proc.stderr
    assert "STUB-ARGS" not in proc.stdout


def test_current_list_passes_its_suppressions(tmp_path: Path) -> None:
    proc = _run(tmp_path, f"# EXPIRES: {FUTURE}\n# why\nPYSEC-0000-1\n")
    assert proc.returncode == 0, proc.stderr
    assert "STUB-ARGS: --ignore-vuln PYSEC-0000-1" in proc.stdout


def test_empty_list_audits_unsuppressed_whatever_its_expiry(tmp_path: Path) -> None:
    proc = _run(tmp_path, f"# EXPIRES: {PAST}\n# nothing suppressed\n")
    assert proc.returncode == 0, proc.stderr
    assert "no suppressions active" in proc.stdout
    assert "STUB-ARGS: \n" in proc.stdout or proc.stdout.rstrip().endswith("STUB-ARGS:")


def test_missing_expires_line_still_fails(tmp_path: Path) -> None:
    proc = _run(tmp_path, "# nothing suppressed\n")
    assert proc.returncode == 1
    assert "EXPIRES" in proc.stderr


def test_the_shipped_list_suppresses_nothing() -> None:
    lines = (ROOT / ".github" / "pip-audit-ignore.txt").read_text(encoding="utf-8").splitlines()
    active = [ln.split("#", 1)[0].strip() for ln in lines]
    assert [ln for ln in active if ln] == []
