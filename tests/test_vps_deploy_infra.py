from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parent.parent


def test_systemd_unit_is_valid_and_binds_18084():
    unit_path = ROOT / "deploy" / "systemd" / "crmtg.service"
    assert unit_path.exists(), "deploy/systemd/crmtg.service must exist"
    text = unit_path.read_text(encoding="utf-8")
    assert "WorkingDirectory=/opt/crmtg" in text
    assert "EnvironmentFile=-/opt/crmtg/.env" in text
    assert 'Environment="DEMO_AUTOSEED=0"' in text
    assert 'Environment="CRMTG_VPS_RUNTIME=1"' in text
    assert 'Environment="CRM_REQUIRE_AUTH=1"' in text
    assert "--host 127.0.0.1 --port 18084" in text
    assert "Restart=always" in text
    assert "Nice=-5" in text
    assert "CPUWeight=500" in text
    assert "IOWeight=500" in text
    assert "OOMScoreAdjust=-300" in text


def test_should_enable_live_tg_runtime_prefers_vps_over_render(monkeypatch):
    from app.main import should_enable_live_tg_runtime

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("CRMTG_EPHEMERAL_RUNTIME", raising=False)
    monkeypatch.delenv("ALLOW_LOCAL_TG_SESSIONS", raising=False)
    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    monkeypatch.delenv("RENDER", raising=False)

    # Contabo VPS with CRMTG_VPS_RUNTIME=1 must enable live TG runtime
    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    assert should_enable_live_tg_runtime(conn=None, gateway=None) is True



def test_caddy_snippet_routes_crm_domains_to_18084():
    caddy_path = ROOT / "deploy" / "caddy" / "crmtg.caddy"
    assert caddy_path.exists(), "deploy/caddy/crmtg.caddy must exist"
    text = caddy_path.read_text(encoding="utf-8")
    assert "crm.softugc.com" in text
    assert "crm-169-58-145-85.sslip.io" in text
    assert "max_size 200MB" in text
    assert "reverse_proxy 127.0.0.1:18084" in text
    assert "flush_interval -1" in text
    assert "lb_try_duration 60s" in text
    assert "lb_try_interval 150ms" in text
    assert "fail_duration" not in text


def test_caddy_snippet_enforces_edge_waf_and_security_headers():
    caddy_path = ROOT / "deploy" / "caddy" / "crmtg.caddy"
    text = caddy_path.read_text(encoding="utf-8")

    # Balanced braces and quotes sanity check
    assert text.count("{") == text.count("}"), "Unbalanced braces in crmtg.caddy"
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert stripped.count('"') % 2 == 0, f"Unbalanced quotes on line {lineno} of crmtg.caddy"

    # Security & anti-indexing headers (deferred after upstream reverse_proxy)
    assert re.search(r"header\s*\{\s*defer\b", text), "header block must start with defer"
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains"' in text
    assert 'X-Content-Type-Options "nosniff"' in text
    assert 'X-Frame-Options "SAMEORIGIN"' in text
    assert 'Referrer-Policy "no-referrer"' in text
    assert 'X-Robots-Tag "noindex, nofollow, noarchive, nosnippet"' in text
    assert "-Server" in text

    # Edge exploit/scanner path blocker
    assert "@scanners" in text
    for pat in ("/.env*", "*/.env*", "/.git*", "*.php", "*.sql", "/wp-admin*", "/wp-config*", "/phpmyadmin*"):
        assert pat in text, f"Missing scanner path pattern {pat} in crmtg.caddy"
    assert 'respond @scanners "Forbidden" 403' in text

    # Edge scraper & attack bot UA blocker
    assert "@bad_bots" in text
    for bot in ("scrapy", "sqlmap", "nikto", "nmap", "ahrefsbot", "semrushbot", "gptbot", "ccbot", "claude-web", "perplexitybot"):
        assert bot in text.lower(), f"Missing bot token {bot} in crmtg.caddy"
    assert 'respond @bad_bots "Forbidden" 403' in text

    # Script scrapers blocked on anonymous web routes while preserving /mcp, /api/health, and authenticated API automation
    assert "@script_scrapers" in text
    assert "not path /mcp* /api/health /robots.txt" in text
    assert "not header Authorization *" in text
    assert "not header X-MCP-API-Key *" in text
    assert "not header X-MCP-Key *" in text
    assert "not header X-Foldesk-Token *" in text
    assert 'respond @script_scrapers "Forbidden" 403' in text

    # Anti-spoofing client IP headers in reverse_proxy
    assert "header_up X-Real-IP {remote_host}" in text
    assert "header_up X-Forwarded-For {remote_host}" in text


