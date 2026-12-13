"""Bounded item catalogue over compact statistics; parent prices are variant ranges."""
import json
from datetime import timedelta
from typing import Literal
from fastapi import APIRouter,Depends,HTTPException,Query
from sqlalchemy import Integer,case,cast,column,func,literal,null,select,text,union_all,values
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from .db import now,session
from .models import DailyObservation,ItemMedia,ItemMetadata,Listing,MetadataSource,Observation,SnapshotStatistic,User
from .market_api import MarketId,identity,latest_observation,market_view,metadata_name,require_market
from .pricing import ALGORITHM

router=APIRouter(prefix='/api/v1')
Sort=Literal['item_id','name','recent_price','market_value','historical_value','supply','listing_count']
VariantSort=Literal['variant_key','lowest_buyout','recent_price','market_value','supply','listing_count']


def bounded_search(db:Session=Depends(session)):
    # Request-local only; never change collector/worker database settings.
    if db.bind.dialect.name=='postgresql':db.execute(text("SET LOCAL statement_timeout='8s'"))
    try:
        yield db
    except DBAPIError as error:
        if getattr(error.orig,'sqlstate',None)!='57014':raise
        db.rollback()
        raise HTTPException(503,'Catalogue search took too long. Try an item ID or a narrower search, then retry.') from None


def references(market_id,at,item_id=None):
    stat=SnapshotStatistic
    bad=func.sum(case((stat.algorithm!=ALGORITHM,1),else_=0))
    query=select(stat.item_id,stat.variant_key,
        case((bad>0,None),else_=func.round(func.avg(stat.recent_price).filter(Observation.retrieved_at>=at-timedelta(days=14)))).label('market_value'),
        case((bad>0,None),else_=func.round(func.avg(stat.recent_price))).label('historical_value'),
        func.count(stat.recent_price).filter(Observation.retrieved_at>=at-timedelta(days=14)).label('coverage_days'),
        func.max(cast(Observation.synthetic,Integer)).label('synthetic')).join(
        Observation,Observation.snapshot_id==stat.snapshot_id).join(DailyObservation,DailyObservation.observation_id==Observation.id).where(
        DailyObservation.market_id==market_id,Observation.retrieved_at>=at-timedelta(days=60),Observation.retrieved_at<=at
        ).group_by(stat.item_id,stat.variant_key)
    if item_id is not None:
        query=query.where(stat.item_id==item_id)
    return query.cte('catalogue_references').prefix_with('MATERIALIZED',dialect='postgresql')


def cash(value):return str(int(value)) if value is not None else None


def context(db,market_id,expected_snapshot=None):
    market=require_market(db,market_id)
    latest=latest_observation(db,market_id)
    if expected_snapshot is not None and (latest is None or str(latest.snapshot_id)!=expected_snapshot):
        raise HTTPException(409,"Market snapshot changed; refresh the catalogue before expanding variants")
    if latest and db.scalar(select(SnapshotStatistic.item_id).where(SnapshotStatistic.snapshot_id==latest.snapshot_id,
            SnapshotStatistic.algorithm!=ALGORITHM).limit(1)) is not None:
        raise HTTPException(409,'Current pricing algorithm is not supported')
    return market,latest


