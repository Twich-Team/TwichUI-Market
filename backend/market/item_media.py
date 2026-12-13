"""Independent bounded icon resolution; never forwards OAuth to artwork hosts."""
import hashlib,json,re,struct,time
from datetime import timedelta
from time import monotonic
from urllib.parse import urljoin,urlsplit
from urllib.request import Request
from urllib.error import HTTPError,URLError
from sqlalchemy import JSON, cast, func,or_,select,text,type_coerce
from sqlalchemy.orm import aliased
from .db import Session,now
from .models import ItemMedia,ItemMetadata,MetadataSource,Market,Observation,SnapshotStatistic
from .probe import opener
from .item_attributes import valid_namespace
from .security import aware

MAX_ICON_BYTES=32768
MAX_CACHE_BYTES=32*1024*1024
MAX_ICON_REDIRECTS=3
REUSE_BATCH_SIZE=64
MISSING_STATUSES=frozenset((404,410))
REDIRECT_STATUSES=frozenset((301,302,303,307,308))
BLIZZARD_RENDER_HOSTS=frozenset(f'render-{region}.worldofwarcraft.com' for region in ('us','eu','kr','tw'))


def artwork_origin(value):
    if not isinstance(value,str) or len(value)>512 or not value.isascii():
        return None
    if any(ord(character)<=32 or ord(character)==127 or character=='\\' for character in value):
        return None
    try:
        url=urlsplit(value)
        if url.scheme!='https' or url.netloc.lower() not in (url.hostname,f'{url.hostname}:443') or url.query or url.fragment:
            return None
    except ValueError:
        return None
    icon_file=r'[A-Za-z0-9_-]+\.(?:jpg|png)'
    if url.hostname=='render.worldofwarcraft.com':
        if re.fullmatch(r'/(?:forever-)?(?:us|eu|kr|tw)/icons/56/'+icon_file,url.path):
            return 'blizzard'
    if url.hostname in BLIZZARD_RENDER_HOSTS and re.fullmatch(r'/icons/56/'+icon_file,url.path):
        return 'blizzard'
    if url.hostname in ('foreverdb.net','api.foreverdb.net') and re.fullmatch(r'/icons/[0-9]+\.webp',url.path):
        return 'foreverdb'
    if url.hostname=='thewowdb.com' and re.fullmatch(r'/assets/icons/'+icon_file,url.path):
        return 'thewowdb'
    return None


def icon_url(value,*,community=False,foreverdb=False):
    origin=artwork_origin(value)
    return origin=='blizzard' or (foreverdb and origin=='foreverdb') or (community and origin=='thewowdb')


class ArtworkFailure(ValueError):
    def __init__(self,outcome,status=None,headers=None):
        self.outcome=outcome
        self.status=status
        self.headers=headers or {}
        super().__init__(outcome)


def artwork_http_failure(status,headers):
    if status in MISSING_STATUSES:
        outcome='missing'
    elif status==429:
        outcome='rate_limited'
    elif status>=500 or status==408:
        outcome='upstream_unavailable'
    elif status in (401,403):
        outcome='access_blocked'
    else:
        outcome='unexpected_status'
    return ArtworkFailure(outcome,status,headers)


def download_icon(url):
    origin=artwork_origin(url)
    if origin is None:
        raise ArtworkFailure('invalid_artwork_url')
    visited={url}
    for hop in range(MAX_ICON_REDIRECTS+1):
        # A new, unauthenticated GET passes through the configured proxy at each hop.
        request=Request(url,headers={'User-Agent':'TwichUI-Market/0.1','Accept':'image/jpeg,image/png,image/webp'})
        try:
            response=opener.open(request,timeout=5)
        except HTTPError as error:
            response=error
        with response:
            metadata={'status':response.status,'mime':response.headers.get_content_type(),
                'headers':{key:response.headers.get(key) for key in ('Retry-After','Date','X-RateLimit-Remaining','RateLimit-Remaining','RateLimit-Reset','RateLimit-Limit')}}
            if response.status not in REDIRECT_STATUSES:
                return metadata,response.read(MAX_ICON_BYTES+1) if response.status==200 else b''
            location=response.headers.get('Location')
            if not location or len(location)>512 or any(ord(character)<=32 or ord(character)==127 for character in location):
                raise ArtworkFailure('blocked_redirect',response.status)
            try:
                destination=urljoin(url,location)
            except ValueError:
                raise ArtworkFailure('blocked_redirect',response.status) from None
            if artwork_origin(destination)!=origin:
                raise ArtworkFailure('blocked_redirect',response.status)
            if destination in visited or hop==MAX_ICON_REDIRECTS:
                raise ArtworkFailure('redirect_limit',response.status)
            url=destination
            visited.add(url)


