import ctypes
import os
import platform
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import paths
import utils
from app_runtime import dependencies as dependency_updates
from app_runtime import desktop as desktop_actions
from app_runtime import updates as app_updates
from utils import (
    extract_launch_youtube_url,
    extract_supported_youtube_url,
    format_duration,
    is_supported_youtube_url,
    sanitize_filename,
    time_formatting,
    time_to_seconds,
    youtube_regexp,
)
from youtube_backend import feeds as youtube_feeds
from youtube_backend import playback as youtube_playback
from youtube_backend import region as youtube_region
from youtube_backend import ytdlp_runtime


def test_py_yt_subprocess_hides_console_and_preserves_options(monkeypatch):
    check_output = Mock(return_value=b"output")
    original = SimpleNamespace(
        check_output=check_output,
        PIPE=subprocess.PIPE,
        CalledProcessError=subprocess.CalledProcessError,
    )
    module = SimpleNamespace(subprocess=original)
    importer = Mock(return_value=module)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(desktop_actions.importlib, "import_module", importer)
    global_check_output = subprocess.check_output

    utils.configure_py_yt_subprocess()
    wrapper = module.subprocess
    utils.configure_py_yt_subprocess()

    assert module.subprocess is wrapper
    assert subprocess.check_output is global_check_output
    assert wrapper.PIPE is original.PIPE
    assert wrapper.CalledProcessError is original.CalledProcessError
    command = ("node.exe", "script.js", "argument")
    assert wrapper.check_output(command, stderr=wrapper.PIPE) == b"output"
    check_output.assert_called_with(
        command, stderr=subprocess.PIPE, creationflags=0x08000000
    )
    wrapper.check_output(command, creationflags=0x200, timeout=3)
    check_output.assert_called_with(command, creationflags=0x08000200, timeout=3)
    importer.assert_called_with("py_yt.botGuard.bot_guard")


def test_py_yt_subprocess_preserves_errors(monkeypatch):
    error = subprocess.CalledProcessError(1, ["node.exe"], stderr=b"failure")
    original = SimpleNamespace(check_output=Mock(side_effect=error))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    with pytest.raises(subprocess.CalledProcessError) as exc:
        desktop_actions._WindowlessSubprocess(original).check_output(["node.exe"])

    assert exc.value is error


def test_py_yt_subprocess_unchanged_outside_windows(monkeypatch):
    importer = Mock()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(desktop_actions.importlib, "import_module", importer)

    utils.configure_py_yt_subprocess()

    importer.assert_not_called()


@pytest.mark.parametrize(
    ("system", "machine", "asset"),
    [
        ("linux", "x86_64", "deno-x86_64-unknown-linux-gnu.zip"),
        ("linux", "aarch64", "deno-aarch64-unknown-linux-gnu.zip"),
        ("win32", "AMD64", "deno-x86_64-pc-windows-msvc.zip"),
        ("win32", "ARM64", "deno-aarch64-pc-windows-msvc.zip"),
    ],
)
def test_deno_release_platform(monkeypatch, system, machine, asset):
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    assert dependency_updates._deno_release_asset() == asset


