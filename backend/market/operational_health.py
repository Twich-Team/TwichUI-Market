"""Sample functional health independently of orchestration probes and HTTP requests."""

import asyncio
import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text

from .db import Session, now
from .models import (
    CollectionRun, FeedCheck, ItemMedia, ItemMetadata, Market, MarketFeed, Observation,
    RetentionAutomation, RetentionExecution, SnapshotStatistic, StorageMeasurement,
)
from .security import admin

router = APIRouter()
logger = logging.getLogger(__name__)
SAMPLE_INTERVAL = 300
SAMPLE_TTL = 900
MAX_REPORT_BYTES = 256 * 1024
DB_MEASUREMENT_TTL = 3 * 3600
PRIORITY = {"healthy": 0, "unknown": 1, "degraded": 2, "critical": 3}
VALIDATION_FIELDS = ("validation_status", "identical_duplicates", "conflicting_duplicates",
                     "malformed_records", "rejected_records")
RESOURCE_FIELDS = ("process_peak_rss_bytes", "cgroup_memory_current_bytes",
                   "cgroup_memory_peak_bytes", "cgroup_memory_limit_bytes",
                   "cgroup_memory_limit_events", "cgroup_oom_events", "cgroup_oom_kill_events")


def overall(checks):
    return max((check["status"] for check in checks), key=PRIORITY.__getitem__, default="unknown")


def check(status, detail, action=None, **facts):
    return {"status": status, "detail": detail, "action": action, **facts}


def timestamp(value, *, http=False):
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if not isinstance(value, str):
        return None
    try:
        result = parsedate_to_datetime(value) if http else datetime.fromisoformat(value)
        return result.astimezone(UTC) if result.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def age(at, value):
    if value is None or value > at + timedelta(minutes=5):
        return None
    return max(0, int((at - value).total_seconds()))


def validation(run):
    return {field: getattr(run, field, None) for field in VALIDATION_FIELDS}


def recent_validation(db, model, at, *scope):
    amount_fields = VALIDATION_FIELDS[1:]
    values = db.execute(select(
        func.count(model.validation_status), *(func.sum(getattr(model, field)) for field in amount_fields)
    ).where(model.checked_at >= at - timedelta(days=1), *scope)).one()
    return {"validation_checks": values[0], **dict(zip(amount_fields, values[1:]))}


def auction_status(at, market, observation, recent, feeds, validation_24h=None):
    run = recent[0] if recent else None
    checked = timestamp(run.checked_at) if run else None
    published = timestamp(observation.upstream_modified, http=True) if observation else None
    published_age, check_age = age(at, published), age(at, checked)
    failures = max([market.failures, *(feed["consecutive_failures"] for feed in feeds)])
    # House 114 publishes approximately hourly. Allow a missed publication before
    # warning and a further publication interval before escalation.
    poll_seconds = max(300, market.interval_seconds)
    stale_after, critical_after = max(90 * 60, 3 * poll_seconds), max(3 * 3600, 6 * poll_seconds)
    if failures >= 4 or (published_age is not None and published_age >= critical_after):
        status, detail = "critical", "Auction collection is failing or upstream data is critically stale."
    elif (failures or (published_age is not None and published_age >= stale_after)
          or (check_age is not None and check_age >= max(3 * poll_seconds, 900))):
        status, detail = "degraded", "Auction collection is delayed or recent checks have failed."
    elif published_age is None or check_age is None or (market.unified_coverage and not feeds):
        status, detail = "unknown", "Upstream publication or collector evidence is missing."
    else:
        status, detail = "healthy", "Auction data and collector observations are current."
    return check(
        status, detail, None if status == "healthy" else "Inspect the house's latest validation and collector run.",
        region=market.region, house_id=market.house_id, market_id=market.id,
        upstream_snapshot_at=published, freshness_seconds=published_age, last_checked_at=checked,
        consecutive_failures=failures, latest_run_status=run.status if run else None,
        latest_http_status=run.http_status if run else None,
        latest_validation=validation(run), validation_24h=validation_24h, feeds=feeds,
        warning_after_seconds=stale_after, critical_after_seconds=critical_after,
    )