def image_type(data):
    if not 24<=len(data)<=MAX_ICON_BYTES:raise ValueError('Icon byte limit')
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        if len(data)<45 or data[-12:]!=b'\x00\x00\x00\x00IEND\xaeB\x60\x82' or data[12:16]!=b'IHDR':raise ValueError('PNG dimensions unavailable')
        width,height=struct.unpack('>II',data[16:24])
        if not 1<=width<=256 or not 1<=height<=256:raise ValueError('Icon dimensions')
        return 'image/png'
    if len(data)>=30 and data[:4]==b'RIFF' and data[8:12]==b'WEBP' and int.from_bytes(data[4:8],'little')==len(data)-8:
        chunk=data[12:16]
        if chunk==b'VP8L' and data[20]==0x2f:
            bits=int.from_bytes(data[21:25],'little');width=1+(bits&0x3fff);height=1+((bits>>14)&0x3fff)
        elif chunk==b'VP8 ' and data[23:26]==b'\x9d\x01\x2a':
            width=int.from_bytes(data[26:28],'little')&0x3fff;height=int.from_bytes(data[28:30],'little')&0x3fff
        elif chunk==b'VP8X' and not data[20]&2:
            width=1+int.from_bytes(data[24:27],'little');height=1+int.from_bytes(data[27:30],'little')
        else:raise ValueError('Unsupported animated/corrupt WebP')
        if not 1<=width<=256 or not 1<=height<=256:raise ValueError('Icon dimensions')
        return 'image/webp'
    if data.startswith(b'\xff\xd8') and data.endswith(b'\xff\xd9'):
        position=2
        while position+4<len(data):
            if data[position]!=255:break
            marker=data[position+1];position+=2
            if marker in (0xd8,0xd9) or 0xd0<=marker<=0xd7:continue
            size=int.from_bytes(data[position:position+2],'big')
            if size<2 or position+size>len(data):break
            if marker in (0xc0,0xc1,0xc2):
                if size<8:break
                height,width=struct.unpack('>HH',data[position+3:position+7])
                if not 1<=width<=256 or not 1<=height<=256:raise ValueError('Icon dimensions')
                return 'image/jpeg'
            position+=size
    raise ValueError('Unsupported/corrupt icon')


def fetch_icon(url,*,community=False,foreverdb=False,factory=Session,region=None,item_id=None,attempt_id=None):
    if not icon_url(url,community=community,foreverdb=foreverdb):
        raise ArtworkFailure('invalid_artwork_url')
    origin=artwork_origin(url)
    from .models import MetadataAttempt
    from .provider_rates import ProviderWaiting,reserved_request
    # Each image download is a separate invocation from media metadata. The
    # caller may supply the already committed missing-artwork reservation.
    if attempt_id is None:
        with factory.begin() as db:
            attempt=MetadataAttempt(provider=origin,
                region=region or 'us',item_id=item_id,kind='artwork',state='reserved',started_at=now())
            db.add(attempt);db.flush();attempt_id=attempt.id
    status=None
    outcome='transport_error'
    try:
        if origin in ('thewowdb','foreverdb'):
            meta,data=reserved_request(factory,origin,lambda:download_icon(url))
        else:
            # Public Blizzard artwork CDN is separate from its authenticated pool.
            meta,data=download_icon(url)
        status=meta['status']
        if status!=200:
            raise artwork_http_failure(status,meta['headers'])
        try:
            mime=image_type(data)
        except ValueError:
            raise ArtworkFailure('invalid_artwork',status) from None
        if meta['mime']!=mime:
            raise ArtworkFailure('invalid_artwork',status)
        outcome='image_returned'
        return data,mime
    except ProviderWaiting:
        outcome='quota_deferred'
        raise
    except ArtworkFailure as error:
        outcome,status=error.outcome,error.status
        raise
    except (URLError,TimeoutError,OSError) as error:
        if isinstance(error,URLError) and str(error.reason).startswith('Tunnel connection failed: 403 '):
            outcome,status='proxy_denied',403
        raise ArtworkFailure(outcome,status) from None
    finally:
        with factory.begin() as db:
            attempt=db.get(MetadataAttempt,attempt_id)
            attempt.state='deferred' if outcome=='quota_deferred' else 'finished'
            attempt.completed_at,attempt.http_status=now(),status
            attempt.outcome=outcome
            attempt.returned_json,attempt.new_json='["icon"]' if outcome=='image_returned' else '[]','[]'