@router.get('/markets/{market_id}/catalogue')
def catalogue(market_id: MarketId,q: str=Query('',max_length=64),sort: Sort='item_id',
              direction: Literal['asc','desc']='asc',page: int=Query(0,ge=0,le=100000),
              page_size: int=Query(50,ge=1,le=100),user: User=Depends(identity),db: Session=Depends(bounded_search)):
    market,latest=context(db,market_id)
    envelope={'contract_version':1,'market':market_view(market),'algorithm':ALGORITHM,
              'snapshot_id':str(latest.snapshot_id) if latest else None,'observed_at':latest.retrieved_at if latest else None,
              'page':page,'page_size':page_size,'total_items':0,'items':[],'synthetic':bool(latest and latest.synthetic)}
    if not latest:return envelope
    stat=SnapshotStatistic
    filters=[stat.snapshot_id==latest.snapshot_id]
    if q.strip():
        term=q.strip()
        if term.isascii() and term.isdigit():
            if int(term)>2**31-1:return envelope
            filters.append(stat.item_id==int(term))
        else:filters.append(func.lower(func.coalesce(ItemMetadata.name,ItemMetadata.fallback_name)).contains(term.lower(),autoescape=True))
    base=select(stat.item_id).outerjoin(ItemMetadata,(ItemMetadata.region==market.region)&(ItemMetadata.item_id==stat.item_id)
        ).where(*filters)
    ids=base.distinct().subquery('matching_items')
    envelope['total_items']=db.scalar(select(func.count()).select_from(ids))
    refs=references(market_id,now())
    # Combine current variants and historical references before grouping, rather
    # than joining two large relations whose newest-snapshot estimates may be
    # stale. Each input is evaluated once; vanished variants are excluded below.
    current=select(stat.item_id,stat.variant_key,literal(1).label('present'),
        stat.supply,stat.listing_count,stat.recent_price,stat.lowest_buyout,
        null().label('market_value'),null().label('historical_value'),null().label('historical_synthetic'),
        func.coalesce(ItemMetadata.name,ItemMetadata.fallback_name).label('name')
        ).outerjoin(ItemMetadata,(ItemMetadata.region==market.region)&(ItemMetadata.item_id==stat.item_id)).where(*filters)
    history=select(refs.c.item_id,refs.c.variant_key,literal(0),null(),null(),null(),null(),
        refs.c.market_value,refs.c.historical_value,refs.c.synthetic,null())
    combined=union_all(current,history).subquery('current_and_history')
    variant=select(combined.c.item_id,combined.c.variant_key,
        *[func.max(combined.c[key]).label(key) for key in
          ('supply','listing_count','recent_price','lowest_buyout','market_value','historical_value','historical_synthetic','name')]
        ).group_by(combined.c.item_id,combined.c.variant_key).having(func.max(combined.c.present)==1).subquery('current_variants')
    grouped=select(variant.c.item_id,func.count().label('variant_count'),
        case((func.count()==1,func.min(variant.c.variant_key)),else_=None).label('sole_variant_key'),
        func.sum(variant.c.supply).label('supply'),func.sum(variant.c.listing_count).label('listing_count'),
        func.min(variant.c.lowest_buyout).label('lowest_min'),func.max(variant.c.lowest_buyout).label('lowest_max'),
        func.min(variant.c.recent_price).label('recent_min'),func.max(variant.c.recent_price).label('recent_max'),
        func.min(variant.c.market_value).label('market_min'),func.max(variant.c.market_value).label('market_max'),
        func.min(variant.c.historical_value).label('historical_min'),func.max(variant.c.historical_value).label('historical_max'),
        func.count(variant.c.recent_price).label('priced_variants'),func.max(variant.c.historical_synthetic).label('historical_synthetic'),
        func.max(variant.c.name).label('name')).group_by(variant.c.item_id).subquery('item_groups')
    sort_column={'item_id':grouped.c.item_id,'name':func.lower(grouped.c.name),
        'recent_price':grouped.c.recent_min,'market_value':grouped.c.market_min,'historical_value':grouped.c.historical_min,
        'supply':grouped.c.supply,'listing_count':grouped.c.listing_count}[sort]
    ordering=(sort_column.desc() if direction=='desc' else sort_column.asc()).nulls_last()
    rows=list(db.execute(select(grouped).order_by(ordering,grouped.c.item_id.asc()).offset(page*page_size).limit(page_size)).mappings())
    identities={}
    if rows:
        page_ids=values(column('item_id',Integer)).data([(row['item_id'],) for row in rows]).cte('page_ids')
        identities={record.item_id:record for record in db.execute(
            select(page_ids.c.item_id,ItemMetadata,ItemMedia.asset_hash,ItemMedia.source,MetadataSource.source_json)
            .select_from(page_ids)
            .outerjoin(ItemMetadata,(ItemMetadata.region==market.region)&(ItemMetadata.item_id==page_ids.c.item_id))
            .outerjoin(ItemMedia,(ItemMedia.region==market.region)&(ItemMedia.item_id==page_ids.c.item_id)
                       &ItemMedia.asset_hash.is_not(None)&ItemMedia.data.is_not(None))
            .outerjoin(MetadataSource,(MetadataSource.region==ItemMedia.region)&(MetadataSource.item_id==ItemMedia.item_id)
                       &(MetadataSource.provider==ItemMedia.source)&(MetadataSource.locale=='en_US')))}
    for row in rows:
        item_id=row['item_id']
        _,item_meta,digest,media_provider,source_json=identities[item_id]
        attribution=json.loads(source_json).get('attribution') if source_json else None
        if not attribution and media_provider=='thewowdb' and item_meta and item_meta.fallback:
            attribution=json.loads(item_meta.fallback)['source']['attribution']
        envelope['items'].append({'item_id':item_id,**metadata_name(item_meta,item_id),
            'icon_attribution':attribution,
            'icon_url':f'/api/v1/items/{market.region}/{item_id}/icon?v={digest}' if digest else None,
            'variant_count':row['variant_count'],'sole_variant_key':row['sole_variant_key'],'priced_variant_count':row['priced_variants'],
            'supply':row['supply'],'listing_count':row['listing_count'],
            'price_ranges':{key:{'minimum':cash(row[prefix+'_min']),'maximum':cash(row[prefix+'_max'])} for key,prefix in
                            [('lowest_buyout','lowest'),('recent_price','recent'),('market_value','market'),('historical_value','historical')]},
            'synthetic':bool(latest.synthetic or row['historical_synthetic'])})
    envelope['synthetic']=envelope['synthetic'] or any(r['synthetic'] for r in envelope['items'])
    return envelope


