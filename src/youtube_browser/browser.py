import logging
import webbrowser
from threading import Thread

import wx

import paths
import utils
from app_runtime.async_utils import submit_async
from app_state.database import DownloadQueue, Favorite, QueuedDownload
from app_state.settings_handler import config_get
from gui.activity_dialog import LoadingDialog
from gui.channel_actions import ChannelActions
from gui.channel_dialog import ChannelDialog
from gui.download_progress import DownloadProgress
from gui.playlist_dialog import PlaylistDialog
from gui.quality_selection import QualitySelectionDialog
from gui.search_dialog import SearchDialog
from gui.settings_dialog import SettingsDialog
from gui.theme_handler import apply_theme
from language_handler import _
from media_player.media_gui import MediaGui, play_mix
from speech_client import speak
from utils import get_playable_stream
from youtube_browser.scraper import Scraper
from youtube_browser.search_handler import Search

logger = logging.getLogger(__name__)


# ...
class YoutubeBrowser(wx.Frame):
    def __init__(self, parent):
        wx.Frame.__init__(self, parent=parent, title=parent.Title)
        self.favorites = Favorite()
        self.scraper = Scraper(owner=self)
        self.channel_actions = ChannelActions(self)
        self.search = None
        self._closing = False
        self._request_generation = 0
        self._search_future = None
        self._load_more_future = None
        self._loading_more = False
        self._has_more = False
        # ...
        self._init_ui()
        apply_theme(self)
        self._setup_menus()
        self._bind_events()
        # ...

        if self.searchAction():
            self.Show()
            self.Parent.Hide()
            self.toggleFavorite()
        else:
            self.Destroy()

    def _init_ui(self):
        self.Centre()
        self.SetSize(wx.DisplaySize())
        self.Maximize(True)
        self.panel = wx.Panel(self, style=wx.TAB_TRAVERSAL)

        list_label = _("نتائج البحث: ")
        lbl = wx.StaticText(self.panel, -1, list_label)
        self.searchResults = wx.ListBox(self.panel, -1, name=list_label)
        self.loadMoreButton = wx.Button(self.panel, -1, _("تحميل المزيد من النتائج"))
        self.loadMoreButton.Enabled = False
        self.loadMoreButton.Hide()

        self.playButton = wx.Button(self.panel, -1, _("تشغيل (enter)"), name="controls")
        self.downloadButton = wx.Button(self.panel, -1, _("تنزيل"), name="controls")
        self.favCheck = wx.CheckBox(self.panel, -1, _("تفضيل الفيديو"))

        searchButton = wx.Button(self.panel, -1, _("بحث... (ctrl+f)"))
        self.searchButton = searchButton  # Keep reference for accelerator
        backButton = wx.Button(self.panel, -1, _("العودة إلى النافذة الرئيسية"))

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer1 = wx.BoxSizer(wx.HORIZONTAL)
        sizer1.Add(backButton, 1, wx.ALL, 5)
        sizer1.Add(searchButton, 1, wx.ALL, 5)

        sizer2 = wx.BoxSizer(wx.HORIZONTAL)
        sizer2.Add(self.playButton, 1, wx.ALL, 5)
        sizer2.Add(self.downloadButton, 1, wx.ALL, 5)
        sizer2.Add(self.favCheck, 1, wx.ALL, 5)

        sizer.Add(sizer1, 0, wx.EXPAND)
        sizer.Add(lbl, 0, wx.ALL, 5)
        sizer.Add(self.searchResults, 1, wx.EXPAND | wx.ALL, 5)
        sizer.Add(self.loadMoreButton, 0, wx.ALIGN_CENTER | wx.ALL, 5)
        sizer.Add(sizer2, 0, wx.EXPAND)

        self.panel.SetSizer(sizer)

    def _setup_menus(self):
        menuBar = wx.MenuBar()
        optionsMenu = wx.Menu()
        settingsItem = optionsMenu.Append(-1, _("الإعدادات...\talt+s"))
        self.settingsItemId = settingsItem.GetId()
        self.downloadQueueId = optionsMenu.Append(
            -1, _("Download queue\tCtrl+Shift+Q")
        ).GetId()

        hotKeys = wx.AcceleratorTable(
            [
                (wx.ACCEL_ALT, ord("S"), self.settingsItemId),
                (wx.ACCEL_CTRL, ord("F"), self.searchButton.GetId()),
                (wx.ACCEL_CTRL, ord("D"), 1003),  # Direct download
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("Q"), self.downloadQueueId),
                (wx.ACCEL_CTRL, ord("L"), 1004),  # Copy link
            ]
        )
        self.SetAcceleratorTable(hotKeys)
        menuBar.Append(optionsMenu, _("خيارات"))
        self.SetMenuBar(menuBar)

        # Context Menu
        self.contextMenu = wx.Menu()
        self.videoPlayItemId = self.contextMenu.Append(-1, _("تشغيل")).GetId()
        self.audioPlayItemId = self.contextMenu.Append(
            -1, _("التشغيل كمقطع صوتي")
        ).GetId()

        self.downloadMenu = wx.Menu()
        videoSubMenu = wx.Menu()
        self.mp4DownloadId = videoSubMenu.Append(-1, "mp4").GetId()
        self.mkvDownloadId = videoSubMenu.Append(-1, "mkv").GetId()
        self.downloadMenu.AppendSubMenu(videoSubMenu, _("فيديو"))

        audioSubMenu = wx.Menu()
        self.m4aDownloadId = audioSubMenu.Append(-1, "m4a").GetId()
        self.mp3DownloadId = audioSubMenu.Append(-1, "mp3").GetId()
        self.wavDownloadId = audioSubMenu.Append(-1, "wav").GetId()
        self.flacDownloadId = audioSubMenu.Append(-1, "flac").GetId()
        self.downloadMenu.AppendSubMenu(audioSubMenu, _("صوت"))

        self.downloadId = self.contextMenu.AppendSubMenu(
            self.downloadMenu, _("تنزيل")
        ).GetId()
        self.directDownloadId = self.contextMenu.Append(
            -1, _("التنزيل المباشر...\tctrl+d")
        ).GetId()
        self.addToQueueId = self.contextMenu.Append(
            -1, _("Add to download queue")
        ).GetId()
        self.openQueueId = self.contextMenu.Append(-1, _("Download queue")).GetId()

        openChannelMenu = wx.Menu()
        openChannelInAppItem = openChannelMenu.Append(-1, _("فتح داخل التطبيق"))
        self.openChannelInAppId = openChannelInAppItem.GetId()
        openChannelInBrowserItem = openChannelMenu.Append(-1, _("فتح في المتصفح"))
        self.openChannelInBrowserId = openChannelInBrowserItem.GetId()
        self.contextMenu.AppendSubMenu(openChannelMenu, _("الانتقال إلى القناة"))
        self.subscribeChannelId = self.contextMenu.Append(
            -1, _("Subscribe to Channel\tCtrl+Shift+A")
        ).GetId()
        self.playLiveBroadcastId = self.contextMenu.Append(
            -1, _("Play Live Broadcast\tCtrl+Shift+J")
        ).GetId()
        self.downloadChannelId = self.contextMenu.Append(-1, _("تنزيل القناة")).GetId()
        self.copyItemId = self.contextMenu.Append(-1, _("نسخ رابط المقطع")).GetId()
        self.browserItemId = self.contextMenu.Append(
            -1, _("الفتح من خلال متصفح الإنترنت")
        ).GetId()

        self.searchResults.SetAcceleratorTable(
            wx.AcceleratorTable(
                [
                    (wx.ACCEL_NORMAL, wx.WXK_RETURN, 1001),
                    (wx.ACCEL_CTRL, wx.WXK_RETURN, 1002),
                    (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("A"), self.subscribeChannelId),
                    (
                        wx.ACCEL_CTRL | wx.ACCEL_SHIFT,
                        ord("J"),
                        self.playLiveBroadcastId,
                    ),
                ]
            )
        )

    def _bind_events(self):
        self.Bind(wx.EVT_MENU, self.onSettings, id=self.settingsItemId)
        self.Bind(wx.EVT_MENU, self.onDownloadQueue, id=self.downloadQueueId)
        self.Bind(wx.EVT_MENU, self.onDownloadQueue, id=self.openQueueId)
        self.Bind(wx.EVT_MENU, self.onAddToQueue, id=self.addToQueueId)
        self.loadMoreButton.Bind(wx.EVT_BUTTON, self.onLoadMore)
        self.playButton.Bind(wx.EVT_BUTTON, lambda e: self.playAudio())
        self.downloadButton.Bind(wx.EVT_BUTTON, self.onDownload)
        self.favCheck.Bind(wx.EVT_CHECKBOX, self.onFavorite)
        self.searchButton.Bind(wx.EVT_BUTTON, self.onSearch)
        self.Bind(
            wx.EVT_BUTTON, self.backAction
        )  # Assuming backButton is focused correctly

        self.searchResults.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.playAudio())
        self.searchResults.Bind(wx.EVT_LISTBOX, self.onListBox)
        self.searchResults.Bind(wx.EVT_CONTEXT_MENU, self.onContextMenu)

        self.Bind(wx.EVT_MENU, lambda e: self.playAudio(), id=1001)
        self.Bind(wx.EVT_MENU, lambda e: self.playVideo(), id=1002)
        self.Bind(wx.EVT_MENU, lambda e: self.playVideo(), id=self.videoPlayItemId)
        self.Bind(wx.EVT_MENU, lambda e: self.playAudio(), id=self.audioPlayItemId)

        self.Bind(
            wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mp4"), id=self.mp4DownloadId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mkv"), id=self.mkvDownloadId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "m4a"), id=self.m4aDownloadId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "mp3"), id=self.mp3DownloadId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "wav"), id=self.wavDownloadId
        )
        self.Bind(
            wx.EVT_MENU,
            lambda e: self.onAudioDownload(e, "flac"),
            id=self.flacDownloadId,
        )
        self.Bind(wx.EVT_MENU, lambda e: self.directDownload(), id=1003)
        self.Bind(
            wx.EVT_MENU, lambda e: self.directDownload(), id=self.directDownloadId
        )
        self.Bind(wx.EVT_MENU, self.onCopy, id=1004)
        self.Bind(wx.EVT_MENU, self.onCopy, id=self.copyItemId)

        self.Bind(wx.EVT_MENU, self.onOpenChannel, id=self.openChannelInAppId)
        self.Bind(
            wx.EVT_MENU, self.onOpenChannelInBrowser, id=self.openChannelInBrowserId
        )
        self.Bind(wx.EVT_MENU, self.onDownloadChannel, id=self.downloadChannelId)
        self.Bind(wx.EVT_MENU, self.on_subscribe_to_channel, id=self.subscribeChannelId)
        self.Bind(wx.EVT_MENU, self.on_play_live_broadcast, id=self.playLiveBroadcastId)
        self.Bind(wx.EVT_MENU, self.onOpenInBrowser, id=self.browserItemId)

        self.Bind(wx.EVT_CHAR_HOOK, self.onHook)
        self.Bind(wx.EVT_SHOW, self.onShow)
        self.Bind(wx.EVT_CLOSE, self.onClose)
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

    def onSettings(self, event):
        SettingsDialog(self)

    def onContextMenu(self, event):
        if self.searchResults.GetCount() > 0:
            self.contextMenu.Enable(self.addToQueueId, self._can_queue_selection())
            self.searchResults.PopupMenu(self.contextMenu)

    def _can_queue_selection(self):
        index = self.searchResults.Selection
        return (
            self.search is not None
            and index != wx.NOT_FOUND
            and self.search.get_type(index) == "video"
            and self.search.get_views(index) is not None
        )

    def onAddToQueue(self, event):
        from gui.download_dialog import queue_add_message

        if not self._can_queue_selection():
            return
        index = self.searchResults.Selection
        formats = ("mp4", "mkv", "m4a", "mp3", "wav", "flac")
        format_index = int(config_get("defaultformat"))
        item = QueuedDownload(
            url=self.search.get_url(index),
            title=self.search.get_title(index),
            format=formats[format_index] if 0 <= format_index < len(formats) else "mp4",
            path=config_get("path") or paths.get_default_download_dir(),
            folder=False,
        )
        speak(queue_add_message(DownloadQueue.add(item)), interrupt=True)

    def onDownloadQueue(self, event):
        from gui.download_dialog import show_download_window

        show_download_window(self, focus_queue=True)

    def _download_media(
        self,
        format_type,
        url,
        dlg,
        download_type="video",
        path=None,
        title=None,
        quality=None,
    ):
        from download_handler.downloader import start_media_download

        folder = download_type != "video"

        start_media_download(
            url,
            format_type,
            self,
            path=path,
            title=title,
            quality=quality,
            folder=folder,
        )

    def _cancel_requests(self):
        self._request_generation += 1
        for name in ("_search_future", "_load_more_future"):
            future = getattr(self, name)
            if future is not None:
                future.cancel()
                setattr(self, name, None)
        self._loading_more = False

    def _on_destroy(self, event):
        if event.GetEventObject() is self:
            self._close_requests()
        event.Skip()

    def _close_requests(self):
        if not self._closing:
            self._closing = True
            self._cancel_requests()
            self.scraper.close()

    def onClose(self, event):
        self._close_requests()
        wx.Exit()

    def _dispatch_result(self, future, callback, *args):
        # Future callbacks can run on the asyncio thread. Result data is passed
        # to wx; no controls or current selection are read here.
        if future.cancelled():
            return
        try:
            result = future.result()
        except Exception as error:
            wx.CallAfter(callback, *args, None, error)
        else:
            wx.CallAfter(callback, *args, result, None)

    def searchAction(self, value=""):
        dialog = SearchDialog(self, value=value)
        query = dialog.query
        filter_val = dialog.filter
        if query is None:
            self.toggleControls()
            return False

        self._cancel_requests()
        request_id = self._request_generation
        self.search = None
        self._has_more = False
        self.scraper.set_results(None)
        speak(_("جاري البحث..."), interrupt=True)
        self.searchResults.Clear()
        self.loadMoreButton.Enabled = False
        self.favCheck.Enabled = False
        self.toggleControls()

        async def search_task():
            search = await Search(query, filter_val).init_async()
            if search is None:
                raise RuntimeError("Search returned no results")
            return search

        try:
            self._search_future = submit_async(search_task())
        except Exception as error:
            self._apply_search_result(request_id, None, error)
        else:
            self._search_future.add_done_callback(
                lambda future: self._dispatch_result(
                    future, self._apply_search_result, request_id
                )
            )
        return True

    def _apply_search_result(self, request_id, result, error):
        if self._closing or not self or request_id != self._request_generation:
            return
        self._search_future = None
        if error is not None:
            logger.error("Search failed: %s", error)
            utils.show_error(
                _("تعذر إجراء عملية البحث بسبب وجود خلل ما في الاتصال بالشبكة."),
                error,
                parent=self,
            )
            return
        self.search = result
        self.on_search_complete()

    def on_search_complete(self):
        titles = self.search.get_titles()
        self.searchResults.Set(titles)
        self._has_more = self.search.has_more
        self.loadMoreButton.Enabled = self._has_more
        self.toggleControls()
        if self.searchResults.GetCount() > 0:
            self.searchResults.SetSelection(0)
        self.searchResults.SetFocus()
        self.toggleDownload()
        self.togglePlay()
        self.toggleChannelActions()
        self.toggleFavorite()
        speak(_("اكتمل البحث"), interrupt=True)

        # Clear queue and add new videos for scraping
        self.scraper.set_results(self.search)
        self.search.scraper = self.scraper
        # Top 3 results are prioritized (priority 0) for instant play
        for i in range(min(3, self.search.count)):
            self.scraper.add_item(i, priority=0)
        # Next 7 results are pre-fetched with normal priority
        for i in range(3, min(10, self.search.count)):
            self.scraper.add_item(i, priority=10)

    def onSearch(self, event):
        if self.search:
            self.searchAction(self.search.query)
        else:
            self.searchAction()

    def playVideo(self):
        number = self.searchResults.Selection
        if number == wx.NOT_FOUND:
            return
        if self.search.get_type(number) == "playlist":
            playlist_url = self.search.get_url(number)
            mix_id = utils.extract_mix_id(playlist_url)
            if mix_id:
                play_mix(self, mix_id, utils.extract_video_id(playlist_url))
                self.Hide()
                return
            PlaylistDialog(self, playlist_url)
            return
        if self.search.get_type(number) == "channel":
            ChannelDialog(
                self,
                self.search.get_url(number),
                self.search.get_title(number),
            )
            return
        title = self.search.get_title(number)
        url = self.search.get_url(number)
        stream = self.search.get_stream(number, audio_mode=False)
        if stream is None:
            if not utils.check_yt_dlp(self):
                return
            stream = LoadingDialog(
                self, _("جاري التشغيل"), get_playable_stream, url, False
            ).res
        if stream:
            MediaGui(
                self,
                title,
                stream,
                url,
                can_download=(self.search.get_views(number) is not None),
                results=self.search,
            )
            self.Hide()

    def playAudio(self):
        number = self.searchResults.Selection
        if number == wx.NOT_FOUND:
            return
        if self.search.get_type(number) in ("playlist", "channel"):
            mix_id = utils.extract_mix_id(self.search.get_url(number))
            if mix_id:
                play_mix(
                    self,
                    mix_id,
                    utils.extract_video_id(self.search.get_url(number)),
                    audio_mode=True,
                )
                self.Hide()
                return
            self.playVideo()
            return
        title = self.search.get_title(number)
        url = self.search.get_url(number)
        stream = self.search.get_stream(number, audio_mode=True)
        if not utils.check_yt_dlp(self):
            return
        if stream is None:
            stream = LoadingDialog(
                self, _("جاري التشغيل"), get_playable_stream, url, True
            ).res
        if stream:
            MediaGui(
                self,
                title,
                stream,
                url,
                can_download=(self.search.get_views(number) is not None),
                results=self.search,
                audio_mode=True,
            )
            self.Hide()

    def onHook(self, event):
        if (
            event.KeyCode == wx.WXK_SPACE
            and self.search
            and self.searchResults.Selection != wx.NOT_FOUND
            and self.search.get_type(self.searchResults.Selection) == "video"
            and self.FindFocus() == self.searchResults
        ):
            self.favCheck.Value = not self.favCheck.Value
            self.onFavorite(None)
        elif event.KeyCode == wx.WXK_BACK and not isinstance(
            self.FindFocus(), MediaGui
        ):
            self.backAction(None)
        else:
            if (
                event.KeyCode in (wx.WXK_DOWN, wx.WXK_END)
                and not event.HasAnyModifiers()
                and self.searchResults.HasFocus()
            ):
                if event.KeyCode == wx.WXK_END:
                    self.loadMore()
                else:
                    self._autoload_more()
            event.Skip()

    def _selected_channel(self):
        index = self.searchResults.Selection
        if self.search is not None and index != wx.NOT_FOUND:
            return self.search.get_channel(index) or {}
        return {}

    def on_subscribe_to_channel(self, event):
        self.channel_actions.subscribe(self._selected_channel())

    def on_play_live_broadcast(self, event):
        search = self.search
        index = self.searchResults.Selection
        self.channel_actions.play_live(
            self._selected_channel(),
            is_current=lambda: (
                self.search is search and self.searchResults.Selection == index
            ),
        )

    def onOpenChannel(self, event):
        n = self.searchResults.Selection
        if n != wx.NOT_FOUND:
            channel = self.search.get_channel(n)
            if channel["url"]:
                ChannelDialog(self, channel["url"], channel["name"])

    def onOpenChannelInBrowser(self, event):
        n = self.searchResults.Selection
        if n != wx.NOT_FOUND:
            channel = self.search.get_channel(n)
            if channel["url"]:
                webbrowser.open(channel["url"])

    def onDownloadChannel(self, event):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        channel = self.search.get_channel(n)
        title = channel["name"]
        url = channel["url"]
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), title)
        self._download_media(
            int(config_get("defaultformat")), url, dlg, "channel", title=title
        )

    def onOpenInBrowser(self, event):
        n = self.searchResults.Selection
        if n != wx.NOT_FOUND:
            webbrowser.open(self.search.get_url(n))

    def onDownload(self, event):
        downloadMenu = wx.Menu()
        videoSubMenu = wx.Menu()
        mp4Id = videoSubMenu.Append(-1, "mp4").GetId()
        mkvId = videoSubMenu.Append(-1, "mkv").GetId()
        downloadMenu.AppendSubMenu(videoSubMenu, _("فيديو"))

        audioMenu = wx.Menu()
        m4aId = audioMenu.Append(-1, "m4a").GetId()
        mp3Id = audioMenu.Append(-1, "mp3").GetId()
        wavId = audioMenu.Append(-1, "wav").GetId()
        flacId = audioMenu.Append(-1, "flac").GetId()
        downloadMenu.AppendSubMenu(audioMenu, _("صوت"))

        self.Bind(wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mp4"), id=mp4Id)
        self.Bind(wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mkv"), id=mkvId)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "m4a"), id=m4aId)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "mp3"), id=mp3Id)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "wav"), id=wavId)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "flac"), id=flacId)
        self.PopupMenu(downloadMenu)

    def onAudioDownload(self, event, format_type):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        url = self.search.get_url(n)
        title = self.search.get_title(n)
        download_type = self.search.get_type(n)
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), title)
        self._download_media(format_type, url, dlg, download_type, title=title)

    def onVideoDownload(self, event, format_type):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        url = self.search.get_url(n)
        title = self.search.get_title(n)
        download_type = self.search.get_type(n)

        if not utils.check_yt_dlp(self):
            return
        loading = LoadingDialog(
            self,
            _("جاري جلب الجودات المتاحة..."),
            utils.get_available_qualities,
            url,
        )
        if loading.cancelled:
            return
        qualities = loading.res
        quality = None
        if qualities:
            quality_dlg = QualitySelectionDialog(self, qualities)
            if quality_dlg.ShowModal() == wx.ID_OK:
                quality = quality_dlg.get_selected_quality()
            else:
                return
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), title)
        self._download_media(
            format_type, url, dlg, download_type, title=title, quality=quality
        )

    def onCopy(self, event):
        n = self.searchResults.Selection
        if n != wx.NOT_FOUND:
            utils.copy_to_clipboard(self.search.get_url(n))
            wx.MessageBox(_("تم نسخ رابط المقطع بنجاح"), _("اكتمال"), parent=self)

    def loadMore(self):
        if self._closing or not self.search or self._loading_more or not self._has_more:
            return
        self._loading_more = True
        search = self.search
        request_id = self._request_generation
        speak(_("جاري تحميل المزيد من النتائج"), interrupt=True)
        try:
            self._load_more_future = submit_async(search.load_more())
        except Exception as error:
            self._apply_load_more_result(request_id, search, None, error)
        else:
            self._load_more_future.add_done_callback(
                lambda future: self._dispatch_result(
                    future, self._apply_load_more_result, request_id, search
                )
            )

    def _apply_load_more_result(self, request_id, search, result, error):
        if (
            self._closing
            or not self
            or request_id != self._request_generation
            or search is not self.search
        ):
            return
        self._loading_more = False
        self._load_more_future = None
        if error is not None:
            logger.error("Load more failed: %s", error)
            speak(
                _("Could not load more items. Use Load more to retry."), interrupt=True
            )
            return
        self.on_load_more_complete(result)

    def on_load_more_complete(self, result):
        self._has_more = bool(result and self.search.has_more)
        if not result or not self.search.new_videos:
            self._update_load_more_button()
            speak(
                _("No items on this page. Load more to continue.")
                if self._has_more
                else _("لا توجد عناصر إضافية"),
                interrupt=True,
            )
            return
        was_empty = not self.searchResults.GetCount()
        self.searchResults.Append(self.search.get_last_titles())
        for i in range(self.search.count - self.search.new_videos, self.search.count):
            self.scraper.add_item(i, priority=10)
        if was_empty:
            self.toggleControls()
        self._update_load_more_button()
        # Appending preserves selection. Do not steal focus if the user moved
        # to another control while the network request was in flight.
        speak(_("تم تحميل المزيد من نتائج البحث"), interrupt=True)

    def _update_load_more_button(self):
        if not self._has_more and self.loadMoreButton.HasFocus():
            self.searchResults.SetFocus()
        self.loadMoreButton.Enabled = self._has_more

    def onListBox(self, event):
        self.toggleDownload()
        self.togglePlay()
        self.toggleChannelActions()
        self.toggleFavorite()
        n = self.searchResults.Selection
        if n != wx.NOT_FOUND:
            self.scraper.add_item(n, priority=0)
            if n > 0 and n % 10 == 0:
                for i in range(n, min(n + 10, self.search.count)):
                    self.scraper.add_item(i, priority=10)

        self._autoload_more()

    def _autoload_more(self):
        selection = self.searchResults.Selection
        if (
            selection != wx.NOT_FOUND
            and selection == self.searchResults.GetCount() - 1
            and config_get("autoload")
        ):
            self.loadMore()

    def onLoadMore(self, event):
        self.loadMore()

    def backAction(self, event):
        parent = self.Parent
        self._close_requests()
        self.Destroy()
        parent.Show()

    def toggleControls(self):
        show = self.searchResults.GetCount() > 0
        for control in self.panel.GetChildren():
            if control.Name == "controls":
                control.Show(show)
        self.loadMoreButton.Show(self.search is not None and self._has_more)
        self.panel.Layout()

    def toggleDownload(self):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            self.contextMenu.Enable(self.downloadId, False)
            self.contextMenu.Enable(self.directDownloadId, False)
            self.downloadButton.Enabled = False
            return
        is_live = (
            self.search.get_views(n) is None and self.search.get_type(n) == "video"
        )
        enable = not is_live
        self.contextMenu.Enable(self.downloadId, enable)
        self.contextMenu.Enable(self.directDownloadId, enable)
        self.downloadButton.Enabled = enable

    def toggleChannelActions(self):
        enabled = bool(self._selected_channel().get("url"))
        self.contextMenu.Enable(self.openChannelInAppId, enabled)
        self.contextMenu.Enable(self.openChannelInBrowserId, enabled)
        self.contextMenu.Enable(self.downloadChannelId, enabled)
        self.contextMenu.Enable(self.subscribeChannelId, enabled)
        self.contextMenu.Enable(self.playLiveBroadcastId, enabled)

    def togglePlay(self):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        is_collection = self.search.get_type(n) in ("playlist", "channel")
        self.playButton.Label = _("فتح") if is_collection else _("تشغيل (enter)")
        self.contextMenu.Enable(self.videoPlayItemId, not is_collection)
        self.contextMenu.Enable(self.audioPlayItemId, not is_collection)

    def onFavorite(self, event):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        url = self.search.get_url(n)
        if self.favCheck.Value:
            title = self.search.get_title(n)
            channel = self.search.get_channel(n)
            data = {
                "title": title,
                "display_title": f"{title}. {channel['name']}",
                "url": url,
                "live": 1 if not self.search.get_views(n) else 0,
                "channel_url": channel["url"],
                "channel_name": channel["name"],
            }
            self.favorites.add_favorite(data)
            speak(_("تمت إضافة الفيديو إلى قائمة المفضلة"))
        else:
            self.favorites.remove_favorite(url)
            speak(_("تم حذف الفيديو من قائمة المفضلة"))

    def toggleFavorite(self):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            self.favCheck.Enabled = False
            return
        self.favCheck.Enabled = self.search.get_type(n) == "video"
        if not self.favCheck.Enabled:
            return

        search = self.search
        url = search.get_url(n)

        def check_url(target_url):
            found = self.favorites.is_favorite(target_url)

            def update():
                if (
                    not self._closing
                    and self
                    and self.search is search
                    and self.searchResults.Selection == n
                ):
                    self.favCheck.SetValue(found)

            wx.CallAfter(update)

        Thread(target=check_url, args=[url], daemon=True).start()

    def directDownload(self):
        n = self.searchResults.Selection
        if n == wx.NOT_FOUND:
            return
        if self.search.get_views(n) is None and self.search.get_type(n) == "video":
            return
        url = self.search.get_url(n)
        title = self.search.get_title(n)
        download_type = self.search.get_type(n)
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), title)
        self._download_media(
            int(config_get("defaultformat")), url, dlg, download_type, title=title
        )

    def onShow(self, event):
        self.searchResults.SetFocus()
        event.Skip()