def retry_at_for_artwork(failure,headers,at,previous_wait,item):
    from .provider_rates import retry_delay

    if failure=='missing':
        return at+timedelta(days=7)
    initial=900
    delay=max(initial,min(21600,2*previous_wait))
    delay=max(delay+(item%60),retry_delay(headers.get('Retry-After'),at,headers.get('Date')))
    return at+timedelta(seconds=delay)


def latest_snapshot(market_id):
    return select(Observation.snapshot_id).where(
        Observation.market_id==market_id
    ).order_by(Observation.retrieved_at.desc(),Observation.id.desc()).limit(1).scalar_subquery()


def source_artwork_url(db):
    source=MetadataSource.source_json
    document=cast(source,JSON) if db.bind.dialect.name=='postgresql' else type_coerce(source,JSON)
    return document['icon_url'].as_string()


def reuse_current_artwork(factory=Session,*,at=None):
    """Reuse verified bytes only for an identical provider reference in the same region."""
    from .models import MetadataAttempt,MetadataProvider

    at=at or now()
    copied=0
    with factory.begin() as db:
        if db.bind.dialect.name=='postgresql' and not db.scalar(text('SELECT pg_try_advisory_xact_lock(7140235)')):
            return 0
        used=db.scalar(select(func.coalesce(func.sum(ItemMedia.byte_count),0)))
        artwork_providers=('foreverdb','thewowdb')
        if used>=MAX_CACHE_BYTES:
            return 0
        for market in db.scalars(select(Market).where(Market.enabled.is_(True),Market.verified.is_(True)).order_by(Market.id)):
            items=select(SnapshotStatistic.item_id).where(
                SnapshotStatistic.snapshot_id==latest_snapshot(market.id)
            ).distinct().subquery()
            donor=aliased(ItemMedia)
            target=aliased(ItemMedia)
            recent=select(ItemMedia.source,ItemMedia.source_url,func.min(ItemMedia.item_id).label('item_id')).where(
                ItemMedia.region==market.region,ItemMedia.source.in_(artwork_providers),
                ItemMedia.data.is_not(None),ItemMedia.asset_hash.is_not(None),ItemMedia.byte_count>0,
                ItemMedia.status=='available',ItemMedia.resolved_at>=at-timedelta(days=7),
                ItemMedia.retry_after>at,
            ).group_by(ItemMedia.source,ItemMedia.source_url).subquery()
            reference=source_artwork_url(db)
            candidates=(select(items.c.item_id,MetadataSource.source_json,donor)
                .join(MetadataSource,(MetadataSource.region==market.region)&(MetadataSource.item_id==items.c.item_id)
                      &(MetadataSource.locale=='en_US')&(MetadataSource.status=='available'))
                .join(MetadataProvider,(MetadataProvider.provider==MetadataSource.provider)
                      &MetadataProvider.enabled.is_(True)&MetadataProvider.automatic.is_(True))
                .join(recent,(recent.c.source==MetadataSource.provider)&(recent.c.source_url==reference))
                .join(donor,(donor.region==market.region)&(donor.item_id==recent.c.item_id))
                .outerjoin(target,(target.region==market.region)&(target.item_id==items.c.item_id))
                .where(target.data.is_(None),or_(target.retry_after.is_(None),target.retry_after<=at))
                .order_by(items.c.item_id,MetadataSource.provider)
                .limit(REUSE_BATCH_SIZE-copied))
            for item,source_json,source in db.execute(candidates):
                row=db.get(ItemMedia,(market.region,item))
                if row and row.data:
                    continue
                if used+source.byte_count>MAX_CACHE_BYTES:
                    continue
                origin=json.loads(source_json)
                if not icon_url(source.source_url,foreverdb=source.source=='foreverdb',community=source.source=='thewowdb'):
                    continue
                if len(source.data)!=source.byte_count or hashlib.sha256(source.data).hexdigest()!=source.asset_hash:
                    continue
                try:
                    if image_type(source.data)!=source.content_type:
                        continue
                except ValueError:
                    continue
                if row is None:
                    row=ItemMedia(region=market.region,item_id=item)
                    db.add(row)
                row.status,row.source,row.source_url='available',source.source,source.source_url
                row.namespace,row.metadata_hash=origin.get('build'),origin.get('payload_hash')
                row.data,row.byte_count,row.content_type=source.data,source.byte_count,source.content_type
                row.asset_hash,row.resolved_at,row.retry_after=source.asset_hash,source.resolved_at,source.retry_after
                row.checked_at,row.http_status=at,None
                db.add(MetadataAttempt(provider=row.source,region=row.region,item_id=item,kind='artwork',
                    state='finished',started_at=at,completed_at=at,outcome='cached_artwork_reused',
                    returned_json='["icon"]',new_json='["icon"]'))
                used+=source.byte_count
                copied+=1
            if copied>=REUSE_BATCH_SIZE:
                break
    return copied


