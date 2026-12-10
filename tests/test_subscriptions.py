from unittest.mock import MagicMock, call, patch

import pytest
import wx

import utils
from accessible_youtube_downloader_pro import HomeScreen
from gui.subscriptions_dialog import SubscriptionsDialog


def test_get_subscribed_channels_success(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("cookie_data")
    mock_response = {
        "channels": [
            {
                "id": "UCchannel1",
                "name": "Channel One",
                "subscribers": "1.2M subscribers",
                "url": "https://www.youtube.com/channel/UCchannel1",
            },
            {
                "id": "UCchannel2",
                "name": "Channel Two",
                "subscribers": "34K subscribers",
                "url": "https://www.youtube.com/channel/UCchannel2",
            },
        ],
        "continuation": "next",
    }
    with (
        patch("youtube_backend.feeds.ensure_deno_installed", return_value=True),
        patch("youtube_backend.feeds.ensure_cookies_configured", return_value=True),
        patch("youtube_backend.feeds.config_get", return_value=str(cookie_file)),
        patch(
            "youtube_backend.feeds.deno_service.send_command",
            return_value=mock_response,
        ),
    ):
        result = utils.get_subscribed_channels()
        assert "error" not in result
        assert result["continuation"] == "next"
        assert len(result["channels"]) == 2
        assert result["channels"][0]["name"] == "Channel One"
        assert result["channels"][0]["subscribers"] == "1.2M subscribers"
        assert (
            result["channels"][1]["url"] == "https://www.youtube.com/channel/UCchannel2"
        )


def test_get_subscribed_channels_uses_the_supplied_next_page():
    response = {"channels": [], "continuation": "following"}
    with (
        patch("youtube_backend.feeds.ensure_deno_installed") as check_runtime,
        patch("youtube_backend.feeds.ensure_cookies_configured") as check_cookies,
        patch("youtube_backend.feeds.get_windows_region", return_value="EG"),
        patch(
            "youtube_backend.feeds.deno_service.send_command", return_value=response
        ) as send,
    ):
        result = utils.get_subscribed_channels(
            continuation="next", cookies_path="cookies.txt"
        )

    check_runtime.assert_not_called()
    check_cookies.assert_not_called()
    send.assert_called_once_with(
        "get_subscribed_channels",
        {"cookiesPath": "cookies.txt", "location": "EG", "continuationToken": "next"},
    )
    assert result == response


def test_get_subscribed_channels_service_error(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("cookie_data")
    with (
        patch("youtube_backend.feeds.ensure_deno_installed", return_value=True),
        patch("youtube_backend.feeds.ensure_cookies_configured", return_value=True),
        patch("youtube_backend.feeds.config_get", return_value=str(cookie_file)),
        patch(
            "youtube_backend.feeds.deno_service.send_command",
            return_value={"error": "Not logged in with provided cookies"},
        ),
    ):
        result = utils.get_subscribed_channels()
        assert result["channels"] == []
        assert result["error"] == "Not logged in with provided cookies"


def test_get_subscribed_channels_no_cookies():
    with patch("youtube_backend.feeds.ensure_cookies_configured", return_value=False):
        result = utils.get_subscribed_channels()
        assert result["channels"] == []
        assert "error" not in result


def test_home_screen_subscriptions_button_visibility(tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text("data")

    with (
        patch(
            "gui.home_screen.utils.has_cookies_file",
            return_value=True,
        ),
        patch("gui.home_screen.browser_extension_manager.sync_browser_extension_files"),
    ):
        home = HomeScreen(start_hidden=True)
        assert home.subscriptionsBtn.IsShown() is True
        home.subscriptionsItem.Enable.assert_called_with(True)

        with patch(
            "gui.home_screen.utils.has_cookies_file",
            return_value=False,
        ):
            home.update_shorts_button_visibility()
            assert home.subscriptionsBtn.IsShown() is False
            home.subscriptionsItem.Enable.assert_called_with(False)


def test_subscriptions_dialog_update_channels_success():
    parent_mock = MagicMock()
    with patch("gui.subscriptions_dialog.SubscriptionsDialog.load_channels"):
        dlg = SubscriptionsDialog(parent_mock)
        data = {
            "channels": [
                {
                    "name": "Tech Channel",
                    "subscribers": "100K subscribers",
                    "url": "https://www.youtube.com/@tech",
                }
            ]
        }
        with patch("gui.subscriptions_dialog.speak") as mock_speak:
            dlg._update_channels(data)
            assert len(dlg.channels) == 1
            assert dlg.channelsList.Items == ["Tech Channel, 100K subscribers"]
            assert dlg.channelsList.GetSelection() == 0
            mock_speak.assert_called()


def test_subscriptions_dialog_update_channels_error():
    parent_mock = MagicMock()
    with patch("gui.subscriptions_dialog.SubscriptionsDialog.load_channels"):
        dlg = SubscriptionsDialog(parent_mock)
        with (
            patch("gui.subscriptions_dialog.wx.MessageBox") as mock_box,
            patch("gui.subscriptions_dialog.speak") as mock_speak,
        ):
            dlg._update_channels({"error": "Failed to fetch"})
            mock_box.assert_called_once()
            mock_speak.assert_called_with("Failed to fetch", interrupt=True)


def test_subscriptions_dialog_open_channel():
    parent_mock = MagicMock()
    with patch("gui.subscriptions_dialog.SubscriptionsDialog.load_channels"):
        dlg = SubscriptionsDialog(parent_mock)
        dlg.channels = [{"name": "Tech", "url": "https://www.youtube.com/@tech"}]
        dlg.channelsList.GetSelection = MagicMock(return_value=0)
        with patch("gui.subscriptions_dialog.ChannelDialog") as mock_cd:
            dlg.open_channel()
            mock_cd.assert_called_once_with(
                dlg, "https://www.youtube.com/@tech", "Tech"
            )


@pytest.mark.parametrize("use_end", [False, True])
def test_subscribed_channels_pages_keep_selection_and_allow_retry(use_end):
    def channel(name):
        return {"id": name, "name": name, "url": f"https://www.youtube.com/@{name}"}

    first, second, third = [channel(name) for name in ("First", "Second", "Third")]
    with (
        patch("gui.subscriptions_dialog.Thread") as thread,
        patch("gui.subscriptions_dialog.speak"),
        patch(
            "gui.subscriptions_dialog.utils.ensure_deno_installed", return_value=True
        ),
        patch(
            "gui.subscriptions_dialog.utils.ensure_cookies_configured",
            return_value=True,
        ),
        patch("gui.subscriptions_dialog.config_get", return_value="cookies.txt"),
        patch("gui.subscriptions_dialog.utils.get_subscribed_channels") as fetch,
    ):
        fetch.side_effect = [
            {"channels": [first, second], "continuation": "page-two"},
            {"error": "Temporary failure"},
            {"channels": [second], "continuation": "page-three"},
            {"channels": [third], "continuation": None},
        ]
        dlg = SubscriptionsDialog(wx.Frame(None))
        thread.call_args.kwargs["target"]()
        assert dlg.loadMoreButton.IsShown()

        end = MagicMock(KeyCode=wx.WXK_END)
        end.HasAnyModifiers.return_value = False
        selection = MagicMock()
        if use_end:
            dlg.onHook(end)
            end.Skip.assert_called_once()
        dlg.channelsList.SetSelection(1)
        dlg.onListBox(selection)
        assert thread.call_count == 2
        thread.call_args.kwargs["target"]()
        assert dlg.channelsList.Items == ["First", "Second"]
        assert dlg.continuation == "page-two"
        assert dlg.loadMoreButton.IsShown()

        dlg.onHook(end)
        thread.call_args.kwargs["target"]()
        assert dlg.channelsList.Items == ["First", "Second"]
        assert dlg.continuation == "page-three"

        dlg.onHook(end)
        thread.call_args.kwargs["target"]()
        assert dlg.channelsList.Items == ["First", "Second", "Third"]
        assert dlg.channelsList.GetSelection() == 1
        assert dlg.channelsList.HasFocus()
        assert not dlg.loadMoreButton.IsShown()

        dlg.onHook(end)
        assert thread.call_count == 4
        assert fetch.call_args_list == [
            call(continuation=None, cookies_path="cookies.txt"),
            call(continuation="page-two", cookies_path="cookies.txt"),
            call(continuation="page-two", cookies_path="cookies.txt"),
            call(continuation="page-three", cookies_path="cookies.txt"),
        ]
