"""Sequential scheduled collector. Live verification is required per market."""
import base64
import json
import logging
import os
import signal
import sys
import time
import uuid
from datetime import timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from sqlalchemy import select, text
from sqlalchemy.exc import DataError, IntegrityError
from .db import Session, now
from .ingest import ListingCapacityExceeded, SnapshotValidationError, Validation, ingest, record_daily
from .models import CollectionRun, Market, Observation
from .probe import REGIONS, request
from .security import aware

log = logging.getLogger('market.worker')
# The Forever auction publisher refreshes approximately hourly. A rejected
# body should not make us skip the next publication window.
VALIDATION_RETRY_CAP_SECONDS = 30 * 60


class UpstreamFailure(Exception):
    def __init__(self, reason, status=None, retry_after=None):
        self.reason, self.status, self.retry_after = reason, status, retry_after
        super().__init__(reason)


def retry_seconds(value, at):
    if value is None:
        return 0
    try:
        seconds = int(value) if str(value).isdigit() else int((aware(parsedate_to_datetime(value)) - at).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(seconds, 86400))


def collection_retry_delay(error, failures, at, *, http_status):
    content_rejected = (http_status == 200 and isinstance(error, SnapshotValidationError)
                        and not isinstance(error, ListingCapacityExceeded))
    ceiling = VALIDATION_RETRY_CAP_SECONDS if content_rejected else 86400
    retry_after = retry_seconds(error.retry_after, at) if isinstance(error, UpstreamFailure) else 0
    return max(300, min(300 * 2**min(failures - 1, 8), ceiling), retry_after)


class BlizzardClient:
    def __init__(self, transport=request):
        self.transport = transport
        self.token = None
        self.expires = 0
        self.blocked_until = 0

    def throttle(self,metadata):
        if metadata['status']==429:
            self.blocked_until=time.monotonic()+max(300,retry_seconds(metadata['headers'].get('Retry-After'),now()))

    def authenticate(self):
        if time.monotonic()<self.blocked_until:
            raise UpstreamFailure('Upstream rate-limit cooldown',retry_after=str(int(self.blocked_until-time.monotonic())+1))
        if self.token and self.expires > time.monotonic():
            return self.token
        client_id, secret = os.environ.get('BLIZZARD_CLIENT_ID'), os.environ.get('BLIZZARD_CLIENT_SECRET')
        if not client_id or not secret:
            raise UpstreamFailure('Blizzard credentials missing')
        basic = base64.b64encode(f'{client_id}:{secret}'.encode()).decode()
        metadata, body = self.transport('https://oauth.battle.net/token', data=b'grant_type=client_credentials',
                                        authorization=f'Basic {basic}')
        self.throttle(metadata)
        if metadata['status'] != 200:
            raise UpstreamFailure('OAuth request failed', metadata['status'], metadata['headers'].get('Retry-After'))
        result = json.loads(body)
        if not isinstance(result, dict): raise UpstreamFailure('Invalid OAuth response')
        token, lifetime = result.get('access_token'), result.get('expires_in')
        if not isinstance(token, str) or not token or type(lifetime) is not int or lifetime < 60:
            raise UpstreamFailure('Invalid OAuth response')
        self.token, self.expires = token, time.monotonic() + min(lifetime - 30, 86400)
        return self.token

    def fetch(self, market):
        if market.region not in REGIONS or market.source_kind not in ('auctions', 'commodities'):
            raise UpstreamFailure('Invalid market mapping')
        if market.ruleset_id <= 0 or market.house_id <= 0:
            raise UpstreamFailure('Invalid market mapping')
        path = f'/data/wow/ruleset/{market.ruleset_id}/auctions/{market.house_id}'
        if market.source_kind == 'commodities':
            path += '/commodities'
        url = f'https://{market.region}.api.blizzard.com{path}?' + urlencode({
            'namespace':f'dynamic-forever-{market.region}', 'locale':'en_US'})
        metadata, body = self.transport(url, token=self.authenticate(), conditional={
            'If-None-Match':market.etag, 'If-Modified-Since':market.last_modified})
        self.throttle(metadata)
        if metadata['status'] == 401:
            self.token, self.expires = None, 0
        return metadata, body

    def fetch_item(self,region,item_id):
        if region not in REGIONS or type(item_id) is not int or not 1<=item_id<=2**31-1:
            raise UpstreamFailure('Invalid metadata mapping')
        url=f'https://{region}.api.blizzard.com/data/wow/item/{item_id}?'+urlencode({
            'namespace':f'static-forever-{region}','locale':'en_US'})
        metadata,body=self.transport(url,token=self.authenticate(),timeout=10,max_bytes=262144)
        self.throttle(metadata)
        if metadata['status']==401:
            self.token,self.expires=None,0
        return metadata,body

    def fetch_item_media(self,region,item_id):
        if region not in REGIONS or type(item_id) is not int or not 1<=item_id<=2**31-1:
            raise UpstreamFailure('Invalid metadata mapping')
        url=f'https://{region}.api.blizzard.com/data/wow/media/item/{item_id}?'+urlencode({
            'namespace':f'static-forever-{region}','locale':'en_US'})
        metadata,body=self.transport(url,token=self.authenticate(),timeout=10,max_bytes=262144)
        self.throttle(metadata)
        if metadata['status']==401:self.token,self.expires=None,0
        return metadata,body


