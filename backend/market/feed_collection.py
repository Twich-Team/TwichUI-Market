"""Bounded sequential source capture and conservative complete-market publication.

Successes survive a peer failure. No mixed-age logical observation is published.
All configuration is opt-in and bound to a reviewed exact source identity.
"""
import gzip
import hashlib
import json
import re
import uuid
from io import BytesIO
from itertools import batched
from datetime import timedelta
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from sqlalchemy import Integer, String, column, delete, insert, select, values
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import defer
from .auction_payload import MAX_PAYLOAD
from .db import now
from .ingest import (BATCH_SIZE, VALIDATION_COUNTS, SnapshotValidationError, Validation, canonical,
                     group_listings, listing_digest, read_snapshot, record_daily,
                     write_listings, write_statistics)
from .models import (FeedCapture, FeedCheck, ItemSourceCoverage, Listing, MarketFeed,
                     Observation, Snapshot, SnapshotStatistic)
from .security import aware

KINDS = ('auctions', 'commodities')
# Retain small normalized feeds to avoid a second parse. Large feeds are
# replayed from their checksummed captures one at a time during publication.
MAX_STAGED_LISTINGS = 25_000


def verified_identity(market, feed):
    expected = {'region': market.region, 'ruleset_id': market.ruleset_id,
                'house_id': market.house_id, 'source_kind': feed.source_kind,
                'namespace': f'dynamic-forever-{market.region}', 'scope': 'ruleset_house'}
    proof = json.loads(feed.verification)
    if not isinstance(proof, dict): raise ValueError('Invalid feed verification object')
    if feed.source_kind not in KINDS or proof.get('identity') != expected:
        raise ValueError('Feed verification does not match market')
    if not isinstance(proof.get('evidence_sha256'), str) or re.fullmatch('[0-9a-f]{64}', proof['evidence_sha256']) is None:
        raise ValueError('Missing reviewed feed evidence')
    return expected


def decode(capture):
    # Reject a corrupted oversized/decompression-bomb capture before allocation.
    if capture.compressed_payload is None: raise ValueError('Source payload was compacted')
    with gzip.GzipFile(fileobj=BytesIO(capture.compressed_payload)) as stream:
        body = stream.read(MAX_PAYLOAD + 1)
    if len(body) > MAX_PAYLOAD or len(body) != capture.payload_bytes:
        raise ValueError('Capture byte bound')
    if hashlib.sha256(body).hexdigest() != capture.payload_hash:
        raise ValueError('Capture integrity failure')
    return body


def validate_response_identity(market, feed, payload):
    # The commodity feed has no house/name fields; bind its self link to the
    # same-house commodities path established by the reviewed receipt.
    from urllib.parse import parse_qs, urlparse
    path = f'/data/wow/ruleset/{market.ruleset_id}/auctions/{market.house_id}'
    if feed.source_kind == 'commodities':
        path += '/commodities'
    links = payload.get('_links')
    source = links.get('self') if isinstance(links, dict) else None
    href = source.get('href') if isinstance(source, dict) else None
    if not isinstance(href, str):
        raise SnapshotValidationError('Missing source identity link')
    parsed = urlparse(href)
    if (parsed.scheme != 'https' or parsed.netloc != f'{market.region}.api.blizzard.com'
            or parsed.path != path or parse_qs(parsed.query).get('namespace') != [f'dynamic-forever-{market.region}']):
        raise SnapshotValidationError('Response source identity mismatch')
    if feed.source_kind == 'auctions' and (type(payload.get('id')) is not int or payload['id'] != market.house_id):
        raise SnapshotValidationError('House identity mismatch')


