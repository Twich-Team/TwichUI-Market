"""Resource-bounded isolated restore verification and renewal of recovery evidence."""
from datetime import datetime, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

GIB=1024**3
RESTORE_PROBE_SQL = 'SELECT pg_database_size(current_database())'


def restore_filesystem():
    from management import Refused
    path = Path(os.environ.get('RESTORE_FILESYSTEM_PATH', '/tmp'))
    volume_id = os.environ.get('RESTORE_VOLUME_ID')
    if volume_id:
        marker = path / 'volume-id'
        try:
            valid = (not marker.is_symlink() and marker.is_file()
                     and marker.stat().st_size <= 128
                     and marker.read_text().strip() == volume_id)
        except OSError:
            valid = False
        if not valid:
            raise Refused('The dedicated isolated restore volume is not mounted')
    return path


def restore_capacity():
    """Estimate copied heap/index size, WAL and transient index build files."""
    from management import Refused
    filesystem = restore_filesystem()
    size = int(output(['psql', '-Atc', RESTORE_PROBE_SQL], os.environ, timeout=10))
    reserve = int(os.environ.get('RESTORE_MIN_FREE_BYTES', str(2 * GIB)))
    configured_limit = os.environ.get('RESTORE_MAX_DATABASE_BYTES')
    maximum = int(configured_limit) if configured_limit else None
    if size <= 0 or reserve < GIB or (maximum is not None and maximum <= 0):
        raise Refused('Invalid isolated restore capacity measurement or configuration')
    disk = os.statvfs(filesystem)
    required = 2 * size + reserve
    return dict(source_database_bytes=size, restore_available_bytes=disk.f_bavail * disk.f_frsize,
                restore_capacity_bytes=disk.f_blocks * disk.f_frsize, restore_required_bytes=required,
                restore_warning_bytes=required + max(2 * GIB, size // 2),
                restore_max_database_bytes=maximum, reserve_bytes=reserve)


def require_restore_capacity(capacity):
    from management import Refused
    limit = capacity['restore_max_database_bytes']
    if (limit is not None and capacity['source_database_bytes'] > limit
            or capacity['restore_available_bytes'] < capacity['restore_required_bytes']):
        raise Refused('Isolated restore capacity or filesystem safety reserve is insufficient')


def target_environment():
    from management import Refused
    result=dict(os.environ)
    target=os.environ.get('RESTORE_PGHOST')
    port = os.environ.get('RESTORE_PGPORT', '5432')
    if not target:
        if os.environ.get('PGDATABASE')!='market_test':
            raise Refused('A separate isolated restore server must be configured')
        target=os.environ.get('PGHOST')
        port=os.environ.get('RESTORE_PGPORT', os.environ.get('PGPORT', '5432'))
    if target==os.environ.get('PGHOST') and os.environ.get('PGDATABASE')!='market_test':
        raise Refused('Restore verification cannot use the production PostgreSQL server')
    result.update(PGHOST=target,PGPORT=port,
        PGUSER=os.environ.get('RESTORE_PGUSER','market'),PGDATABASE='market_test',PGCONNECT_TIMEOUT='5')
    if os.environ.get('PGDATABASE') != 'market_test':
        result.pop('PGPASSWORD', None)
        result.pop('PGPASSFILE', None)
        result.pop('PGSSLMODE', None)
    if not target:
        result.pop('PGHOST')
    if os.environ.get('RESTORE_PGPASSWORD_FILE'):
        result['PGPASSWORD']=Path(os.environ['RESTORE_PGPASSWORD_FILE']).read_text().strip()
    elif os.environ.get('RESTORE_PGPASSWORD'):result['PGPASSWORD']=os.environ['RESTORE_PGPASSWORD']
    result['PGOPTIONS']='-c statement_timeout=600000 -c lock_timeout=2000'
    return result


def output(command,env,timeout=20):
    return subprocess.check_output(command,env=env,timeout=timeout,stderr=subprocess.DEVNULL).decode().strip()


def atomic_json(directory,name,value):
    from management import Refused
    root=Path(directory)
    if not root.is_dir() or root.is_symlink():raise Refused('Recovery evidence directory is unavailable')
    temporary=root/('.recovery-'+uuid.uuid4().hex)
    try:
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o644)
        # These contain non-secret verification facts. API/worker UIDs read the
        # shared receipts through read-only mounts despite the service's077umask.
        os.fchmod(fd,0o644)
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,root/name)
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:temporary.unlink(missing_ok=True)


