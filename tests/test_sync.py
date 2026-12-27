import asyncio
import time
from datetime import datetime, timedelta, timezone

import cloud_mcp

from oppo_health.catalog import build_catalog
from oppo_health.storage import BEIJING, Repository
from oppo_health.sync import SyncService


def test_sync_backfill_deduplicates_and_respects_due(settings, fake_legacy, tmp_path):
    catalog = build_catalog(fake_legacy.MCP_METRIC_CHOICES)
    settings = settings.__class__(**(settings.__dict__ | {"database_path": tmp_path / "health.sqlite3", "legacy_database_path": tmp_path / "legacy.db"}))
    repo = Repository(settings.database_path, fake_legacy, catalog, settings.legacy_database_path)
    service = SyncService(repo, fake_legacy, settings, catalog)
    first = asyncio.run(service.sync(["steps"], mode="backfill"))
    assert first["status"] == "success"
    assert fake_legacy.calls == [("steps", 365)]
    assert repo.metric_count("steps") == 1
    second = asyncio.run(service.sync(["steps"], mode="backfill"))
    assert second["metrics"][0]["status"] == "deferred"
    third = asyncio.run(service.sync(["steps"], mode="incremental", force=True))
    assert third["status"] == "success"
    assert fake_legacy.calls[-1] == ("steps", 7)
    assert repo.metric_count("steps") == 1
    service.close()

def test_missing_oppo_auth_blocks_without_upstream_calls(settings, fake_legacy, tmp_path):
    catalog = build_catalog(fake_legacy.MCP_METRIC_CHOICES)
    settings = settings.__class__(**(settings.__dict__ | {"database_path": tmp_path / "health.sqlite3", "legacy_database_path": tmp_path / "legacy.db"}))
    repo = Repository(settings.database_path, fake_legacy, catalog, settings.legacy_database_path)

    def missing_auth():
        raise FileNotFoundError("auth not mounted")

    fake_legacy._load_auth = missing_auth
    service = SyncService(repo, fake_legacy, settings, catalog)
    result = asyncio.run(service.sync(["steps"], mode="backfill", force=True))
    assert result["metrics"][0]["status"] == "blocked_auth"
    assert repo.sync_status("steps")["metrics"][0]["status"] == "blocked_auth"
    assert fake_legacy.calls == []
    service.close()


def test_expiry_blocks_sync_then_new_auth_recovers_from_last_beijing_day(settings, fake_legacy):
    repo = Repository(settings.database_path, fake_legacy, build_catalog(fake_legacy.MCP_METRIC_CHOICES), settings.legacy_database_path)
    auth = fake_legacy._load_auth()
    fake_legacy._load_auth = lambda: auth
    service = SyncService(repo, fake_legacy, settings, repo.catalog)
    try:
        last = (datetime.now(BEIJING) - timedelta(days=7)).replace(hour=1)
        repo.set_sync_state("steps", status="success", backfill_complete=1,
                            last_success_at=last.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))
        auth["access_token_exp"] = int(time.time() * 1000) - 1000
        assert service._sync_one("steps", "incremental")["status"] == "blocked_auth"
        assert not fake_legacy.calls
        auth["access_token_exp"] = str(int(time.time() + 3600))
        assert service._sync_one("steps", "incremental")["status"] == "success"
        assert fake_legacy.calls == [("steps", 8)]
        repo.set_sync_state("steps", status="failed", last_success_at="2000-01-01T00:00:00Z")
        service._sync_one("steps", "incremental", force=True)
        assert fake_legacy.calls[-1] == ("steps", settings.retention_days)
    finally:
        service.close()


def test_daily_recovery_uses_full_beijing_days(monkeypatch, tmp_path):
    calls = []

    def capture(path, body, auth):
        calls.append(body)
        return {"errorCode": 0, "body": []}

    monkeypatch.setattr(cloud_mcp, "CACHE_DB", str(tmp_path / "raw.db"))
    monkeypatch.setattr(cloud_mcp, "_load_auth", lambda: {})
    monkeypatch.setattr(cloud_mcp, "_post", capture)
    cloud_mcp.cloud_sync("heart_rate", days=8)
    assert len(calls) == 8
    assert calls[0]["startTimestamp"] == cloud_mcp._first_day_timestamp(8)
    assert calls[-1]["endTimestamp"] == cloud_mcp._first_day_timestamp(1) + 86_399_999
    assert all(a["endTimestamp"] + 1 == b["startTimestamp"] for a, b in zip(calls, calls[1:]))


def test_upstream_retries_transient_curl_errors(monkeypatch, settings, fake_legacy, tmp_path):
    import oppo_health.sync as sync_module

    catalog = build_catalog(fake_legacy.MCP_METRIC_CHOICES)
    settings = settings.__class__(**(settings.__dict__ | {"database_path": tmp_path / "health.sqlite3", "legacy_database_path": tmp_path / "legacy.db"}))
    repo = Repository(settings.database_path, fake_legacy, catalog, settings.legacy_database_path)
    service = SyncService(repo, fake_legacy, settings, catalog)
    responses = iter([{"http_error": 28, "body": "non_json_response"}, {"errorCode": 0, "body": {"ok": True}}])
    requests = []
    sleeps = []

    def original(path, body, auth, timeout=20):
        requests.append((path, body))
        return next(responses)

    monkeypatch.setattr(service, "_original_post", original)
    monkeypatch.setattr(sync_module.time, "sleep", lambda seconds: sleeps.append(seconds))
    assert fake_legacy._post("/fixture", {"page": 1}, {}) == {"errorCode": 0, "body": {"ok": True}}
    assert len(requests) == 2
    assert sleeps == [2]
    service.close()
