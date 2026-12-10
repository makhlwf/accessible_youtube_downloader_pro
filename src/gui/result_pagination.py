import inspect
import logging
from threading import Thread

import wx

from app_runtime.async_utils import run_in_async_loop
from app_state.settings_handler import config_get
from language_handler import _
from speech_client import speak

logger = logging.getLogger(__name__)


class ResultPagination:
    def __init__(self, dialog, button, on_first_items):
        self._dialog = dialog
        self._button = button
        self._on_first_items = on_first_items
        self._box = None
        self._result = None
        self._views = {}
        self._pending = set()
        self._closed = False
        button.Disable()
        button.Bind(wx.EVT_BUTTON, lambda event: self.load_more())
        button.Bind(wx.EVT_KILL_FOCUS, self._on_button_blur)
        dialog.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

    def set_result(self, result, box, empty_text):
        self._result = result
        self._box = box
        shown_result, _count = self._views.get(box, (None, 0))
        if result is not None and result is shown_result:
            if result not in self._pending:
                self._append_titles()
        else:
            titles = result.get_display_titles() if result is not None else []
            box.Set(titles or [empty_text])
            self._views[box] = (result, len(titles))
            if titles:
                box.SetSelection(0)
        self._update_button()

    def load_at_end(self):
        if self._result is None or not self._result.has_more:
            return
        _result, shown_count = self._views[self._box]
        if (
            shown_count
            and self._box.Selection == shown_count - 1
            and config_get("autoload")
        ):
            self.load_more()

    def on_key(self, event):
        if (
            event.KeyCode in (wx.WXK_DOWN, wx.WXK_END)
            and not event.HasAnyModifiers()
            and self._box is not None
            and self._box.HasFocus()
        ):
            if (
                event.KeyCode == wx.WXK_END
                and self._result is not None
                and self._result.has_more
            ):
                self.load_more()
            else:
                self.load_at_end()

    def load_more(self):
        result = self._result
        if self._closed or result is None or result in self._pending:
            return
        if not result.has_more:
            self._announce(_("لا توجد عناصر إضافية"))
            return
        self._pending.add(result)
        self._announce(_("جاري تحميل المزيد من النتائج"))
        Thread(target=self._load_page, args=(result,), daemon=True).start()

    def _load_page(self, result):
        try:
            loaded = result.load_more()
            if inspect.isawaitable(loaded):
                run_in_async_loop(loaded)
        except Exception:
            logger.exception("Unable to load another results page")
            wx.CallAfter(self._finish_page, result, False)
        else:
            wx.CallAfter(self._finish_page, result, True)

    def _finish_page(self, result, success):
        self._pending.discard(result)
        if self._closed or not self._dialog or result is not self._result:
            return

        if not success:
            self._announce(_("Could not load more items. Use Load more to retry."))
            return

        added = self._append_titles()
        if added:
            status = (
                _("More items loaded: {count}.")
                if result.has_more
                else _("Last page loaded. Items added: {count}.")
            ).format(count=added)
            self._announce(status)
        elif result.has_more:
            self._announce(_("No items on this page. Load more to continue."))
        else:
            self._announce(_("لا توجد عناصر إضافية"))
        self._update_button()

    def _append_titles(self):
        result, old_count = self._views[self._box]
        titles = result.get_display_titles(start=old_count)
        if not titles:
            return 0
        if not old_count:
            self._box.Clear()
        self._box.Append(titles)
        shown_count = old_count + len(titles)
        self._views[self._box] = (result, shown_count)
        for index in range(old_count, shown_count):
            self._dialog.scraper.add_item(index, priority=10)
        if not old_count:
            self._box.SetSelection(0)
            self._on_first_items()
        return len(titles)

    def _announce(self, message):
        if self._dialog.IsShown():
            speak(message, interrupt=True)

    def _update_button(self):
        if self._closed or not self._dialog:
            return
        has_more = bool(self._result and self._result.has_more)
        if has_more or not self._button.HasFocus():
            self._button.Enable(has_more)

    def _on_button_blur(self, event):
        wx.CallAfter(self._update_button)
        event.Skip()

    def close(self):
        self._closed = True

    def _on_destroy(self, event):
        if event.GetEventObject() is self._dialog:
            self.close()
        event.Skip()