class CheckedArchive:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.bytes = 0

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        self.bytes += len(data)
        return data


def nas_recovery_destination(manager, row):
    """Accept only the dedicated, encrypted NAS origin for off-VM proof."""
    host = os.environ.get('BACKUP_OFF_VM_HOST')
    share = os.environ.get('BACKUP_OFF_VM_SHARE')
    failure_domain = os.environ.get('BACKUP_OFF_VM_FAILURE_DOMAIN')
    if not all((host, share, failure_domain)) or not row.get('storage_id'):
        return None
    config = manager.candidate(row['storage_id'])
    if (config.get('type') == 'smb' and config.get('host') == host
            and config.get('port', 445) == 445 and config.get('share') == share
            and config.get('directory', '') == '' and config.get('require_encryption') is True):
        return failure_domain
    return None


def restore(manager,actor,job_id,*,automatic=False):
    from management import Refused,stamp
    with manager.lock(),manager.db() as db:
        job=manager.get(db,'restore',{})
        if job.get('id')!=job_id or job.get('status')!='queued':raise Refused('Restore job changed')
        job.update(status='running',started_at=stamp());manager.set(db,'restore',job);db.commit()
        database='market_test_restore_'+uuid.uuid4().hex[:20]
        created=False;env=None
        try:
            if os.environ.get('BACKUP_RESTORE_TEST_ENABLED')!='true':raise Refused('Isolated restore capacity is not configured')
            env=target_environment()
            expected_cluster = os.environ.get('RESTORE_EXPECTED_CLUSTER_NAME')
            if expected_cluster and output(['psql', '-Atc', 'SHOW cluster_name'], env) != expected_cluster:
                raise Refused('The disposable PostgreSQL cluster identity did not verify')
            previous=manager.get(db,'restore_cleanup')
            if previous:
                if not re.fullmatch(r'market_test_restore_[a-f0-9]{20}',previous):raise Refused('Unsafe restore cleanup receipt')
                subprocess.run(['dropdb','--if-exists','--force',previous],env=env,check=True,timeout=30,stderr=subprocess.DEVNULL)
                manager.set(db,'restore_cleanup',None);db.commit()
            row=manager.find(db,job['backup_id'])
            major=int(output(['psql','-Atc','SHOW server_version_num'],env))//10000
            manifest=manager.read_json(row['filename'][:-5]+'.json')
            if manifest['postgres_major']!=major:raise Refused('Isolated restore PostgreSQL major version must match the archive')
            capacity = restore_capacity()
            require_restore_capacity(capacity)
            maximum = capacity['restore_max_database_bytes']
            reserve = capacity['reserve_bytes']
            filesystem = restore_filesystem()
            manager.set(db,'restore_cleanup',database);job['database']=database;manager.set(db,'restore',job);db.commit()
            subprocess.run(['createdb',database],env=env,check=True,timeout=30,stderr=subprocess.DEVNULL);created=True
            next_check=0
            def resource_check():
                nonlocal next_check
                if time.monotonic()<next_check:return
                next_check=time.monotonic()+3
                disk=os.statvfs(filesystem)
                measured=int(output(['psql','-Atc',"SELECT pg_database_size('"+database+"')"],env,timeout=10))
                if (maximum is not None and measured > maximum) or disk.f_bavail*disk.f_frsize<reserve:
                    raise Refused('Isolated restore exceeded its storage budget; recovery remains paused')
            with manager.store.open(row['filename']) as source:
                checked = CheckedArchive(source)
                manager.decode(checked,database,env=env,check=resource_check)
            if checked.digest.hexdigest() != row['sha256'] or checked.bytes != row['bytes']:
                raise Refused('Bytes restored do not match the verified archive')
            # pg_restore validated constraints/index creation. Capture actual schema and table populations.
            tables=output(['psql','-d',database,'-Atc',"SELECT coalesce(json_agg(tablename ORDER BY tablename),'[]') FROM pg_tables WHERE schemaname='public'"],env)
            names=json.loads(tables)
            counts={}
            for name in names:
                if not re.fullmatch('[a-z_][a-z_0-9]{0,62}',name):raise Refused('Unexpected restored schema identifier')
                counts[name]=int(output(['psql','-d',database,'-Atc','SELECT count(*) FROM "'+name+'"'],env,timeout=120))
            evidence=dict(tables=len(names),row_counts=counts,database_bytes=int(output(['psql','-Atc',"SELECT pg_database_size('"+database+"')"],env)))
            if 'alembic_version' in names:
                evidence['migration']=output(['psql','-d',database,'-Atc','SELECT version_num FROM alembic_version'],env)
            if os.environ.get('RESTORE_VALIDATE_MARKET_SCHEMA') == 'true':
                evidence['market'] = validate_market(database, env, evidence)
            current = manager.get(db, 'automatic_recovery', {})
            if automatic or current.get('backup_id') != row['id']:
                manifest.update(restoration_verified_at=stamp(),restored=evidence)
                if automatic:
                    # An operation pin is distinct from explicit administrator protection.
                    manifest['recovery_pin']=True
                    manifest['required_by']=sorted(set(manifest.get('required_by',[]))|{'automatic-retention'})
                manager.write_json(row['filename'][:-5]+'.json',manifest)
            # A manual recheck has its own receipt. Keep the manifest timestamp
            # pinned to the active automatic recovery record until it is renewed.
            if automatic:publish_recovery(manager,db,actor,row,manifest)
            job.update(status='succeeded',finished_at=stamp(),restored=evidence,backup_id=row['id'])
            if automatic:manager.set(db,'automatic_restore_retry',None)
            manager.receipt(db,actor,'restore.verified',dict(id=job_id,backup_id=row['id'],automatic=automatic))
        except Exception as exc:
            job.update(status='failed',finished_at=stamp(),error=str(exc) if isinstance(exc,Refused) else 'Isolated restore failed; production and valid recovery copies were preserved')
            manager.receipt(db,actor,'restore.failed',dict(id=job_id))
        finally:
            if created:
                try:
                    subprocess.run(['dropdb','--if-exists','--force',database],env=env,check=True,timeout=30,stderr=subprocess.DEVNULL)
                    manager.set(db,'restore_cleanup',None)
                except Exception:job['cleanup_pending']=True
            manager.set(db,'restore',job)
        return job


