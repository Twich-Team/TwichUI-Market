import base64,hashlib,json
from datetime import timedelta
from email.message import Message
from io import BytesIO
from urllib.error import URLError
from sqlalchemy import select
import pytest
from market.db import now
from market.ingest import ingest
from market.item_attributes import attributes
from market.item_media import ArtworkFailure,fetch_icon,image_type,icon_url,resolve_media_once,reuse_current_artwork
from market.metadata import store_metadata
from market.models import ItemMedia,ItemMetadata,Market,MetadataAttempt,MetadataProvider,MetadataSource
PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jQpUAAAAASUVORK5CYII=')


def setup(database):
    with database.begin() as db:
        market=Market(region='us',ruleset_id=2,house_id=110,source_kind='auctions',label='Profile fixture',enabled=True,verified=True)
        db.add(market);db.flush()
        ingest(db,market.id,b'{"auctions":[{"id":1,"item":{"id":25},"quantity":1,"buyout":100}]}',request_key='profiles',synthetic=True)
        return market.id


class Client:
    def __init__(self,status=200,url='https://render.worldofwarcraft.com/forever-us/icons/56/135274.jpg'):
        self.status,self.url=status,url;self.calls=0
    def fetch_item_media(self,region,item):
        self.calls+=1
        return {'status':self.status,'headers':{'Battlenet-Namespace':'static-1.60.1_70399-forever-us'}},json.dumps({'id':item,'assets':[{'key':'icon','value':self.url}]}).encode()


def test_rich_blizzard_attributes_remain_base_item_and_region_scoped(owner,database):
    ident=setup(database)
    payload={'id':25,'name':'Fixture Sword','quality':{'type':'RARE'},'level':20,'sell_price':123,
             'preview_item':{'item':{'id':25},'weapon':{'damage':{'display_string':'10 - 20 Damage'}},'stats':[{'display':{'display_string':'+4 Strength'}}]}}
    with database.begin() as db:store_metadata(db,'us',25,json.dumps(payload).encode(),synthetic=True,resolved_namespace='static-1.60.1_70399-forever-us')
    profile=owner.get(f'/api/v1/markets/{ident}/item-profiles/25').json()
    assert profile['quality']=='RARE' and profile['attributes']['scope']=='base_item'
    assert profile['attributes']['vendor_sell']=='123' and len(profile['attributes']['lines'])==2
    assert profile['source']['confidence']=='synthetic'
    assert profile['source']['namespace']=='static-1.60.1_70399-forever-us'
    assert 'not inferred' in profile['variant_notice']
    assert owner.get('/api/v1/items/eu/25/icon').status_code==404


def test_media_cache_independent_of_name_and_has_private_etag(owner,database):
    ident=setup(database);at=now();client=Client()
    assert resolve_media_once(database,client,at=at,image_fetch=lambda _: (PNG,'image/png'))
    assert not resolve_media_once(database,client,at=at+timedelta(minutes=1),image_fetch=lambda _:None)
    response=owner.get('/api/v1/items/us/25/icon')
    assert response.status_code==200 and response.content==PNG
    assert response.headers['content-type']=='image/png'
    assert response.headers['cache-control'].startswith('private')
    assert owner.get('/api/v1/items/us/25/icon',headers={'If-None-Match':response.headers['etag']}).status_code==304
    assert owner.get(f'/api/v1/markets/{ident}/item-profiles/25').json()['metadata_status']=='unresolved'
    with database() as db:assert db.get(ItemMedia,('us',25)).namespace=='static-1.60.1_70399-forever-us'


class ArtworkResponse(BytesIO):
    def __init__(self,status=200,*,body=b'',location=None,retry_after=None):
        super().__init__(body)
        self.status=status
        self.headers=Message()
        self.headers['Content-Type']='image/png'
        if location:self.headers['Location']=location
        if retry_after:self.headers['Retry-After']=retry_after


def image_transport(monkeypatch,*responses):
    from market.item_media import opener

    calls=[]
    pending=iter(responses)
    def send(request,timeout):
        calls.append(request.full_url)
        assert timeout==5
        assert not request.has_header('Authorization')
        assert not request.has_header('Cookie')
        result=next(pending)
        if isinstance(result,Exception):
            raise result
        return result
    monkeypatch.setattr(opener,'open',send)
    return calls