def test_github_actions_workflow_runs_pytest_then_deploys_to_vps():
    wf_path = ROOT / ".github" / "workflows" / "deploy-vps.yml"
    assert wf_path.exists(), ".github/workflows/deploy-vps.yml must exist"
    text = wf_path.read_text(encoding="utf-8")
    assert "branches: [main]" in text
    assert "workflow_dispatch:" in text
    assert "pytest -q" in text
    assert "needs: test" in text
    assert "appleboy/ssh-action@v1.2.0" in text
    assert 'mkdir -p -m 700 "$APP_DIR/backups"' in text
    assert "umask 077" in text
    assert 'chmod 600 "$APP_DIR/backups/crm.db.pre-${TARGET_SHA:0:8}"' in text
    assert "systemctl restart crmtg.service" in text
    assert "http://127.0.0.1:18084/api/health" in text
    assert "http://127.0.0.1:18084/api/accounts" not in text

    # Zero-downtime artifact staging: build in test job, upload/download artifact, zero npm on VPS
    assert "actions/upload-artifact@v4" in text
    assert "actions/download-artifact@v4" in text
    assert "name: inbox-v2-dist" in text
    assert "path: app/static/inbox-v2" in text
    assert "/opt/crmtg/.deploy_stage/inbox-v2" in text
    assert "/opt/crmtg/backups/inbox-v2.prev" in text or "backups/inbox-v2.prev" in text
    assert ".venv/.requirements.sha256" in text
    assert "caddy validate --config /etc/caddy/Caddyfile" in text
    assert "caddy reload --config /etc/caddy/Caddyfile" in text
    assert 'cmp -s "$tmp_caddy" "$target_caddy"' in text
    assert "crmtg-dnat.service" in text
    assert "crmtg-dnat.sh" in text
    assert "systemctl enable --now crmtg-dnat.service" in text
    assert "systemctl disable --now softugc-crmtg-socat.service" in text
    assert "pages=100, sleep=0.02" in text
    assert text.index("systemctl enable --now crmtg-dnat.service") < text.index("caddy reload --config /etc/caddy/Caddyfile")
    assert text.index("caddy reload --config /etc/caddy/Caddyfile") < text.index("systemctl restart crmtg.service")

    deploy_section = text.split("\n  deploy:\n", 1)[1]
    assert deploy_section.index("systemctl restart crmtg.service") < deploy_section.index("proactive_audit.py")
    assert "npm ci" not in deploy_section, "deploy job must never run npm ci on VPS"
    assert "npm run build" not in deploy_section, "deploy job must never run npm run build on VPS"


def test_crmtg_dnat_systemd_unit_and_script():
    unit_path = ROOT / "deploy" / "systemd" / "crmtg-dnat.service"
    script_path = ROOT / "deploy" / "systemd" / "crmtg-dnat.sh"
    assert unit_path.exists(), "deploy/systemd/crmtg-dnat.service must exist"
    assert script_path.exists(), "deploy/systemd/crmtg-dnat.sh must exist"
    assert script_path.stat().st_mode & 0o111, "deploy/systemd/crmtg-dnat.sh must be executable"

    unit_text = unit_path.read_text(encoding="utf-8")
    assert "After=docker.service network-online.target" in unit_text
    assert "Type=oneshot" in unit_text
    assert "RemainAfterExit=yes" in unit_text
    assert 'Environment="CRMTG_VPS_RUNTIME=1"' in unit_text
    assert "ExecStart=/bin/bash /opt/crmtg/deploy/systemd/crmtg-dnat.sh" in unit_text

    script_text = script_path.read_text(encoding="utf-8")
    assert '-i "$BR_IFACE"' in script_text
    assert "127.0.0.1:18084" in script_text
    assert "route_localnet=1" in script_text
    assert "PREROUTING" in script_text
    assert "INPUT" in script_text

    proc = subprocess.run(["bash", "-n", str(script_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


def test_api_health_shallow_does_not_block_on_locked_conn(tmp_path: Path, monkeypatch):
    import threading
    import time
    from fastapi.testclient import TestClient
    from app.db import connect, init_db, locked_conn
    from app.main import create_app

    db_path = tmp_path / "health_lock.db"
    conn = connect(db_path)
    init_db(conn)
    monkeypatch.setenv("CRM_REQUIRE_AUTH", "0")
    monkeypatch.setenv("DISABLE_TG_WATCHES", "1")
    monkeypatch.setenv("CLOUD_BACKUP_ENABLED", "0")

    app = create_app(conn=conn)
    assert getattr(app.state, "_db_file_path", None) == str(db_path)

    acquired = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        with locked_conn(conn):
            acquired.set()
            release.wait(timeout=3.0)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert acquired.wait(timeout=2.0)
    try:
        with TestClient(app) as client:
            t0 = time.monotonic()
            resp = client.get("/api/health")
            elapsed = time.monotonic() - t0
            assert resp.status_code == 200
            assert resp.json() == {"ok": True, "status": "healthy", "db_ok": True}
            assert elapsed < 1.0, f"shallow /api/health blocked on locked_conn ({elapsed:.2f}s)"
    finally:
        release.set()
        holder.join(timeout=2.0)
        conn.close()


def test_inbox_hub_close_all_wakes_subscribers():
    import asyncio
    from app.main import InboxHub

    async def _run():
        hub = InboxHub()
        assert hub.is_closed is False
        q1 = hub.subscribe(1)
        q2 = hub.subscribe(0)
        hub.close_all()
        assert hub.is_closed is True
        m1 = await asyncio.wait_for(q1.get(), timeout=1.0)
        m2 = await asyncio.wait_for(q2.get(), timeout=1.0)
        assert m1 == {"__sse_shutdown__": True}
        assert m2 == {"__sse_shutdown__": True}

    asyncio.run(_run())