def capture_feed(db, market, feed, client, at, staged, *, force_refresh):
    from .worker import UpstreamFailure, collection_retry_delay
    check = FeedCheck(market_id=market.id, source_kind=feed.source_kind, checked_at=at, status='failed')
    db.add(check)
    feed.last_check = at
    validation = None
    try:
        verified_identity(market, feed)
        if feed.retry_after and aware(feed.retry_after) > at:
            check.status, check.error = 'deferred', 'Feed is waiting for its persisted retry window'
            check.validation_status = 'deferred'
            db.flush()
            return check
        # Retry failed validation without conditionals. An unexpected 304
        # must never clear a failed snapshot or bless the older accepted capture.
        recovering = force_refresh or feed.failures > 0
        transport = SimpleNamespace(region=market.region, ruleset_id=market.ruleset_id,
            house_id=market.house_id, source_kind=feed.source_kind,
            etag=None if recovering else feed.etag, last_modified=None if recovering else feed.last_modified)
        meta, body = client.fetch(transport)
        check.http_status, check.payload_bytes = meta['status'], len(body)
        if meta['status'] == 200:
            if len(body) > MAX_PAYLOAD:
                raise ValueError('Payload byte bound')
            validation = Validation()
            headers = meta['headers']
            if headers.get('Battlenet-Namespace') != f'dynamic-forever-{market.region}':
                raise SnapshotValidationError('Namespace mismatch')
            rows, envelope = read_snapshot(body, feed.source_kind, validation, base_commodities=True)
            validate_response_identity(market, feed, envelope)
            payload_hash = hashlib.sha256(body).hexdigest()
            capture = db.scalar(select(FeedCapture).where(FeedCapture.market_id == market.id,
                FeedCapture.source_kind == feed.source_kind, FeedCapture.payload_hash == payload_hash))
            if capture is None:
                capture = FeedCapture(market_id=market.id, source_kind=feed.source_kind, observed_at=at,
                    payload_hash=payload_hash, content_hash=listing_digest(rows),
                    payload_bytes=len(body), compressed_payload=gzip.compress(body, mtime=0), payload_retained_at=at,
                    listing_count=len(rows), item_count=len({row.item_id for row in rows}))
                db.add(capture)
                db.flush()
            if capture.compressed_payload is None:
                capture.compressed_payload = gzip.compress(body, mtime=0)
                capture.payload_retained_at = at
            feed.capture_id = capture.id
            feed.last_modified, feed.etag = headers.get('Last-Modified'), headers.get('ETag')
            if len(rows) <= MAX_STAGED_LISTINGS:
                staged[capture.id] = rows
            check.status = 'collected'
        elif meta['status'] == 304:
            if feed.capture_id is None:
                feed.etag = feed.last_modified = None
                raise SnapshotValidationError('304 without prior capture')
            if recovering:
                raise SnapshotValidationError('304 during unconditional snapshot recovery')
            check.status = 'unchanged'
            check.validation_status = 'unchanged'
        else:
            raise UpstreamFailure('Upstream HTTP failure', meta['status'], meta['headers'].get('Retry-After'))
        check.capture_id, check.upstream_modified, check.etag = feed.capture_id, feed.last_modified, feed.etag
        feed.last_success, feed.failures, feed.last_error, feed.retry_after = at, 0, None, None
    except (UpstreamFailure, OSError, ValueError, KeyError, TypeError) as error:
        feed.failures += 1
        if isinstance(error, SnapshotValidationError):
            reason = str(error)
            check.validation_status = 'rejected'
        else:
            reason = (f'Upstream HTTP {error.status}' if error.status else error.reason) if isinstance(error, UpstreamFailure) else 'Feed transport, identity or payload validation failed'
        if validation is not None:
            validation.reject()
        if check.validation_status is None:
            check.validation_status = 'rejected' if check.http_status == 200 else 'unavailable'
        check.error = feed.last_error = reason
        delay = collection_retry_delay(error, feed.failures, at, http_status=check.http_status)
        feed.retry_after = at + timedelta(seconds=delay)
    if validation is not None:
        validation.record(check)
    db.flush()
    return check


def variant_keys(batch):
    return values(column('item_id', Integer), column('variant_key', String(64))).data(batch).cte('variant_keys')


def validate_no_overlap(db, snapshot_id, source_kind, rows, groups):
    # Validate against first-feed rows written inside the publication transaction
    # or retained by that immutable snapshot. Bounded batches avoid holding an
    # additional feed-wide ID/variant index while decoding the second capture.
    for batch in batched(rows, BATCH_SIZE):
        duplicate = db.scalar(select(Listing.id).where(
            Listing.snapshot_id == snapshot_id, Listing.source_kind != source_kind,
            Listing.auction_id.in_([row.auction_id for row in batch])).limit(1))
        if duplicate is not None:
            raise ValueError('Unverified cross-feed overlap')
    for batch in batched(groups, BATCH_SIZE):
        keys = variant_keys(batch)
        duplicate = db.scalar(select(SnapshotStatistic.item_id).join(
            keys, (SnapshotStatistic.item_id == keys.c.item_id) & (SnapshotStatistic.variant_key == keys.c.variant_key)
        ).where(SnapshotStatistic.snapshot_id == snapshot_id, SnapshotStatistic.source_kind != source_kind).limit(1))
        if duplicate is not None:
            raise ValueError('Unverified cross-feed overlap')


