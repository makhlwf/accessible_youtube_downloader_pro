import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gui import channel_actions
from media_player import media_gui
from youtube_backend import playback

CHANNEL = {"url": "https://www.youtube.com/@example", "name": "Example"}
VIDEO_ID = "dQw4w9WgXcQ"


@pytest.fixture
def queued_actions(monkeypatch):
    owner = Mock(_closing=False)
    owner.IsShown.return_value = True
    owner.IsActive.return_value = True
    owner.IsBeingDeleted.return_value = False
    workers = []
    callbacks = []
    monkeypatch.setattr(
        channel_actions,
        "Thread",
        lambda target, daemon: Mock(start=lambda: workers.append(target)),
    )
    monkeypatch.setattr(
        channel_actions.wx,
        "CallAfter",
        lambda callback, *args, **kwargs: callbacks.append(
            lambda: callback(*args, **kwargs)
        ),
    )
    return channel_actions.ChannelActions(owner), workers, callbacks


def test_subscription_requires_cookies_and_ignores_repeated_activation(
    queued_actions, monkeypatch, tmp_path
):
    actions, workers, callbacks = queued_actions
    cookies = tmp_path / "cookies.txt"
    monkeypatch.setattr(channel_actions, "config_get", lambda key: str(cookies))
    monkeypatch.setattr(
        channel_actions.utils, "ensure_deno_installed", Mock(return_value=True)
    )
    subscribe = Mock(return_value={"success": True})
    monkeypatch.setattr(channel_actions, "subscribe_to_channel", subscribe)
    speak = Mock()
    monkeypatch.setattr(channel_actions, "speak", speak)

    actions.subscribe(CHANNEL)
    assert not workers
    assert "cookies" in speak.call_args.args[0]

    cookies.touch()
    actions.subscribe(CHANNEL)
    actions.subscribe(CHANNEL)
    assert len(workers) == 1
    workers[0]()
    callbacks[0]()

    subscribe.assert_called_once_with(CHANNEL["url"], str(cookies))
    speak.assert_called_with("Subscribed to Example.", interrupt=True)


def test_live_lookup_uses_latest_request_after_selection_changes(
    queued_actions, monkeypatch
):
    actions, workers, callbacks = queued_actions
    monkeypatch.setattr(channel_actions.utils, "check_yt_dlp", Mock(return_value=True))
    monkeypatch.setattr(channel_actions, "speak", Mock())
    stream = object()
    monkeypatch.setattr(
        channel_actions, "get_channel_live_stream", Mock(return_value=stream)
    )
    first_is_current = Mock(return_value=True)
    on_play = Mock()

    actions.play_live(CHANNEL, on_play=on_play, is_current=first_is_current)
    workers[0]()
    first_is_current.return_value = False
    next_channel = {"url": "https://www.youtube.com/@other", "name": "Other"}
    actions.play_live(next_channel, on_play=on_play)
    callbacks[0]()
    on_play.assert_not_called()

    workers[1]()
    callbacks[1]()
    on_play.assert_called_once_with(stream)


def test_live_playback_keeps_the_initiating_control_for_focus_return(
    queued_actions, monkeypatch
):
    actions, workers, callbacks = queued_actions
    focus = object()
    stream = object()
    monkeypatch.setattr(channel_actions, "focused_control_in", lambda owner: focus)
    monkeypatch.setattr(channel_actions.utils, "check_yt_dlp", Mock(return_value=True))
    monkeypatch.setattr(channel_actions, "speak", Mock())
    monkeypatch.setattr(
        channel_actions, "get_channel_live_stream", Mock(return_value=stream)
    )
    launch = Mock()
    monkeypatch.setattr(channel_actions, "open_live_player", launch)

    actions.play_live(CHANNEL)
    monkeypatch.setattr(channel_actions, "focused_control_in", lambda owner: object())
    workers[0]()
    callbacks[0]()

    launch.assert_called_once_with(
        actions.owner, stream, audio_mode=True, return_focus=focus
    )


def test_failed_live_player_startup_preserves_the_replaced_player(monkeypatch):
    previous = media_gui.MediaGui.__new__(media_gui.MediaGui)
    previous.player = object()
    previous.suspend_for_live_broadcast = Mock(return_value=True)
    previous.resume_after_live_broadcast = Mock()
    previous.closeAction = Mock()
    new_player = Mock(side_effect=RuntimeError("MPV rejected the live URL"))
    show_error = Mock()
    monkeypatch.setattr(media_gui, "Player", new_player)
    monkeypatch.setattr(media_gui, "config_get", lambda key: 0)
    monkeypatch.setattr(media_gui.utils, "show_error", show_error)
    monkeypatch.setattr(channel_actions, "speak", Mock())
    stream = playback.Stream(
        "Live",
        "https://example.com/live.m3u8",
        webpage_url=f"https://www.youtube.com/watch?v={VIDEO_ID}",
    )

    channel_actions.open_live_player(
        None, stream, audio_mode=True, return_focus=None, replacing=previous
    )

    previous.suspend_for_live_broadcast.assert_called_once()
    previous.resume_after_live_broadcast.assert_called_once_with(True)
    previous.closeAction.assert_not_called()
    show_error.assert_called_once()


