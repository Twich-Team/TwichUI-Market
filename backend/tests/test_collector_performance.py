"""Synthetic fixtures using the observed house-114 record shape and item cardinality."""
from datetime import timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import func, select

from market.auction_payload import MAX_PAYLOAD
from market.db import now
from market.models import CollectionRun, Listing, Market, Observation, Snapshot, SnapshotStatistic
from market.worker import collect_once


def auction_fixture(count, *, duplicates=False):
    buffer = BytesIO()
    buffer.write(b'{"id":114,"auctions":[')
    for i in range(count):
        if i:
            buffer.write(b',')
        item = 1000 + i % 5921
        listing = {
            'id': 61_000_000 + i, 'item': {'id': item, 'bonus_lists': [12700 + (i // 5921) % 5]},
            'quantity': 1 + i % 12, 'buyout': 4099 + i, 'time_left': 'LONG',
        }
        record = json.dumps(listing, separators=(',', ':')).encode()
        buffer.write(record)
        if duplicates and i == count // 2:
            buffer.write(b',' + record)
    buffer.write(b']}')
    return buffer.getvalue()


class FixtureTransport:
    def __init__(self, body):
        self.body = body

    def fetch(self, _):
        return {'status': 200, 'headers': {'ETag': '"synthetic"', 'Last-Modified': 'Sat, 12 Dec 2026 22:30:00 GMT',
                                          'Battlenet-Namespace': 'dynamic-forever-us'}}, self.body


def test_production_sized_auction_ingestion_preserves_all_unique_records(database):
    # Run the same integration path against 299,999 unique records plus one
    # duplicate with MARKET_COLLECTOR_TEST_LISTINGS=299999 for a local stress run.
    count = int(os.getenv('MARKET_COLLECTOR_TEST_LISTINGS', '200000'))
    assert 200_000 <= count < 300_000
    at = now() - timedelta(seconds=5)
    with database.begin() as db:
        db.add(Market(id=1, region='us', ruleset_id=2, house_id=114, source_kind='auctions', label='Synthetic only',
                      enabled=True, verified=True, next_check=at))
    body = auction_fixture(count, duplicates=True)
    assert len(body) < MAX_PAYLOAD
    assert collect_once(database, FixtureTransport(body), at=at)
    with database() as db:
        run = db.scalar(select(CollectionRun))
        assert (run.status, run.validation_status, run.identical_duplicates) == ('collected', 'accepted', 1)
        assert db.scalar(select(Snapshot.listing_count)) == count
        assert db.scalar(select(func.count()).select_from(Listing)) == count
        assert db.scalar(select(func.sum(SnapshotStatistic.listing_count))) == count
        assert db.scalar(select(func.sum(SnapshotStatistic.supply))) == sum(1 + i % 12 for i in range(count))
        assert db.scalar(select(Observation.upstream_modified)) == 'Sat, 12 Dec 2026 22:30:00 GMT'



def test_streaming_validation_peak_memory_in_fresh_process():
    if sys.platform != 'linux':
        pytest.skip('Linux process high-water measurement')
    result = subprocess.run([sys.executable, __file__], check=True,
                            capture_output=True, text=True, timeout=90)
    peak_kib = int(result.stdout)
    assert peak_kib < 250 * 1024, f'200,000-listing validation peaked at {peak_kib / 1024:.1f} MiB'


if __name__ == '__main__':
    from market.ingest import Validation, read_snapshot

    receipt = Validation()
    listings, _ = read_snapshot(auction_fixture(200_000, duplicates=True), 'auctions', receipt)
    assert len(listings) == 200_000 and receipt.identical_duplicates == 1
    # VmHWM measures this process since exec without inherited parent/test peaks.
    status = Path('/proc/self/status').read_text().splitlines()
    print(next(line.split()[1] for line in status if line.startswith('VmHWM:')))