def coverage(db, market, snapshot_id):
    ids = select(SnapshotStatistic.item_id).where(SnapshotStatistic.snapshot_id == snapshot_id).distinct().subquery()
    named = (func.coalesce(ItemMetadata.name, ItemMetadata.fallback_name).is_not(None)
             & ItemMetadata.synthetic.is_(False))
    cached = ((ItemMedia.status == "available") & (ItemMedia.byte_count > 0)
              & ItemMedia.asset_hash.is_not(None) & ItemMedia.data.is_not(None))
    records = db.execute(
        select(func.count(), func.count().filter(named), func.count().filter(cached), ItemMedia.status)
        .select_from(ids)
        .outerjoin(ItemMetadata, (ItemMetadata.region == market.region) & (ItemMetadata.item_id == ids.c.item_id))
        .outerjoin(ItemMedia, (ItemMedia.region == market.region) & (ItemMedia.item_id == ids.c.item_id))
        .group_by(ItemMedia.status)
    ).all()
    total = sum(row[0] for row in records)
    named_count = sum(row[1] for row in records)
    cached_count = sum(row[2] for row in records)
    counts = {status or "unattempted": count for count, _, _, status in records}
    missing = counts.get("missing", 0)
    unresolved = sum(counts.get(key, 0) for key in ("unattempted", "error", "pending", "budget", "source_missing", "unavailable"))
    eligible = max(total - missing, 0)
    return dict(market_id=market.id, house_id=market.house_id, items=total, names=named_count,
                cached_icons=cached_count, known_missing_icons=missing, backlog=unresolved,
                media_status=counts, name_ratio=named_count / total if total else None,
                icon_ratio=cached_count / eligible if eligible else None)


def enrichment_status(coverage_by_house):
    items = [row for row in coverage_by_house if row["items"]]
    if not items:
        return check("unknown", "No current item coverage sample.", houses=coverage_by_house)
    failed = any(
        row["name_ratio"] < .99 or row["backlog"] > max(5, row["items"] * .01)
        or (row["icon_ratio"] is not None and row["icon_ratio"] < .99)
        for row in items
    )
    if failed:
        return check("degraded", "Metadata or artwork coverage is below target.",
                     "Check artwork provider failures and the enrichment backlog.", houses=coverage_by_house)
    return check("healthy", "Metadata and available artwork coverage meet the target.", houses=coverage_by_house)


def resource_status(at, runs):
    samples = [run for run in runs if getattr(run, "cgroup_memory_limit_bytes", None)]
    report = samples[0] if samples else None
    observed_at = timestamp(report.checked_at) if report else None
    if report is None or age(at, observed_at) is None or age(at, observed_at) >= SAMPLE_TTL:
        return check("unknown", "Current collector resource evidence is unavailable.", observed_at=observed_at)
    facts = {field: getattr(report, field) for field in RESOURCE_FIELDS}
    limit = report.cgroup_memory_limit_bytes
    current = report.cgroup_memory_current_bytes
    prior = next((run for run in samples[1:] if run.cgroup_memory_limit_bytes == limit), None)
    prior_kills = prior.cgroup_oom_kill_events if prior else None
    kills = report.cgroup_oom_kill_events
    incremental_oom = kills is not None and prior_kills is not None and kills > prior_kills
    pressure = current / limit if current is not None else None
    status = ("critical" if incremental_oom or (pressure is not None and pressure >= .95)
              else "degraded" if pressure is not None and pressure >= .80
              else "unknown" if pressure is None else "healthy")
    return check(status, "Collector memory sample recorded during a collection check.",
                 None if status == "healthy" else "Check the collector's cgroup counters and container events.",
                 observed_at=observed_at, **facts)


def retention_status(at, automation, run):
    state = run.status if run else None
    finished = timestamp(run.finished_at) if run else None
    started = timestamp(run.started_at) if run else None
    if not automation or not automation.enabled:
        status, detail = "unknown", "Automatic retention is disabled or has no execution configuration."
    elif state in ("paused", "failed", "interrupted"):
        status, detail = "degraded", f"The latest retention execution is {state}."
    elif state == "running" and (age(at, started) or 0) < 3600:
        status, detail = "healthy", "The scheduled retention execution is running."
    elif state in ("complete", "budget_exhausted") and finished and (age(at, finished) or 0) < 30 * 3600:
        status, detail = "healthy", "The scheduled retention execution completed."
    elif run:
        status, detail = "degraded", "The retention execution has not completed within its expected window."
    else:
        status, detail = "unknown", "No completed retention execution has been observed."
    return check(status, detail, None if status == "healthy" else "Review retention execution and recovery evidence.",
                 execution_status=state, started_at=started, finished_at=finished,
                 next_run_at=timestamp(automation.next_run_at) if automation else None,
                 rows_processed=run.rows_processed if run else None)


def storage_status(at, latest, previous):
    if latest is None:
        return check("unknown", "Database allocation has not been sampled.")
    observed_at = timestamp(latest.sampled_at)
    growth = latest.database_bytes - previous.database_bytes if previous else None
    free = latest.filesystem_available_bytes
    sample_age = age(at, observed_at)
    status = ("unknown" if sample_age is None or sample_age >= DB_MEASUREMENT_TTL or free is None
              else "critical" if free < 2 * 1024**3 else "degraded" if free < 4 * 1024**3 else "healthy")
    return check(status, "Storage monitor allocation and filesystem sample.",
                 None if status == "healthy" else "Check database growth, retention and Backbone filesystem capacity.",
                 observed_at=observed_at, database_bytes=latest.database_bytes, filesystem_available_bytes=free,
                 growth_bytes=growth, growth_sample_start=timestamp(previous.sampled_at) if previous else None)