def validate_market(database, env, evidence):
    """Exercise Market's account, current market and retained-history relations."""
    from management import Refused
    required = {'alembic_version', 'users', 'markets', 'observations', 'snapshots',
                'listings', 'snapshot_statistics', 'daily_observations'}
    if not required.issubset(evidence['row_counts']) or not re.fullmatch(
            r'[a-z0-9_]{1,64}', evidence.get('migration', '')):
        raise Refused('Restored database is missing the Market schema or migration revision')
    query = """
        WITH enabled_heads AS (
            SELECT latest.snapshot_id FROM markets AS market
            JOIN LATERAL (
                SELECT snapshot_id FROM observations
                WHERE market_id = market.id AND NOT synthetic
                ORDER BY retrieved_at DESC, id DESC LIMIT 1
            ) AS latest ON true
            JOIN snapshots ON snapshots.id = latest.snapshot_id
            WHERE market.enabled AND market.verified AND snapshots.statistics_retained
        )
        SELECT json_build_object(
            'active_administrators', (SELECT count(*) FROM users WHERE active AND role = 'admin'),
            'heads_with_prices', (SELECT count(*) FROM enabled_heads AS head WHERE EXISTS (
                SELECT 1 FROM snapshot_statistics
                WHERE snapshot_id = head.snapshot_id AND supply > 0 AND recent_price > 0
            )),
            'historical_observation_present', EXISTS (
                SELECT 1 FROM daily_observations AS day
                JOIN observations ON observations.id = day.observation_id
                WHERE NOT observations.synthetic
            ),
            'validated_foreign_keys', (SELECT count(*) FROM pg_constraint
                                      WHERE contype = 'f' AND convalidated)
        )
    """
    result = json.loads(output(['psql', '-d', database, '-Atc', query], env, timeout=30))
    if not all(result.values()):
        raise Refused('Restored Market account, market statistics or historical records did not verify')
    return result