def test_deno_release_rejects_unsupported_arch(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(platform, "machine", lambda: "riscv64")
    with pytest.raises(RuntimeError, match="Unsupported Deno platform"):
        dependency_updates._deno_release_asset()


@pytest.mark.parametrize("system", ["linux", "win32"])
def test_deno_version_uses_resolved_runtime_and_platform_flags(monkeypatch, system):
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(paths, "get_deno_path", lambda: "/runtime/deno", raising=False)
    monkeypatch.setattr(os.path, "exists", lambda path: True)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    run = Mock(return_value=SimpleNamespace(returncode=0, stdout="deno 2.9.0\n"))
    monkeypatch.setattr(subprocess, "run", run)
    assert utils.get_deno_version() == "v2.9.0"
    assert run.call_args.args[0] == ["/runtime/deno", "--version"]
    assert run.call_args.kwargs["creationflags"] == (
        0 if system == "linux" else 0x08000000
    )
    dependency_updates._run_deno_cache("config.json", "deno.lock")
    assert run.call_args.args[0][0] == "/runtime/deno"
    assert run.call_args.kwargs["creationflags"] == (
        0 if system == "linux" else 0x08000000
    )


@pytest.mark.parametrize("frozen", [False, True])
def test_linux_autostart_enable_disable(tmp_path, monkeypatch, frozen):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/Hex Player/python")
    monkeypatch.setattr(paths, "get_app_path", lambda: "/opt/Hex Player")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    entry = tmp_path / "autostart" / "hexplayer.desktop"
    utils.set_startup(True)
    content = entry.read_text(encoding="utf-8")
    assert "Type=Application\n" in content
    assert 'Exec="/opt/Hex Player/python"' in content
    assert '"--background"' in content
    assert ("accessible_youtube_downloader_pro.py" in content) is not frozen
    utils.set_startup(False)
    utils.set_startup(False)
    assert not entry.exists()


def test_desktop_exec_escapes_special_characters():
    assert (
        desktop_actions._desktop_exec_argument('/opt/a $b%"c')
        == '"/opt/a \\\\$b%%\\\\"c"'
    )


def test_time_formatting():
    assert time_formatting(0) == "0 ثانية"
    assert time_formatting(1) == "ثانية واحدة"
    assert time_formatting(2) == "ثانيتين"
    assert "3 ثواني" in time_formatting(3)
    assert "11 ثانية" in time_formatting(11)
    assert "دقيقة واحدة" in time_formatting(60)
    assert "ساعة واحدة" in time_formatting(3600)
    assert "ساعتان" in time_formatting(7200)
    assert time_formatting(None) == ""


def test_time_to_seconds():
    assert time_to_seconds("01:00") == 60
    assert time_to_seconds("1:00:00") == 3600
    assert time_to_seconds("30") == 30
    assert time_to_seconds("invalid") is None
    assert time_to_seconds(None) is None


def test_sanitize_filename():
    assert sanitize_filename("hello/world") == "hello_world"
    assert sanitize_filename("file?name*") == "file_name_"
    assert sanitize_filename("") == "unnamed"
    assert sanitize_filename(None) == "unnamed"


def test_youtube_regexp():
    assert youtube_regexp("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is not None
    assert youtube_regexp("https://youtu.be/dQw4w9WgXcQ") is not None
    assert (
        youtube_regexp("https://www.youtube.com/watch?feature=shared&v=dQw4w9WgXcQ")
        is not None
    )
    assert (
        youtube_regexp("https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=shared")
        is not None
    )
    assert youtube_regexp("https://www.youtube.com/embed/dQw4w9WgXcQ") is not None
    assert youtube_regexp("https://www.youtube.com/v/dQw4w9WgXcQ") is not None
    assert youtube_regexp("https://www.youtube.com/shorts/dQw4w9WgXcQ") is not None
    assert (
        youtube_regexp("https://youtube.com/shorts/dQw4w9WgXcQ?feature=share")
        is not None
    )
    assert (
        youtube_regexp("https://m.youtube.com/shorts/dQw4w9WgXcQ?si=test") is not None
    )
    assert youtube_regexp("not a youtube link") is None


def test_is_supported_youtube_url():
    assert is_supported_youtube_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert is_supported_youtube_url("https://youtu.be/dQw4w9WgXcQ")
    assert is_supported_youtube_url("https://music.youtube.com/watch?v=dQw4w9WgXcQ")
    assert is_supported_youtube_url("https://www.youtube.com/playlist?list=PL123")
    assert is_supported_youtube_url("https://www.youtube.com/channel/UC12345678901")
    assert is_supported_youtube_url("https://www.youtube.com/@HexPlayer")
    assert not is_supported_youtube_url("https://www.youtube.com/")
    assert not is_supported_youtube_url("https://example.com/watch?v=dQw4w9WgXcQ")


def test_extract_supported_youtube_url():
    text = "open https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=shared now"
    assert (
        extract_supported_youtube_url(text)
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=shared"
    )
    assert extract_supported_youtube_url("youtube.com/playlist?list=PL123") == (
        "https://youtube.com/playlist?list=PL123"
    )
    assert extract_supported_youtube_url("no link here") == ""


def test_extract_launch_youtube_url():
    assert (
        extract_launch_youtube_url(
            "hexplayer://open?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DdQw4w9WgXcQ"
        )
        == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert (
        extract_launch_youtube_url(
            "hexplayer://open/https%3A%2F%2Fyoutu.be%2FdQw4w9WgXcQ"
        )
        == "https://youtu.be/dQw4w9WgXcQ"
    )
    assert (
        extract_launch_youtube_url("hexplayer://open?url=https%3A%2F%2Fexample.com")
        == ""
    )


def test_format_duration():
    assert "المدة:" in format_duration(60)
    assert format_duration(None) == "مباشر"
    assert "المدة:" in format_duration("01:00")


def test_get_watch_history_returns_local_history_without_cookies(monkeypatch):
    deno_calls = []
    cookie_calls = []
    monkeypatch.setattr(
        youtube_feeds,
        "ensure_deno_installed",
        lambda **kw: deno_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        youtube_feeds,
        "ensure_cookies_configured",
        lambda **kw: cookie_calls.append(kw) or False,
    )
    monkeypatch.setattr(
        youtube_feeds,
        "_local_watch_history_response",
        lambda continuation=None, error=None: {
            "videos": [{"title": "Local Video"}],
            "continuation": None,
            "source": "local",
            "error": error,
        },
    )

    result = utils.get_watch_history()

    assert len(deno_calls) == 1
    assert len(cookie_calls) == 1
    assert result["videos"][0]["title"] == "Local Video"
    assert result["source"] == "local"
    assert "error" in result
    assert "عذراً، يتطلب عرض سجل يوتيوب أونلاين" in result["error"]


def test_get_watch_history_falls_back_to_local_on_cookie_error(monkeypatch):
    deno_calls = []
    cookie_calls = []
    local_pages = []
    monkeypatch.setattr(
        youtube_feeds,
        "ensure_deno_installed",
        lambda **kw: deno_calls.append(kw) or True,
    )
    monkeypatch.setattr(
        youtube_feeds,
        "ensure_cookies_configured",
        lambda **kw: cookie_calls.append(kw) or True,
    )
    monkeypatch.setattr(youtube_feeds, "config_get", lambda key: "cookies.txt")
    monkeypatch.setattr(youtube_feeds.os.path, "exists", lambda path: True)
    monkeypatch.setattr(youtube_feeds, "_", lambda message: message)
    monkeypatch.setattr(
        youtube_feeds.deno_service,
        "send_command",
        lambda command, params: {"error": "Not logged in with provided cookies"},
    )

    def get_local_page(limit, offset):
        local_pages.append((limit, offset))
        return [{"title": "Fallback Video"}]

    monkeypatch.setattr(youtube_feeds.WatchHistory, "get_page", get_local_page)

    result = utils.get_watch_history(continuation="50")

    assert len(deno_calls) == 1
    assert len(cookie_calls) == 1
    assert local_pages == [(51, 0)]
    assert result["videos"][0]["title"] == "Fallback Video"
    assert result["source"] == "local"
    assert "YouTube could not sign in with the selected cookie file." in result["error"]


def test_update_watch_history_stores_local_history_without_cookies(monkeypatch):
    calls = []

    class FakeWatchHistory:
        @classmethod
        def add_or_update(cls, data):
            calls.append(data)

    monkeypatch.setattr(youtube_feeds, "WatchHistory", FakeWatchHistory)
    monkeypatch.setattr(youtube_feeds, "config_get", lambda key: "")
    monkeypatch.setattr(
        youtube_feeds.deno_service,
        "send_command",
        lambda command, params: (_ for _ in ()).throw(
            AssertionError("Deno should not be called without cookies")
        ),
    )

    utils.update_watch_history(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        watched_seconds=12.5,
        title="Played Video",
        channel_name="Channel",
    )

    assert calls == [
        {
            "title": "Played Video",
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "channel_name": "Channel",
            "channel_url": "",
            "is_live": False,
            "watched_seconds": 12.5,
        }
    ]


def test_get_windows_region():
    region = utils.get_windows_region()
    assert isinstance(region, str)
    assert len(region) == 2
    assert region.isupper()
    assert region.isalpha()


def test_get_windows_region_mocked(monkeypatch, tmp_path):
    host_name = os.name
    local_os = SimpleNamespace(**vars(os))
    local_os.name = "nt"
    get_geo_name = Mock(side_effect=lambda buf, size: setattr(buf, "value", "DE") or 2)
    monkeypatch.setattr(youtube_region, "os", local_os)
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(kernel32=SimpleNamespace(GetUserDefaultGeoName=get_geo_name)),
        raising=False,
    )

    assert os.name == host_name
    assert Path(str(tmp_path)) == tmp_path
    assert utils.get_windows_region() == "DE"
    get_geo_name.assert_called_once()
    assert get_geo_name.call_args.args[1] == 10


def test_update_watch_history_uses_deno_service_when_cookies_present(
    monkeypatch, tmp_path
):
    calls = []
    deno_calls = []

    class FakeWatchHistory:
        @classmethod
        def add_or_update(cls, data):
            calls.append(data)

    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n")

    monkeypatch.setattr(youtube_feeds, "WatchHistory", FakeWatchHistory)
    monkeypatch.setattr(youtube_feeds, "config_get", lambda key: str(cookie_file))
    monkeypatch.setattr(
        youtube_feeds.deno_service,
        "send_command",
        lambda command, params: (
            deno_calls.append((command, params)) or {"success": True}
        ),
    )

    utils.update_watch_history(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        watched_seconds=42.0,
        title="Sample Video",
        channel_name="Sample Author",
    )

    assert len(calls) == 1
    assert len(deno_calls) == 1
    assert deno_calls[0][0] == "update_watch_history"
    assert deno_calls[0][1]["videoId"] == "dQw4w9WgXcQ"
    assert deno_calls[0][1]["watchedSeconds"] == "42.0"


def test_info_cache_bounded_lru_and_expiration():
    cache = utils.InfoCache(default_ttl=10, maxsize=3)
    cache.set("k1", "v1")
    cache.set("k2", "v2")
    cache.set("k3", "v3")

    assert cache.get("k1") == "v1"
    assert cache.get("k2") == "v2"
    assert cache.get("k3") == "v3"

    # Adding a 4th key should evict the oldest accessed key (k1 was accessed before k2 and k3, so k1's access moved it to end)
    # Access k1 and k2 to make k3 the oldest
    cache.get("k1")
    cache.get("k2")
    cache.set("k4", "v4")

    assert cache.get("k3") is None
    assert cache.get("k1") == "v1"
    assert cache.get("k2") == "v2"
    assert cache.get("k4") == "v4"
    assert len(cache.cache) <= 3

    # Clear method
    cache.clear()
    assert len(cache.cache) == 0
    assert cache.get("k1") is None


def test_detect_linux_distro_family_fedora_override(monkeypatch):
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "fedora")
    assert app_updates._detect_linux_distro_family() == "fedora"
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "RHEL")
    assert app_updates._detect_linux_distro_family() == "fedora"
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "rpm")
    assert app_updates._detect_linux_distro_family() == "fedora"


