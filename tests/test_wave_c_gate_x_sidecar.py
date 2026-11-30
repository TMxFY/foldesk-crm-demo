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
        "deploy/x-sidecar/app",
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
        "deploy/x-sidecar/Dockerfile",
        "deploy/x-sidecar/docker-compose.yml",
        "deploy/x-sidecar/requirements.txt",
        "deploy/x-sidecar/app/browser.py",
        "app/x_dm_worker.py",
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


def test_gate_ab_dockerfile_user_softugc_enforced(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "df_sb")
    assert _run_verify_fast(sb).returncode == 0

    df = sb / "deploy" / "x-sidecar" / "Dockerfile"
    orig = df.read_text(encoding="utf-8")

    # Commenting out USER softugc must fail
    df.write_text(orig.replace("USER softugc", "# USER softugc"), encoding="utf-8")
    res_commented = _run_verify_fast(sb)
    assert res_commented.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/Dockerfile" in res_commented.stderr

    # Overriding USER softugc with trailing USER root must fail
    df.write_text(orig + "\nUSER root\n", encoding="utf-8")
    res_root = _run_verify_fast(sb)
    assert res_root.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/Dockerfile" in res_root.stderr

    # Deleting Dockerfile while deploy/x-sidecar exists must fail
    df.unlink()
    res_missing = _run_verify_fast(sb)
    assert res_missing.returncode == 1
    assert "Gate AB violation: missing deploy/x-sidecar/Dockerfile" in res_missing.stderr


def test_gate_ab_compose_loopback_ports_enforced(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "compose_sb")
    assert _run_verify_fast(sb).returncode == 0

    compose = sb / "deploy" / "x-sidecar" / "docker-compose.yml"
    orig = compose.read_text(encoding="utf-8")

    # Exposing API port on 0.0.0.0 must fail
    compose.write_text(orig.replace("127.0.0.1:8821:8821", "0.0.0.0:8821:8821"), encoding="utf-8")
    res_pub_api = _run_verify_fast(sb)
    assert res_pub_api.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/docker-compose.yml" in res_pub_api.stderr

    # Exposing noVNC port without loopback prefix must fail
    compose.write_text(orig.replace("127.0.0.1:6080:6080", "6080:6080"), encoding="utf-8")
    res_pub_vnc = _run_verify_fast(sb)
    assert res_pub_vnc.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/docker-compose.yml" in res_pub_vnc.stderr

    # Removing noVNC port bind entirely must fail
    compose.write_text(orig.replace('      - "127.0.0.1:6080:6080"\n', ""), encoding="utf-8")
    res_missing_vnc = _run_verify_fast(sb)
    assert res_missing_vnc.returncode == 1
    assert "127.0.0.1:6080" in res_missing_vnc.stderr


@pytest.mark.parametrize(
    "forbidden_lib",
    ["2captcha", "anticaptcha", "capsolver", "playwright_stealth"],
)
def test_gate_ab_browser_rejects_captcha_bypass_libs(tmp_path: Path, forbidden_lib: str) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, f"captcha_{forbidden_lib}")
    browser = sb / "deploy" / "x-sidecar" / "app" / "browser.py"
    orig = browser.read_text(encoding="utf-8")

    browser.write_text(orig + f"\n# injected {forbidden_lib}\n", encoding="utf-8")
    res = _run_verify_fast(sb)
    assert res.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/app/browser.py" in res.stderr
    assert forbidden_lib in res.stderr


def test_gate_ab_browser_headless_false_and_requirements_enforced(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "browser_headless_sb")
    browser = sb / "deploy" / "x-sidecar" / "app" / "browser.py"
    orig_browser = browser.read_text(encoding="utf-8")

    # Flipping headless to True must fail
    browser.write_text(orig_browser.replace('"headless": False', '"headless": True'), encoding="utf-8")
    res_true = _run_verify_fast(sb)
    assert res_true.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/app/browser.py" in res_true.stderr

    # Removing "headless": False must fail
    browser.write_text(orig_browser.replace('        "headless": False,\n', ""), encoding="utf-8")
    res_removed = _run_verify_fast(sb)
    assert res_removed.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/app/browser.py" in res_removed.stderr

    # Restore browser and inject playwright-stealth into requirements.txt -> must fail
    browser.write_text(orig_browser, encoding="utf-8")
    reqs = sb / "deploy" / "x-sidecar" / "requirements.txt"
    reqs.write_text(reqs.read_text(encoding="utf-8") + "\nplaywright-stealth>=1.0.6\n", encoding="utf-8")
    res_reqs = _run_verify_fast(sb)
    assert res_reqs.returncode == 1
    assert "Gate AB violation in deploy/x-sidecar/requirements.txt" in res_reqs.stderr