def database_checks(at):
    with Session() as db:
        if db.bind.dialect.name == "postgresql":
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '2s'"))
        houses, artwork, runs = [], [], []
        for market in db.scalars(select(Market).where(Market.enabled.is_(True)).order_by(Market.id)):
            observation = db.scalar(select(Observation).where(
                Observation.market_id == market.id, Observation.synthetic.is_(False)
            ).order_by(Observation.retrieved_at.desc(), Observation.id.desc()).limit(1))
            recent = list(db.scalars(select(CollectionRun).where(CollectionRun.market_id == market.id)
                          .order_by(CollectionRun.checked_at.desc(), CollectionRun.id.desc()).limit(8)))
            feeds = []
            if market.unified_coverage:
                for feed in db.scalars(select(MarketFeed).where(
                    MarketFeed.market_id == market.id, MarketFeed.enabled.is_(True)
                ).order_by(MarketFeed.source_kind)):
                    latest = db.scalar(select(FeedCheck).where(
                        FeedCheck.market_id == market.id, FeedCheck.source_kind == feed.source_kind
                    ).order_by(FeedCheck.checked_at.desc(), FeedCheck.id.desc()).limit(1))
                    feeds.append(dict(kind=feed.source_kind, consecutive_failures=feed.failures,
                                      upstream_snapshot_at=timestamp(feed.last_modified, http=True),
                                      last_checked_at=timestamp(feed.last_check), validation=validation(latest),
                                      validation_24h=recent_validation(
                                          db, FeedCheck, at, FeedCheck.market_id == market.id,
                                          FeedCheck.source_kind == feed.source_kind,
                                      )))
            houses.append(auction_status(at, market, observation, recent, feeds,
                                         recent_validation(db, CollectionRun, at, CollectionRun.market_id == market.id)))
            runs.extend(recent)
            if observation:
                artwork.append(coverage(db, market, observation.snapshot_id))
        measurement = db.scalar(select(StorageMeasurement).order_by(StorageMeasurement.sampled_at.desc()).limit(1))
        older = db.scalar(select(StorageMeasurement).where(StorageMeasurement.sampled_at <=
                          measurement.sampled_at - timedelta(days=1)).order_by(
                              StorageMeasurement.sampled_at.desc()).limit(1)) if measurement else None
        automation = db.get(RetentionAutomation, 1)
        execution = db.scalar(select(RetentionExecution).order_by(RetentionExecution.id.desc()).limit(1))
        return {
            "auctions": check(overall(houses), "Latest verified auction data by configured house.", houses=houses),
            "enrichment": enrichment_status(artwork),
            "collector": resource_status(at, sorted(runs, key=lambda run: timestamp(run.checked_at), reverse=True)),
            "retention": retention_status(at, automation, execution),
            "database": storage_status(at, measurement, older),
        }


