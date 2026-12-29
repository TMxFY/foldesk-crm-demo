from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import urlopen

from app.db import ROOT, connect, init_db, utc_now, utc_today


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
    except subprocess.SubprocessError:
        candidates.append(ROOT / "e2e" / "node_modules")
    if not (ROOT / "e2e" / "node_modules").exists():
        venv_link = ROOT / ".venv"
        if venv_link.is_symlink():
            candidates.append(venv_link.resolve().parent / "e2e" / "node_modules")
    parts = [str(p) for p in candidates if p.is_dir()]
    if os.environ.get("NODE_PATH"):
        parts.append(os.environ["NODE_PATH"])
    return os.pathsep.join(parts)


TOTAL_DIALOGS = 160
AWAITING_REPLY_COUNT = 35


def _seed_large_inbox_db(db_path: Path) -> None:
    conn = connect(db_path)
    init_db(conn)
    now = utc_now()
    today = utc_today()
    base_dt = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)

    conn.execute(
        """
        INSERT INTO accounts (
            id, phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, created_at,
            health, updated_at, daily_limit, sent_today, sent_date, provider
        ) VALUES (1, '+79005550101', 'data/sessions/scroll_acc1.session', 'connected', 520001,
                  'vladwilhelm', 'Vladislav Wilhelm', ?, 'active', ?, 50, 3, ?, 'telegram')
        """,
        (now, now, today),
    )

    long_previews = [
        "Интересно, сколько стоит пакет на 50 роликов в месяц? Подскажите условия и когда можем созвониться на демо с командой.",
        "Посмотрели примеры UGC, очень зашло! Пришлите пожалуйста цену, сроки запуска и ссылку на оплату для нашего бренда.",
        "Можем стартовать уже на этой неделе, но нужно уточнить детали по количеству аккаунтов, форматам видео и отчётности.",
    ]
    short_previews = [
        "Ок, спасибо",
        "Принял",
        "Понял, жду",
        "Супер!",
    ]

    for i in range(TOTAL_DIALOGS):
        lid = 2000 + i
        did = 5000 + i
        peer_id = 810000 + i
        uname = f"scroll_lead_{i:03d}"
        name = f"Чат #{i:03d} — {'Длинное превью AI/SLA' if i % 3 == 0 else 'Короткий диалог'}"
        last_dt = base_dt - timedelta(minutes=i * 7)
        last_at = last_dt.strftime("%Y-%m-%dT%H:%M:%S")
        is_awaiting = i < AWAITING_REPLY_COUNT
        is_tall = i % 3 == 0
        if is_awaiting:
            unread = 1 + (i % 4)
            lfp = 1
            status = "waiting"
            preview = long_previews[i % len(long_previews)] if is_tall else f"Вопрос по запуску #{i:03d}"
        elif is_tall:
            unread = 0
            lfp = 1 if i % 2 == 0 else 0
            status = "talking"
            preview = long_previews[i % len(long_previews)]
        else:
            unread = 0
            lfp = 0
            status = "contacted"
            preview = short_previews[i % len(short_previews)]

        conn.execute(
            """
            INSERT INTO leads (
                id, account_id, telegram_user_id, username, name, status, amount, currency,
                company, niche, created_at, updated_at, provider
            ) VALUES (?, 1, ?, ?, ?, ?, ?, 'USD', ?, 'AI SaaS', ?, ?, 'telegram')
            """,
            (lid, peer_id, uname, name, status, 1000 + i * 50, f"Company {i:03d}", now, now),
        )
        conn.execute(
            """
            INSERT INTO dialogs (
                id, account_id, peer_type, peer_id, username, title, provider,
                is_group, unread_count, last_message_at, last_message_preview,
                last_from_peer, muted, lead_id, created_at, updated_at
            ) VALUES (?, 1, 'user', ?, ?, ?, 'telegram', 0, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (did, peer_id, uname, name, unread, last_at, preview, lfp, lid, now, now),
        )
        conn.execute(
            """
            INSERT INTO messages (
                dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (did, 100000 + i, "in" if lfp == 1 else "out", preview, last_at, now, now),
        )

    conn.commit()
    conn.close()


def test_inbox_scroll_virtualization_playwright(tmp_path: Path):
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    db_path = tmp_path / "inbox_scroll.db"
    screenshot_path = tmp_path / "inbox-scroll-bottom.png"
    admin_password = "InboxScrollPW!2026"
    _seed_large_inbox_db(db_path)

    env = dict(os.environ)
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("BOT_TOKEN", None)
    env["PYTHONPATH"] = str(ROOT)
    env["CRM_REQUIRE_AUTH"] = "1"
    env["CRM_ADMIN_PASSWORD"] = admin_password
    env["CRM_VIEW_MODE"] = "sheet"
    env["CLOUD_BACKUP_ENABLED"] = "0"
    env["DISABLE_TG_WATCHES"] = "0"
    env["DEMO_AUTOSEED"] = "0"
    env["BOOTSTRAP_PROD_SNAPSHOT"] = "0"
    env["AIRTABLE_API_KEY"] = ""
    env["AIRTABLE_BASE_ID"] = ""
    env["AIRTABLE_TOKEN"] = ""

    server_code = f"""
import uvicorn
from pathlib import Path
from app.db import connect, init_db
from app.main import create_app
from tests.fake_gateway import FakeGateway

conn = connect(Path({str(db_path)!r}))
init_db(conn)
gw = FakeGateway(code="11111", password="secret", needs_password=False, history={{}})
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
            except OSError:
                time.sleep(0.15)
        assert ready, "Inbox scroll test server did not start in time"

        pw_script = f"""
const {{ chromium }} = require('playwright');
const fs = require('fs');

const TOTAL = {TOTAL_DIALOGS};
const AWAITING = {AWAITING_REPLY_COUNT};
const SHOT = {str(screenshot_path)!r};

async function settleFrames(page, count = 4) {{
  await page.evaluate(
    (n) =>
      new Promise((resolve) => {{
        let left = n;
        const tick = () => {{
          if (--left <= 0) resolve();
          else requestAnimationFrame(tick);
        }};
        requestAnimationFrame(tick);
      }}),
    count,
  );
}}

async function readSnapshot(page) {{
  return page.evaluate(() => {{
    const view = document.querySelector('#inbox-view');
    const ul = document.querySelector('#dialog-results');
    const items = Array.from(ul ? ul.children : []).filter((el) => el.dataset && el.dataset.dialogId);
    const ids = items.map((el) => Number(el.dataset.dialogId));
    const idxs = items.map((el) => Number(el.dataset.rowIndex));
    const viewStyle = view ? getComputedStyle(view) : null;
    const ulStyle = ul ? getComputedStyle(ul) : null;
    const viewRect = view ? view.getBoundingClientRect() : null;
    const lastEl = items.find((el) => Number(el.dataset.rowIndex) === {TOTAL_DIALOGS - 1});
    const lastRect = lastEl ? lastEl.getBoundingClientRect() : null;
    const rowHeights = items.map((el) => Math.round(el.getBoundingClientRect().height));
    return {{
      scrollTop: view ? view.scrollTop : -1,
      scrollHeight: view ? view.scrollHeight : -1,
      clientHeight: view ? view.clientHeight : -1,
      viewOverflowY: viewStyle ? viewStyle.overflowY : null,
      viewOverflowAnchor: viewStyle ? viewStyle.overflowAnchor : null,
      ulOverflowY: ulStyle ? ulStyle.overflowY : null,
      ulOverflowAnchor: ulStyle ? ulStyle.overflowAnchor : null,
      ids,
      idxs,
      padTop: ul ? ul.style.paddingTop : '',
      padBottom: ul ? ul.style.paddingBottom : '',
      minRowH: rowHeights.length ? Math.min(...rowHeights) : 0,
      maxRowH: rowHeights.length ? Math.max(...rowHeights) : 0,
      lastRowVisible: Boolean(
        viewRect &&
          lastRect &&
          lastRect.bottom > viewRect.top &&
          lastRect.top < viewRect.bottom + 2,
      ),
      viewCenter: viewRect
        ? {{ x: viewRect.left + viewRect.width / 2, y: viewRect.top + viewRect.height / 2 }}
        : null,
    }};
  }});
}}

function assertWindowInvariants(snap, label) {{
  const idSet = new Set();
  for (const id of snap.ids) {{
    if (idSet.has(id)) {{
      throw new Error(`[${{label}}] Duplicate dialogId rendered: ${{id}}`);
    }}
    idSet.add(id);
  }}
  for (let i = 1; i < snap.idxs.length; i += 1) {{
    if (snap.idxs[i] <= snap.idxs[i - 1]) {{
      throw new Error(`[${{label}}] Non-ascending rowIndex sequence: ${{snap.idxs.join(',')}}`);
    }}
  }}
}}

(async () => {{
  const chromePath = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  const launchOpts = {{ headless: true }};
  if (fs.existsSync(chromePath)) launchOpts.executablePath = chromePath;
  const browser = await chromium.launch(launchOpts);
  const context = await browser.newContext({{ viewport: {{ width: 1440, height: 900 }} }});
  const page = await context.newPage();

  const consoleErrors = [];
  const pageErrors = [];
  const server5xx = [];
  page.on('pageerror', (err) => pageErrors.push(err.message));
  page.on('console', (msg) => {{
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  }});
  page.on('response', (res) => {{
    if (res.status() >= 500) server5xx.push(`${{res.status()}} ${{res.url()}}`);
  }});

  const loginRes = await page.request.post('{base_url}/api/auth/login', {{
    data: {{ username: 'tim', password: '{admin_password}' }},
  }});
  if (!loginRes.ok()) throw new Error(`Login failed: ${{loginRes.status()}}`);

  await page.goto('{base_url}/', {{ waitUntil: 'domcontentloaded' }});
  await page.locator('a[data-sheet-link="inbox"]').first().click();
  await page.waitForFunction(() => window.__INBOX_V2_ACTIVE__ === true, {{ timeout: 10000 }});
  await page.locator('#inbox-v2-host[data-inbox-v2="mounted"]').waitFor({{ state: 'visible' }});
  await page.locator('#dialog-results .dialog').first().waitFor({{ state: 'visible', timeout: 10000 }});
  await settleFrames(page, 6);

  // 1. Single scroll container contract
  const initSnap = await readSnapshot(page);
  if (initSnap.viewOverflowY !== 'auto' && initSnap.viewOverflowY !== 'scroll') {{
    throw new Error(`Expected #inbox-view overflowY auto/scroll, got ${{initSnap.viewOverflowY}}`);
  }}
  if (initSnap.viewOverflowAnchor !== 'none') {{
    throw new Error(`Expected #inbox-view overflowAnchor none, got ${{initSnap.viewOverflowAnchor}}`);
  }}
  if (initSnap.ulOverflowY !== 'visible') {{
    throw new Error(`Expected #dialog-results overflowY visible (no nested scroll), got ${{initSnap.ulOverflowY}}`);
  }}
  if (initSnap.scrollHeight <= initSnap.clientHeight) {{
    throw new Error(`Expected scrollable list: scrollHeight=${{initSnap.scrollHeight}} clientHeight=${{initSnap.clientHeight}}`);
  }}
  assertWindowInvariants(initSnap, 'init');

  if (initSnap.idxs[0] !== 0) {{
    throw new Error(`Expected initial first row index 0, got ${{initSnap.idxs[0]}}`);
  }}

  // 2. Full top-to-bottom real mouse wheel sweep (no loop, no duplicates, no skips, reaches bottom)
  await page.mouse.move(initSnap.viewCenter.x, initSnap.viewCenter.y);
  const seenIds = new Set(initSnap.ids);
  let prevScrollTop = initSnap.scrollTop;
  let bottomHits = 0;
  let reachedBottom = false;
  let sawHeightVariance = initSnap.maxRowH - initSnap.minRowH >= 12;
  let steps = 0;

  for (let step = 0; step < 250; step += 1) {{
    steps += 1;
    await page.mouse.wheel(0, 280);
    await settleFrames(page, 4);
    const snap = await readSnapshot(page);
    assertWindowInvariants(snap, `wheel-down-${{step}}`);
    if (snap.maxRowH - snap.minRowH >= 12) sawHeightVariance = true;
    for (const id of snap.ids) seenIds.add(id);

    if (snap.scrollTop < prevScrollTop - 1) {{
      throw new Error(
        `Scroll bounced backward at step ${{step}}: prev=${{prevScrollTop}} cur=${{snap.scrollTop}} (scrollHeight=${{snap.scrollHeight}})`
      );
    }}
    prevScrollTop = snap.scrollTop;

    const atBottom = snap.scrollTop + snap.clientHeight >= snap.scrollHeight - 2;
    if (atBottom) {{
      bottomHits += 1;
      if (bottomHits >= 2) {{
        reachedBottom = true;
        if (!snap.idxs.includes(TOTAL - 1)) {{
          throw new Error(`Reached bottom but last row index ${{TOTAL - 1}} not rendered: idxs=${{snap.idxs.join(',')}}`);
        }}
        if (!snap.lastRowVisible) {{
          throw new Error(`Reached bottom but last row index ${{TOTAL - 1}} not visible inside #inbox-view`);
        }}
        await page.screenshot({{ path: SHOT }});
        break;
      }}
    }} else {{
      bottomHits = 0;
    }}
  }}

  if (!reachedBottom) {{
    throw new Error(`Failed to reach bottom within 250 wheel steps (last scrollTop=${{prevScrollTop}}, seenIds=${{seenIds.size}})`);
  }}
  if (seenIds.size !== TOTAL) {{
    throw new Error(`Skipped dialogs during full scroll sweep: expected ${{TOTAL}}, saw ${{seenIds.size}}`);
  }}
  if (!sawHeightVariance) {{
    throw new Error('Fixture did not produce variable row heights (>=12px difference)');
  }}

  // 3. Scroll back up to the very top
  let reachedTop = false;
  for (let step = 0; step < 250; step += 1) {{
    await page.mouse.wheel(0, -400);
    await settleFrames(page, 3);
    const snap = await readSnapshot(page);
    assertWindowInvariants(snap, `wheel-up-${{step}}`);
    if (snap.scrollTop === 0) {{
      if (snap.idxs[0] !== 0) {{
        throw new Error(`Scrolled to top but first row index is ${{snap.idxs[0]}} instead of 0`);
      }}
      reachedTop = true;
      break;
    }}
  }}
  if (!reachedTop) {{
    throw new Error('Failed to scroll back to top (scrollTop=0)');
  }}

  // 4. Filter switching resets scrollTop to 0
  await page.evaluate(() => {{
    const view = document.querySelector('#inbox-view');
    if (view) view.scrollTop = 2600;
  }});
  await settleFrames(page, 6);
  const midSnap = await readSnapshot(page);
  if (midSnap.scrollTop < 1500 || midSnap.idxs[0] <= 10) {{
    throw new Error(`Expected mid-list scroll before filter switch, got scrollTop=${{midSnap.scrollTop}}, firstIdx=${{midSnap.idxs[0]}}`);
  }}

  await page.locator('[data-filter="awaiting_reply"]').click();
  await settleFrames(page, 6);
  const waitSnap = await readSnapshot(page);
  assertWindowInvariants(waitSnap, 'awaiting_reply');
  if (waitSnap.scrollTop !== 0) {{
    throw new Error(`Expected scrollTop=0 after switching to awaiting_reply, got ${{waitSnap.scrollTop}}`);
  }}
  if (waitSnap.idxs[0] !== 0) {{
    throw new Error(`Expected first row index 0 in awaiting_reply, got ${{waitSnap.idxs[0]}}`);
  }}
  if (waitSnap.ids.length === 0 || waitSnap.ids.length > AWAITING) {{
    throw new Error(`Unexpected row count in awaiting_reply: ${{waitSnap.ids.length}}`);
  }}

  await page.locator('[data-filter="all"]').click();
  await settleFrames(page, 6);
  const backAllSnap = await readSnapshot(page);
  assertWindowInvariants(backAllSnap, 'back-to-all');
  if (backAllSnap.scrollTop !== 0 || backAllSnap.idxs[0] !== 0) {{
    throw new Error(`Expected reset to top after returning to all, got scrollTop=${{backAllSnap.scrollTop}}, firstIdx=${{backAllSnap.idxs[0]}}`);
  }}

  // 5. Scroll to mid-list, trigger live inbox refresh, verify no duplicates & can still reach row 159
  await page.evaluate(() => {{
    const view = document.querySelector('#inbox-view');
    if (view) view.scrollTop = 2200;
  }});
  await settleFrames(page, 6);
  const beforeRefresh = await readSnapshot(page);
  await page.evaluate(async () => {{
    await window.__INBOX_V2_BRIDGE__.refresh();
  }});
  await settleFrames(page, 6);
  const afterRefresh = await readSnapshot(page);
  assertWindowInvariants(afterRefresh, 'after-refresh');
  if (afterRefresh.scrollTop < beforeRefresh.scrollTop - 400) {{
    throw new Error(
      `Unexpected large backward scroll jump on refresh: before=${{beforeRefresh.scrollTop}}, after=${{afterRefresh.scrollTop}}`
    );
  }}

  let reachedBottomAfterRefresh = false;
  let prevAfterTop = afterRefresh.scrollTop;
  let lastRefreshSnap = afterRefresh;
  await page.mouse.move(afterRefresh.viewCenter.x, afterRefresh.viewCenter.y);
  for (let step = 0; step < 250; step += 1) {{
    await page.mouse.wheel(0, 320);
    await settleFrames(page, 4);
    const snap = await readSnapshot(page);
    lastRefreshSnap = snap;
    assertWindowInvariants(snap, `refresh-down-${{step}}`);
    if (snap.scrollTop < prevAfterTop - 1) {{
      throw new Error(`Scroll bounced backward after refresh at step ${{step}}: prev=${{prevAfterTop}} cur=${{snap.scrollTop}}`);
    }}
    prevAfterTop = snap.scrollTop;
    if (snap.scrollTop + snap.clientHeight >= snap.scrollHeight - 2) {{
      if (snap.idxs.includes(TOTAL - 1) && snap.lastRowVisible) {{
        reachedBottomAfterRefresh = true;
        break;
      }}
    }}
  }}
  if (!reachedBottomAfterRefresh) {{
    throw new Error(
      `Could not reach last row index 159 after refresh: ${{JSON.stringify({{ scrollTop: lastRefreshSnap.scrollTop, scrollHeight: lastRefreshSnap.scrollHeight, clientHeight: lastRefreshSnap.clientHeight, firstIdx: lastRefreshSnap.idxs[0], lastIdx: lastRefreshSnap.idxs[lastRefreshSnap.idxs.length - 1], lastRowVisible: lastRefreshSnap.lastRowVisible }})}}`
    );
  }}

  if (pageErrors.length || consoleErrors.length || server5xx.length) {{
    throw new Error(
      `Browser/Server errors detected: pageErrors=${{JSON.stringify(pageErrors)}} consoleErrors=${{JSON.stringify(consoleErrors)}} server5xx=${{JSON.stringify(server5xx)}}`
    );
  }}

  console.log(JSON.stringify({{
    ok: true,
    steps,
    seen: seenIds.size,
    totalHeightBottom: prevScrollTop,
    minRowH: initSnap.minRowH,
    maxRowH: initSnap.maxRowH,
  }}));
  await browser.close();
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
        node_env = dict(os.environ)
        node_env["NODE_PATH"] = _resolve_playwright_node_path()
        node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
        proc = subprocess.run(
            [node_bin, "-e", pw_script],
            cwd=str(ROOT / "e2e"),
            env=node_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, (
            f"Inbox scroll virtualization Playwright E2E failed:\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert screenshot_path.is_file(), f"Expected screenshot at {screenshot_path}"
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
