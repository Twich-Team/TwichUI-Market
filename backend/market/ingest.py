"""Transactional normalization; callers own transaction and rollback on failure."""
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta, timezone
from itertools import batched
from typing import NamedTuple

from .auction_payload import MAX_PAYLOAD, read_auctions
from sqlalchemy import delete, insert, select, text
from .db import now
from .models import DailyObservation, Listing, Market, Observation, Snapshot, SnapshotStatistic
from .security import aware

# Raw auction listings are distinct from summary variants. Keep admission bounded
# while allowing the verified house-114 feed above the former 150,000-row ceiling.
MAX_LISTINGS = 300_000
BATCH_SIZE = 1000


class SnapshotValidationError(ValueError):
    """Fixed validation reason safe to persist without exposing response content."""


class ListingCapacityExceeded(SnapshotValidationError):
    """A bounded collector capacity failure, not malformed upstream data."""


VALIDATION_COUNTS = (
    'identical_duplicates', 'conflicting_duplicates', 'malformed_records', 'rejected_records',
)


@dataclass
class Validation:
    validation_status: str = 'rejected'
    identical_duplicates: int = 0
    conflicting_duplicates: int = 0
    malformed_records: int = 0
    rejected_records: int = 0
    scanned_records: int = 0

    def reject(self):
        self.validation_status = 'rejected'
        self.rejected_records = self.scanned_records

    def record(self, target):
        target.validation_status = self.validation_status
        for name in VALIDATION_COUNTS:
            setattr(target, name, getattr(self, name))


class NormalizedListing(NamedTuple):
    auction_id: int
    item_id: int
    variant: str
    variant_key: str
    quantity: int
    buyout: int | None
    unit_price: int | None
    bid: int | None
    time_left: str | None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def listing_digest(rows):
    """Hash exactly canonical(rows), without two full serialized-list copies."""
    digest = hashlib.sha256(b'[')
    for index, row in enumerate(rows):
        if index:
            digest.update(b',')
        digest.update(canonical(row._asdict() if isinstance(row, NormalizedListing) else row).encode())
    digest.update(b']')
    return digest.hexdigest()


def positive(value, name, optional=False):
    if optional and value is None:
        return None
    if type(value) is not int or value <= 0 or value > 2**63 - 1:
        raise ValueError(f"Invalid {name}")
    return value


def normalize_listing(auction, kind, variants):
    if not isinstance(auction, dict) or not isinstance(auction.get('item'), dict):
        raise ValueError('Malformed auction')
    aid = positive(auction.get('id'), 'auction id')
    item_id = positive(auction['item'].get('id'), 'item id')
    if item_id > 2**31 - 1:
        raise ValueError('Item id out of range')
    quantity = positive(auction.get('quantity'), 'quantity')
    if quantity > 2**31 - 1:
        raise ValueError('Quantity out of range')
    variant = canonical(auction['item'])
    if len(variant) > 4096:
        raise ValueError('Item variant too large')
    variant_identity = variants.get(variant)
    if variant_identity is None:
        variant_identity = (variant, hashlib.sha256(variant.encode()).hexdigest())
        variants[variant] = variant_identity
    buyout = positive(auction.get('buyout'), 'buyout', True)
    unit_price = positive(auction.get('unit_price'), 'unit price', True)
    bid = positive(auction.get('bid'), 'bid', True)
    if kind == 'commodities':
        if unit_price is None or buyout is not None:
            raise ValueError('Commodity requires unit price only')
        if unit_price * quantity > 2**63 - 1:
            raise ValueError('Commodity total out of range')
    elif unit_price is not None or (buyout is None and bid is None):
        raise ValueError('Auction requires buyout or bid')
    time_left = auction.get('time_left')
    if time_left is not None and (not isinstance(time_left, str) or len(time_left) > 32):
        raise ValueError('Invalid time left')
    return NormalizedListing(aid, item_id, *variant_identity, quantity, buyout, unit_price, bid, time_left)


def normalize_rows(auctions, kind, validation, *, base_commodities=False):
    if kind not in ('auctions', 'commodities'):
        raise SnapshotValidationError('Unknown source kind')
    by_id, alternatives, variants = {}, {}, {}
    first_malformed = None
    try:
        for auction in auctions:
            validation.scanned_records += 1
            if validation.scanned_records > MAX_LISTINGS:
                raise ListingCapacityExceeded(f'Feed exceeds collector listing capacity ({MAX_LISTINGS}); last valid data retained')
            try:
                row = normalize_listing(auction, kind, variants)
                if base_commodities and kind == 'commodities' and auction['item'] != {'id': row.item_id}:
                    raise ValueError('Unverified commodity variant contract')
            except ValueError as error:
                if first_malformed is None:
                    first_malformed = str(error)
                validation.malformed_records += 1
                continue
            # Compare every source field even if the current pricing model does
            # not use it. Canonical keys make repeated JSON objects order-independent.
            signature = hashlib.sha256(canonical(auction).encode()).digest()
            existing = by_id.get(row.auction_id)
            if existing is None:
                by_id[row.auction_id] = row, signature
                continue
            if signature == existing[1] or signature in alternatives.get(row.auction_id, ()):
                validation.identical_duplicates += 1
                continue
            alternatives.setdefault(row.auction_id, set()).add(signature)
            validation.conflicting_duplicates += 1
    except ListingCapacityExceeded:
        validation.reject()
        raise
    except ValueError as error:
        validation.reject()
        raise SnapshotValidationError(str(error)) from error
    if validation.conflicting_duplicates or validation.malformed_records:
        validation.reject()
        reason = 'Conflicting auction records' if validation.conflicting_duplicates else first_malformed
        raise SnapshotValidationError(f'{reason}; last valid data retained')
    validation.validation_status = 'accepted'
    # Named tuples keep per-record overhead low. Ordered input preserves the
    # existing content hash, snapshot reuse, and archive identities.
    return [by_id[aid][0] for aid in sorted(by_id)]