def latest_artwork_candidate(db,market,ready,blizzard_ready,at):
    stat=SnapshotStatistic
    cached_reference=select(MetadataSource.item_id).where(
        MetadataSource.region==market.region,MetadataSource.item_id==stat.item_id,
        MetadataSource.locale=='en_US',MetadataSource.provider.in_(ready),
        source_artwork_url(db).is_not(None),
        or_(ItemMedia.status.is_distinct_from('source_missing'),MetadataSource.provider!=ItemMedia.source),
    ).exists()
    due=or_(ItemMedia.retry_after.is_(None),ItemMedia.retry_after<=at)
    query=(select(stat.item_id)
        .outerjoin(ItemMedia,(ItemMedia.region==market.region)&(ItemMedia.item_id==stat.item_id))
        .outerjoin(ItemMetadata,(ItemMetadata.region==market.region)&(ItemMetadata.item_id==stat.item_id))
        .where(stat.snapshot_id==latest_snapshot(market.id),due,
               True if blizzard_ready else ItemMedia.data.is_(None)&cached_reference)
        .group_by(stat.item_id,ItemMetadata.requested_at,ItemMedia.asset_hash,ItemMedia.retry_after)
        .order_by(ItemMedia.asset_hash.is_not(None),ItemMetadata.requested_at.desc().nulls_last(),
                  ItemMedia.retry_after.asc().nulls_first(),stat.item_id)
        .limit(1))
    return db.scalar(query)


def stored_artwork_reference(db,region,item,row,artwork_ready,blizzard_ready):
    if row and row.data:
        return None
    if row and blizzard_ready and row.status in ('unavailable','error','budget') and row.source=='blizzard' and icon_url(row.source_url):
        return 'blizzard',{'icon_url':row.source_url,'build':row.namespace,'payload_hash':row.metadata_hash}
    for ident in ('foreverdb','thewowdb'):
        if ident not in artwork_ready or (row and row.status=='source_missing' and row.source==ident):
            continue
        source=db.get(MetadataSource,(region,item,'en_US',ident))
        origin=json.loads(source.source_json) if source and source.source_json else {}
        if icon_url(origin.get('icon_url'),foreverdb=ident=='foreverdb',community=ident=='thewowdb'):
            return ident,origin
    return None


