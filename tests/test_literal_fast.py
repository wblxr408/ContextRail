"""Literal file history remains available without launching PowerShell."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from contextrail import file_history


class LiteralHistory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.query = SimpleNamespace(workspace=self.root)

    def read(self, cmd):
        return file_history.literal_paths(dict(tool_name='exec_command', tool_input={'cmd': cmd},
                                               cwd=str(self.root)), self.query)

    def test_no_child_for_simple_reads(self):
        cases = [('Get-Content README.md', 'README.md'),
                 ('get-content app/main.py -Tail 20', 'app/main.py'),
                 ("Get-Content -LiteralPath 'docs/文 档.md' -Raw", 'docs/文 档.md'),
                 ('Get-Content -Path "app/main.py" -TotalCount 4', 'app/main.py'),
                 (r'Get-Content .\src\module.py -Head 0', r'.\src\module.py')]
        with patch.object(subprocess, 'run', side_effect=FileNotFoundError) as child:
            for command, name in cases:
                with self.subTest(command=command):
                    self.assertEqual(self.read(command), [str(self.root / name)])
            child.assert_not_called()

    @unittest.skipUnless(shutil.which('pwsh.exe'), 'PowerShell differential requires pwsh.exe')
    def test_uncertain_commands_keep_the_ast_result(self):
        for suffix in ["-LiteralPath 'don''t.md'", 'README.md -First 2', 'README.md | Select-Object -First 2',
                       'README.md -Tail 2147483648', '"$env:HOME/a.md"', 'a.py b.md']:
            command = 'Get-Content ' + suffix
            with self.subTest(command=command):
                proc = subprocess.run(['pwsh.exe', '-NoProfile', '-NonInteractive', '-File',
                                       str(Path(file_history.__file__).with_name('file_literal_path.ps1'))],
                                      input=json.dumps({'command': command}).encode(), capture_output=True,
                                      check=True, timeout=10)
                paths = json.loads(proc.stdout)['paths']
                self.assertEqual(self.read(command), [str(self.root / paths[0])] if len(paths)==1 else [])
