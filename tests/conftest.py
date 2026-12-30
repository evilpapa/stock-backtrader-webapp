"""Isolate Streamlit AppTest from later multiprocessing spawn tests."""
import sys

import pytest


@pytest.fixture(autouse=True)
def restore_main_after_streamlit():
    # AppTest replaces __main__ with its temporary page. A spawned child would
    # otherwise run that page without the parent's injected __args.
    main = sys.modules['__main__']
    yield
    if 'streamlit' in sys.modules and sys.modules.get('__main__') is not main:
        sys.modules['__main__'] = main
