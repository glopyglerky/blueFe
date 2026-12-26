import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location('solver', Path(__file__).with_name('bluefe-solver-isolation.py'))
S = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(S)


class ClosureTests(unittest.TestCase):
    def metadata(self):
        names = sorted(S.EXPECTED) + ['solver-dependency-audit']
        return dict(packages=[dict(id=name, name=name, version='0.0.0') for name in names],
                    resolve=dict(nodes=[dict(id=name, features=[], dependencies=[]) for name in names]))

    def test_exact_compiler_closure(self):
        self.assertEqual(len(S.graph(self.metadata())), 9)

    def test_driver_and_middle_are_rejected(self):
        for name in ('rustc_driver', 'rustc_middle'):
            data = self.metadata()
            data['packages'].append(dict(id=name, name=name, version='0.0.0'))
            data['resolve']['nodes'].append(dict(id=name, features=[], dependencies=[]))
            with self.assertRaises(ValueError):
                S.graph(data)

    def test_nightly_feature_is_rejected(self):
        data = self.metadata()
        data['resolve']['nodes'][0]['features'].append('nightly')
        with self.assertRaises(ValueError):
            S.graph(data)

    def test_removed_compiler_crate_is_rejected(self):
        data = self.metadata()
        del data['resolve']['nodes'][0]
        with self.assertRaises(ValueError):
            S.graph(data)


if __name__ == '__main__':
    unittest.main()
