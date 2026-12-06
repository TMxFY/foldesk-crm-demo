from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

from fastapi.testclient import TestClient

from app.db import ROOT, connect, init_db
from app.main import create_app


def _client(tmp_path: Path) -> TestClient:
    conn = connect(tmp_path / "crm_v5_ui.sqlite3")
    init_db(conn)
    app = create_app(conn=conn)
    return TestClient(app)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _resolve_playwright_node_path() -> str:
    candidates = [ROOT / "e2e" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "--git-common-dir"],
            text=True,
        ).strip()
        if common:
            main_root = (ROOT / common).resolve().parent
            candidates.append(main_root / "e2e" / "node_modules")
    except Exception:
        pass
    parts = [str(p) for p in candidates if p.is_dir()]
    if os.environ.get("NODE_PATH"):
        parts.append(os.environ["NODE_PATH"])
    return os.pathsep.join(parts)


def test_v5_index_html_has_calendar_charts_mcp_and_airtable_controls(tmp_path: Path):
    client = _client(tmp_path)
    res = client.get("/")
    assert res.status_code == 200
    html = res.text

    for expected_id in (
        'id="open-mcp-modal-btn"',
        'id="mcp-modal-box"',
        'id="mcp-config-stdio"',
        'id="mcp-config-http"',
        'id="mcp-tools-list"',
        'id="airtable-sync-btn"',
        'id="board-airtable-sync-btn"',
        'id="calendar"',
        'id="calendar-event-form"',
        'id="calendar-grid-container"',
        'id="analytics-period-switch"',
        'id="analytics-charts-grid"',
        'id="analytics-chart-daily-flow"',
        'id="analytics-chart-revenue"',
        'id="analytics-chart-funnel-dropoff"',
        'id="analytics-chart-channels-sources"',
        'id="analytics-chart-heatmap"',
    ):
        assert expected_id in html, f"Missing {expected_id} in index.html"


