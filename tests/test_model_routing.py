
import sys as _sys
from pathlib import Path as _Path
_sys.path.insert(0, str(_Path(__file__).resolve().parent.parent / "bridge"))
import os as _os
_os.environ.setdefault("FEIYU_CLI_OWNER", "fixture_owner_cli")
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import model_catalog
import settings


class AstraRouting(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.entry = dict(provider='codex', id='gpt-6.3-astra', option_id='reasoningEffort',
                          efforts=['persistent', 'high', 'medium'], default='medium')
        self.enterContext(patch.object(model_catalog.t3_client, 'live_catalog', return_value={'models': [self.entry]}))

    def test_explicit_astra_effort(self):
        for effort in ('high', 'persistent'):
            for direct in (f'【模型：gpt-6.3-astra {effort}】检查样例', f'用 6.3 astra {effort} 检查样例'):
                with self.subTest(direct=direct):
                    choice = model_catalog.owner_override(self.root, {'direct': direct})
                    self.assertEqual(choice['model'], 'gpt-6.3-astra')
                    self.assertEqual(choice['options'], {'reasoningEffort': effort})
                    self.assertEqual(settings.model_spec(choice)['effort'], effort)

    def test_persistent_is_opt_in_and_requires_catalog_support(self):
        self.assertEqual(model_catalog.resolve_spec(self.root, '6.3 astra')['effort'], 'medium')
        self.entry['default'] = 'persistent'
        self.assertEqual(model_catalog.resolve_spec(self.root, '6.3 astra')['effort'], 'high')
        self.entry.update(default='high', efforts=['high'])
        with self.assertRaises(model_catalog.UnavailableChoice):
            model_catalog.owner_override(self.root, {'direct': '用 6.3 astra persistent 检查样例'})