def record_resource_usage(run, root=Path('/sys/fs/cgroup')):
    if sys.platform != 'linux':
        return
    import resource
    run.process_peak_rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024

    def read_number(name):
        try:
            return int((root / name).read_text())
        except (OSError, ValueError):
            return None

    limit = read_number('memory.max')
    if limit is None:
        return
    run.cgroup_memory_limit_bytes = limit
    run.cgroup_memory_current_bytes = read_number('memory.current')
    run.cgroup_memory_peak_bytes = read_number('memory.peak')
    try:
        events = dict(line.split() for line in (root / 'memory.events').read_text().splitlines())
        run.cgroup_memory_limit_events = int(events['max'])
        run.cgroup_oom_events = int(events['oom'])
        run.cgroup_oom_kill_events = int(events['oom_kill'])
    except (OSError, ValueError, KeyError):
        pass


def collect_once(factory=Session, client=None, *, at=None, max_database_bytes=None):
    at = at or now()
    client = client or BlizzardClient()
    with factory.begin() as db:
        if db.bind.dialect.name == 'postgresql':
            # Global lock keeps all collector processes sequential; released on crash/rollback.
            if not db.scalar(text('SELECT pg_try_advisory_xact_lock(7140232)')):
                return False
        market = db.scalar(select(Market).where(Market.enabled.is_(True), Market.verified.is_(True),
            Market.next_check <= at).order_by(Market.next_check, Market.id).with_for_update(skip_locked=True).limit(1))
        if not market:
            return False
        started = time.monotonic()
        run = CollectionRun(market_id=market.id, checked_at=at, status='failed')
        db.add(run)
        validation = None
        try:
            from .capacity import status as capacity_status
            capacity = capacity_status(db, limit=max_database_bytes)
            if capacity['paused_reason']:
                raise UpstreamFailure(capacity['paused_reason'])
            from .models import MarketFeed
            if market.unified_coverage:
                feeds = list(db.scalars(select(MarketFeed).where(MarketFeed.market_id == market.id,
                    MarketFeed.enabled.is_(True)).order_by(MarketFeed.source_kind)))
                from .feed_collection import collect_feeds
                collect_feeds(db, market, feeds, client, at, run)
                run.duration_seconds = int(time.monotonic() - started)
                record_resource_usage(run)
                log.info('market=%s status=%s http=%s', market.id, run.status, run.http_status)
                return True
            if db.scalar(select(MarketFeed.market_id).where(MarketFeed.market_id==market.id).limit(1)) is not None:
                raise UpstreamFailure('Unified feed configuration requires a compatible collector; collection paused')
            recovering = market.failures > 0
            transport = SimpleNamespace(region=market.region, ruleset_id=market.ruleset_id,
                house_id=market.house_id, source_kind=market.source_kind,
                etag=None if recovering else market.etag,
                last_modified=None if recovering else market.last_modified)
            metadata, body = client.fetch(transport)
            run.http_status = metadata['status']
            run.payload_bytes = len(body)
            if metadata['status'] == 200:
                # A savepoint rolls back partially imported data while preserving the failure record.
                validation = Validation()
                with db.begin_nested():
                    ingest(db, market.id, body, request_key=uuid.uuid4().hex, retrieved_at=at,
                           modified=metadata['headers'].get('Last-Modified'), validation=validation)
                market.etag = metadata['headers'].get('ETag')
                run.status = 'collected'
            elif metadata['status'] == 304:
                latest = db.scalar(select(Observation).where(Observation.market_id == market.id)
                    .order_by(Observation.retrieved_at.desc(), Observation.id.desc()).limit(1))
                if not latest:
                    market.etag, market.last_modified = None, None
                    raise SnapshotValidationError('304 without prior snapshot')
                if recovering:
                    raise SnapshotValidationError('304 during unconditional snapshot recovery')
                observation=Observation(market_id=market.id, snapshot_id=latest.snapshot_id,
                    request_key=uuid.uuid4().hex, retrieved_at=at, upstream_modified=latest.upstream_modified,
                    namespace=latest.namespace, payload_hash=latest.payload_hash, payload_bytes=0,
                    synthetic=latest.synthetic)
                db.add(observation)
                db.flush()
                record_daily(db,observation)
                market.last_success = at
                run.status = run.validation_status = 'unchanged'
            else:
                raise UpstreamFailure('Upstream HTTP failure', metadata['status'], metadata['headers'].get('Retry-After'))
            market.failures, market.last_error = 0, None
            market.next_check = at + timedelta(seconds=max(300, market.interval_seconds))
        except (UpstreamFailure, OSError, ValueError, KeyError, DataError, IntegrityError) as exc:
            # Never store/log exception strings from network transports: they may contain secrets.
            market.failures += 1
            if isinstance(exc, SnapshotValidationError):
                reason = str(exc)
            else:
                reason = exc.reason if isinstance(exc, UpstreamFailure) else 'Transport or payload validation failed'
            if validation is not None:
                validation.reject()
            run.validation_status = 'rejected' if validation is not None or isinstance(exc, SnapshotValidationError) else 'unavailable'
            run.error = market.last_error = reason
            if isinstance(exc, UpstreamFailure) and exc.status:
                run.http_status = exc.status
            delay = collection_retry_delay(exc, market.failures, at, http_status=run.http_status)
            market.next_check = at + timedelta(seconds=delay)
        if validation is not None:
            validation.record(run)
        run.duration_seconds = int(time.monotonic() - started)
        record_resource_usage(run)
        log.info('market=%s status=%s http=%s', market.id, run.status, run.http_status)
    return True


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    stopping = False
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    client = BlizzardClient()
    next_maintenance = 0
    next_metadata = 0
    while not stopping:
        try:
            if time.monotonic() >= next_maintenance:
                from .maintenance import maintain
                maintain(apply=True)
                next_maintenance = time.monotonic()+86400
            worked = collect_once(client=client)
            if os.environ.get("ITEM_ENRICHMENT_IN_COLLECTOR","true").lower()=="true" and time.monotonic() >= next_metadata:
                from .metadata import resolve_once
                resolve_once(client=client)
                from .item_media import resolve_media_once
                resolve_media_once(client=client)
                from .community_metadata import resolve_community_once
                resolve_community_once()
                next_metadata=time.monotonic()+15
        except Exception:
            # The transaction rolls back; safe generic message, no DSNs or response content.
            log.error('Collector transaction failed; will retry')
            worked = False
        for _ in range(2 if worked else 15):
            if stopping:
                break
            time.sleep(1)


if __name__ == '__main__':
    main()
