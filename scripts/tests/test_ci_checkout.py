"""CI must test the combined source without relabelling it as release evidence."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('ci_checkout',ROOT/'scripts/verify-ci-checkout.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
BASE='a'*40;HEAD='b'*40;PREVIEW='c'*40


class CICheckout(unittest.TestCase):
    def env(self,event='pull_request'):
        return {'GITHUB_ACTIONS':'true','GITHUB_WORKSPACE':str(ROOT),'GITHUB_SHA':PREVIEW,
            'GITHUB_EVENT_NAME':event,'CI_PR_BASE_SHA':BASE,'CI_PR_HEAD_SHA':HEAD}

    def test_head_only_checkout_is_changed_to_the_exact_existing_preview(self):
        replies=[HEAD,'','','',PREVIEW,f'tree {"d"*40}\nparent {BASE}\nparent {HEAD}\n']
        with patch.object(module,'git',side_effect=replies) as git:
            result=module.verify(self.env())
        self.assertEqual(git.call_args_list[2].args,('fetch','--no-tags','--depth=2','origin',PREVIEW))
        self.assertEqual(git.call_args_list[3].args,('checkout','--detach',PREVIEW))
        self.assertEqual(result['tested_commit'],PREVIEW)
        self.assertTrue(result['checkout_changed']);self.assertFalse(result['release_admissible'])

    def test_existing_correct_preview_needs_no_checkout(self):
        with patch.object(module,'git',side_effect=[PREVIEW,PREVIEW,f'parent {BASE}\nparent {HEAD}']) as git:
            result=module.verify(self.env())
        self.assertFalse(result['checkout_changed']);self.assertEqual(git.call_count,3)

    def test_dirty_checkout_wrong_head_or_wrong_parents_fail_closed(self):
        for replies in [[HEAD,' M file'],['e'*40],[PREVIEW,PREVIEW,f'parent {HEAD}\nparent {BASE}']]:
            with patch.object(module,'git',side_effect=replies):
                with self.assertRaises(ValueError):module.verify(self.env())

    def test_preview_base_advance_requires_proven_ancestry_and_records_both(self):
        advanced='e'*40
        replies=[PREVIEW,PREVIEW,f'parent {advanced}\nparent {HEAD}','','']
        with patch.object(module,'git',side_effect=replies) as git:
            result=module.verify(self.env())
        self.assertEqual(result['event_base_commit'],BASE)
        self.assertEqual(result['pr_base_commit'],advanced)
        self.assertEqual(git.call_args_list[-1].args,('merge-base','--is-ancestor',BASE,advanced))
        import subprocess
        with patch.object(module,'git',side_effect=replies[:-1]+[subprocess.CalledProcessError(1,'git')]):
            with self.assertRaises(subprocess.CalledProcessError):module.verify(self.env())

    def test_non_pr_runs_never_switch_sources(self):
        with patch.object(module,'git',side_effect=[HEAD]):
            with self.assertRaises(ValueError):module.verify(self.env('push'))
        with patch.object(module,'git',side_effect=[PREVIEW,PREVIEW]):
            result=module.verify(self.env('push'))
        self.assertEqual(result['source_kind'],'commit');self.assertIsNone(result['release_admissible'])

    def test_non_actions_workspace_and_untrusted_sha_are_rejected_before_git(self):
        for change in [{'GITHUB_ACTIONS':'false'},{'GITHUB_WORKSPACE':'/tmp'},{'GITHUB_SHA':'refs/heads/main'}]:
            with patch.object(module,'git') as git:
                with self.assertRaises(ValueError):module.verify({**self.env(),**change})
                git.assert_not_called()


class CompanionScope(unittest.TestCase):
    def setUp(self):
        checkout = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(checkout)
        self.enterContext(patch.object(module, 'ROOT', self.root))
        self.git('init', '-q')
        self.git('config', 'user.email', 'ci@example.invalid')
        self.git('config', 'user.name', 'CI fixture')
        self.git('config', 'core.filemode', 'true')
        self.write('docs/guide.md')
        self.write('desktop/source.txt')
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.root), *args], text=True).strip()

    def write(self, path, contents='initial\n'):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding='utf-8')

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def classify(self, candidate, **overrides):
        return module.documentation_only({
            'source_kind': 'pull_request_preview',
            'event_base_commit': self.base,
            'pr_base_commit': self.base,
            'tested_commit': candidate,
            **overrides,
        })

    def test_added_and_modified_documentation_is_eligible(self):
        self.write('docs/guide.md', 'updated\n')
        self.write('docs/new-guide.md')
        self.assertTrue(self.classify(self.commit()))

    def test_mixed_and_sensitive_changes_keep_full_validation(self):
        for path in (
            'desktop/source.txt', 'backend/market/source.py', 'web/src/source.ts',
            '.github/workflows/desktop.yml', 'docs/evidence/release-proof.json',
            'docs/private-prepared-native-acceptance.md', 'AGENTS.md',
        ):
            with self.subTest(path=path):
                self.git('reset', '--hard', self.base)
                self.write('docs/guide.md', 'updated\n')
                self.write(path, 'updated\n')
                self.assertFalse(self.classify(self.commit()))

    def test_moves_and_file_type_changes_keep_full_validation(self):
        (self.root / 'desktop/source.txt').rename(self.root / 'docs/moved.md')
        self.assertFalse(self.classify(self.commit()))
        self.git('reset', '--hard', self.base)
        (self.root / 'docs/guide.md').chmod(0o755)
        self.assertFalse(self.classify(self.commit()))

    def test_empty_diff_push_and_advanced_base_keep_full_validation(self):
        self.assertFalse(self.classify(self.base))
        self.write('docs/guide.md', 'updated\n')
        candidate = self.commit()
        self.assertFalse(self.classify(candidate, source_kind='commit'))
        self.assertFalse(self.classify(candidate, event_base_commit='e' * 40))


if __name__=='__main__':unittest.main()
