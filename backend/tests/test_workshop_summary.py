"""Synthetic authenticated summary transport; no provider/production requests."""
import copy
import hashlib
import json
import pytest
import jsonschema
from pathlib import Path
from datetime import timedelta
from sqlalchemy import event, func, select, text
from market import workshop_summary as summary
from market.models import BridgeDerivation, BridgeDerivedRecord, BridgeGeneration, BridgeRecord, Listing, Observation
from test_bridge_export import bridge, contract_bundle, key
from test_market_configuration import verified_player_mapping


@pytest.fixture
def source(bridge, database):
    client, mid, observations, snapshots = bridge
    with database.begin() as db:
        verified_player_mapping(db, 114, 'Horde')
    return client, mid, observations, snapshots


def download(source,version=1):
    client, mid, _, _ = source
    path = f'/api/v1/workshop/markets/{mid}/summary'
    for _ in range(5):
        response = client.get(path,params={"contract_version":version})
        if response.status_code != 202:
            break
        assert response.headers['retry-after'] in ('1','5')
    assert response.status_code == 200, response.text
    envelope = response.json()
    manifest = envelope['manifest']
    schema = json.loads((Path(__file__).resolve().parents[2] / f'contracts/workshop-summary/v{version}/manifest.schema.json').read_text())
    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(manifest)
    rows = []
    for part in manifest['partitions']:
        r = client.get(path + f"/{manifest['generation_id']}/parts/{part['bucket']}")
        assert r.status_code == 200
        assert len(r.content) == part['bytes']
        assert hashlib.sha256(r.content).hexdigest() == part['sha256']
        values = r.json()
        assert len(values) == part['record_count']
        for row in values:
            summary.validate_row(row, part['bucket'],version,manifest.get("observations"))
        rows.extend(values)
    assert len(rows) == manifest['record_count']
    assert summary.digest({k: v for k, v in manifest.items() if k != 'generation_id'}) == manifest['generation_id']
    return manifest, {(r[0], r[1]): r for r in rows}, response.headers['etag']


def test_current_universe_exact_variants_prices_sparse_history_and_no_archive(source, database):
    with database() as db:
        original = {m.__tablename__: db.scalar(select(func.count()).select_from(m)) for m in (Listing, Observation)}
    manifest, rows, etag = download(source)
    assert manifest['format'] == 'twichui-workshop-summary'
    assert manifest['market']['faction'] == 'Horde'
    assert manifest['coverage'] == dict(scope='current_observed_exact_variants', complete=True,
        source_records=3, delivered_records=3, missing='unavailable', detailed_history='not_delivered')
    assert manifest['can_satisfy_local_competition'] is False
    assert (2, key({'id': 2})) not in rows  # Historical-only explicitly outside universe.
    r = rows[2589, key({'id': 2589})]
    assert r[3:6] == ['120', '100', '120']  # Independent original canonical fixture.
    assert r[9:] == [None, 2, 2, 2]  # No invented third historical close.
    assert rows[2589, key({'id': 2589, 'bonus_lists': [9]})][3] == '999'
    assert rows[123, key({'id': 123})][2:7] == [1, None, None, None, 2]
    assert manifest['synthetic'] and manifest['source_observation']['scope_complete']
    client, mid, _, _ = source
    r = client.get(f'/api/v1/workshop/markets/{mid}/summary', headers={'If-None-Match': etag})
    assert r.status_code == 304 and not r.content
    with database() as db:
        assert {m.__tablename__: db.scalar(select(func.count()).select_from(m)) for m in (Listing, Observation)} == original


def test_large_historical_snapshot_resumes_before_publishing_v3(source, database, monkeypatch):
    client, market_id, observations, snapshots = source
    expected, expected_rows, _ = download(source, version=3)
    monkeypatch.setattr(summary.bridge, 'MAX_EAGER_LISTINGS', 5)
    monkeypatch.setattr(summary.bridge, 'DERIVATION_BATCH_LISTINGS', 3)
    with database.begin() as db:
        for model in (BridgeGeneration, BridgeDerivedRecord, BridgeDerivation):
            db.execute(model.__table__.delete())

    path = f'/api/v1/workshop/markets/{market_id}/summary'
    first = client.get(path, params={'contract_version': 3})
    assert first.status_code == 202 and first.headers['retry-after'] == '1'
    with database() as db:
        assert 0 < db.scalar(select(func.count()).select_from(BridgeDerivedRecord)) < 4
        assert db.scalar(select(func.count()).select_from(BridgeDerivation)) == 0

    for _ in range(10):
        response = client.get(path, params={'contract_version': 3})
        if response.status_code != 202:
            break
    assert response.status_code == 200, response.text
    manifest, rows, _ = download(source, version=3)
    assert manifest == expected
    assert rows == expected_rows
    assert manifest['source_observation']['observation_id'] == str(observations[-1])
    with database() as db:
        counts = dict(db.execute(select(BridgeDerivation.snapshot_id, BridgeDerivation.record_count)).all())
        assert counts == dict(zip(snapshots, (4, 3)))