def test_playwright_v5_calendar_charts_mcp_airtable_and_softugc_ui(tmp_path: Path):
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db_path = tmp_path / "e2e_v5.db"
    admin_password = "V5PlaywrightPass!2026"

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("BOT_TOKEN", None)
    env["PYTHONPATH"] = str(ROOT)
    env["CRM_REQUIRE_AUTH"] = "1"
    env["CRM_ADMIN_PASSWORD"] = admin_password
    env["CRM_VIEW_MODE"] = "sheet"
    env["CLOUD_BACKUP_ENABLED"] = "0"
    env["DISABLE_TG_WATCHES"] = "1"
    env["DEMO_AUTOSEED"] = "0"
    env["BOOTSTRAP_PROD_SNAPSHOT"] = "0"
    env["AIRTABLE_API_KEY"] = ""
    env["AIRTABLE_BASE_ID"] = ""
    env["AIRTABLE_TOKEN"] = ""

    server_code = f"""
import uvicorn
from pathlib import Path
from app.db import connect, init_db
from app.demo import seed_demo
from app.main import create_app
from app.telegram_gateway import FakeGateway

conn = connect(Path({str(db_path)!r}))
init_db(conn)
seed_demo(conn)
gw = FakeGateway(code="11111", password="secret", needs_password=False)
app = create_app(conn=conn, gateway=gw)
uvicorn.run(app, host="127.0.0.1", port={port}, log_level="warning")
"""

    server = subprocess.Popen(
        [sys.executable, "-c", server_code],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        ready = False
        for _ in range(60):
            try:
                with urlopen(f"{base_url}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.15)
        assert ready, "Test server did not start in time"

        pw_script = f"""
const fs = require('fs');
const {{ chromium }} = require('playwright');

(async () => {{
  const chromePath = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  const launchOpts = {{ headless: true }};
  if (fs.existsSync(chromePath)) launchOpts.executablePath = chromePath;
  const browser = await chromium.launch(launchOpts);
  const context = await browser.newContext({{ viewport: {{ width: 1440, height: 900 }} }});
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (err) => errors.push('pageerror: ' + err.message));
  page.on('console', (msg) => {{
    if (msg.type() === 'error' && !/status of 4\\d\\d/.test(msg.text())) {{
      errors.push('console.error: ' + msg.text());
    }}
  }});

  // Real CRM session cookie authentication (no synthetic BOT_TOKEN bypass)
  const unauthRes = await page.request.get('{base_url}/api/leads');
  if (unauthRes.status() !== 401) {{
    throw new Error(`Expected 401 without auth cookie, got ${{unauthRes.status()}}`);
  }}
  const loginRes = await page.request.post('{base_url}/api/auth/login', {{
    data: {{ username: 'tim', password: '{admin_password}' }},
  }});
  if (!loginRes.ok()) {{
    throw new Error(`CRM login failed: ${{loginRes.status()}} ${{await loginRes.text()}}`);
  }}

  await page.goto('{base_url}/', {{ waitUntil: 'domcontentloaded' }});
  await page.locator('#board .lead-card').first().waitFor({{ state: 'visible', timeout: 15000 }});

  // Verify no stray <img> elements break F03-N2
  const imgCount = await page.getByRole('img').count();
  if (imgCount !== 0) {{
    throw new Error(`Expected 0 visible role=img elements, got ${{imgCount}}`);
  }}

  // 1. Open MCP centered popup (position: fixed) & verify 16 tools + stdio & http configs, then close via Escape
  await page.locator('#open-mcp-modal-btn').click();
  await page.locator('#mcp-modal-box').waitFor({{ state: 'visible' }});
  await page.locator('#mcp-tools-list [data-mcp-tool]').first().waitFor({{ state: 'visible', timeout: 10000 }});
  const mcpPos = await page.locator('#mcp-modal-box').evaluate((el) => getComputedStyle(el).position);
  if (mcpPos !== 'fixed') {{
    throw new Error(`Expected #mcp-modal-box position=fixed popup, got ${{mcpPos}}`);
  }}
  const toolCount = await page.locator('#mcp-tools-list [data-mcp-tool]').count();
  if (toolCount < 16) {{
    throw new Error(`Expected at least 16 MCP tools, got ${{toolCount}}`);
  }}
  const stdioText = await page.locator('#mcp-config-stdio').textContent();
  const httpText = await page.locator('#mcp-config-http').textContent();
  if (!stdioText.includes('mcpServers') || !httpText.includes('/mcp')) {{
    throw new Error(`Unexpected MCP configs: stdio=${{stdioText}} http=${{httpText}}`);
  }}
  await page.keyboard.press('Escape');
  await page.locator('#mcp-modal-box').waitFor({{ state: 'hidden' }});

  // 1b. Open Auth centered popup -> clean Login + Password only (no registration or presets)
  await page.locator('#crm-user-btn').click();
  await page.locator('#crm-auth-modal').waitFor({{ state: 'visible' }});
  const authPos = await page.locator('#crm-auth-modal').evaluate((el) => getComputedStyle(el).position);
  if (authPos !== 'fixed') {{
    throw new Error(`Expected #crm-auth-modal position=fixed popup, got ${{authPos}}`);
  }}
  const loginFieldsOk = await page.evaluate(() => Boolean(
    document.querySelector('#modal-login-username') &&
    document.querySelector('#modal-login-password') &&
    !document.querySelector('#modal-tab-register') &&
    !document.querySelector('[data-modal-preset-user]') &&
    !document.querySelector('#modal-users-list')
  ));
  if (!loginFieldsOk) {{
    throw new Error('Auth popup must show only username+password without registration/presets');
  }}
  await page.locator('#close-crm-auth-modal-btn').click();
  await page.locator('#crm-auth-modal').waitFor({{ state: 'hidden' }});

  // 2. Test Airtable sync API & PipelineV7 Kanban/Table toggle + 7 SoftUGC stages
  await page.locator('#leads-view-table-btn').click();
  await page.locator('#s07 .crm-table').waitFor({{ state: 'visible' }});
  await page.request.post('{base_url}/api/pipeline/stages/airtable');
  await page.request.post('{base_url}/api/airtable/sync', {{ data: {{ direction: 'both' }} }});
  await page.reload({{ waitUntil: 'domcontentloaded' }});
  await page.locator('#board .col[data-stage="call_scheduled"]').waitFor({{ state: 'visible', timeout: 15000 }});
  const stageCols = await page.locator('#board .col').count();
  if (stageCols < 6) {{
    throw new Error(`Expected at least 6 visible stages on board after sync, got ${{stageCols}}`);
  }}

  // 3. Open PipelineV7 lead drawer (#lead-card) and edit Budget, WhoIs & Note
  const firstCard = page.locator('#board .lead-card').first();
  const leadId = await firstCard.getAttribute('data-lead-id');
  await firstCard.click();
  await page.locator('.lead-drawer #lead-card').waitFor({{ state: 'visible' }});
  const drawerStageOptions = await page.locator('.lead-drawer #lead-card select[aria-label="Статус"] option').count();
  if (drawerStageOptions < 7) {{
    throw new Error(`Expected at least 7 SoftUGC stages in drawer select, got ${{drawerStageOptions}}`);
  }}

  const amountInput = page.locator('.lead-drawer #lead-card input.lead-amount-input');
  await amountInput.fill('4200');
  await amountInput.press('Enter');

  const whoIsEditor = page.locator('.lead-drawer #lead-card textarea.who-is-editor');
  await whoIsEditor.fill('AI Video SaaS · SoftUGC Cloud Corp');
  await whoIsEditor.blur();

  const noteInput = page.locator('.lead-drawer #lead-card .v7-drawer-note-form input');
  await noteInput.fill('Проверили SoftUGC сделку в v7');
  await page.locator('.lead-drawer #lead-card .v7-drawer-note-form button[type="submit"]').click();
  await page.waitForTimeout(350);

  const checkCardRes = await page.request.get(`{base_url}/api/leads/${{leadId}}/card`);
  const checkCard = await checkCardRes.json();
  if (Number(checkCard.amount) !== 4200 || !(checkCard.who_is_summary || '').includes('SoftUGC Cloud Corp')) {{
    throw new Error(`SoftUGC v7 drawer fields did not persist: ${{JSON.stringify(checkCard)}}`);
  }}
  const closeDrawerBtn = page.locator('.lead-drawer button[aria-label="Закрыть карточку"]');
  if (await closeDrawerBtn.isVisible()) {{
    await closeDrawerBtn.click();
  }}

  // 4. Test Calendar (direct sheet hash, lazy-loaded when activated)
  await page.evaluate(() => {{ window.location.hash = '#calendar'; }});
  await page.locator('#calendar').waitFor({{ state: 'visible' }});
  await page.locator('#cal-new-event-btn').click();
  await page.locator('#cal-ev-title').fill('Демо созвон по AI UGC');
  await page.locator('#cal-ev-type').selectOption('call');
  await page.locator('#cal-ev-start').fill('2026-11-15T15:00');
  await page.locator('#cal-ev-end').fill('2026-11-15T15:30');
  await page.locator('#cal-ev-link').fill('https://meet.google.com/ugc-demo');
  await page.locator('#cal-ev-submit-btn').click();

  await page.locator('#cal-view-switch button[data-cal-view="month"]').click();
  const createdChip = page.locator('#calendar-grid-container .cal-item-chip').filter({{ hasText: 'Демо созвон по AI UGC' }}).first();
  await createdChip.waitFor({{ state: 'visible' }});
  const chipUid = await createdChip.getAttribute('data-cal-uid');

  // Drag chip to 2026-11-20 cell
  await page.locator('#calendar-grid-container').evaluate((el) => el.scrollIntoView({{ block: 'start' }}));
  const targetCell = page.locator('#calendar-grid-container .cal-day-cell[data-cal-date="2026-11-20"]').first();
  await createdChip.dragTo(targetCell);
  await page.waitForTimeout(300);

  const movedChip = page.locator('#calendar-grid-container .cal-day-cell[data-cal-date="2026-11-20"] .cal-item-chip').filter({{ hasText: 'Демо созвон по AI UGC' }});
  if ((await movedChip.count()) < 1) {{
    throw new Error(`Expected calendar chip ${{chipUid}} to move to 2026-11-20`);
  }}

  // Switch Calendar views: week, day, agenda, month
  for (const viewMode of ['week', 'day', 'agenda', 'month']) {{
    await page.locator(`#cal-view-switch button[data-cal-view="${{viewMode}}"]`).click();
    const attrView = await page.locator('#calendar-grid-container').getAttribute('data-cal-view');
    if (attrView !== viewMode) {{
      throw new Error(`Expected calendar view ${{viewMode}}, got ${{attrView}}`);
    }}
  }}

  // 5. Test AnalyticsV7 KPI cards, conversion funnel, accounts health & campaigns grid
  await page.locator('a[data-sheet-link="analytics"]').first().click();
  await page.locator('#analytics').waitFor({{ state: 'visible' }});
  await page.locator('#analytics-v7-root').waitFor({{ state: 'visible' }});
  const kpiCards = await page.locator('#analytics .kpi-grid-4 .kpi-card').count();
  if (kpiCards !== 4) {{
    throw new Error(`Expected 4 AnalyticsV7 KPI cards, got ${{kpiCards}}`);
  }}
  await page.locator('#stats-accounts-health').waitFor({{ state: 'visible' }});
  await page.locator('#stats-campaigns-grid').waitFor({{ state: 'visible' }});
  const funnelBars = await page.locator('#analytics .prog-track').count();
  if (funnelBars < 5) {{
    throw new Error(`Expected 5 conversion funnel bars in AnalyticsV7, got ${{funnelBars}}`);
  }}

  if (errors.length) {{
    throw new Error('Browser errors: ' + errors.join('; '));
  }}

  await browser.close();
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
        node_env = dict(os.environ)
        node_env["NODE_PATH"] = _resolve_playwright_node_path()
        proc = subprocess.run(
            ["node", "-e", pw_script],
            cwd=str(ROOT / "e2e"),
            env=node_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, f"Playwright V5 E2E failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
