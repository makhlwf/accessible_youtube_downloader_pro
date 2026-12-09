import os
from http.cookiejar import Cookie
from unittest.mock import patch

from youtube_backend import cookies_manager, ytdlp_runtime


def test_linux_browser_discovery_respects_xdg(tmp_path, monkeypatch):
    monkeypatch.setattr(cookies_manager.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    chrome = tmp_path / "google-chrome"
    chrome.mkdir()
    directories = cookies_manager._get_browser_directories()
    assert directories["chrome"] == [str(chrome)]
    assert directories["edge"] == [str(tmp_path / "microsoft-edge")]
    assert directories["brave"] == [str(tmp_path / "BraveSoftware" / "Brave-Browser")]
    assert "User Data" not in str(directories)
    assert any(
        browser["id"] == "chrome" and browser["detected"]
        for browser in cookies_manager.get_installed_browsers()
    )


def test_linux_browser_discovery_ignores_relative_xdg(tmp_path, monkeypatch):
    monkeypatch.setattr(cookies_manager.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    monkeypatch.setattr(
        cookies_manager.os.path, "expanduser", lambda value: str(tmp_path)
    )
    directories = cookies_manager._get_browser_directories()
    assert directories["chrome"] == [str(tmp_path / ".config" / "google-chrome")]
    assert str(tmp_path / ".mozilla" / "firefox") in directories["firefox"]


def test_windows_browser_directories_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(cookies_manager.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    directories = cookies_manager._get_browser_directories()
    assert directories["chrome"] == [
        str(tmp_path / "local" / "Google" / "Chrome" / "User Data")
    ]
    assert (
        str(tmp_path / "roaming" / "Mozilla" / "Firefox" / "Profiles")
        in directories["firefox"]
    )


def test_supported_browsers_map():
    assert "firefox" in cookies_manager.SUPPORTED_BROWSERS_MAP
    assert "chrome" in cookies_manager.SUPPORTED_BROWSERS_MAP
    assert "edge" in cookies_manager.SUPPORTED_BROWSERS_MAP
    assert "brave" in cookies_manager.SUPPORTED_BROWSERS_MAP


def test_cookie_to_netscape_line():
    cookie = Cookie(
        version=0,
        name="SAPISID",
        value="sample_token",
        port=None,
        port_specified=False,
        domain=".youtube.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=1893456000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )
    line = cookies_manager.cookie_to_netscape_line(cookie)
    assert (
        line.strip() == ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tSAPISID\tsample_token"
    )


def test_get_installed_browsers():
    browsers = cookies_manager.get_installed_browsers()
    assert isinstance(browsers, list)
    assert len(browsers) > 0
    for b in browsers:
        assert "id" in b
        assert "name" in b


def test_extract_and_save_browser_cookies_success(tmp_path):
    target_file = str(tmp_path / "browser_cookies.txt")
    cookie = Cookie(
        version=0,
        name="LOGIN_INFO",
        value="test_val",
        port=None,
        port_specified=False,
        domain=".youtube.com",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=1893456000,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
    )
    with patch(
        "youtube_backend.cookies_manager._extract_cookies_from_browser_raw",
        return_value=[cookie],
    ):
        res = cookies_manager.extract_and_save_browser_cookies(
            "firefox", target_path=target_file
        )
        assert res["success"] is True
        assert res["count"] == 1
        assert res["path"] == target_file
        assert os.path.exists(target_file)
        with open(target_file, "r", encoding="utf-8") as f:
            content = f.read()
            assert "LOGIN_INFO" in content
            assert "# Netscape HTTP Cookie File" in content


def test_extract_and_save_browser_cookies_no_cookies_found(tmp_path):
    target_file = str(tmp_path / "browser_cookies.txt")
    with patch(
        "youtube_backend.cookies_manager._extract_cookies_from_browser_raw",
        return_value=[],
    ):
        res = cookies_manager.extract_and_save_browser_cookies(
            "firefox", target_path=target_file
        )
        assert res["success"] is False
        assert "no_cookies" in res["error_type"]


def test_save_raw_browser_cookies_success(tmp_path):
    target_file = str(tmp_path / "browser_cookies.txt")
    raw_cookies = [
        {
            "domain": ".youtube.com",
            "name": "SAPISID",
            "value": "secret_val",
            "path": "/",
            "secure": True,
            "expirationDate": 1893456000,
        },
        {
            "domain": "example.com",
            "name": "unrelated",
            "value": "123",
            "path": "/",
        },
    ]
    res = cookies_manager.save_raw_browser_cookies(raw_cookies, target_path=target_file)
    assert res["success"] is True
    assert res["count"] == 1
    assert res["path"] == target_file
    assert os.path.exists(target_file)
    with open(target_file, "r", encoding="utf-8") as f:
        content = f.read()
        assert "SAPISID" in content
        assert "secret_val" in content
        assert "# Netscape HTTP Cookie File" in content


def test_save_raw_browser_cookies_empty(tmp_path):
    target_file = str(tmp_path / "browser_cookies.txt")
    res = cookies_manager.save_raw_browser_cookies([], target_path=target_file)
    assert res["success"] is False
    assert res["error_type"] == "no_cookies"


def test_cookies_player_client_integration(tmp_path, monkeypatch):
    import download_handler.downloader
    import utils
    from app_state import settings_handler
    from download_handler.downloader import Downloader

    cookie_file = tmp_path / "browser_cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tLOGIN_INFO\taaa\n"
    )

    monkeypatch.setattr(
        settings_handler,
        "config_get",
        lambda k: str(cookie_file) if k == "cookiespath" else "default",
    )
    monkeypatch.setattr(
        download_handler.downloader,
        "config_get",
        lambda k: str(cookie_file) if k == "cookiespath" else "default",
    )
    monkeypatch.setattr(
        ytdlp_runtime,
        "config_get",
        lambda k: str(cookie_file) if k == "cookiespath" else "default",
    )

    # get_ydl_instance with cookies should use ['default']
    class DummyYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(ytdlp_runtime, "YoutubeDL", DummyYDL)

    ydl = utils.get_ydl_instance(cookies_path=str(cookie_file))
    assert ydl.opts["extractor_args"]["youtube"]["player_client"] == ["default"]
    assert ydl.opts["cookiefile"] == str(cookie_file)

    # Downloader with cookies should use ['default']
    downloader = Downloader(
        "https://www.youtube.com/watch?v=test", "output", "best", None, None
    )
    opts = downloader._base_options(use_cookies=True)
    assert opts["extractor_args"]["youtube"]["player_client"] == ["default"]
    assert opts["cookiefile"] == str(cookie_file)