def test_artwork_cdn_redirects_use_only_credential_free_known_icon_destinations(database,monkeypatch):
    legacy='https://render-us.worldofwarcraft.com/icons/56/example.png'
    canonical='https://render.worldofwarcraft.com/us/icons/56/example.png'
    final='https://render.worldofwarcraft.com/us/icons/56/renamed.png'
    calls=image_transport(monkeypatch,ArtworkResponse(302,location=canonical),
                          ArtworkResponse(307,location='renamed.png'),ArtworkResponse(body=PNG))
    assert fetch_icon(legacy,factory=database)==(PNG,'image/png')
    assert calls==[legacy,canonical,final]
    with database() as db:
        result=db.scalar(select(MetadataAttempt))
        assert (result.outcome,result.http_status)==('image_returned',200)


def test_foreverdb_artwork_alias_redirect_does_not_forward_credentials(database,monkeypatch):
    from market.metadata_recovery import ensure_providers

    with database.begin() as db:
        ensure_providers(db)
        db.get(MetadataProvider,'foreverdb').enabled=True
    alias='https://api.foreverdb.net/icons/134269.webp'
    canonical='https://foreverdb.net/icons/134269.webp'
    calls=image_transport(monkeypatch,ArtworkResponse(301,location=canonical),ArtworkResponse(body=PNG))
    assert fetch_icon(alias,foreverdb=True,factory=database)==(PNG,'image/png')
    assert calls==[alias,canonical]


@pytest.mark.parametrize('location,outcome',[
    ('https://example.org/icons/56/example.png','blocked_redirect'),
    ('https://render.worldofwarcraft.com/us/icons/56/example.png','redirect_limit'),
])
def test_artwork_redirect_policy_does_not_request_unapproved_hops(database,monkeypatch,location,outcome):
    url='https://render.worldofwarcraft.com/us/icons/56/example.png'
    calls=image_transport(monkeypatch,ArtworkResponse(302,location=location))
    with pytest.raises(ArtworkFailure,match=outcome):
        fetch_icon(url,factory=database)
    assert calls==[url]


def test_proxy_denial_is_recorded_separately_from_authenticated_metadata(database,monkeypatch):
    setup(database)
    image_transport(monkeypatch,URLError(OSError('Tunnel connection failed: 403 Forbidden')))
    at=now()
    assert resolve_media_once(database,Client(),at=at)
    with database() as db:
        row=db.get(ItemMedia,('us',25))
        assert (row.status,row.http_status)==('error',403)
        evidence=db.execute(select(MetadataAttempt.kind,MetadataAttempt.http_status,MetadataAttempt.outcome)).all()
        assert set(evidence)=={('media',200,'proxy_denied'),('artwork',403,'proxy_denied')}


def test_temporary_artwork_failure_resumes_the_saved_url_without_fetching_metadata_again(owner,database,monkeypatch):
    ident=setup(database)
    calls=image_transport(monkeypatch,ArtworkResponse(503,retry_after='1800'),ArtworkResponse(body=PNG))
    at=now()
    media=Client()
    assert resolve_media_once(database,media,at=at)
    assert not resolve_media_once(database,Client(),at=at+timedelta(minutes=29))
    with database() as db:
        row=db.get(ItemMedia,('us',25))
        assert (row.status,row.http_status,row.source_url)==('unavailable',503,media.url)
    restarted_client=Client()
    assert resolve_media_once(database,restarted_client,at=at+timedelta(minutes=30))
    assert media.calls==1 and restarted_client.calls==0
    assert calls==[media.url,media.url]
    expected=f'/api/v1/items/us/25/icon?v={hashlib.sha256(PNG).hexdigest()}'
    assert owner.get(f'/api/v1/markets/{ident}/catalogue?q=25').json()['items'][0]['icon_url']==expected
    assert owner.get(f'/api/v1/markets/{ident}/item-profiles/25').json()['icon_url']==expected
    assert owner.get(expected).content==PNG


def test_missing_supplemental_artwork_falls_back_to_blizzard(database):
    from market.metadata_recovery import ensure_providers

    setup(database)
    missing='https://foreverdb.net/icons/25.webp'
    with database.begin() as db:
        ensure_providers(db)
        provider=db.get(MetadataProvider,'foreverdb')
        provider.enabled=provider.automatic=True
        db.add(MetadataSource(region='us',item_id=25,provider='foreverdb',source_json=json.dumps({'icon_url':missing})))
    calls=[]
    def fetch(url):
        calls.append(url)
        if url==missing:
            raise ArtworkFailure('missing',404)
        return PNG,'image/png'
    at=now()
    media=Client()
    assert resolve_media_once(database,media,at=at,image_fetch=fetch)
    assert not resolve_media_once(database,media,at=at+timedelta(seconds=10),image_fetch=fetch)
    assert resolve_media_once(database,media,at=at+timedelta(seconds=31),image_fetch=fetch)
    assert calls==[missing,media.url]
    with database() as db:
        row=db.get(ItemMedia,('us',25))
        assert (row.status,row.source,row.data)==('available','blizzard',PNG)