def publish(db, market, checks, at, staged):
    """Publish a complete logical observation and its rows in one transaction."""
    captures = [db.get(FeedCapture, check.capture_id, options=(defer(FeedCapture.compressed_payload),))
                for check in checks]
    if any(c is None or c.market_id != market.id or c.source_kind != check.source_kind for c, check in zip(captures, checks)):
        raise ValueError('Source capture identity mismatch')
    content_hash = hashlib.sha256(canonical([[c.source_kind, c.content_hash] for c in captures]).encode()).hexdigest()
    snapshot = db.scalar(select(Snapshot).where(Snapshot.market_id == market.id, Snapshot.content_hash == content_hash))
    needs_raw = snapshot is None or not snapshot.raw_retained
    needs_statistics = snapshot is None or not snapshot.statistics_retained
    if snapshot is None:
        snapshot = Snapshot(market_id=market.id, content_hash=content_hash,
                            listing_count=sum(c.listing_count for c in captures))
        db.add(snapshot)
        db.flush()
    if needs_raw or needs_statistics:
        if needs_raw: db.execute(delete(Listing).where(Listing.snapshot_id == snapshot.id))
        if needs_statistics: db.execute(delete(SnapshotStatistic).where(SnapshotStatistic.snapshot_id == snapshot.id))
        for index, capture in enumerate(captures):
            rows = staged.pop(capture.id, None)
            if rows is None:
                rows, _ = read_snapshot(decode(capture), capture.source_kind, Validation(), base_commodities=True)
            groups = group_listings(rows)
            if index:
                validate_no_overlap(db, snapshot.id, capture.source_kind, rows, groups)
            if needs_raw:
                write_listings(db, snapshot.id, capture.source_kind, rows)
            if needs_statistics:
                write_statistics(db, snapshot.id, capture.source_kind, groups)
            # New coverage is recorded only for genuinely observed commodity
            # identities. Ordinary historical absence behavior stays unchanged.
            if capture.source_kind == 'commodities':
                for batch in batched(groups, BATCH_SIZE):
                    keys = variant_keys(batch)
                    existing = set(db.execute(select(ItemSourceCoverage.item_id, ItemSourceCoverage.variant_key)
                        .join(keys, (ItemSourceCoverage.item_id == keys.c.item_id)
                              & (ItemSourceCoverage.variant_key == keys.c.variant_key))
                        .where(ItemSourceCoverage.market_id == market.id)))
                    additions = [key for key in batch if key not in existing]
                    if not additions:
                        continue
                    keys = variant_keys(additions)
                    prior = db.scalar(select(SnapshotStatistic.item_id)
                        .join(keys, (SnapshotStatistic.item_id == keys.c.item_id)
                              & (SnapshotStatistic.variant_key == keys.c.variant_key))
                        .join(Snapshot, Snapshot.id == SnapshotStatistic.snapshot_id)
                        .where(Snapshot.market_id == market.id, SnapshotStatistic.source_kind == 'auctions').limit(1))
                    if prior is not None:
                        raise ValueError('Unverified historical source transition')
                    db.execute(insert(ItemSourceCoverage), [
                        dict(market_id=market.id, item_id=item, variant_key=variant,
                             source_kind='commodities', first_observed_at=capture.observed_at)
                        for item, variant in additions
                    ])
            del rows, groups
    snapshot.raw_retained = snapshot.statistics_retained = True
    manifest = [{'source_kind': c.source_kind, 'check_id': check.id, 'capture_id': c.id,
        'payload_sha256': c.payload_hash, 'checked_at': at.isoformat(),
        'region': market.region, 'ruleset_id': market.ruleset_id, 'house_id': market.house_id,
        'namespace': f'dynamic-forever-{market.region}', 'status': check.status, 'http_status': check.http_status,
        'verification_sha256': json.loads(db.get(MarketFeed, (market.id, c.source_kind)).verification)['evidence_sha256'],
        'upstream_modified': check.upstream_modified} for c, check in zip(captures, checks)]
    # The logical source time is the older feed, never the newer peer's time.
    modified = [check.upstream_modified for check in checks]
    try:
        oldest = min(modified, key=lambda value: aware(parsedate_to_datetime(value))) if all(modified) else None
    except (ValueError, TypeError, OverflowError):
        oldest = None
    raw_manifest = canonical(manifest)
    observation = Observation(market_id=market.id, snapshot_id=snapshot.id, request_key=uuid.uuid4().hex,
        retrieved_at=at, upstream_modified=oldest, namespace=f'dynamic-forever-{market.region}',
        payload_hash=hashlib.sha256(raw_manifest.encode()).hexdigest(), payload_bytes=sum(c.payload_bytes for c, check in zip(captures, checks) if check.status=='collected'),
        synthetic=False, source_manifest=raw_manifest)
    db.add(observation)
    db.flush()
    record_daily(db, observation)
    market.last_success, market.last_modified = at, oldest
    return observation