def test_live_playback_suspends_the_player_behind_a_channel_dialog(monkeypatch):
    previous = media_gui.MediaGui.__new__(media_gui.MediaGui)
    previous.player = object()
    previous.suspend_for_live_broadcast = Mock(return_value=True)
    previous.resume_after_live_broadcast = Mock()
    parent = media_gui.wx.Dialog(previous)
    new_player = Mock()
    new_player.return_value.media.get_time.return_value = -1
    new_player.return_value.media.get_position.return_value = 0.0
    monkeypatch.setattr(media_gui, "Player", new_player)
    monkeypatch.setattr(media_gui, "config_get", lambda key: 0)
    monkeypatch.setattr(media_gui, "Thread", Mock())
    monkeypatch.setattr(channel_actions, "speak", Mock())
    stream = playback.Stream(
        "Live",
        "https://example.com/live.m3u8",
        webpage_url=f"https://www.youtube.com/watch?v={VIDEO_ID}",
    )

    channel_actions.open_live_player(parent, stream, audio_mode=True, return_focus=None)
    live_window = new_player.call_args.args[2]
    live_window.UnregisterHotKey = Mock()
    previous.suspend_for_live_broadcast.assert_called_once()
    previous.resume_after_live_broadcast.assert_not_called()
    assert not parent.IsShown()

    live_window.closeAction()

    assert parent.IsShown()
    previous.resume_after_live_broadcast.assert_called_once_with(True)


def test_pending_track_change_waits_for_live_playback_to_close():
    player = media_gui.MediaGui.__new__(media_gui.MediaGui)
    player._closing = False
    player._track_request_id = 2
    player.player = Mock()
    player.player.media.get_state.return_value = media_gui.State.Stopped
    player.can_update_player_ui = Mock(return_value=True)
    player.registerHotKey = Mock()
    player._unregister_media_hotkeys = Mock()
    player._update_discord_presence = Mock()
    player._perform_track_change = Mock()
    stream = object()
    url = f"https://www.youtube.com/watch?v={VIDEO_ID}"

    was_playing = player.suspend_for_live_broadcast()
    player._on_track_resolved(2, stream, url, "Next video", 1, None)
    player._perform_track_change.assert_not_called()

    player.resume_after_live_broadcast(was_playing)
    player._perform_track_change.assert_called_once_with(stream, url, "Next video", 1)


class UserNotLive(Exception):
    pass


class DownloadError(Exception):
    def __init__(self, cause):
        self.exc_info = (type(cause), cause, None)


@pytest.fixture
def live_extractor(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "yt_dlp.utils",
        SimpleNamespace(DownloadError=DownloadError, UserNotLive=UserNotLive),
    )
    ydl = Mock(params={})
    extractor = Mock()
    extractor.__enter__ = Mock(return_value=ydl)
    extractor.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(playback, "get_ydl_instance", Mock(return_value=extractor))
    return ydl


@pytest.mark.parametrize("status", ["is_upcoming", "was_live", "post_live", "not_live"])
def test_live_lookup_ignores_inactive_videos(live_extractor, status):
    live_extractor.extract_info.return_value = {"id": VIDEO_ID, "live_status": status}

    assert playback.get_channel_live_stream(CHANNEL["url"]) is None
    live_extractor.extract_info.assert_called_once_with(
        f"{CHANNEL['url']}/live", download=False
    )


def test_live_lookup_distinguishes_offline_from_extraction_failure(live_extractor):
    live_extractor.extract_info.side_effect = DownloadError(UserNotLive())
    assert playback.get_channel_live_stream(CHANNEL["url"]) is None

    live_extractor.extract_info.side_effect = DownloadError(OSError("network error"))
    with pytest.raises(DownloadError):
        playback.get_channel_live_stream(CHANNEL["url"])


def test_live_tab_opens_only_current_broadcast_from_its_entries(
    live_extractor, monkeypatch
):
    live_extractor.extract_info.side_effect = [
        {
            "_type": "playlist",
            "entries": [
                {"id": "abcdefghijk", "live_status": "is_upcoming"},
                {"id": VIDEO_ID, "live_status": "is_live"},
            ],
        },
        {"id": VIDEO_ID, "live_status": "is_live"},
    ]
    stream = SimpleNamespace(webpage_url="")
    build_stream = Mock(return_value=stream)
    monkeypatch.setattr(playback, "_stream_from_info", build_stream)

    assert playback.get_channel_live_stream(CHANNEL["url"], audio_mode=True) is stream
    assert stream.webpage_url == f"https://www.youtube.com/watch?v={VIDEO_ID}"
    live_extractor.extract_info.assert_called_with(stream.webpage_url, download=False)
    build_stream.assert_called_once_with(
        {"id": VIDEO_ID, "live_status": "is_live"}, audio_mode=True
    )