def test_backfill_reuses_verified_bytes_only_for_the_same_provider_asset(database):
    from market.metadata_recovery import ensure_providers

    market_id=setup(database)
    at=now()
    url='https://foreverdb.net/icons/123.webp'
    resolved=at-timedelta(hours=3)
    expires=at+timedelta(days=6)
    with database.begin() as db:
        ensure_providers(db)
        provider=db.get(MetadataProvider,'foreverdb')
        provider.enabled=provider.automatic=True
        listings=[{'id':item,'item':{'id':item},'quantity':1,'buyout':100} for item in range(25,29)]
        ingest(db,market_id,json.dumps({'auctions':listings}).encode(),request_key='artwork-reuse',
               retrieved_at=at,synthetic=True)
        db.add(ItemMedia(region='us',item_id=25,source='foreverdb',source_url=url,status='available',
            content_type='image/png',data=PNG,byte_count=len(PNG),asset_hash=hashlib.sha256(PNG).hexdigest(),
            resolved_at=resolved,retry_after=expires))
        db.add(ItemMedia(region='us',item_id=28,retry_after=at+timedelta(seconds=120)))
        for item,reference in ((26,url),(27,'https://foreverdb.net/icons/124.webp'),(28,url)):
            db.add(MetadataSource(region='us',item_id=item,provider='foreverdb',status='available',
                source_json=json.dumps({'icon_url':reference,'payload_hash':f'item-data-{item}'})))
    assert reuse_current_artwork(database,at=at)==1
    assert reuse_current_artwork(database,at=at)==0
    with database() as db:
        row=db.get(ItemMedia,('us',26))
        assert (row.status,row.data,row.source_url,row.metadata_hash)==('available',PNG,url,'item-data-26')
        assert row.resolved_at.replace(tzinfo=resolved.tzinfo)==resolved
        assert row.retry_after.replace(tzinfo=expires.tzinfo)==expires
        assert db.get(ItemMedia,('us',27)) is None
        assert db.get(ItemMedia,('us',28)).data is None
        assert db.scalar(select(MetadataAttempt)).outcome=='cached_artwork_reused'


@pytest.mark.parametrize('url',['http://render.worldofwarcraft.com/us/icons/56/a.jpg','https://render.worldofwarcraft.com.evil.test/us/icons/56/a.jpg','https://user:secret@render.worldofwarcraft.com/us/icons/56/a.jpg','https://127.0.0.1/icon.jpg','https://render.worldofwarcraft.com/us/icons/56/a.svg','https://render.worldofwarcraft.com:8443/us/icons/56/a.jpg','https://render.worldofwarcraft.com/us/icons/56/a.jpg?token=secret'])
def test_untrusted_images_never_fetch(database,url):
    setup(database);called=[]
    assert resolve_media_once(database,Client(url=url),image_fetch=lambda value:called.append(value))
    assert called==[]
    with database() as db:assert db.get(ItemMedia,('us',25)).status=='error'


def test_missing_media_is_negative_cached_and_wrong_edition_rejected(database):
    setup(database);at=now();client=Client(404)
    assert resolve_media_once(database,client,at=at)
    assert not resolve_media_once(database,client,at=at+timedelta(days=1))
    assert client.calls==1
    with database.begin() as db:
        with pytest.raises(ValueError):store_metadata(db,'us',25,b'{"id":25,"name":"Wrong edition"}',resolved_namespace='static-retail-us')
    with pytest.raises(ValueError):image_type(b'<svg onload="bad"></svg>')
    with pytest.raises(ValueError):attributes({'id':25,'preview_item':{'item':{'id':26}}})


def test_metadata_priority_only_queues_observed_items_with_csrf(owner,database):
    ident=setup(database)
    assert owner.post(f'/api/v1/markets/{ident}/item-metadata-requests',json={'item_ids':[25,9999]}).json()=={'queued':1}
    with database() as db:
        assert db.get(ItemMetadata,('us',25)).requested_at is not None
        assert db.get(ItemMetadata,('us',9999)) is None
    owner.headers.pop('x-csrf-token')
    assert owner.post(f'/api/v1/markets/{ident}/item-metadata-requests',json={'item_ids':[25]}).status_code==403