def publish_recovery(manager,db,actor,row,manifest):
    from management import Refused,stamp
    directory=os.environ.get('BACKUP_RECOVERY_DIRECTORY')
    approval=os.environ.get('RETENTION_LOCAL_RECOVERY_APPROVAL','')
    off_vm = os.environ.get('BACKUP_OFF_VM_FAILURE_DOMAIN')
    if not directory or (not off_vm and not approval):
        raise Refused('Recovery evidence destination is unavailable')
    if off_vm:
        if not nas_recovery_destination(manager, row) or manager.store.kind != 'smb':
            raise Refused('The restored archive is outside the configured encrypted NAS destination')
        info = manager.store.info(row['filename'])
        if info['identity'] != manifest['file_identity'] or info['bytes'] != manifest['bytes']:
            raise Refused('NAS archive identity changed during restore verification')
    created=datetime.fromisoformat(manifest['created_at'])
    if datetime.now(timezone.utc)-created>=timedelta(hours=24):raise Refused('Archive creation is older than the retention recovery window; a new scheduled backup is needed')
    evidence=dict(backup_id=row['id'],filename=row['filename'],sha256=manifest['sha256'],restored_archive_sha256=manifest['sha256'],
        local_restoration_verified_at=manifest['restoration_verified_at'],archive_created_at=manifest['created_at'],expires_at=(created+timedelta(hours=24)).isoformat(),owner_approval_reference=approval,
        off_vm_verified=bool(off_vm),off_vm_verified_at=manifest['restoration_verified_at'] if off_vm else None,
        automatic=True,verified_at=stamp())
    if off_vm:
        evidence['failure_domain'] = off_vm
    atomic_json(directory,'evidence.json',evidence)
    if os.environ.get('BACKUP_STATUS_DIRECTORY'):
        atomic_json(os.environ['BACKUP_STATUS_DIRECTORY'],'status.json',dict(status='ok',filename=row['filename'],
            last_success=manifest['created_at'],bytes=manifest['bytes'],last_restoration_verified_at=manifest['restoration_verified_at'],
            restored_archive_filename=row['filename'],restored_archive_sha256=manifest['sha256'],restored_archive_created_at=manifest['created_at']))
    # Only release pins that this automation created. Explicit protection is never cleared.
    old=manager.get(db,'automatic_recovery')
    manager.set(db,'automatic_recovery',dict(backup_id=row['id'],storage_id=row['storage_id'],filename=row['filename'],
        verified_at=manifest['restoration_verified_at'],expires_at=(created+timedelta(hours=24)).isoformat(),
        sha256=manifest['sha256'],bytes=manifest['bytes'],file_identity=manifest['file_identity']))
    manager.receipt(db,actor,'recovery.renewed',dict(backup_id=row['id'],expires_at=(created+timedelta(hours=24)).isoformat()))
    db.commit()
    if old and old['backup_id']!=row['id']:
        try:
            with manager.location(old['storage_id']):
                previous=manager.read_json(old['filename'][:-5]+'.json')
                if previous.get('recovery_pin'):
                    previous['recovery_pin']=False
                    previous['required_by']=[v for v in previous['required_by'] if v!='automatic-retention']
                    manager.write_json(old['filename'][:-5]+'.json',previous)
                    manager.receipt(db,actor,'recovery.previous_pin.released',dict(backup_id=old['backup_id']))
        except Exception:
            # Never lose the new proof because an old pin could not be released; fail safe by retaining that copy.
            manager.receipt(db,actor,'recovery.previous_pin.retained',dict(backup_id=old['backup_id']))


