"""Local uvicorn app for e2e. FakeGateway only: no Telegram network."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Explicit E2E sandbox flags & disabled cloud/tg watchers must be set before importing app.main.
os.environ["CRMTG_E2E_SANDBOX"] = "1"
os.environ["CRMTG_EPHEMERAL_RUNTIME"] = "1"
os.environ["CRMTG_SKIP_DOTENV"] = "1"
os.environ.setdefault("CRM_VIEW_MODE", "all")
os.environ["BOT_TOKEN"] = ""
os.environ["BOT_CHAT_ID"] = "900001"
os.environ["CLOUD_BACKUP_ENABLED"] = "0"
os.environ["DISABLE_TG_WATCHES"] = "1"

from app.db import connect, init_db, resolve_session
from app.main import create_app, stop_inbox_watches
from app.telegram_gateway import GatewayError
from tests.fake_gateway import FakeGateway

DIALOGS = [
    {"telegram_user_id": 42, "username": "ivan", "name": "Иван Петров"},
    {"telegram_user_id": 43, "username": "olga", "name": "Ольга"},
    {"telegram_user_id": 44, "username": "emile", "name": "Кафе Émile 😀"},
    {"telegram_user_id": 45, "username": "petr", "name": "Пётр"},
]

PETR_HISTORY = [
    {
        "telegram_message_id": 9001,
        "text": "был в телеграме",
        "sent_at": "2020-01-01T00:00:00",
        "direction": "in",
    }
]


def seed_history(gateway) -> None:
    gateway.history.clear()
    gateway.history[45] = [dict(row) for row in PETR_HISTORY]

TMP = Path(__file__).resolve().parent / ".tmp"
TMP.mkdir(exist_ok=True)
DB_PATH = Path(
    os.environ.get("E2E_DB_PATH")
    or (TMP / f"crm_{os.environ.get('PORT', 'default')}.db")
)


class E2EGateway(FakeGateway):
    def __init__(self):
        super().__init__(
            code="11111",
            password="secret",
            needs_password=False,
            dialogs=DIALOGS,
        )
        seed_history(self)

    async def request_code(self, phone: str, session_path: str) -> str:
        # +79990000002 asks for 2FA. Any other phone connects after the code.
        self.needs_password = (phone or "").strip().endswith("0002")
        return await super().request_code(phone, session_path)


class DigestBox:
    def __init__(self):
        self.mode = "ok"

    def __call__(self, req, timeout=None):
        class Resp:
            def __init__(self, status, body):
                self.status = status
                self._body = body

            def read(self_inner):
                return self_inner._body

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *args):
                return False

        if self.mode == "fail":
            return Resp(403, b'{"ok": false}')
        return Resp(200, b'{"ok": true, "result": {"message_id": 1}}')


digest_box = DigestBox()


def build():
    if DB_PATH.exists():
        DB_PATH.unlink()
    conn = connect(DB_PATH)
    init_db(conn)
    gateway = E2EGateway()
    # Isolated sandbox operator bot. Real BOT_TOKEN from the parent shell must not be used.
    os.environ["CRMTG_E2E_SANDBOX"] = "1"
    os.environ["BOT_TOKEN"] = ""
    os.environ["BOT_CHAT_ID"] = "900001"
    app = create_app(conn=conn, gateway=gateway, wa_gateway=None)
    app.state.digest_opener = digest_box

    @app.post("/api/test/seed-e2e")
    async def seed_e2e():
        from app.db import utc_now

        now = utc_now()
        acc_cur = conn.execute(
            """
            INSERT INTO accounts (
                phone, session_path, status, health, provider,
                telegram_user_id, telegram_username, telegram_name,
                daily_limit, sent_today, created_at, updated_at
            ) VALUES (?, ?, 'connected', 'active', 'telegram', ?, ?, ?, 40, 0, ?, ?)
            """,
            ("+79995550101", "data/sessions/demo_e2e.session", 9101, "e2e_sender", "E2E Sender", now, now),
        )
        acc_id = int(acc_cur.lastrowid)

        lead_rows = [
            (acc_id, 42, "ivan", "Иван Петров", "GlowSkin", "D2C Skincare", "talking", 3200),
            (acc_id, 43, "olga", "Ольга", "PureMood", "Wellness D2C", "new", 2400),
            (acc_id, 44, "emile", "Кафе Émile", "AuraFit", "Consumer App", "call_scheduled", 3600),
            (acc_id, 45, "petr", "Пётр", "VitalBeam", "Fitness App", "waiting", 2800),
        ]
        lead_ids: dict[str, int] = {}
        for aid, tgid, uname, name, company, niche, status, amount in lead_rows:
            lcur = conn.execute(
                """
                INSERT INTO leads (
                    account_id, telegram_user_id, username, name, company, niche,
                    status, amount, segment, language, provider, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'whale', 'ru', 'telegram', ?, ?)
                """,
                (aid, tgid, uname, name, company, niche, status, amount, now, now),
            )
            lead_ids[uname] = int(lcur.lastrowid)

        conn.execute(
            """
            INSERT INTO campaigns (
                name, account_id, account_ids_json, daily_limit, status,
                segment, language, copy_profile, created_at, updated_at
            ) VALUES ('Whales RU — TG', ?, ?, 40, 'running', 'whale', 'ru', 'whale_mass', ?, ?)
            """,
            (acc_id, f"[{acc_id}]", now, now),
        )

        dlg_1 = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, lead_id, peer_type, peer_id, username, title, provider,
                    is_group, unread_count, last_message_at, last_message_preview,
                    last_from_peer, created_at, updated_at
                ) VALUES (?, ?, 'user', 42, 'ivan', 'Иван Петров', 'telegram', 0, 1, ?, 'Привет! Жду примеры роликов', 1, ?, ?)
                """,
                (acc_id, lead_ids["ivan"], now, now, now),
            ).lastrowid
        )
        dlg_2 = int(
            conn.execute(
                """
                INSERT INTO dialogs (
                    account_id, lead_id, peer_type, peer_id, username, title, provider,
                    is_group, unread_count, last_message_at, last_message_preview,
                    last_from_peer, created_at, updated_at
                ) VALUES (?, ?, 'user', 45, 'petr', 'Пётр', 'telegram', 0, 1, ?, 'был в телеграме', 1, ?, ?)
                """,
                (acc_id, lead_ids["petr"], now, now, now),
            ).lastrowid
        )
        conn.execute(
            """
            INSERT INTO messages (
                dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
            ) VALUES (?, 8001, 'in', 'Привет! Жду примеры роликов', ?, ?, ?)
            """,
            (dlg_1, now, now, now),
        )
        conn.execute(
            """
            INSERT INTO messages (
                dialog_id, telegram_message_id, direction, text, sent_at, created_at, updated_at
            ) VALUES (?, 9001, 'in', 'был в телеграме', '2020-01-01T00:00:00', ?, ?)
            """,
            (dlg_2, now, now),
        )
        conn.commit()
        return {"ok": True, "account_id": acc_id, "dialogs": [dlg_1, dlg_2]}

    @app.post("/api/test/reset")
    async def reset():
        await stop_inbox_watches(app)
        app.state.gateway = gateway
        with gateway._lock:
            gateway._listeners.clear()
            gateway._backlog.clear()
        conn.execute("DELETE FROM messages")
        conn.execute("DELETE FROM dialogs")
        conn.execute("DELETE FROM notes")
        conn.execute("DELETE FROM tasks")
        conn.execute("DELETE FROM reminders")
        conn.execute("DELETE FROM lead_events")
        conn.execute("DELETE FROM property_values")
        conn.execute("DELETE FROM campaign_recipients")
        conn.execute("DELETE FROM campaign_steps")
        conn.execute("DELETE FROM campaigns")
        conn.execute("DELETE FROM folders")
        conn.execute("DELETE FROM saved_views")
        conn.execute("DELETE FROM snippets")
        conn.execute("DELETE FROM kv_settings WHERE key = 'snippets_user_modified'")
        conn.execute("DELETE FROM leads")
        conn.execute("DELETE FROM property_defs")
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM pipeline_stages")
        conn.commit()
        from app.db import _ensure_default_pipeline_stages
        from app.snippets import seed_default_snippets

        _ensure_default_pipeline_stages(conn)
        conn.commit()
        seed_default_snippets(conn)
        gateway._pending.clear()
        gateway.sent.clear()
        gateway.needs_password = False
        gateway.health = None
        gateway._message_seq = 0
        seed_history(gateway)
        digest_box.mode = "ok"
        return {"ok": True}

    @app.post("/api/test/digest-transport")
    async def digest_transport(body: dict):
        mode = body.get("mode")
        if mode not in ("ok", "fail"):
            return {"ok": False}
        digest_box.mode = mode
        return {"mode": mode}

    @app.post("/api/test/session-health")
    async def session_health(body: dict):
        health = body.get("health")
        gateway.health = health or None
        return {"health": gateway.health}

    return app


app = build()


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ["PORT"])
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1)
