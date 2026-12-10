from threading import Thread

import wx

import utils
from app_state.settings_handler import config_get
from gui.channel_dialog import ChannelDialog
from gui.theme_handler import apply_theme
from language_handler import _
from speech_client import speak


class SubscriptionsDialog(wx.Frame):
    """Lists the channels the logged-in user is subscribed to.

    Each entry shows the channel name and its subscriber count; activating an
    entry opens that channel in the in-app channel browser (ChannelDialog).
    Requires a valid cookies file — the home screen only offers this window
    when cookies are configured.
    """

    def __init__(self, parent):
        wx.Frame.__init__(self, parent=parent, title=_("القنوات المشترك بها"))
        self.Centre()
        self.SetSize(wx.DisplaySize())
        self.Maximize(True)
        self.panel = wx.Panel(self, style=wx.TAB_TRAVERSAL)

        lbl = wx.StaticText(self.panel, -1, _("القنوات التي تشترك بها في يوتيوب:"))
        self.channelsList = wx.ListBox(self.panel, -1, name=_("القنوات المشترك بها"))
        self.loadMoreButton = wx.Button(self.panel, -1, _("تحميل المزيد"))
        self.loadMoreButton.Hide()

        self.openButton = wx.Button(
            self.panel, -1, _("فتح القناة\tenter"), name="controls"
        )
        self.openButton.Disable()
        backButton = wx.Button(self.panel, -1, _("العودة إلى النافذة الرئيسية"))

        sizer1 = wx.BoxSizer(wx.HORIZONTAL)
        sizer1.Add(backButton, 1, wx.ALL)

        sizer2 = wx.BoxSizer(wx.HORIZONTAL)
        for control in self.panel.GetChildren():
            if control.Name == "controls":
                sizer2.Add(control, 1)

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer.Add(sizer1, 0, wx.EXPAND)
        sizer.Add(lbl, 0, wx.ALL, 5)
        sizer.Add(self.channelsList, 1, wx.EXPAND | wx.ALL, 5)
        sizer.Add(self.loadMoreButton, 0, wx.ALL | wx.ALIGN_CENTER, 5)
        sizer.Add(sizer2, 0, wx.EXPAND | wx.ALL, 5)
        self.panel.SetSizer(sizer)
        apply_theme(self)

        self.openButton.Bind(wx.EVT_BUTTON, lambda event: self.open_channel())
        self.loadMoreButton.Bind(wx.EVT_BUTTON, lambda event: self.load_channels(True))
        backButton.Bind(wx.EVT_BUTTON, lambda event: self.backAction())
        self.channelsList.Bind(wx.EVT_LISTBOX, self.onListBox)
        self.Bind(
            wx.EVT_LISTBOX_DCLICK, lambda event: self.open_channel(), self.channelsList
        )
        self.Bind(wx.EVT_CLOSE, self.onClose)
        self.Bind(wx.EVT_CHAR_HOOK, self.onHook)

        self.channels = []
        self.continuation = None
        self._loading = False
        self._closed = False
        self.Show()
        self.Parent.Hide()
        self.channelsList.SetFocus()
        self.load_channels()

    def load_channels(self, load_more=False):
        continuation = self.continuation if load_more else None
        if self._closed or self._loading or (load_more and not continuation):
            return
        self._loading = True
        feature_name = _("القنوات المشترك بها")
        if not (
            utils.ensure_deno_installed(parent=self, feature_name=feature_name)
            and utils.ensure_cookies_configured(parent=self, feature_name=feature_name)
        ):
            self._loading = False
            if not load_more and not self._closed and self:
                self.channelsList.Set([_("تعذر تحميل قائمة القنوات")])
            return
        if self._closed or not self:
            return
        cookies_path = config_get("cookiespath")

        if load_more:
            speak(_("جاري تحميل المزيد من النتائج"), interrupt=True)
        else:
            self.channelsList.Set([_("جاري تحميل قائمة القنوات... يرجى الانتظار")])
            speak(_("جاري تحميل قائمة القنوات المشترك بها"), interrupt=True)

        def _load():
            data = utils.get_subscribed_channels(
                continuation=continuation, cookies_path=cookies_path
            )
            wx.CallAfter(self._update_channels, data, load_more)

        Thread(target=_load, daemon=True).start()

    def _update_channels(self, data, load_more=False):
        if self._closed or not self:
            return
        self._loading = False
        if not isinstance(data, dict):
            data = {"error": _("تعذر تحميل قائمة القنوات")}
        error = data.get("error")
        if error:
            if self.IsShown():
                speak(error, interrupt=True)
            if load_more:
                return
            wx.MessageBox(
                error,
                _("تنبيه"),
                style=wx.OK | wx.ICON_WARNING,
                parent=self,
            )
            if not self._closed and self:
                self.channelsList.Set([_("تعذر تحميل قائمة القنوات")])
                self.channelsList.SetFocus()
            return

        token = data.get("continuation")
        has_more = bool(token and (not load_more or token != self.continuation))
        self.continuation = token if has_more else None
        seen = (
            {channel.get("id") or channel["url"] for channel in self.channels}
            if load_more
            else set()
        )
        channels = []
        for channel in data.get("channels") or []:
            if not isinstance(channel, dict) or not channel.get("url"):
                continue
            key = channel.get("id") or channel["url"]
            if key not in seen:
                channels.append(channel)
                seen.add(key)

        titles = []
        for channel in channels:
            name = channel.get("name") or _("غير معروف")
            subscribers = channel.get("subscribers") or ""
            if subscribers:
                titles.append(f"{name}, {subscribers}")
            else:
                titles.append(name)
        empty_message = (
            _("No items on this page. Load more to continue.")
            if has_more
            else _("لا توجد قنوات مشترك بها")
        )
        if load_more and self.channels:
            self.channels.extend(channels)
            if titles:
                self.channelsList.Append(titles)
        else:
            self.channels = channels
            self.channelsList.Set(titles or [empty_message])
            if titles:
                self.channelsList.SetSelection(0)

        self.openButton.Enable(bool(self.channels))
        if not load_more or (not has_more and self.loadMoreButton.HasFocus()):
            self.channelsList.SetFocus()
        self.loadMoreButton.Show(has_more)
        self.panel.Layout()

        if not self.IsShown():
            return
        if titles:
            message = _("تم تحميل {count} قناة")
            if load_more:
                message = (
                    _("More items loaded: {count}.")
                    if has_more
                    else _("Last page loaded. Items added: {count}.")
                )
            speak(message.format(count=len(titles)), interrupt=True)
        elif self.channels and not has_more:
            speak(_("لا توجد عناصر إضافية"), interrupt=True)
        else:
            speak(empty_message, interrupt=True)

    def open_channel(self):
        selection = self.channelsList.GetSelection()
        if selection == wx.NOT_FOUND or not self.channels:
            return
        if selection >= len(self.channels):
            return
        channel = self.channels[selection]
        url = channel.get("url")
        if not url:
            return
        ChannelDialog(self, url, channel.get("name") or _("قناة"))

    def backAction(self):
        self._closed = True
        self.Parent.Show()
        self.Destroy()

    def onClose(self, event):
        self.backAction()

    def _load_at_last_channel(self):
        if self.channels and self.channelsList.GetSelection() == len(self.channels) - 1:
            self.load_channels(load_more=True)

    def onListBox(self, event):
        self._load_at_last_channel()
        event.Skip()

    def onHook(self, event):
        key = event.KeyCode
        if key == wx.WXK_ESCAPE:
            self.backAction()
            return
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and self.channelsList.HasFocus():
            self.open_channel()
            return
        if (
            key in (wx.WXK_END, wx.WXK_DOWN)
            and self.channelsList.HasFocus()
            and not event.HasAnyModifiers()
        ):
            if key == wx.WXK_END:
                self.load_channels(load_more=True)
            else:
                self._load_at_last_channel()
        event.Skip()
