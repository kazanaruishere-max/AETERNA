"""Unit tests for .opencode <-> .agents bidirectional sync & CI parity check."""

from __future__ import annotations

import os
from pathlib import Path

from scripts.sync_agents import check_sync, sync_dirs


def test_sync_and_check_bidirectional(tmp_path: Path) -> None:
    op = tmp_path / ".opencode"
    ag = tmp_path / ".agents"
    (op / "agents").mkdir(parents=True)
    (ag / "agents").mkdir(parents=True)

    f_op = op / "agents" / "aeterna-lead.md"
    f_op.write_text("# Lead v1\n", encoding="utf-8")

    diffs = check_sync(op, ag)
    assert diffs == ["missing:agents/aeterna-lead.md"]

    copied = sync_dirs(op, ag, direction="newest")
    assert copied == [".opencode->agents/aeterna-lead.md"]
    assert check_sync(op, ag) == []

    # Edit .agents side newer -> sync back to .opencode
    f_ag = ag / "agents" / "aeterna-lead.md"
    f_ag.write_text("# Lead v2 from agents\n", encoding="utf-8")
    os.utime(f_ag, (f_op.stat().st_atime + 10, f_op.stat().st_mtime + 10))

    assert check_sync(op, ag) == ["mismatch:agents/aeterna-lead.md"]
    copied2 = sync_dirs(op, ag, direction="newest")
    assert copied2 == [".agents->agents/aeterna-lead.md"]
    assert check_sync(op, ag) == []
    assert f_op.read_text(encoding="utf-8") == "# Lead v2 from agents\n"
