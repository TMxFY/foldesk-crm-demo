from pathlib import Path

from app import cloud_persistence as cp
from app.db import connect, init_db


def _make_valid_crm_db(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        init_db(conn)
        conn.commit()
    finally:
        conn.close()


def test_restore_from_cloud_fast_boot_skips_r2_on_valid_vps_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "crm.db"
    _make_valid_crm_db(db_path)

    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.delenv("CRMTG_FORCE_CLOUD_RESTORE_ON_BOOT", raising=False)

    http_calls = []
    monkeypatch.setattr(
        cp,
        "_resolve_r2_config",
        lambda conn=None: http_calls.append("resolve") or {"account_id": "a", "access_key": "k", "secret_key": "s", "bucket": "b"},
    )
    monkeypatch.setattr(
        cp.httpx,
        "Client",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("HTTP client must not be called on fast VPS boot")),
    )

    res = cp.restore_from_cloud(db_path, force=False)
    assert res == {
        "ok": True,
        "restored": False,
        "configured": True,
        "reason": "local_vps_db_present",
    }
    assert http_calls == []


def test_restore_from_cloud_force_true_calls_r2_even_with_valid_vps_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "crm.db"
    _make_valid_crm_db(db_path)

    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.delenv("CRMTG_FORCE_CLOUD_RESTORE_ON_BOOT", raising=False)

    calls = []
    monkeypatch.setattr(cp, "_resolve_r2_config", lambda conn=None: calls.append("resolve") or None)

    res = cp.restore_from_cloud(db_path, force=True)
    assert res == {"ok": False, "restored": False, "configured": False}
    assert calls == ["resolve"]


def test_restore_from_cloud_force_env_override_calls_r2(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "crm.db"
    _make_valid_crm_db(db_path)

    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.setenv("CRMTG_FORCE_CLOUD_RESTORE_ON_BOOT", "1")

    calls = []
    monkeypatch.setattr(cp, "_resolve_r2_config", lambda conn=None: calls.append("resolve") or None)

    res = cp.restore_from_cloud(db_path, force=False)
    assert res == {"ok": False, "restored": False, "configured": False}
    assert calls == ["resolve"]


def test_restore_from_cloud_missing_or_corrupt_vps_db_falls_back_to_r2(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CRMTG_VPS_RUNTIME", "1")
    monkeypatch.delenv("CRMTG_FORCE_CLOUD_RESTORE_ON_BOOT", raising=False)

    calls = []
    monkeypatch.setattr(cp, "_resolve_r2_config", lambda conn=None: calls.append("resolve") or None)

    missing_res = cp.restore_from_cloud(tmp_path / "missing.db", force=False)
    assert missing_res == {"ok": False, "restored": False, "configured": False}

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlite database" * 300)
    corrupt_res = cp.restore_from_cloud(corrupt_db, force=False)
    assert corrupt_res == {"ok": False, "restored": False, "configured": False}

    assert calls == ["resolve", "resolve"]


def test_restore_from_cloud_non_vps_runtime_preserves_r2_lookup(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "crm.db"
    _make_valid_crm_db(db_path)

    monkeypatch.delenv("CRMTG_VPS_RUNTIME", raising=False)
    monkeypatch.delenv("CRMTG_FORCE_CLOUD_RESTORE_ON_BOOT", raising=False)

    calls = []
    monkeypatch.setattr(cp, "_resolve_r2_config", lambda conn=None: calls.append("resolve") or None)

    res = cp.restore_from_cloud(db_path, force=False)
    assert res == {"ok": False, "restored": False, "configured": False}
    assert calls == ["resolve"]
