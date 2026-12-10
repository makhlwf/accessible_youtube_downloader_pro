from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import wx

from gui import result_pagination
from gui.result_pagination import ResultPagination


class Results:
    def __init__(self, titles):
        self.titles = titles
        self.has_more = True
        self.load_more = Mock()

    def get_display_titles(self, start=0):
        return self.titles[start:]


@pytest.fixture
def view(monkeypatch):
    dialog = wx.Dialog(None)
    dialog.scraper = Mock()
    button = wx.Button(dialog)
    items = wx.ListBox(dialog)
    first_items = Mock()
    workers = []
    callbacks = []
    speech = Mock()

    class Worker:
        def __init__(self, target, args, daemon):
            self.target = target
            self.args = args

        def start(self):
            workers.append((self.target, self.args))

    def call_after(callback, *args):
        callbacks.append((callback, args))

    def run_worker():
        worker, args = workers.pop(0)
        worker(*args)

    def deliver():
        callback, args = callbacks.pop(0)
        callback(*args)

    monkeypatch.setattr(result_pagination, "Thread", Worker)
    monkeypatch.setattr(result_pagination.wx, "CallAfter", call_after)
    monkeypatch.setattr(result_pagination, "config_get", lambda key: True)
    monkeypatch.setattr(result_pagination, "speak", speech)
    return SimpleNamespace(
        dialog=dialog,
        button=button,
        items=items,
        paginator=ResultPagination(dialog, button, first_items),
        first_items=first_items,
        workers=workers,
        run_worker=run_worker,
        deliver=deliver,
        speech=speech,
    )


def test_down_on_already_selected_last_item_loads_once_without_moving_focus(view):
    result = Results(["first"])

    def load_last_page():
        result.titles.append("second")
        result.has_more = False

    result.load_more.side_effect = load_last_page
    view.paginator.set_result(result, view.items, "empty")
    view.items.SetFocus()
    key = Mock(KeyCode=wx.WXK_DOWN)
    key.HasAnyModifiers.return_value = False
    view.paginator.on_key(key)
    view.paginator.on_key(key)
    view.paginator.load_at_end()
    assert len(view.workers) == 1
    assert view.speech.call_count == 1
    view.run_worker()
    assert view.items.Items == ["first"]
    view.deliver()
    assert view.items.Items == ["first", "second"]
    assert view.items.Selection == 0
    assert view.items.HasFocus()
    assert not view.button.IsEnabled()
    view.dialog.scraper.add_item.assert_called_once_with(1, priority=10)


@pytest.mark.parametrize("return_before_reply", [False, True])
def test_page_belongs_to_original_tab_and_appends_only_once(view, return_before_reply):
    first = Results(["first A", "second A"])
    second = Results(["first B"])
    first.load_more.side_effect = lambda: first.titles.append("third A")
    other_box = wx.ListBox(view.dialog)
    view.paginator.set_result(first, view.items, "empty")
    view.items.SetSelection(1)
    view.paginator.load_more()
    view.paginator.set_result(second, other_box, "empty")
    view.run_worker()
    if return_before_reply:
        view.paginator.set_result(first, view.items, "empty")
    view.deliver()

    assert other_box.Items == ["first B"]
    second.load_more.assert_not_called()
    if not return_before_reply:
        assert view.speech.call_count == 1
        view.paginator.set_result(first, view.items, "empty")
    assert view.items.Items == ["first A", "second A", "third A"]
    assert view.items.Selection == 1


def test_empty_page_failure_and_retry_keep_manual_button_reachable(view):
    result = Results([])

    def load_last_page():
        result.titles.append("first")
        result.has_more = False

    result.load_more.side_effect = [None, RuntimeError("offline")]
    view.paginator.set_result(result, view.items, "empty")
    view.button.SetFocus()
    for _attempt in range(2):
        view.paginator.load_more()
        view.run_worker()
        view.deliver()
        assert view.button.IsEnabled()
        assert view.items.Items == ["empty"]

    result.load_more.side_effect = load_last_page
    view.paginator.load_more()
    view.run_worker()
    view.deliver()
    assert view.items.Items == ["first"]
    assert view.items.Selection == 0
    assert view.button.HasFocus()
    assert view.button.IsEnabled()
    view.first_items.assert_called_once()

    view.items.SetFocus()
    view.paginator._on_button_blur(Mock())
    view.deliver()
    assert not view.button.IsEnabled()


def test_closing_discards_queued_page_without_speaking_or_updating(view):
    result = Results(["first"])
    result.load_more.side_effect = lambda: result.titles.append("second")
    view.paginator.set_result(result, view.items, "empty")
    view.paginator.load_more()
    view.run_worker()
    view.paginator.close()
    view.deliver()
    assert view.items.Items == ["first"]
    assert view.speech.call_count == 1


def test_autoload_setting_does_not_disable_manual_loading(view, monkeypatch):
    monkeypatch.setattr(result_pagination, "config_get", lambda key: False)
    view.paginator.set_result(Results(["first"]), view.items, "empty")
    view.paginator.load_at_end()
    assert not view.workers
    assert view.button.IsEnabled()
    view.paginator.load_more()
    assert len(view.workers) == 1


def test_end_loads_more_from_any_row_when_autoload_is_off(view, monkeypatch):
    monkeypatch.setattr(result_pagination, "config_get", lambda key: False)
    view.paginator.set_result(Results(["first", "second"]), view.items, "empty")
    view.items.SetFocus()
    key = Mock(KeyCode=wx.WXK_END)
    key.HasAnyModifiers.return_value = False

    view.paginator.on_key(key)

    assert len(view.workers) == 1
    assert view.items.Selection == 0
