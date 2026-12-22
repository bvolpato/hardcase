import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    """No test reads the developer's home directory: skills, CLI logins, or SSH configuration."""
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
