"""Explicitly synthetic browser fixtures; refuses a non-test database."""
import json
from base64 import b64decode
from datetime import timedelta
from hashlib import sha256
from market.db import Session,engine,now
from market.ingest import ingest
from market.metadata import store_metadata
from market.models import Market,User,StorageMeasurement,CollectionRun,CompanionAuthorization,ItemMedia
from market.security import hasher

assert engine.url.database=='market_test','Refusing to seed a non-test database'
# An ephemeral test-only master key in the running API container, never in artifacts.
import os,base64,secrets
from pathlib import Path
if os.environ.get('METADATA_KEYRING_FILE'):
    path=Path(os.environ['METADATA_KEYRING_FILE'])
    assert str(path)=='/tmp/metadata-browser-keyring.json'
    path.write_text(json.dumps({'active':'browser','keys':{'browser':base64.b64encode(secrets.token_bytes(32)).decode()}}))
    path.chmod(0o600)
if os.environ.get("METADATA_TEST_KEYRING_ONLY")=="true":raise SystemExit(0)
with Session.begin() as db:
    db.add(CompanionAuthorization(id='E'*43,device_name='Expired browser fixture',platform='Windows',app_version='2.0.0-beta.1',issuer_origin=os.environ.get('APP_ORIGIN','http://proxy'),
        redirect_uri='http://127.0.0.1:43123/companion/callback',state_value='S'*43,state_hash=__import__('hashlib').sha256(('S'*43).encode()).hexdigest(),code_challenge='C'*43,
        created_at=now()-timedelta(minutes=6),expires_at=now()-timedelta(minutes=1)))
    db.add_all([StorageMeasurement(sampled_at=now()-timedelta(days=1),database_bytes=10485760),StorageMeasurement(sampled_at=now(),database_bytes=11534336)])
    store_metadata(db,'eu',12363,b'{"id":12363,"name":"Synthetic Arcane Crystal","quality":{"type":"UNCOMMON"},"level":60,"required_level":55,"preview_item":{"item":{"id":12363},"stats":[{"display":{"display_string":"+10 Fixture Strength"}}]}}',synthetic=True)
    icon=b64decode('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAE0lEQVR4nGO4Nd/ILLCUAYiBLAAmAgVPjctEMgAAAABJRU5ErkJggg==')
    db.add(ItemMedia(region='eu',item_id=12363,status='available',data=icon,byte_count=len(icon),
                     content_type='image/png',asset_hash=sha256(icon).hexdigest(),resolved_at=now()))
    store_metadata(db,'eu',20000,b'{"id":20000,"name":"Synthetic Enchanted Blade","quality":{"type":"RARE"},"level":40}',synthetic=True)
    db.add(User(username='owner',password_hash=hasher.hash('synthetic browser owner password'),role='admin'))
    db.add(User(username='member_fixture',password_hash=hasher.hash('synthetic browser member password'),role='member'))
    for name in ['prefs_persistence','prefs_isolation_a','prefs_isolation_b','prefs_resilience']:
        db.add(User(username=name,password_hash=hasher.hash('synthetic preferences password'),role='member'))
    for house,label in [(113,'Synthetic Alliance'),(114,'Synthetic Horde')]:
        market=Market(region='eu',ruleset_id=2,house_id=house,source_kind='auctions',label=label)
        db.add(market)
        db.flush()
        for days in [3650,800,3,2,1,0]:
            quantity=10 if days==0 and house==113 else 20
            price=500 if days==0 and house==113 else 2000
            rows=[{'id':9007199254740993,'item':{'id':12363},'quantity':quantity,'buyout':price,'time_left':'LONG'}]
            if house==113:
                rows.extend([{'id':1000+variant,'item':{'id':20000,'bonus_lists':[variant]},'quantity':variant+1,'buyout':(variant+1)*10000*(variant+1)} for variant in [1,2]])
                rows.extend([{'id':2000+index,'item':{'id':20001+index},'quantity':1,'buyout':10000} for index in range(40)])
            body=json.dumps({'auctions':rows}).encode()
            ingest(db,market.id,body,request_key=f'browser-{house}-{days}',retrieved_at=now()-timedelta(days=days),synthetic=True)
        db.add(CollectionRun(market_id=market.id,checked_at=now(),status='collected',http_status=200,duration_seconds=2,payload_bytes=len(body),error=None))
print('Synthetic browser fixtures seeded in isolated market_test')

# Synthetic local catalog recovery evidence; no external provider is contacted.
from market.metadata_providers import parse_everloot
from market.metadata_catalog import store_source
from market.metadata_recovery import ensure_providers,enqueue
from market.models import MetadataProvider,MetadataTask
from sqlalchemy import select
with Session.begin() as db:
    ensure_providers(db)
    db.get(MetadataProvider,'everloot').enabled=True
    db.get(MetadataProvider,'thewowdb').last_error='forbidden'
    fields,origin=parse_everloot(json.dumps({'ok':True,'type':'item','id':20001,'title':'Synthetic Recovered Gloves',
        'url':'https://everloot.app/item/20001','gameData':{'build':'1.60.1.70532'},
        'attribution':{'licence':'CC BY-SA 4.0','credit':'Data from Everloot, CC BY-SA 4.0','source':'https://everloot.app'}}).encode(),20001)
    store_source(db,'eu',20001,'everloot',fields,origin)
    owner=db.scalar(select(User).where(User.username=='owner'))
    market=db.scalar(select(Market).where(Market.house_id==113))
    job,_=enqueue(db,market.id,'single',['everloot'],actor_id=owner.id,item_id=20001,budget=1)
    db.flush()
    task=db.scalar(select(MetadataTask).where(MetadataTask.job_id==job.id))
    task.state='completed';task.attempts=1;task.result_json=json.dumps({'status':'available','provider':'everloot',
        'recovered_fields':['name'],'source':origin})
    job.state='completed';job.requests_used=1