def test_detect_linux_distro_family_debian_override(monkeypatch):
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "debian")
    assert app_updates._detect_linux_distro_family() == "debian"
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "Ubuntu")
    assert app_updates._detect_linux_distro_family() == "debian"
    monkeypatch.setenv("HEXPLAYER_DISTRO_OVERRIDE", "deb")
    assert app_updates._detect_linux_distro_family() == "debian"


def test_detect_linux_distro_family_os_release_file(monkeypatch, tmp_path):
    monkeypatch.delenv("HEXPLAYER_DISTRO_OVERRIDE", raising=False)
    fedora_os_release = tmp_path / "os-release-fedora"
    fedora_os_release.write_text(
        'NAME="Fedora Linux"\nID=fedora\nVERSION_ID=43\n', encoding="utf-8"
    )
    monkeypatch.setenv("OS_RELEASE_FILE", str(fedora_os_release))
    assert app_updates._detect_linux_distro_family() == "fedora"

    ubuntu_os_release = tmp_path / "os-release-ubuntu"
    ubuntu_os_release.write_text(
        'NAME="Ubuntu"\nID=ubuntu\nID_LIKE="debian"\n', encoding="utf-8"
    )
    monkeypatch.setenv("OS_RELEASE_FILE", str(ubuntu_os_release))
    assert app_updates._detect_linux_distro_family() == "debian"

    centos_os_release = tmp_path / "os-release-centos"
    centos_os_release.write_text(
        'NAME="CentOS Stream"\nID="centos"\nID_LIKE="rhel fedora"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OS_RELEASE_FILE", str(centos_os_release))
    assert app_updates._detect_linux_distro_family() == "fedora"

    arch_os_release = tmp_path / "os-release-arch"
    arch_os_release.write_text('NAME="Arch Linux"\nID=arch\n', encoding="utf-8")
    monkeypatch.setenv("OS_RELEASE_FILE", str(arch_os_release))
    assert app_updates._detect_linux_distro_family() == "unknown"


def test_detect_linux_distro_family_freedesktop(monkeypatch):
    monkeypatch.delenv("HEXPLAYER_DISTRO_OVERRIDE", raising=False)
    monkeypatch.delenv("OS_RELEASE_FILE", raising=False)
    monkeypatch.setattr(
        app_updates.platform,
        "freedesktop_os_release",
        lambda: {"ID": "fedora", "ID_LIKE": "rhel"},
        raising=False,
    )
    assert app_updates._detect_linux_distro_family() == "fedora"

    monkeypatch.setattr(
        app_updates.platform,
        "freedesktop_os_release",
        lambda: {"ID": "debian"},
        raising=False,
    )
    assert app_updates._detect_linux_distro_family() == "debian"


def test_linux_release_asset_url_rpm():
    rpm_url = "https://github.com/makhlwf/accessible_youtube_downloader_pro/releases/download/v4.8.0/HexPlayer-4.8.0-1.x86_64.rpm"
    assert app_updates._linux_release_asset_url(rpm_url, "x86_64") == rpm_url
    assert (
        app_updates._linux_release_asset_url(rpm_url, "x86_64", distro="fedora")
        == rpm_url
    )
    assert (
        app_updates._linux_release_asset_url(rpm_url, "x86_64", distro="debian") == ""
    )
    assert app_updates._linux_release_asset_url(rpm_url, "aarch64") == ""

    rpm_linux_arch = "https://github.com/makhlwf/accessible_youtube_downloader_pro/releases/download/v4.8.0/HexPlayer-4.8.0-linux-x86_64.rpm"
    assert (
        app_updates._linux_release_asset_url(rpm_linux_arch, "x86_64") == rpm_linux_arch
    )


def test_concurrent_media_metadata_uses_one_extractor(monkeypatch):
    extraction_started = Event()
    follower_registered = Event()
    release = Event()
    info = {"title": "Example"}
    url = "https://www.youtube.com/watch?v=metadata123"
    begin = youtube_playback._begin_stream_extraction

    def begin_and_signal(key):
        event, owner = begin(key)
        if not owner:
            follower_registered.set()
        return event, owner

    def extract(url, download):
        extraction_started.set()
        assert release.wait(5)
        return info

    class Extractor:
        def __enter__(self):
            return SimpleNamespace(extract_info=extract)

        def __exit__(self, *args):
            pass

    get_extractor = Mock(side_effect=lambda *args: Extractor())
    monkeypatch.setattr(ytdlp_runtime, "YoutubeDL", object())
    monkeypatch.setattr(youtube_playback, "get_ydl_instance", get_extractor)
    monkeypatch.setattr(
        youtube_playback, "get_configured_player_clients", lambda **kwargs: ["default"]
    )
    monkeypatch.setattr(youtube_playback, "_begin_stream_extraction", begin_and_signal)
    monkeypatch.setattr(
        youtube_playback, "_info_cache", utils.InfoCache(maxsize=8, default_ttl=3600)
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(utils.get_media_info, url)
        try:
            assert extraction_started.wait(5)
            second = pool.submit(utils.get_media_info, url)
            assert follower_registered.wait(5)
        finally:
            release.set()
        assert first.result(timeout=5) is info
        assert second.result(timeout=5) is info
    get_extractor.assert_called_once()
