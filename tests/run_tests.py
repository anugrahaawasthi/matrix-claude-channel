#!/usr/bin/env python3
"""Run every test (no network: a fake homeserver on 127.0.0.1).

  python3 -I tests/run_tests.py          add -v for one line per test
  /usr/bin/python3 -I tests/run_tests.py
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

if __name__ == '__main__':
    print('Python %s (%s)' % (sys.version.split()[0], sys.executable))
    suite = unittest.defaultTestLoader.discover(HERE, pattern='test_*.py', top_level_dir=HERE)
    result = unittest.TextTestRunner(verbosity=2 if '-v' in sys.argv else 1, buffer=True).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
