"""Fixtures from tests/test_shared_post_upload.py that other test modules request (registered in tests/conftest.py)."""
import pytest


@pytest.fixture
def chdir_upload(tmp_path, monkeypatch):
    """Every file an upload writes goes into `tmp_path`, which is returned: the upload directories are relative, so
    changing the working directory moves them all.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path
