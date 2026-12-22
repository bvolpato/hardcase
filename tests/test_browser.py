from __future__ import annotations

import threading
from unittest.mock import Mock

import pytest

from hc import browser
from hc.prompts import effective_prompt


@pytest.fixture(autouse=True)
def isolated_browser_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        browser, "_port_lock_path", lambda kind, port=9334: tmp_path / f"{port}-{kind}.lock"
    )


def test_cdp_url_never_falls_back_to_a_visible_browser(monkeypatch):
    up: set[str] = set()
    monkeypatch.setattr(browser, "_responds", lambda url: url in up)
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    assert browser.cdp_url() == browser.owned_cdp_url()
    up.add(browser.owned_cdp_url())
    assert browser.cdp_url() == "http://127.0.0.1:9334"
    monkeypatch.setenv("HARDCASE_BROWSER_CDP_URL", "http://127.0.0.1:9555")
    assert browser.cdp_url() == "http://127.0.0.1:9555"


def test_ensure_browser_reuses_a_healthy_endpoint(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    monkeypatch.setattr(browser, "_responds", lambda _: True)
    launch = Mock()
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    assert browser.ensure_browser(tmp_path) == browser.owned_cdp_url()
    launch.assert_not_called()


def test_explicit_endpoint_is_checked_but_never_started(tmp_path, monkeypatch):
    monkeypatch.setenv("HARDCASE_BROWSER_CDP_URL", "http://127.0.0.1:9555")
    responds = Mock(return_value=True)
    launch = Mock()
    monkeypatch.setattr(browser, "_responds", responds)
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    assert browser.ensure_browser(tmp_path) == "http://127.0.0.1:9555"
    responds.assert_called_once_with("http://127.0.0.1:9555")
    responds.return_value = False
    with pytest.raises(RuntimeError, match=r"explicit.*9555"):
        browser.ensure_browser(tmp_path)
    launch.assert_not_called()


def test_ensure_browser_waits_for_existing_supervisor_without_duplicates(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    healthy = threading.Event()
    monkeypatch.setattr(browser, "_responds", lambda _: healthy.is_set())
    monkeypatch.setattr(browser.time, "sleep", lambda _: healthy.set())
    launch = Mock()
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    with browser._lock(tmp_path / "browser" / "supervisor.lock"):
        assert browser.ensure_browser(tmp_path) == browser.owned_cdp_url()
    launch.assert_not_called()


def test_startup_in_another_data_directory_reuses_the_port_owner(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    healthy = threading.Event()
    monkeypatch.setattr(browser, "_responds", lambda _: healthy.is_set())
    monkeypatch.setattr(browser.time, "sleep", lambda _: healthy.set())
    launch = Mock()
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    with browser._lock(browser._port_lock_path("supervisor")):
        assert browser.ensure_browser(tmp_path / "another-project") == browser.owned_cdp_url()
    launch.assert_not_called()


def test_ensure_browser_starts_a_detached_supervisor_and_waits_for_cdp(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    healthy = threading.Event()
    process = Mock()
    process.poll.return_value = None
    launch = Mock(return_value=process)
    monkeypatch.setattr(browser, "_responds", lambda _: healthy.is_set())
    monkeypatch.setattr(browser, "find_chrome", lambda: tmp_path / "chrome")
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    monkeypatch.setattr(browser.time, "sleep", lambda _: healthy.set())
    assert browser.ensure_browser(tmp_path) == browser.owned_cdp_url()
    assert launch.call_count == 1
    assert launch.call_args.kwargs["start_new_session"] is True
    assert launch.call_args.kwargs["stdin"] == browser.subprocess.DEVNULL
    process.terminate.assert_not_called()


def test_supervisor_startup_failure_is_reported_without_visible_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    monkeypatch.setattr(browser, "_responds", lambda _: False)
    monkeypatch.setattr(browser, "find_chrome", lambda: tmp_path / "chrome")
    process = Mock()
    process.poll.return_value = 1
    monkeypatch.setattr(browser.subprocess, "Popen", lambda *args, **kwargs: process)
    with pytest.raises(RuntimeError, match=r"supervisor exited.*browser\.log"):
        browser.ensure_browser(tmp_path)


def test_browser_supervisor_restarts_crashed_chrome_and_reaps_it_on_shutdown(tmp_path, monkeypatch):
    stop = threading.Event()
    crashed = Mock(pid=123, returncode=1)
    crashed.poll.return_value = 1
    running = Mock(pid=124)
    running.poll.return_value = None
    processes = iter([crashed, running])

    def launch(*args, **kwargs):
        process = next(processes)
        if process is running:
            stop.set()
        return process

    monkeypatch.setattr(browser, "_responds", lambda _: False)
    monkeypatch.setattr(browser, "find_chrome", lambda: tmp_path / "chrome")
    monkeypatch.setattr(browser, "RESTART_DELAY_SECONDS", 0)
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    browser.run_browser(tmp_path, stop_event=stop)
    running.terminate.assert_called_once()
    running.wait.assert_called_once_with(timeout=10)
    with browser._lock(tmp_path / "browser" / "supervisor.lock"):
        pass


def test_unresponsive_owned_chrome_is_restarted(tmp_path, monkeypatch):
    stop = threading.Event()
    hung = Mock(pid=123)
    replacement = Mock(pid=124)
    hung.poll.return_value = replacement.poll.return_value = None
    processes = iter([hung, replacement])

    def launch(*args, **kwargs):
        process = next(processes)
        if process is replacement:
            stop.set()
        return process

    monkeypatch.setattr(stop, "wait", lambda _: None)
    monkeypatch.setattr(browser, "_responds", lambda _: False)
    monkeypatch.setattr(browser, "find_chrome", lambda: tmp_path / "chrome")
    monkeypatch.setattr(browser, "HEALTH_GRACE_SECONDS", 0)
    monkeypatch.setattr(browser.subprocess, "Popen", launch)
    browser.run_browser(tmp_path, stop_event=stop)
    hung.terminate.assert_called_once()
    hung.wait.assert_called_once_with(timeout=10)
    replacement.terminate.assert_called_once()


def test_browser_startup_timeout_is_bounded(tmp_path, monkeypatch):
    monkeypatch.delenv("HARDCASE_BROWSER_CDP_URL", raising=False)
    monkeypatch.setattr(browser, "_responds", lambda _: False)
    clock = iter([0, 1])
    monkeypatch.setattr(browser.time, "monotonic", lambda: next(clock))
    with browser._lock(browser._port_lock_path("supervisor")):
        with pytest.raises(RuntimeError, match=r"did not become ready.*9334"):
            browser.ensure_browser(tmp_path, startup_timeout=0.5)


def test_execution_contract_names_the_selected_browser_endpoint(tmp_path):
    profile = {"model": "example-model", "effort": "high"}
    prompt, _ = effective_prompt(
        {"prompt": "Build it."}, profile, tmp_path, "http://127.0.0.1:9334"
    )
    assert 'connectOverCDP("http://127.0.0.1:9334")' in prompt
    assert "9333" not in prompt


@pytest.mark.parametrize("platform,backend", [("linux", "swiftshader"), ("darwin", "metal")])
def test_browser_mutes_playback_renders_webgl_and_listens_on_loopback(
    monkeypatch, tmp_path, platform, backend
):
    # Metal off macOS left WebGL unavailable on a Linux workspace: every 3D page rendered black.
    monkeypatch.setattr(browser.sys, "platform", platform)
    argv = browser.chrome_argv(tmp_path / "chrome", tmp_path / "profile", 9334)
    assert "--mute-audio" in argv
    assert [arg for arg in argv if arg.startswith("--use-angle=")] == [f"--use-angle={backend}"]
    # A container's /dev/shm is too small for large pages; Chrome crashed during captures.
    assert ("--disable-dev-shm-usage" in argv) is (platform == "linux")
    # The debugging port gives full control of the browser, so it never leaves this machine.
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert f"--user-data-dir={tmp_path / 'profile'}" in argv
