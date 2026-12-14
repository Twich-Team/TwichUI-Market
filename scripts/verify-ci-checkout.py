"""Verify CI's actual tested commit; PR previews are never release approvals.

Some shared workflows check out the PR head while running the combined workflow
file. Switch only an untouched Actions PR checkout to GitHub's existing preview
commit. This fetches/checks out a commit; it never merges or updates a branch.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(['git','-C',str(ROOT),*args],text=True).strip()


def sha(value):
    if not isinstance(value,str) or not re.fullmatch(r'[0-9a-f]{40}',value):
        raise ValueError('CI source must be an exact commit SHA')
    return value


def verify(environment=None):
    env=os.environ if environment is None else environment
    if env.get('GITHUB_ACTIONS')!='true' or Path(env.get('GITHUB_WORKSPACE','')).resolve()!=ROOT.resolve():
        raise ValueError('Source preparation is restricted to this GitHub Actions workspace')
    expected=sha(env.get('GITHUB_SHA'))
    event=env.get('GITHUB_EVENT_NAME')
    actual=sha(git('rev-parse','HEAD'))
    preview=event=='pull_request'
    head=sha(env.get('CI_PR_HEAD_SHA')) if preview else None
    base=sha(env.get('CI_PR_BASE_SHA')) if preview else None
    changed=False
    if actual!=expected:
        if not preview or actual!=head:
            raise ValueError('Unexpected initial CI checkout; refusing to change it')
        if git('status','--porcelain'):
            raise ValueError('CI source preparation requires a clean checkout')
        git('fetch','--no-tags','--depth=2','origin',expected)
        git('checkout','--detach',expected)
        changed=True
    actual=sha(git('rev-parse','HEAD'))
    if actual!=expected:raise ValueError('CI tested commit differs from the event commit')
    actual_base=None
    if preview:
        parents=[line.split()[1] for line in git('cat-file','-p','HEAD').splitlines() if line.startswith('parent ')]
        if len(parents)!=2 or parents[1]!=head:
            raise ValueError('PR preview does not contain the exact event head')
        actual_base=sha(parents[0])
        if actual_base!=base:
            # GitHub can advance the preview's base after the PR event was saved.
            # Accept only a provable forward base advance, never an unrelated tree.
            git('fetch','--no-tags','--deepen=64','origin',actual_base,base)
            git('merge-base','--is-ancestor',base,actual_base)
    return {'event':event,'tested_commit':actual,'source_kind':'pull_request_preview' if preview else 'commit',
        'event_base_commit':base,'pr_base_commit':actual_base,'pr_head_commit':head,'checkout_changed':changed,
        'release_admissible':False if preview else None,
        'notice':'PR preview validation is integration evidence only. Release/deployment require separate exact-commit CI and owner authorization.'}


def documentation_only(source):
    base = source['pr_base_commit']
    if source['source_kind'] != 'pull_request_preview' or base != source['event_base_commit']:
        return False

    # Inspect the actual merge preview. Unpaired delete/add records prevent a
    # rename from moving a build input into the allowlisted directory.
    records = subprocess.check_output(
        ['git', '-C', str(ROOT), 'diff', '--raw', '-z', '--no-renames',
         base, source['tested_commit'], '--'],
    ).split(b'\0')[:-1]
    if not records or len(records) % 2:
        return False

    for header, path in zip(records[::2], records[1::2]):
        old_mode, new_mode, _, _, status = header.split()
        if (new_mode, old_mode, status) not in (
            (b'100644', b':000000', b'A'),
            (b'100644', b':100644', b'M'),
        ):
            return False
        if not re.fullmatch(rb'docs/[a-zA-Z0-9][a-zA-Z0-9_.-]*\.md', path):
            return False
        # This handoff is shipped alongside the private DEV build.
        if path == b'docs/private-prepared-native-acceptance.md':
            return False
    return True


if __name__=='__main__':
    source = verify()
    if sys.argv[1:] == ['--companion-scope']:
        docs_only = documentation_only(source)
        print(f"Companion validation scope: {'documentation only' if docs_only else 'full'}")
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print(f'docs-only={str(docs_only).lower()}', file=output)
    else:
        print(json.dumps(source,indent=2))