def test_gate_ab_x_dm_worker_blocks_local_headless_playwright_default(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "xdm_sb")
    xdm = sb / "app" / "x_dm_worker.py"
    orig = xdm.read_text(encoding="utf-8")

    # Falling back to send_x_dm_via_playwright in else branch must fail
    bad_else = orig.replace("driver = _disabled_local_driver", "driver = send_x_dm_via_playwright")
    assert bad_else != orig
    xdm.write_text(bad_else, encoding="utf-8")
    res_else = _run_verify_fast(sb)
    assert res_else.returncode == 1
    assert "Gate AB violation in app/x_dm_worker.py" in res_else.stderr

    # Defaulting CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT to "1" must fail
    bad_default = orig.replace(
        'os.environ.get("CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT", "")',
        'os.environ.get("CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT", "1")',
    )
    assert bad_default != orig
    xdm.write_text(bad_default, encoding="utf-8")
    res_default = _run_verify_fast(sb)
    assert res_default.returncode == 1
    assert "CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT" in res_default.stderr

    # Replacing entire selector with send_fn or send_x_dm_via_playwright must fail
    bad_or = orig.replace(
        '    elif os.environ.get("CRMTG_ALLOW_LOCAL_X_PLAYWRIGHT", "").strip() == "1":\n'
        "        driver = send_x_dm_via_playwright\n"
        "    else:\n"
        "        driver = _disabled_local_driver",
        "    else:\n        driver = send_fn or send_x_dm_via_playwright",
    )
    assert bad_or != orig
    xdm.write_text(bad_or, encoding="utf-8")
    res_or = _run_verify_fast(sb)
    assert res_or.returncode == 1
    assert "Gate AB violation in app/x_dm_worker.py" in res_or.stderr


def test_gate_ab_outreach_warmbly_cold_email_gate_enforced(tmp_path: Path) -> None:
    sb = _build_gate_ab_sandbox(tmp_path, "outreach_sb")
    outreach = sb / "app" / "outreach.py"
    orig = outreach.read_text(encoding="utf-8")

    # Removing is_cold_email_enabled() gate around enqueue_leads_to_warmbly must fail
    bad_unguarded = orig.replace("if is_cold_email_enabled():", "if True:")
    assert bad_unguarded != orig
    outreach.write_text(bad_unguarded, encoding="utf-8")
    res_unguarded = _run_verify_fast(sb)
    assert res_unguarded.returncode == 1
    assert "Gate AB violation in app/outreach.py" in res_unguarded.stderr

    # Flipping CRMTG_COLD_EMAIL_ENABLED default to "1" must fail
    bad_default = orig.replace(
        'os.environ.get("CRMTG_COLD_EMAIL_ENABLED", "")',
        'os.environ.get("CRMTG_COLD_EMAIL_ENABLED", "1")',
    )
    assert bad_default != orig
    outreach.write_text(bad_default, encoding="utf-8")
    res_default = _run_verify_fast(sb)
    assert res_default.returncode == 1
    assert "CRMTG_COLD_EMAIL_ENABLED" in res_default.stderr

    # Making is_cold_email_enabled() unconditionally return True must fail
    bad_true = orig.replace(
        '    return os.environ.get("CRMTG_COLD_EMAIL_ENABLED", "").strip().lower() in (\n'
        '        "1",\n'
        '        "true",\n'
        '        "yes",\n'
        '        "on",\n'
        "    )",
        "    return True",
    )
    assert bad_true != orig
    outreach.write_text(bad_true, encoding="utf-8")
    res_true = _run_verify_fast(sb)
    assert res_true.returncode == 1
    assert "Gate AB violation in app/outreach.py" in res_true.stderr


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
