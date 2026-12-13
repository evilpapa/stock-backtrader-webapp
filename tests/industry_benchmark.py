"""Run with python -m tests.industry_benchmark /path/to/baseline/industry_history.py.

Export the trusted baseline with git show 0948229:src/utils/industry_history.py.
Only matrix construction is timed, not imports, fixture generation or data access.
"""

import runpy
import sys
from statistics import median
from timeit import repeat

import numpy as np
import pandas as pd

from src.utils.industry_history import build_industry_matrix


def benchmark(original):
    dates = pd.bdate_range('2015-01-01', periods=1250)
    random = np.random.default_rng(42)
    members = pd.DataFrame({
        'ts_code': [f'{number % 500:06}.SZ' for number in range(1500)],
        'l1_name': random.choice(list('ABCDE'), 1500),
        'in_date': dates[random.integers(0, 900, 1500)],
        'out_date': dates[random.integers(600, 1250, 1500)],
    })
    members.loc[::4, 'out_date'] = pd.NaT
    pd.testing.assert_frame_equal(original(members, dates), build_industry_matrix(members, dates))

    def measure(function):
        return median(repeat(lambda: function(members, dates), number=1, repeat=3))

    before, after = measure(original), measure(build_industry_matrix)
    print(f'{before:.6f}s -> {after:.6f}s ({before / after:.2f}x)')


if __name__ == '__main__':
    benchmark(runpy.run_path(sys.argv[1])['build_industry_matrix'])
