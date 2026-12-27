"""Shared fixture: a scratch working directory, so that uploads are not written into the checkout."""
import pytest


@pytest.fixture
def chdir_upload(tmp_path, monkeypatch):
    """Every file an upload writes goes into `tmp_path`, which is returned: the upload directories are relative, so
    changing the working directory moves them all.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path
