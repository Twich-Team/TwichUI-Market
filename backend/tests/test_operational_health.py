from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy.exc import OperationalError

from market import operational_health as health
from market.app import app
from market.db import session
from market.models import ItemMedia, ItemMetadata, Market, Snapshot, SnapshotStatistic


AT = datetime(2026, 12, 13, 9, tzinfo=UTC)
HOUR = timedelta(hours=1)


def test_readiness_and_liveness_are_independent_of_operations(client, owner, monkeypatch, tmp_path):
    monkeypatch.setenv("MARKET_OPERATIONAL_REPORT", str(tmp_path / "report.json"))
    assert client.get("/api/v1/health/live").json()["status"] == "ok"
    assert client.get("/api/v1/health/ready").json()["status"] == "ok"
    assert client.get("/api/v1/admin/operational-health").json()["status"] == "unknown"
    owner.cookies.clear()
    assert client.get("/api/v1/admin/operational-health").status_code == 401

    class Offline:
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, _query):
            raise OperationalError("SELECT", {}, RuntimeError("private connection data"))

    app.dependency_overrides[session] = lambda: Offline()
    assert client.get("/api/v1/health/live").status_code == 200
    response = client.get("/api/v1/health/ready")
    assert response.status_code == 503
    assert response.json() == {"detail": "Market database is unavailable"}


def test_snapshot_freshness_uses_accepted_upstream_timestamp():
    house = SimpleNamespace(id=2, region="us", house_id=114, failures=0, interval_seconds=300,
                            unified_coverage=False)
    observation = SimpleNamespace(upstream_modified="Sun, 13 Dec 2026 08:00:00 GMT")
    run = SimpleNamespace(checked_at=AT, status="unchanged", http_status=304)
    assert health.auction_status(AT, house, observation, [run], [])["status"] == "healthy"
    house.failures = 1
    assert health.auction_status(AT, house, observation, [run], [])["status"] == "degraded"
    house.failures = 4
    assert health.auction_status(AT, house, observation, [run], [])["status"] == "critical"
    house.failures = 0
    observation.upstream_modified = "Sun, 13 Dec 2026 05:00:00 GMT"
    assert health.auction_status(AT, house, observation, [run], [])["status"] == "critical"
    assert health.auction_status(AT, house, None, [run], [])["status"] == "unknown"


def test_coverage_counts_distinct_latest_items_and_known_missing(database):
    with database.begin() as db:
        market = Market(region="us", ruleset_id=2, house_id=114, source_kind="auctions",
                        label="Horde", enabled=True, verified=True)
        db.add(market)
        db.flush()
        snapshot = Snapshot(market_id=market.id, content_hash="c" * 64, listing_count=4)
        db.add(snapshot)
        db.flush()
        for item, variant in [(1, "a"), (1, "b"), (2, "c"), (3, "d")]:
            db.add(SnapshotStatistic(snapshot_id=snapshot.id, item_id=item, variant_key=variant * 64,
                                     listing_count=1, supply=1, priced_supply=1, source_kind="auctions"))
        db.add_all([
            ItemMetadata(region="us", item_id=1, name="Example", namespace="static-us"),
            ItemMetadata(region="us", item_id=2, fallback_name="Other", namespace="static-us"),
            ItemMedia(region="us", item_id=1, status="available", data=b"example",
                      asset_hash="b" * 64, byte_count=7),
            ItemMedia(region="us", item_id=2, status="missing"),
        ])
        db.flush()
        sampled = health.coverage(db, market, snapshot.id)
    assert sampled["items"] == 3
    assert sampled["names"] == 2
    assert sampled["cached_icons"] == 1
    assert sampled["known_missing_icons"] == 1
    assert sampled["backlog"] == 1
    assert sampled["icon_ratio"] == .5
    assert health.enrichment_status([sampled])["status"] == "degraded"


def test_restore_expiry_and_failure_clear_only_after_fresh_verification():
    backup = {"measured_at": AT.isoformat(), "last_success": (AT - HOUR).isoformat(), "interval_seconds": 43200,
              "backup_available_bytes": 100, "backup_required_bytes": 50, "backup_warning_bytes": 75,
              "backup_capacity_measured_at": AT.isoformat(),
              "restore_available_bytes": 20, "restore_required_bytes": 50, "restore_warning_bytes": 75,
              "latest_restore_status": "failed"}
    recovery = {"off_vm_verified": True, "off_vm_verified_at": (AT - HOUR).isoformat(),
                "expires_at": (AT - HOUR).isoformat()}
    checks = health.backup_checks(AT, backup, recovery)
    assert checks["backup"]["status"] == "healthy"
    assert checks["restore"]["status"] == "critical"
    assert checks["restore"]["action"]
    assert checks["restore_capacity"]["status"] == "critical"
    recovery["expires_at"] = (AT + 12 * HOUR).isoformat()
    assert health.backup_checks(AT, backup, recovery)["restore"]["status"] == "degraded"
    backup["latest_restore_status"] = "verified"
    backup["restore_available_bytes"] = 100
    checks = health.backup_checks(AT, backup, recovery)
    assert health.overall(checks.values()) == "healthy"
    backup.update(backup_budget_bytes=500, backup_budget_measured_at=AT.isoformat(),
                  backup_budget_available_bytes=15, backup_budget_required_bytes=20,
                  backup_budget_warning_bytes=70)
    assert health.backup_checks(AT, backup, recovery)["backup_capacity"]["status"] == "critical"
    assert health.backup_checks(AT, {}, {})["backup"]["status"] == "unknown"


def test_freshness_of_saved_report_and_retention_transitions(tmp_path):
    path = tmp_path / "status" / "ops.json"
    health.save_report(path, {"schema_version": 1, "sampled_at": AT, "status": "critical", "checks": {}})
    assert health.current_report(AT + timedelta(minutes=5), path)["status"] == "critical"
    assert health.current_report(AT + timedelta(minutes=15), path)["stale"] is True
    assert health.current_report(AT + timedelta(minutes=15), path)["status"] == "unknown"

    automation = SimpleNamespace(enabled=True, next_run_at=AT + 24 * HOUR)
    run = SimpleNamespace(status="paused", started_at=AT, finished_at=AT, rows_processed=0)
    assert health.retention_status(AT, automation, run)["status"] == "degraded"
    run.status = "complete"
    assert health.retention_status(AT, automation, run)["status"] == "healthy"