def collect_feeds(db, market, feeds, client, at, run):
    if [f.source_kind for f in feeds] != list(KINDS):
        raise ValueError('Unified coverage requires both verified enabled feeds')
    staged = {}
    force_refresh = (market.last_error or '').startswith('Source captures retained; ')
    checks = [capture_feed(db, market, feed, client, at, staged, force_refresh=force_refresh) for feed in feeds]
    for name in VALIDATION_COUNTS:
        counts = [getattr(c, name) for c in checks if getattr(c, name) is not None]
        if counts:
            setattr(run, name, sum(counts))
    if all(c.status in ('collected', 'unchanged') for c in checks):
        try:
            with db.begin_nested():
                publish(db, market, checks, at, staged)
            run.status = 'unchanged' if all(c.status == 'unchanged' for c in checks) else 'collected'
            run.validation_status = 'unchanged' if run.status == 'unchanged' else 'accepted'
            market.failures, market.last_error = 0, None
        except (ValueError, OSError, DataError, IntegrityError) as error:
            run.status, run.validation_status = 'partial', 'rejected'
            reason = str(error) if str(error) in ('Unverified cross-feed overlap', 'Unverified historical source transition', 'Source capture identity mismatch', 'Capture integrity failure', 'Capture byte bound') else 'unified publication validation failed'
            market.last_error = 'Source captures retained; ' + reason
            market.failures += 1
    else:
        run.status = 'partial'
        run.validation_status = next(state for state in ('rejected', 'unavailable', 'deferred')
                                     if any(c.validation_status == state for c in checks))
        market.failures += 1
        market.last_error = 'Partial collection; last complete market observation retained'
    run.error = market.last_error
    responses = [c for c in checks if c.http_status is not None]
    failed = next((c for c in responses if c.status == 'failed'), None)
    run.http_status = failed.http_status if failed else (max((c.http_status for c in responses), default=None)
                                                         if run.status != 'collected' else 200)
    run.payload_bytes = sum(c.payload_bytes or 0 for c in checks)
    market.next_check = at + timedelta(seconds=max(300, market.interval_seconds))


def coverage_start(db, market_id, item_id, variant_key):
    row = db.get(ItemSourceCoverage, (market_id, item_id, variant_key))
    return aware(row.first_observed_at) if row else None


def feed_health(db, market):
    rows = db.scalars(select(MarketFeed).where(MarketFeed.market_id == market.id).order_by(MarketFeed.source_kind))
    result = []
    for row in rows:
        capture = (db.get(FeedCapture, row.capture_id, options=(defer(FeedCapture.compressed_payload),))
                   if row.capture_id else None)
        age = (now() - aware(row.last_success)).total_seconds() if row.last_success else None
        try:
            source_age = (now() - aware(parsedate_to_datetime(row.last_modified))).total_seconds() if row.last_modified else None
        except (ValueError, TypeError, OverflowError):
            source_age = None
        stale = age is None or age > max(600, market.interval_seconds*2) or source_age is None or source_age < -300 or source_age > max(3600, market.interval_seconds*2)
        result.append({'source_kind': row.source_kind, 'enabled': row.enabled,
            'status': 'disabled' if not row.enabled else 'unavailable' if capture is None else
                'failed' if row.failures else 'stale' if stale else 'healthy',
            'last_check': row.last_check, 'last_success': row.last_success,
            'upstream_modified': row.last_modified, 'failures': row.failures, 'last_error': row.last_error,
            'listing_count': capture.listing_count if capture else None,
            'item_count': capture.item_count if capture else None,
            'captured_at': capture.observed_at if capture else None, 'retry_after': row.retry_after})
    return result
