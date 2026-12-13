"""Wave C Gate AB tests: Maritime x-sidecar, no local headless Playwright default, Cold Email off & +995 GE geo."""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest


WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _build_gate_ab_sandbox(tmp_path: Path, name: str = "gate_ab_sb") -> Path:
    """Build an isolated minimal repo sandbox containing the real Gate AB targets."""
    sb = tmp_path / name
    for rel in (
        "app/static",
        "leadgen",
        "tests",
        "scripts",
        "deploy/systemd",
        ".claude/skills/replica-design",
        ".claude/skills/replica-launch",
        "replica/design",
        "replica/launch",
    ):
        (sb / rel).mkdir(parents=True, exist_ok=True)

    shutil.copy2(WORKTREE_ROOT / "scripts" / "verify.sh", sb / "scripts" / "verify.sh")
    (sb / "scripts" / "verify.sh").chmod(0o755)

    (sb / "app" / "__init__.py").write_text("", encoding="utf-8")
    (sb / "app" / "static" / "app.js").write_text("const ok = 1;\n", encoding="utf-8")
    (sb / "leadgen" / "__init__.py").write_text("", encoding="utf-8")
    (sb / "leadgen" / "vps_autonomous_replenish.py").write_text(
        "import argparse\nif __name__ == '__main__': argparse.ArgumentParser().parse_args()\n",
        encoding="utf-8",
    )
    (sb / ".claude" / "skills" / "replica-design" / "contrast.py").write_text("pass\n", encoding="utf-8")
    (sb / ".claude" / "skills" / "replica-launch" / "listing.py").write_text("pass\n", encoding="utf-8")
    (sb / "replica" / "design" / "tokens.json").write_text("{}\n", encoding="utf-8")
    (sb / "replica" / "launch" / "listing.json").write_text("{}\n", encoding="utf-8")
    (sb / "deploy" / "systemd" / "clean.service").write_text(
        '[Service]\nEnvironment="CRMTG_VPS_RUNTIME=1"\n'
        "ExecStart=/opt/crmtg/.venv/bin/python -m leadgen.vps_autonomous_replenish\n",
        encoding="utf-8",
    )

    for rel_file in (
        "app/outreach.py",
        "app/tg_outreach_guards.py",
    ):
        src = WORKTREE_ROOT / rel_file
        dst = sb / rel_file
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    return sb


def _run_verify_fast(sb: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(sb / "scripts" / "verify.sh"), "--fast-checks-only"],
        cwd=str(sb),
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_sh_bash_syntax_and_fast_checks_pass_on_repo() -> None:
    syntax = subprocess.run(
        ["bash", "-n", str(WORKTREE_ROOT / "scripts" / "verify.sh")],
        cwd=str(WORKTREE_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stdout + "\n" + syntax.stderr

    verify_src = (WORKTREE_ROOT / "scripts" / "verify.sh").read_text(encoding="utf-8")
    assert "# Gate AB:" in verify_src

    fast = _run_verify_fast(WORKTREE_ROOT)
    assert fast.returncode == 0, fast.stdout + "\n" + fast.stderr
    assert "Static AST & Sacred Rules invariants OK." in fast.stdout
    assert "Fast static checks passed" in fast.stdout

def test_gate_ab_tg_outreach_guards_maps_995_ge(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "geo_sb")
    guards = sb / "app" / "tg_outreach_guards.py"
    orig = guards.read_text(encoding="utf-8")

    # Remapping 995 to CIS must fail
    bad_cis = orig.replace('("995", "GE")', '("995", "CIS")')
    assert bad_cis != orig
    guards.write_text(bad_cis, encoding="utf-8")
    res_cis = _run_verify_fast(sb)
    assert res_cis.returncode == 1
    assert "Gate AB violation in app/tg_outreach_guards.py" in res_cis.stderr

    # Removing ("995", "GE") must fail
    bad_removed = orig.replace('    ("995", "GE"),\n', "")
    assert bad_removed != orig
    guards.write_text(bad_removed, encoding="utf-8")
    res_removed = _run_verify_fast(sb)
    assert res_removed.returncode == 1
    assert "Gate AB violation in app/tg_outreach_guards.py" in res_removed.stderr

    # Prefix-shadowing 995 with an earlier ("99", "CIS") entry must fail
    bad_shadowed = orig.replace('    ("995", "GE"),\n', '    ("99", "CIS"),\n    ("995", "GE"),\n')
    assert bad_shadowed != orig
    guards.write_text(bad_shadowed, encoding="utf-8")
    res_shadowed = _run_verify_fast(sb)
    assert res_shadowed.returncode == 1
    assert "Gate AB violation in app/tg_outreach_guards.py" in res_shadowed.stderr