def read_object(path, limit=MAX_REPORT_BYTES):
    try:
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        value = json.loads(data) if len(data) <= limit else None
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def backup_checks(at, backup, recovery):
    measured = timestamp(backup.get("measured_at"))
    receipt_age = age(at, measured)
    fresh = receipt_age is not None and receipt_age < SAMPLE_TTL
    last_backup = timestamp(backup.get("last_success"))
    backup_age = age(at, last_backup)
    interval = backup.get("interval_seconds")
    recent_failure = backup.get("latest_backup_status") in ("failed", "interrupted")
    if fresh and backup.get("schedule_enabled") is False:
        status = "degraded"
    elif not fresh or type(interval) is not int or interval <= 0 or backup_age is None:
        status = "unknown"
    elif backup_age >= 2 * interval:
        status = "critical"
    elif recent_failure or backup_age >= interval + 2 * 3600:
        status = "degraded"
    else:
        status = "healthy"
    archive = check(status, "Application-consistent backup schedule and last integrity-checked archive.",
                    None if status == "healthy" else "Review backup manager scheduling, job status and archive capacity.",
                    last_success_at=last_backup, latest_job_status=backup.get("latest_backup_status"),
                    next_scheduled_at=timestamp(backup.get("next_scheduled_at")), observed_at=measured)

    verified = timestamp(recovery.get("off_vm_verified_at"))
    expires = timestamp(recovery.get("expires_at"))
    verified_age = age(at, verified)
    if recovery.get("off_vm_verified") is not True or verified_age is None or expires is None:
        status, detail = "unknown", "No verifiable off-VM restore receipt is available."
    elif at >= expires:
        status, detail = "critical", "Off-VM restore verification has expired."
    elif expires - at <= timedelta(hours=4) or (fresh and backup.get("latest_restore_status") == "failed"):
        status, detail = "degraded", "Off-VM restore verification is close to expiration or the latest attempt failed."
    else:
        status, detail = "healthy", "Off-VM restore verification is current."
    restore = check(status, detail, None if status == "healthy" else
                    "Run or repair the isolated restore verification before retention proceeds.",
                    last_verified_at=verified, expires_at=expires, observed_at=measured,
                    latest_job_status=backup.get("latest_restore_status") if fresh else None)
    capacity = {}
    for target in ("backup", "restore"):
        available = backup.get(f"{target}_available_bytes")
        required = backup.get(f"{target}_required_bytes")
        warning = backup.get(f"{target}_warning_bytes")
        status = "unknown"
        capacity_at = timestamp(backup.get("backup_capacity_measured_at")) if target == "backup" else measured
        capacity_age = age(at, capacity_at)
        if (fresh and capacity_age is not None and capacity_age < SAMPLE_TTL
                and type(available) is int and type(required) is int and type(warning) is int):
            status = "critical" if available < required else "degraded" if available < warning else "healthy"
        capacity[target] = check(status, f"{target.capitalize()} storage headroom.",
                                 None if status == "healthy" else f"Review free space and required {target} capacity.",
                                 available_bytes=available, required_bytes=required, warning_bytes=warning,
                                 observed_at=capacity_at)
    if backup.get("backup_budget_bytes") is not None:
        measured = timestamp(backup.get("backup_budget_measured_at"))
        available = backup.get("backup_budget_available_bytes")
        required = backup.get("backup_budget_required_bytes")
        warning = backup.get("backup_budget_warning_bytes")
        age_seconds = age(at, measured)
        budget_status = "unknown"
        if (fresh and age_seconds is not None and age_seconds < 2 * 3600
                and all(type(value) is int for value in (available, required, warning))):
            budget_status = "critical" if available < required else "degraded" if available < warning else "healthy"
        budget = check(budget_status, "Managed archive budget headroom.", observed_at=measured,
                       available_bytes=available, required_bytes=required, warning_bytes=warning)
        combined = overall([capacity["backup"], budget])
        capacity["backup"].update(status=combined, managed_budget=budget,
                                  action=None if combined == "healthy" else "Review TrueNAS space and the managed archive budget.")
    return {"backup": archive, "restore": restore, "backup_capacity": capacity["backup"],
            "restore_capacity": capacity["restore"]}


def collect(at):
    try:
        checks = database_checks(at)
    except Exception as error:
        logger.warning("Market operational database sample failed (%s)", type(error).__name__)
        checks = {name: check("unknown", "Database observation failed.", "Check database sample access and latency.")
                  for name in ("auctions", "enrichment", "collector", "retention", "database")}
    checks.update(backup_checks(
        at, read_object(Path("/backup-status/operational.json"), 16384),
        read_object(Path("/retention-recovery/evidence.json"), 16384),
    ))
    return {"schema_version": 1, "status": overall(checks.values()), "sampled_at": at, "checks": checks}


def report_path():
    return Path(os.environ.get("MARKET_OPERATIONAL_REPORT", "/tmp/market-operational/report.json"))


def save_report(path, report):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump(report, stream, default=lambda value: value.isoformat(), allow_nan=False)
            stream.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def current_report(at, path):
    report = read_object(path)
    sampled = timestamp(report.get("sampled_at"))
    seconds = age(at, sampled)
    if report.get("schema_version") != 1 or seconds is None or seconds >= SAMPLE_TTL:
        return {"schema_version": 1, "status": "unknown", "sampled_at": sampled.isoformat() if sampled else None,
                "stale": sampled is not None,
                "checks": {"sampler": check("unknown", "No current operational sample.",
                                            "Check the Market operations sampler and its last observation.")}}
    return {**report, "stale": False}


def sample():
    try:
        save_report(report_path(), collect(now()))
    except (OSError, ValueError):
        logger.warning("Market operational report could not be persisted")


async def run_sampler():
    while True:
        await asyncio.to_thread(sample)
        await asyncio.sleep(SAMPLE_INTERVAL)


@asynccontextmanager
async def lifespan(_app):
    if os.environ.get("MARKET_OPERATIONAL_SAMPLER") != "true":
        yield
        return
    task = asyncio.create_task(run_sampler())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@router.get("/api/v1/admin/operational-health")
def operational_health(_user=Depends(admin)):
    return current_report(now(), report_path())


if __name__ == "__main__":
    print(json.dumps(current_report(now(), report_path()), separators=(",", ":")))