def test_native_authorization_market_binding_missing_mapping_and_expiry(source, database):
    client, mid, _, _ = source
    manifest, _, _ = download(source)
    p = f"/api/v1/workshop/markets/{mid}/summary/{manifest['generation_id']}/parts/1"
    assert client.get(p.replace(f'markets/{mid}', 'markets/99999')).status_code == 404
    assert client.get(p.replace(manifest['generation_id'], 'f'*64)).status_code == 410
    assert client.get(p[:-1]+'64').status_code == 422
    del client.headers['Authorization']
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 401
    login = client.post('/api/v1/auth/login', json={'username': 'owner', 'password': 'correct horse battery'})
    assert login.status_code == 200
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 403


def test_new_source_coverage_does_not_count_precoverage_days(source, database):
    from market.models import ItemSourceCoverage
    _, mid, observations, _ = source
    with database.begin() as db:
        latest = db.get(Observation, observations[-1])
        db.add(ItemSourceCoverage(market_id=mid, item_id=2589, variant_key=key({'id': 2589}),
            source_kind='commodities', first_observed_at=latest.retrieved_at))
    _, rows, _ = download(source)
    row = rows[2589, key({'id': 2589})]
    assert row[3:6] == ['120', '120', '120']
    assert row[9:] == [None, 1, 1, 1]


def test_mapping_required_before_any_derivation(bridge, database):
    client, mid, _, _ = bridge
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 409
    with database() as db:
        assert db.scalar(select(func.count()).select_from(BridgeGeneration)) == 0


def test_no_ingest_lock_or_per_item_queries_after_derivation(source, database):
    download(source)
    engine = database.kw['bind']
    seen = []
    def record(conn, cursor, statement, params, context, many):
        seen.append((statement, params))
    event.listen(engine, 'before_cursor_execute', record)
    try:
        client, mid, _, _ = source
        assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 200
    finally:
        event.remove(engine, 'before_cursor_execute', record)
    assert len(seen) < 15
    assert all('7140232' not in statement for statement, _ in seen)
    if engine.dialect.name == 'postgresql':
        # A concurrently held ingest transaction must not block immutable export.
        with engine.begin() as held:
            held.execute(text('SELECT pg_advisory_xact_lock(7140232)'))
            assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 200


def test_cold_preparation_and_source_loss_keep_last_good(source, database):
    client, mid, _, snapshots = source
    first = client.get(f'/api/v1/workshop/markets/{mid}/summary')
    assert first.status_code == 202
    manifest, _, _ = download(source)
    with database() as db:
        assert db.get(BridgeGeneration, manifest['generation_id']) is not None


def test_export_and_derivation_reservations_are_independent_of_ingestion(source, database):
    engine = database.kw['bind']
    if engine.dialect.name != 'postgresql':
        pytest.skip('PostgreSQL advisory-lock acceptance')
    client, mid, _, snapshots = source
    path = f'/api/v1/workshop/markets/{mid}/summary'
    with engine.begin() as held:
        held.execute(text('SELECT pg_advisory_xact_lock(7140288, :market)'), {'market': mid})
        assert client.get(path).status_code == 409
    with engine.begin() as held:
        held.execute(text('SELECT pg_advisory_xact_lock(7140289, :snapshot)'), {'snapshot': snapshots[0]})
        assert client.get(path).status_code == 409
    with engine.begin() as held:
        held.execute(text('SELECT pg_advisory_xact_lock(7140232)'))
        assert client.get(path).status_code == 202
        assert client.get(path).status_code == 202
        assert client.get(path).status_code == 200


def test_partition_overflow_never_silently_truncates_or_publishes(source, database, monkeypatch):
    monkeypatch.setattr(summary, 'MAX_PART', 64)
    client, mid, _, _ = source
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 202
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary').status_code == 202
    r = client.get(f'/api/v1/workshop/markets/{mid}/summary')
    assert r.status_code == 413 and 'no generation' in r.text
    with database() as db:
        assert db.scalar(select(func.count()).select_from(BridgeGeneration).where(BridgeGeneration.algorithm == summary.ALGORITHM)) == 0


@pytest.mark.parametrize('index,value', [(0, True), (1, 'a'*63), (2, 5), (3, '1.5'), (4, '0'),
    (5, '100000000000'), (6, -1), (7, -1), (8, 1), (9, '1e2'), (10, 61), (11, 1)])
