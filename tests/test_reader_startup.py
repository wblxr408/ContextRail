"""Check actual Git worktree selection and launch cost of the reader."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from contextrail.project import load_project


@unittest.skipUnless(shutil.which('git'), 'requires local Git')
class ReaderStartup(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = folder/'主 仓库'
        self.root.mkdir()
        self.linked = folder/'linked'
        self.git('init','-q','-b','first')

    def git(self, *argv):
        subprocess.run(['git','-C',str(self.root),*map(str, argv)], check=True, capture_output=True)

    def test_bound_reader_resolves_linked_worktree_and_branch_with_one_git_process(self):
        self.git('-c', 'user.name=Local', '-c', 'user.email=local@example.invalid', 'commit',
                 '-q','-m','local fixture','--allow-empty','--no-gpg-sign')
        self.git('worktree','add','-q','-b','second',self.linked)
        sub = self.linked/'child'
        sub.mkdir()
        first = load_project(self.root)
        with patch('subprocess.run', wraps=subprocess.run) as calls:
            other = load_project(sub)
        self.assertEqual(first.scope.project, other.scope.project)
        self.assertNotEqual(first.scope.branch, other.scope.branch)
        self.assertEqual(other.identity['root'], str(self.linked))
        self.assertEqual(other.identity['branch_label'], 'second')
        self.assertEqual(Path(other.identity['git_common_dir']), self.root/'.git')
        self.assertEqual(calls.call_count, 1)
        self.git('checkout', '-q', '--detach')
        detached = load_project(self.root)
        self.assertEqual(detached.scope, first.scope)
        self.assertEqual(detached.identity['branch_label'], 'HEAD')

    def test_unborn_branch_still_uses_repository_identity(self):
        project = load_project(self.root)
        self.assertEqual(project.identity['kind'], 'git')
        self.assertEqual(project.identity['root'], str(self.root))
        self.assertEqual(Path(project.identity['git_common_dir']), self.root/'.git')
        self.assertIsNone(project.identity['branch_label'])
        plain = load_project(self.root.parent)
        self.assertEqual(plain.identity['kind'], 'directory')
        self.assertNotEqual(project.scope.project, plain.scope.project)