def normalize(payload, kind):
    """Compatibility entry point for callers supplying an already decoded payload."""
    if not isinstance(payload, dict) or not isinstance(payload.get('auctions'), list):
        raise ValueError('Expected explicit auctions array')
    if len(payload['auctions']) > MAX_LISTINGS:
        raise ListingCapacityExceeded('Too many listings')
    return [row._asdict() for row in normalize_rows(payload['auctions'], kind, Validation())]


def read_snapshot(body, kind, validation, *, base_commodities=False):
    envelope = {}
    rows = normalize_rows(read_auctions(body, envelope), kind, validation, base_commodities=base_commodities)
    return rows, envelope


def write_listings(db, snapshot_id, source_kind, rows):
    for batch in batched(rows, BATCH_SIZE):
        db.execute(insert(Listing), [dict(snapshot_id=snapshot_id, source_kind=source_kind, **row._asdict())
                                     for row in batch])


def group_listings(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row.item_id, row.variant_key].append(row)
    return groups


def write_statistics(db, snapshot_id, source_kind, groups):
    from .pricing import ALGORITHM, summarize
    statistics = (dict(snapshot_id=snapshot_id, item_id=item, variant_key=variant,
                       algorithm=ALGORITHM, source_kind=source_kind, **summarize(entries))
                  for (item, variant), entries in groups.items())
    for batch in batched(statistics, BATCH_SIZE):
        db.execute(insert(SnapshotStatistic), list(batch))


def record_daily(db,observation):
    day=aware(observation.retrieved_at).astimezone(timezone.utc).date()
    current=db.get(DailyObservation,(observation.market_id,day))
    if current is None:
        db.add(DailyObservation(market_id=observation.market_id,day=day,observation_id=observation.id))
    else:
        previous=db.get(Observation,current.observation_id)
        if (aware(previous.retrieved_at),previous.id)<(aware(observation.retrieved_at),observation.id):
            current.observation_id=observation.id


def ingest(db, market_id, payload_bytes, *, request_key, retrieved_at=None, modified=None, synthetic=False, validation=None):
    existing = db.scalar(select(Observation).where(Observation.request_key == request_key))
    if existing:
        if existing.market_id != market_id or existing.payload_hash != hashlib.sha256(payload_bytes).hexdigest():
            raise ValueError('Idempotency key conflict')
        return existing
    if not 1 <= len(request_key) <= 64 or len(payload_bytes) > MAX_PAYLOAD:
        raise ValueError('Invalid request key or payload size')
    retrieved_at = retrieved_at or now()
    if retrieved_at.tzinfo is None or retrieved_at > now() + timedelta(minutes=5):
        raise ValueError('Invalid retrieval timestamp')
    if modified is not None and len(modified) > 100:
        raise ValueError('Invalid upstream timestamp')
    # Commit order is serialized for stable incremental synchronization watermarks.
    if db.bind.dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(7140232)'))
    # One writer per market. Worker takes the same lock before fetching.
    market = db.scalar(select(Market).where(Market.id == market_id).with_for_update())
    if not market:
        raise ValueError('Unknown market')
    # Recheck after acquiring the market lock: another writer may have committed while we waited.
    existing = db.scalar(select(Observation).where(Observation.request_key == request_key))
    if existing:
        if existing.market_id != market_id or existing.payload_hash != hashlib.sha256(payload_bytes).hexdigest():
            raise ValueError('Idempotency key conflict')
        return existing
    rows, _ = read_snapshot(payload_bytes, market.source_kind, validation if validation is not None else Validation())
    content_hash = listing_digest(rows)
    snapshot = db.scalar(select(Snapshot).where(Snapshot.market_id == market_id, Snapshot.content_hash == content_hash))
    if snapshot is None:
        snapshot = Snapshot(market_id=market_id, content_hash=content_hash, listing_count=len(rows))
        db.add(snapshot)
        db.flush()
    if snapshot.raw_retained:
        # Newly inserted snapshots have no raw rows; existing retained snapshots already do.
        needs_raw = db.scalar(select(Listing.id).where(Listing.snapshot_id==snapshot.id).limit(1)) is None
    else:
        db.execute(delete(Listing).where(Listing.snapshot_id==snapshot.id))
        needs_raw = True
    if needs_raw:
        write_listings(db, snapshot.id, market.source_kind, rows)
    snapshot.raw_retained=True
    if not snapshot.statistics_retained or db.scalar(select(SnapshotStatistic.item_id).where(
            SnapshotStatistic.snapshot_id==snapshot.id).limit(1)) is None:
        if not snapshot.statistics_retained:
            db.execute(delete(SnapshotStatistic).where(SnapshotStatistic.snapshot_id==snapshot.id))
        write_statistics(db, snapshot.id, market.source_kind, group_listings(rows))
    snapshot.statistics_retained=True
    observation = Observation(market_id=market_id, snapshot_id=snapshot.id, request_key=request_key,
                              retrieved_at=retrieved_at, upstream_modified=modified,
                              namespace=f'dynamic-forever-{market.region}',
                              payload_hash=hashlib.sha256(payload_bytes).hexdigest(),
                              payload_bytes=len(payload_bytes), synthetic=synthetic)
    db.add(observation)
    if market.last_success is None or aware(market.last_success) <= retrieved_at:
        market.last_success, market.last_modified = retrieved_at, modified
    db.flush()
    record_daily(db,observation)
    db.flush()
    return observation
