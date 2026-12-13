from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.db import connect, init_db, utc_now
from app.main import create_app
from app.telegram_gateway import GatewayError, TelethonGateway
from tests.fake_gateway import FakeGateway


class _FakeIterClient:
    def __init__(self, dialogs: list[object], archived_dialogs: list[object] | None = None) -> None:
        self._dialogs = dialogs
        self._archived = archived_dialogs or []

    async def iter_dialogs(self, limit: int | None = None, archived: bool | None = None):
        pool = self._archived if archived else self._dialogs
        sliced = pool if limit is None else pool[:limit]
        for item in sliced:
            yield item


def test_telethon_iter_groups_excludes_personal_users_and_classifies_kinds() -> None:
    gw = TelethonGateway()
    dialogs = [
        SimpleNamespace(
            is_user=True,
            is_group=False,
            is_channel=False,
            id=111,
            name="Mom Personal DM",
            entity=SimpleNamespace(id=111, username="mom_dm"),
        ),
        SimpleNamespace(
            is_user=False,
            is_group=True,
            is_channel=False,
            id=-4001,
            name="Closed Founders Club",
            entity=SimpleNamespace(
                id=4001,
                title="Closed Founders Club",
                username=None,
                participants_count=320,
                megagroup=False,
                broadcast=False,
            ),
        ),
        SimpleNamespace(
            is_user=False,
            is_group=False,
            is_channel=True,
            id=-1005001,
            name="App Growth Chat",
            entity=SimpleNamespace(
                id=5001,
                title="App Growth Chat",
                username="app_growth_chat",
                participants_count=1850,
                megagroup=True,
                broadcast=False,
            ),
        ),
        SimpleNamespace(
            is_user=False,
            is_group=False,
            is_channel=True,
            id=-1006001,
            name="Private Alpha Channel",
            entity=SimpleNamespace(
                id=6001,
                title="Private Alpha Channel",
                username=None,
                participants_count=900,
                megagroup=False,
                broadcast=True,
            ),
        ),
        SimpleNamespace(
            is_user=False,
            is_group=False,
            is_channel=True,
            id=-1007001,
            name="Public News Feed",
            entity=SimpleNamespace(
                id=7001,
                title="Public News Feed",
                username="public_news",
                participants_count=4200,
                megagroup=False,
                broadcast=True,
            ),
        ),
    ]

    archived_dialogs = [
        SimpleNamespace(
            is_user=False,
            is_group=True,
            is_channel=False,
            id=-4999,
            name="Archived Niche Club",
            entity=SimpleNamespace(
                id=4999,
                title="Archived Niche Club",
                username=None,
                participants_count=650,
                megagroup=False,
                broadcast=False,
            ),
        ),
    ]

    res = asyncio.run(gw._iter_groups(_FakeIterClient(dialogs, archived_dialogs), limit=0))
    assert [r["peer_id"] for r in res] == [-1007001, -1005001, -1006001, -4999, -4001]
    assert all(r["peer_id"] != 111 for r in res)
    by_id = {r["peer_id"]: r for r in res}
    assert by_id[-4001]["kind"] == "private_group"
    assert by_id[-4001]["archived"] is False
    assert by_id[-4999]["kind"] == "private_group"
    assert by_id[-4999]["archived"] is True
    assert by_id[-1005001]["kind"] == "public_group"
    assert by_id[-1005001]["username"] == "app_growth_chat"
    assert by_id[-1006001]["kind"] == "private_channel"
    assert by_id[-1007001]["kind"] == "public_channel"


class _InventoryGateway(FakeGateway):
    def __init__(self, groups_by_session: dict[str, list[dict] | Exception]) -> None:
        super().__init__()
        self._groups_by_session = groups_by_session

    async def list_groups(self, session_path: str, limit: int = 0) -> list[dict]:
        entry = self._groups_by_session.get(session_path, [])
        if isinstance(entry, Exception):
            raise entry
        items = entry if limit is None or int(limit) <= 0 else entry[:limit]
        return [dict(x) for x in items]


def _insert_account(
    conn,
    *,
    phone: str,
    session_path: str,
    username: str,
    status: str = "connected",
    provider: str = "telegram",
) -> int:
    now = utc_now()
    cur = conn.execute(
        """
        INSERT INTO accounts (
            phone, session_path, status, telegram_user_id,
            telegram_username, telegram_name, provider, health, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
        """,
        (phone, session_path, status, 90000 + len(phone), username, username, provider, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def test_groups_inventory_endpoint_aggregates_filters_and_isolates_errors(tmp_path: Path) -> None:
    conn = connect(tmp_path / "groups_inv.db")
    init_db(conn)
    try:
        id1 = _insert_account(
            conn,
            phone="+381670001101",
            session_path=str(tmp_path / "s1.session"),
            username="tim_korznikov",
        )
        id2 = _insert_account(
            conn,
            phone="+381670001102",
            session_path=str(tmp_path / "s2.session"),
            username="tim_cros",
        )
        _insert_account(
            conn,
            phone="+381670001103",
            session_path=str(tmp_path / "s3.session"),
            username="wa_acc",
            provider="whatsapp",
        )
        _insert_account(
            conn,
            phone="+381670001104",
            session_path=str(tmp_path / "s4.session"),
            username="offline_acc",
            status="error",
        )

        gw = _InventoryGateway(
            {
                str(tmp_path / "s1.session"): [
                    {
                        "peer_id": -1001,
                        "title": "Closed SaaS Founders",
                        "username": None,
                        "participants_count": 410,
                        "kind": "private_group",
                    },
                    {
                        "peer_id": -1002,
                        "title": "AI Channel",
                        "username": "ai_news",
                        "participants_count": 5000,
                        "kind": "public_channel",
                    },
                ],
                str(tmp_path / "s2.session"): GatewayError("FloodWait 60s"),
            }
        )
        app = create_app(conn=conn, gateway=gw)
        with TestClient(app) as client:
            # Default groups_only=True excludes channels
            resp_default = client.get("/api/accounts/groups-inventory")
            assert resp_default.status_code == 200
            gonly = resp_default.json()
            assert gonly["total"] == 1
            assert gonly["groups"][0]["kind"] == "private_group"
            assert gonly["accounts_scanned"][0]["account_id"] == id1
            assert gonly["accounts_scanned"][0]["account_username"] == "@tim_korznikov"
            assert gonly["errors"][str(id2)] == "FloodWait 60s"

            resp_all = client.get("/api/accounts/groups-inventory?limit=0&groups_only=0")
            assert resp_all.status_code == 200
            data = resp_all.json()
            assert data["ok"] is True
            assert data["total"] == 2
            assert data["groups"][0]["title"] == "AI Channel"

            resp_filtered = client.get(f"/api/accounts/groups-inventory?account_ids={id2}")
            assert resp_filtered.status_code == 200
            assert resp_filtered.json()["total"] == 0
            assert str(id2) in resp_filtered.json()["errors"]
    finally:
        conn.close()


def test_fake_gateway_list_groups_excludes_personal_users() -> None:
    gw = FakeGateway(
        groups=[
            {"peer_id": 100, "title": "Personal DM", "is_user": True, "peer_type": "user", "participants_count": 1},
            {"peer_id": -200, "title": "Private Founders", "username": None, "participants_count": 250},
            {"peer_id": -300, "title": "Public Growth", "username": "pub_growth", "participants_count": 900},
        ]
    )
    res = asyncio.run(gw.list_groups("dummy.session", limit=10))
    assert [g["peer_id"] for g in res] == [-300, -200]
    assert res[0]["kind"] == "public_group"
    assert res[1]["kind"] == "private_group"