@router.get('/markets/{market_id}/catalogue/{item_id}/variants')
def variants(market_id: MarketId,item_id: MarketId,page: int=Query(0,ge=0,le=100000),page_size: int=Query(50,ge=1,le=100),
             expected_snapshot: str | None=Query(None,max_length=64),sort: VariantSort='variant_key',
             direction: Literal['asc','desc']='asc',priced_only: bool=False,
             user: User=Depends(identity),db: Session=Depends(bounded_search)):
    market,latest=context(db,market_id,expected_snapshot)
    result={'contract_version':1,'market_id':market_id,'item_id':item_id,'snapshot_id':str(latest.snapshot_id) if latest else None,
            'page':page,'page_size':page_size,'total_variants':0,'variants':[],'algorithm':ALGORITHM,'synthetic':bool(latest and latest.synthetic)}
    if not latest:return result
    stat=SnapshotStatistic
    predicate=(stat.snapshot_id==latest.snapshot_id)&(stat.item_id==item_id)
    if priced_only:
        predicate=predicate & stat.lowest_buyout.is_not(None)
    result['total_variants']=db.scalar(select(func.count()).select_from(stat).where(predicate))
    refs=references(market_id,now(),item_id)
    sort_column=refs.c.market_value if sort=='market_value' else getattr(stat,sort)
    ordering=(sort_column.desc() if direction=='desc' else sort_column.asc()).nulls_last()
    rows=list(db.execute(select(stat,refs.c.market_value,refs.c.historical_value,refs.c.coverage_days,refs.c.synthetic).outerjoin(
        refs,(refs.c.item_id==stat.item_id)&(refs.c.variant_key==stat.variant_key)).where(predicate)
        .order_by(ordering,stat.variant_key).offset(page*page_size).limit(page_size)))
    descriptors=dict(db.execute(select(Listing.variant_key,Listing.variant).where(Listing.snapshot_id==latest.snapshot_id,
        Listing.item_id==item_id,Listing.variant_key.in_([r[0].variant_key for r in rows])).distinct()).all()) if rows else {}
    metadata=db.get(ItemMetadata,(market.region,item_id))
    for row,mv,hv,coverage,synthetic in rows:
        result['variants'].append({'item_id':item_id,**metadata_name(metadata,item_id),'variant_key':row.variant_key,
            'variant':json.loads(descriptors[row.variant_key]) if row.variant_key in descriptors else None,
            'recent_price':cash(row.recent_price),'lowest_buyout':cash(row.lowest_buyout),'market_value':cash(mv),
            'historical_value':cash(hv),'supply':row.supply,'priced_supply':row.priced_supply,'listing_count':row.listing_count,
            'coverage_days':coverage or 0,'synthetic':bool(latest.synthetic or synthetic)})
    result['synthetic']=result['synthetic'] or any(r['synthetic'] for r in result['variants'])
    return result
