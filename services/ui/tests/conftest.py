import pathlib
import sys

SERVICE = pathlib.Path(__file__).resolve().parents[1]
ROOT = SERVICE.parents[1]
for p in (str(SERVICE), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_streamlit_cache():
    """The app caches fetches by (workspace, version) only, so fake clients in different tests must not share entries."""
    import streamlit as st
    st.cache_data.clear()
    yield