def resolve_media_once(factory=Session,client=None,*,at=None,image_fetch=fetch_icon,budget_guard=None,failure_guard=None):
    from .worker import BlizzardClient,UpstreamFailure
    from .models import MetadataProvider, MetadataAttempt
    from .provider_rates import reserve_budget,observe,cooldown,ProviderWaiting,rate_view
    at=at or now();client=client or BlizzardClient()
    candidate=None
    with factory.begin() as db:
        if db.bind.dialect.name=='postgresql' and not db.scalar(text('SELECT pg_try_advisory_xact_lock(7140235)')):return False
        from .metadata_recovery import ensure_providers
        ensure_providers(db)
        settings={p.provider:p for p in db.scalars(select(MetadataProvider))}
        ready={ident for ident,p in settings.items() if p.enabled and p.automatic and rate_view(p,at)['next_eligible_at']<=at}
        blizzard=settings.get('blizzard')
        blizzard_automatic=bool(blizzard and blizzard.enabled and blizzard.automatic)
        blizzard_ready='blizzard' in ready and getattr(client,'blocked_until',0)<=time.monotonic()
        artwork_ready=ready & {'foreverdb','thewowdb'}
        for market in db.scalars(select(Market).where(Market.enabled.is_(True),Market.verified.is_(True)).order_by(Market.id)):
            item=latest_artwork_candidate(db,market,artwork_ready,blizzard_ready,at)
            if item is not None:candidate=(market.region,item);break
        if candidate is None:return False
        region,item=candidate
        row=db.get(ItemMedia,(region,item))
        had_icon=bool(row and row.data)
        used=db.scalar(select(func.coalesce(func.sum(ItemMedia.byte_count),0)))
        if not had_icon and used>=MAX_CACHE_BYTES:
            if row is None:row=ItemMedia(region=region,item_id=item);db.add(row)
            row.status='budget';row.retry_after=at+timedelta(hours=1)
            return True
        cached=stored_artwork_reference(db,region,item,row,artwork_ready,blizzard_ready)
        uses_blizzard_quota=not cached or cached[0]=='blizzard'
        if uses_blizzard_quota:
            if not blizzard_ready:return False
            if budget_guard:
                if not budget_guard(db,at):return False
            else:
                provider=db.get(MetadataProvider,'blizzard',with_for_update=True)
                if not provider.enabled or reserve_budget(provider,at):return False
        if row is None:row=ItemMedia(region=region,item_id=item);db.add(row)
        previous_wait=0
        if row.status in ('unavailable','error') and row.retry_after and row.checked_at:
            previous_wait=max(0,(aware(row.retry_after)-aware(row.checked_at)).total_seconds()-item%60)
        lease_until=at+timedelta(seconds=120)
        row.retry_after=lease_until
        attempt=MetadataAttempt(provider=cached[0] if cached else 'blizzard',region=region,item_id=item,
            kind='artwork' if cached else 'media',started_at=at,state='reserved',
            decision_json=json.dumps({'policy_version':1,'priority':5 if had_icon else 2,
                'explanation':'Stored verified source artwork reference; metadata lookup avoided.' if cached else 'Current item artwork missing or its independent refresh is due.'}))
        db.add(attempt);db.flush();attempt_id=attempt.id
    # External I/O remains bounded; no SQL transaction holds the global image
    # lock. The committed retry timestamp owns this item across worker restarts.
    ident=cached[0] if cached else 'blizzard'
    data,mime,url,namespace,metadata_hash=None,None,None,None,None
    status,headers,media_status,media_headers=None,{},None,{}
    started=monotonic();failure=None;sent=False
    try:
        if cached:
            ident,origin=cached;url=origin['icon_url']
            namespace=origin.get('build');metadata_hash=origin.get('payload_hash')
            # fetch_icon owns the artwork provider's shared reservation. A quota
            # deferral is not an outbound request.
            sent=True
            if image_fetch is fetch_icon:data,mime=fetch_icon(url,foreverdb=ident=='foreverdb',community=ident=='thewowdb',factory=factory,region=region,item_id=item,attempt_id=attempt_id)
            else:data,mime=image_fetch(url)
            status=200
        else:
            sent=True
            meta,body=client.fetch_item_media(region,item)
            media_status,media_headers=meta['status'],meta.get('headers',{})
            if media_status!=200:
                raise artwork_http_failure(media_status,media_headers)
            if len(body)>262144:raise ValueError('Media metadata limit')
            payload=json.loads(body)
            if not isinstance(payload,dict) or payload.get('id')!=item:raise ValueError('Media identity mismatch')
            namespace=media_headers.get('Battlenet-Namespace',f'static-forever-{region}')
            if not valid_namespace(namespace,region):raise ValueError('Media edition mismatch')
            assets=payload.get('assets')
            if not isinstance(assets,list) or len(assets)>20:raise ValueError('Invalid media assets')
            icon=next((a for a in assets if isinstance(a,dict) and a.get('key')=='icon'),None)
            if icon is None:
                raise ArtworkFailure('missing',media_status)
            url=icon.get('value')
            if not icon_url(url):
                url=None
                raise ArtworkFailure('invalid_artwork_url',media_status)
            metadata_hash=hashlib.sha256(body).hexdigest()
            if image_fetch is fetch_icon:data,mime=fetch_icon(url,factory=factory,region=region,item_id=item)
            else:data,mime=image_fetch(url)
            status=200
        if image_type(data)!=mime:raise ValueError('Icon cache/type limit')
    except ProviderWaiting as error:
        sent=False;failure='quota_deferred';waiting=error.until
    except ArtworkFailure as error:
        failure,status,headers=error.outcome,error.status,error.headers
    except UpstreamFailure as error:
        status=media_status=error.status
        headers=media_headers={'Retry-After':error.retry_after}
        failure=artwork_http_failure(status,headers).outcome if status is not None else 'upstream_unavailable'
    except (URLError,TimeoutError,OSError):
        failure='transport_error'
    except (ValueError,TypeError,AttributeError):
        failure='invalid_artwork' if cached or status==200 else 'invalid_media'
    with factory.begin() as db:
        if db.bind.dialect.name=='postgresql':
            db.execute(text('SELECT pg_advisory_xact_lock(7140235)'))
        row=db.get(ItemMedia,(region,item),with_for_update=True)
        attempt=db.get(MetadataAttempt,attempt_id)
        received=at+timedelta(seconds=max(0,monotonic()-started))
        if uses_blizzard_quota:
            provider=db.get(MetadataProvider,'blizzard',with_for_update=True)
            observe(provider,media_status,media_headers,received,reserved_at=at)
            if media_status in (401,402,403,429,503):cooldown(provider,media_status,media_headers,received)
        if row is None or row.retry_after is None or aware(row.retry_after)!=lease_until:
            attempt.state,attempt.completed_at,attempt.outcome='finished',received,'lease_expired'
            return True
        attempt.state,attempt.completed_at,attempt.http_status='finished' if sent else 'deferred',received,status if cached else media_status
        row.checked_at,row.http_status=at,status
        if data is not None and not failure:
            used=db.scalar(select(func.coalesce(func.sum(ItemMedia.byte_count),0)))
            if used-(row.byte_count or 0)+len(data)>MAX_CACHE_BYTES:failure='cache_budget'
        if failure:
            # Both bytes and availability survive a failed refresh.
            row.retry_after=retry_at_for_artwork(failure,headers,at,previous_wait,item)
            if failure=='quota_deferred' and waiting:
                row.retry_after=waiting
            if not row.data:
                # Try Blizzard after a supplemental provider explicitly reports
                # no asset. A missing source is never counted as recovered.
                fallback=bool(cached and ident!='blizzard' and failure=='missing' and blizzard_automatic)
                row.status=('source_missing' if fallback else 'missing') if failure=='missing' else {
                    'rate_limited':'unavailable','upstream_unavailable':'unavailable',
                    'transport_error':'unavailable','cache_budget':'budget','quota_deferred':'pending',
                }.get(failure,'error')
                row.source,row.source_url=ident,url
                row.namespace,row.metadata_hash=namespace,metadata_hash
                if fallback:
                    row.retry_after=at+timedelta(seconds=30)
            if failure_guard and not cached:failure_guard(db,status,headers,at)
            attempt.outcome=failure;attempt.new_json='[]';attempt.returned_json='[]'
        else:
            row.status,row.source,row.namespace='available',ident,namespace
            row.source_url,row.metadata_hash=url,metadata_hash
            row.asset_hash,row.data,row.byte_count=hashlib.sha256(data).hexdigest(),data,len(data)
            row.content_type,row.http_status,row.resolved_at=mime,200,at
            row.retry_after=at+timedelta(days=30 if ident=='blizzard' else 7)
            attempt.outcome='already_known' if had_icon else 'icon_recovered'
            attempt.new_json='[]' if had_icon else '["icon"]';attempt.returned_json='["icon"]'
        return True
