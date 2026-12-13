"""Publish bounded, credential-free observations for the private operations API."""
from datetime import timedelta
from pathlib import Path
import json
import os
import subprocess
import time

from management import RESERVE, Refused, date, stamp
from providers import StorageError
from recovery import atomic_json, restore_capacity


BACKUP_ACTIONS = {
    'backup.queued': 'queued',
    'backup.started': 'running',
    'backup.published': 'succeeded',
    'backup.failed': 'failed',
}
RESTORE_STATES = {'queued', 'running', 'succeeded', 'failed', 'interrupted'}


def sample(manager, previous=None):
    previous = previous or {}
    report = {'measured_at': stamp()}
    with manager.db() as db:
        policy = manager.get(db, 'policy')
        report['schedule_enabled'] = policy['enabled']
        report['interval_seconds'] = policy['interval_seconds'] if policy['enabled'] else None
        report['next_scheduled_at'] = manager.get(db, 'next_at') if policy['enabled'] else None
        report['backup_warning_bytes'] = policy['warning_free_bytes']
        successes = db.execute("SELECT at,json_extract(detail,'$.manifest.bytes') FROM receipts WHERE action='backup.published' ORDER BY at DESC LIMIT 5").fetchall()
        report['last_success'] = successes[0][0] if successes else None
        estimate = manager.estimate([
            {'bytes': size, 'verification': 'archive_integrity_verified'}
            for _, size in successes if type(size) is int and size > 0
        ])
        report['backup_required_bytes'] = RESERVE + estimate
        report['backup_budget_bytes'] = policy['max_bytes']
        report['backup_budget_required_bytes'] = estimate if policy['max_bytes'] else None
        report['backup_budget_warning_bytes'] = max(policy['warning_free_bytes'], 4 * estimate) if policy['max_bytes'] else None
        latest = db.execute("SELECT action FROM receipts WHERE action IN ('backup.queued','backup.started','backup.published','backup.failed') ORDER BY at DESC LIMIT 1").fetchone()
        report['latest_backup_status'] = BACKUP_ACTIONS[latest[0]] if latest else None
        backup = manager.get(db, 'job', {})
        if backup.get('status') == 'interrupted' and not backup.get('kind'):
            report['latest_backup_status'] = 'interrupted'
        restore = manager.get(db, 'restore', {})
        status = restore.get('status')
        report['latest_restore_status'] = status if status in RESTORE_STATES else None
        report['latest_restore_finished_at'] = restore.get('finished_at')

    directory = os.environ.get('BACKUP_RECOVERY_DIRECTORY')
    if directory:
        try:
            evidence = Path(directory) / 'evidence.json'
            if evidence.stat().st_size <= 16384:
                record = json.loads(evidence.read_text())
                report['last_restore_verified_at'] = record.get('local_restoration_verified_at')
                report['last_off_vm_verified_at'] = record.get('off_vm_verified_at') if record.get('off_vm_verified') is True else None
                report['restore_expires_at'] = record.get('expires_at')
        except (OSError, ValueError):
            pass

    report['backup_available_bytes'] = None
    report['backup_capacity_bytes'] = None
    report['backup_capacity_measured_at'] = None
    try:
        with manager.lock():
            manager._operation_deadline = time.monotonic() + 8
            filesystem = manager.filesystem()
        report.update(backup_available_bytes=filesystem['available_bytes'],
                      backup_capacity_bytes=filesystem['capacity_bytes'],
                      backup_capacity_measured_at=stamp())
    except Refused:
        for key in ('backup_available_bytes', 'backup_capacity_bytes', 'backup_capacity_measured_at'):
            report[key] = previous.get(key)
    except (OSError, StorageError):
        pass

    if policy['max_bytes']:
        measure_budget(manager, report, previous)

    if os.environ.get('BACKUP_RESTORE_TEST_ENABLED') == 'true':
        try:
            capacity = restore_capacity()
            report.update({key: capacity[key] for key in ('source_database_bytes',
                'restore_capacity_bytes', 'restore_available_bytes', 'restore_required_bytes',
                'restore_warning_bytes', 'restore_max_database_bytes')})
        except (OSError, Refused, subprocess.SubprocessError, ValueError):
            pass
    return report


def measure_budget(manager, report, previous):
    measured = 'backup_budget_measured_at'
    available = 'backup_budget_available_bytes'
    if previous.get('backup_budget_bytes') == report['backup_budget_bytes']:
        report.update({key: previous.get(key) for key in (measured, available)})
    if report.get(measured) and date(report['measured_at']) - date(report[measured]) < timedelta(hours=1):
        return
    try:
        with manager.lock():
            manager._operation_deadline = time.monotonic() + 8
            rows, _ = manager.rows()
        used = sum(row['bytes'] for row in rows) if all(row['bytes'] is not None for row in rows) else None
        report[available] = max(0, report['backup_budget_bytes'] - used) if used is not None else None
        report[measured] = stamp()
    except Refused:
        pass
    except (OSError, StorageError):
        report[available] = None
        report[measured] = None


def monitor(manager, stopped):
    directory = os.environ.get('BACKUP_STATUS_DIRECTORY')
    if not directory:
        return
    previous = None
    while not stopped.is_set():
        try:
            report = sample(manager, previous)
            atomic_json(directory, 'operational.json', report)
            previous = report
        except Exception:
            print('Backup operational observation failed', flush=True)
        stopped.wait(300)
