from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import wx

from gui import history
from youtube_backend import feeds


@pytest.fixture
def history_requests(monkeypatch):
    workers = []
    replies = []

    def thread(target, daemon):
        return SimpleNamespace(start=lambda: workers.append(target))

    def deliver_reply():
        callback, args = replies.pop(0)
        callback(*args)

    monkeypatch.setattr(history, "Thread", thread)
    monkeypatch.setattr(wx, "CallAfter", lambda fn, *args: replies.append((fn, args)))
    monkeypatch.setattr(wx, "MessageBox", Mock())
    monkeypatch.setattr(history, "apply_theme", Mock())
    monkeypatch.setattr(history, "Favorite", Mock())
    monkeypatch.setattr(history, "Scraper", Mock())
    monkeypatch.setattr(history, "speak", Mock())
    monkeypatch.setattr(history.HistoryDialog, "toggleFavorite", Mock())
    monkeypatch.setattr(wx.Frame, "IsBeingDeleted", lambda self: False, raising=False)
    return workers, deliver_reply


def end_key():
    event = Mock()
    event.GetKeyCode.return_value = wx.WXK_END
    event.HasAnyModifiers.return_value = False
    return event


def test_end_loads_the_next_local_history_page_and_preserves_selection(
    monkeypatch, history_requests
):
    workers, deliver_reply = history_requests
    entries = [{"title": f"Video {i}", "author": "Channel"} for i in range(51)]
    get_page = Mock(side_effect=lambda limit, offset: entries[offset : offset + limit])
    check_deno = Mock(return_value=False)
    monkeypatch.setattr(feeds.WatchHistory, "get_page", get_page)
    monkeypatch.setattr(feeds, "ensure_deno_installed", check_deno)

    dialog = history.HistoryDialog(wx.Frame(None))
    workers.pop(0)()
    deliver_reply()
    dialog.historyList.Bind.assert_any_call(wx.EVT_CHAR_HOOK, dialog.onHistoryKeyDown)
    assert dialog.historyList.GetCount() == 50
    assert dialog.loadMoreButton.IsShown()
    dialog.historyList.SetSelection(0)

    end = end_key()
    dialog.onHistoryKeyDown(end)
    end.Skip.assert_called_once()
    dialog.historyList.SetSelection(49)
    dialog.onLoadMore(None)
    assert len(workers) == 1

    workers.pop(0)()
    dialog.onHistoryKeyDown(end)
    assert not workers
    assert dialog.historyList.GetCount() == 50
    deliver_reply()

    assert get_page.call_args_list == [call(51, 0), call(51, 50)]
    check_deno.assert_called_once()
    wx.MessageBox.assert_called_once()
    assert dialog.historyList.GetString(50) == "Video 50 - Channel"
    assert dialog.historyList.GetSelection() == 49
    assert dialog.historyList.HasFocus()
    dialog.historyList.SetFocus.assert_called_once()
    assert not dialog.loadMoreButton.IsShown()

    dialog.onHistoryKeyDown(end)
    assert not workers


@pytest.mark.parametrize("local_fallback", [False, True])
def test_end_loads_the_next_online_history_page(
    monkeypatch, history_requests, local_fallback
):
    workers, deliver_reply = history_requests
    next_page = {"videos": [{"title": "Older", "author": "Channel"}]}
    if local_fallback:
        next_page.update(source="local", error="Sign-in required")
    get_history = Mock(
        side_effect=[
            {
                "videos": [
                    {"title": "First", "author": "Channel"},
                    {"title": "Second", "author": "Channel"},
                ],
                "continuation": "online-token",
            },
            next_page,
        ]
    )
    monkeypatch.setattr(history.utils, "get_watch_history", get_history)
    dialog = history.HistoryDialog(wx.Frame(None))
    workers.pop(0)()
    deliver_reply()
    dialog.historyList.SetSelection(0)

    end = end_key()
    dialog.onHistoryKeyDown(end)
    end.Skip.assert_called_once()
    assert len(workers) == 1

    dialog.historyList.SetSelection(1)
    workers.pop(0)()
    deliver_reply()

    get_history.assert_called_with("online-token", parent=dialog, local=False)
    if local_fallback:
        assert dialog.historyList.Items == ["Older - Channel"]
        wx.MessageBox.assert_called_once()
    else:
        assert dialog.historyList.Items == [
            "First - Channel",
            "Second - Channel",
            "Older - Channel",
        ]
        assert dialog.historyList.GetSelection() == 1
        assert dialog.historyList.HasFocus()