def automatic_tick(manager):
    from management import stamp,date
    if os.environ.get('BACKUP_AUTOMATIC_RESTORE')!='true':return False
    with manager.lock(),manager.db() as db:
        manager.idle(db)
        retry=manager.get(db,'automatic_restore_retry')
        if retry and date(retry)>datetime.now(timezone.utc):return False
        rows,_=manager.rows()
        eligible=[r for r in rows if r['verification']=='archive_integrity_verified' and datetime.now(timezone.utc)-date(r['created_at'])<timedelta(hours=24)]
        if os.environ.get('BACKUP_OFF_VM_FAILURE_DOMAIN'):
            eligible = [r for r in eligible if nas_recovery_destination(manager, r)]
        if not eligible:return False
        newest=eligible[0]
        current=manager.get(db,'automatic_recovery',{})
        if current.get('backup_id')==newest['id'] and current.get('verified_at'):return False
        # Persist backoff before hashing/adopting an existing multi-gigabyte archive.
        manager.set(db,'automatic_restore_retry',(datetime.now(timezone.utc)+timedelta(minutes=30)).isoformat());db.commit()
        if newest.get('storage_id')=='local' and newest.get('restoration_verified_at') and datetime.now(timezone.utc)-date(newest['restoration_verified_at'])<timedelta(hours=24):
            manager._location='local'
            manifest=manager.read_json(newest['filename'][:-5]+'.json')
            if manifest.get('restored') and manager.checksum(newest['filename'])==manifest['sha256']:
                original=dict(manifest)
                manifest['recovery_pin']=True
                manifest['required_by']=sorted(set(manifest.get('required_by',[]))|{'automatic-retention'})
                manager.write_json(newest['filename'][:-5]+'.json',manifest)
                try:publish_recovery(manager,db,'scheduler',newest,manifest)
                except Exception:
                    # Publication did not establish a trusted point; retain its original protection.
                    manager.write_json(newest['filename'][:-5]+'.json',original)
                    manager.receipt(db,'scheduler','recovery.adoption.failed',dict(backup_id=newest['id']))
                    return False
                manager.set(db,'automatic_restore_retry',None)
                manager.receipt(db,'scheduler','recovery.adopted.verified_local',dict(backup_id=newest['id'],original_verified_at=manifest['restoration_verified_at']))
                return True
        manager.set(db,'automatic_restore_retry',(datetime.now(timezone.utc)+timedelta(minutes=30)).isoformat())
        job=dict(id=uuid.uuid4().hex,status='queued',backup_id=newest['id'],actor='scheduler',requested_at=stamp(),automatic=True)
        manager.set(db,'restore',job);manager.receipt(db,'scheduler','restore.queued',job)
    restore(manager,'scheduler',job['id'],automatic=True)
    return True


def proof(manager,key):
    """Cheap identity check between full daily restore/checksum verifications."""
    from management import Refused
    with manager.lock(),manager.db() as db:
        record=manager.get(db,'automatic_recovery',{})
        if record.get('backup_id')!=key:raise Refused('A current verified recovery record is required')
        row=manager.find(db,key)
        manifest=manager.read_json(row['filename'][:-5]+'.json')
        info=manager.store.info(row['filename'])
        if (record.get('sha256')!=manifest.get('sha256') or record.get('bytes')!=info['bytes'] or
            record.get('file_identity')!=info['identity'] or record.get('verified_at')!=manifest.get('restoration_verified_at') or
            not row['protected'] or 'automatic-retention' not in row['required_by']):
            raise Refused('Recovery archive identity changed; a new complete verification is required')
        manager.set(db,'recovery_lease_until',(datetime.now(timezone.utc)+timedelta(seconds=120)).isoformat())
        return dict(manifest,protected=True,integrity_checked_at=record['verified_at'],identity_checked_at=__import__('management').stamp())