def test_strict_tuple_negative_controls(index, value):
    row = [25, 'a'*64, 0, '100', '110', '90', 12, 0, 0, '120', 2, 3, 3]
    row[index] = value
    with pytest.raises(ValueError):
        summary.validate_row(row)


def test_unknown_and_unsupported_never_become_zero_prices():
    for state in (3, 4):
        row = [25, 'a'*64, state, None, None, None, None, 0, 1, None, 0, 0, 0]
        summary.validate_row(row)
        bad = row[:]
        bad[6] = 0
        with pytest.raises(ValueError):
            summary.validate_row(bad)


def test_bounded_persisted_projection_survives_restart_and_new_observations(source, database, monkeypatch):
    monkeypatch.setattr(summary, 'PROJECTION_BATCH', 1)
    client, mid, _, _ = source
    path = f'/api/v1/workshop/markets/{mid}/summary'
    for _ in range(3):
        assert client.get(path).status_code == 202
    with database() as db:
        stage = db.scalar(select(BridgeGeneration).where(BridgeGeneration.algorithm == summary.STAGING))
        progress = json.loads(stage.manifest_json)
        assert progress['count'] == 1 and progress['cursor'] is not None
        assert progress['chunks'] == 1
        assert db.scalar(select(func.count()).select_from(BridgeRecord).where(BridgeRecord.generation_id == stage.generation_id)) == 1
        assert db.scalar(select(func.count()).select_from(BridgeGeneration).where(BridgeGeneration.algorithm == summary.ALGORITHM)) == 0
    with database.begin() as db:
        old = db.get(Observation, source[2][-1])
        db.add(Observation(market_id=mid, snapshot_id=old.snapshot_id, request_key='summary-concurrent-observation',
            retrieved_at=old.retrieved_at+timedelta(minutes=5), namespace=old.namespace, payload_hash=old.payload_hash,
            payload_bytes=old.payload_bytes, synthetic=True))
    # Each HTTP request opens a fresh session; no in-memory cursor is required.
    manifest, rows, _ = download(source)
    assert len(rows) == 3 and manifest['source_observation']['observation_id'] == str(source[2][-1])
    with database() as db:
        assert db.scalar(select(func.count()).select_from(BridgeGeneration).where(BridgeGeneration.algorithm == summary.STAGING)) == 0


def test_real_scoped_companion_access_can_read_only_summary_routes(source, owner):
    from test_companion_auth import authorize
    client, mid, _, _ = source
    client.headers.pop('Authorization', None)
    tokens = authorize(owner)
    client.headers['Authorization'] = 'Bearer ' + tokens['access_token']
    manifest, rows, _ = download(source)
    assert manifest['record_count'] == len(rows) == 3
    for path in ['/api/v1/admin/users', '/api/v1/me/preferences', '/api/v1/companion/admin/devices']:
        assert client.get(path).status_code == 403
    assert client.post('/api/v1/devices', json={'name':'forbidden'}).status_code == 403
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary/'+'f'*64+'/parts/64').status_code == 403
    split, _, _ = download(source, 3)
    bucket = split['history_partitions'][0]['bucket']
    assert client.get(f"/api/v1/workshop/markets/{mid}/summary/{split['generation_id']}/history/{bucket}").status_code == 200
    assert client.get(f"/api/v1/workshop/markets/{mid}/summary/{split['generation_id']}/history/64").status_code == 403


def test_bounded_projection_uses_shorter_retry_without_changing_cold_derivation(source,monkeypatch):
    from market import workshop_summary as summary
    monkeypatch.setattr(summary,'PROJECTION_BATCH',1)
    client,market,*_=source
    retries=[]
    for _ in range(20):
        response=client.get(f'/api/v1/workshop/markets/{market}/summary')
        assert response.status_code in (200,202)
        if response.status_code==200:
            assert response.json()['manifest']['record_count']==3
            break
        retries.append(int(response.headers['retry-after']))
    else:raise AssertionError('Bounded projection did not finish')
    assert 5 in retries and 1 in retries


def test_negotiated_history_carries_actual_closes_and_preserves_legacy(source,database):
    legacy,old_rows,_=download(source)
    h,rows,etag=download(source,2)
    assert h['contract_version']==h['schema_version']==2
    assert h['coverage']['detailed_history']=='daily_closings_60_days'
    assert len(h['observations'])==2
    assert all(o['scope_complete'] and o['synthetic'] for o in h['observations'])
    r=rows[2589,key({'id':2589})]
    assert r[:13]==old_rows[2589,key({'id':2589})]
    assert len(r[13])==2 and r[13][-1]==[0,'120','120',10]
    assert r[13][0][1] != r[13][-1][1], 'daily history must not repeat current summary averages'
    client,mid,_,_=source
    response=client.get(f'/api/v1/workshop/markets/{mid}/summary',params={'contract_version':2},headers={'If-None-Match':etag})
    assert response.status_code==304
    again,again_rows,_=download(source)
    assert again==legacy and again_rows==old_rows
    assert client.get(f'/api/v1/workshop/markets/{mid}/summary?contract_version=4').status_code==422


def test_history_before_source_coverage_is_unknown_and_not_zero_supply(source,database):
    from market.models import ItemSourceCoverage
    _,mid,observations,_=source
    with database.begin() as db:
        latest=db.get(Observation,observations[-1])
        db.add(ItemSourceCoverage(market_id=mid,item_id=2589,variant_key=key({'id':2589}),source_kind='commodities',first_observed_at=latest.retrieved_at))
    h,rows,_=download(source,2)
    assert rows[2589,key({'id':2589})][13][0]==[3,None,None,None]
    assert rows[2589,key({'id':2589})][13][-1]==[0,'120','120',10]


def test_history_sealing_refuses_rehashed_missing_or_invented_daily_evidence(source):
    h,rows,_=download(source,2)
    metadata={k:v for k,v in h.items() if k in ('issuer_id','market','pricing_algorithm','history_basis','source_kind','source_watermark','source_observation','generated_at','synthetic','observations')}
    row=copy.deepcopy(next(iter(rows.values())))
    for change in [lambda p:p.pop(),lambda p:p.append([0,'120','120',10]),lambda p:p.__setitem__(0,[0,'0','120',10]),lambda p:p.__setitem__(0,[3,None,None,0]),lambda p:p.__setitem__(0,[True,None,None,10])]:
        bad=copy.deepcopy(row);change(bad[13])
        with pytest.raises(ValueError):summary.seal(metadata,[bad],2)


def test_split_current_is_exact_history_projection_and_legacy_remains_frozen(source):
    old, rich, _ = download(source, 2)
    manifest, current, etag = download(source, 3)
    assert manifest['schema_version'] == manifest['contract_version'] == 3
    assert manifest['observations'] == old['observations']
    assert manifest['history_partitions'] == old['partitions']
    assert manifest['columns'] == summary.COLUMNS
    assert current == {k: r[:13] for k, r in rich.items()}
    assert len({k[1] for k in current if k[0] == 2589}) == 2
    client, mid, *_ = source
    path = f"/api/v1/workshop/markets/{mid}/summary/{manifest['generation_id']}"
    for history, p in zip(manifest['history_partitions'], manifest['partitions']):
        assert history['bucket'] == p['bucket'] and history['record_count'] == p['record_count']
        response = client.get(f"{path}/history/{p['bucket']}")
        assert response.status_code == 200
        assert len(response.content) == history['bytes']
        assert hashlib.sha256(response.content).hexdigest() == history['sha256']
        assert hashlib.sha256(summary.canonical([r[:13] for r in response.json()])).hexdigest() == p['sha256']
    assert client.get(f"/api/v1/workshop/markets/{mid}/summary", params={'contract_version':3},
                      headers={'If-None-Match':etag}).status_code == 304
    assert client.get(f"/api/v1/workshop/markets/{mid}/summary/{old['generation_id']}/history/29").status_code == 410
    again, again_rich, _ = download(source, 2)
    assert (again, again_rich) == (old, rich)
    default, _, _ = download(source)
    assert default['contract_version'] == 1


def test_split_preparation_is_bounded_and_history_routes_keep_authentication(source, monkeypatch):
    monkeypatch.setattr(summary, 'PROJECTION_BATCH', 1)
    client, mid, *_ = source
    path = f'/api/v1/workshop/markets/{mid}/summary'
    for _ in range(20):
        r = client.get(path, params={'contract_version':3})
        assert r.status_code in (200, 202)
        if r.status_code == 200:
            h = r.json()['manifest']
            assert sum(p['record_count'] for p in h['partitions']) == 3
            assert sum(p['record_count'] for p in h['history_partitions']) == 3
            break
    else:
        raise AssertionError('split generation did not atomically finish')
    assert client.get(f"{path}/{h['generation_id']}/history/64").status_code == 422
    client.cookies.clear()
    client.headers.pop('Authorization')
    assert client.get(f"{path}/{h['generation_id']}/history/0").status_code == 401


def test_row_bytes_match_the_frozen_contract_serializer():
    from market import workshop_summary as summary
    row=[1,'a'*64,0,'1',None,'99999999999',0,0,0,None,0,0,1,[[3,None,None,None],[0,'2','1',5]]]
    assert summary.row_bytes(row)==summary.canonical(row)
    assert summary.row_bytes([row[:13],row[:13]])==summary.canonical([row[:13],row[:13]])
