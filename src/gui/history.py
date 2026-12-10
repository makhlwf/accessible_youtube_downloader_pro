import logging
import webbrowser
from threading import Thread

import wx

import utils
from app_state.database import Favorite
from gui.activity_dialog import LoadingDialog
from gui.download_progress import DownloadProgress
from gui.quality_selection import QualitySelectionDialog
from gui.theme_handler import apply_theme
from language_handler import _
from media_player.media_gui import MediaGui
from speech_client import speak
from youtube_browser.scraper import Scraper
from youtube_browser.search_handler import SimpleResult

logger = logging.getLogger(__name__)


class HistoryDialog(wx.Frame):
    def __init__(self, parent):
        wx.Frame.__init__(self, parent=parent, title=_("سجل المشاهدة"))
        self.Centre()
        self.SetSize(wx.DisplaySize())
        self.Maximize(True)
        self.panel = wx.Panel(self, style=wx.TAB_TRAVERSAL)
        self.scraper = Scraper(owner=self)
        list_label = _("الفيديوهات التي شاهدتها مؤخرًا: ")
        lbl = wx.StaticText(self.panel, -1, list_label)
        self.historyList = wx.ListBox(self.panel, -1, name=list_label)
        self.loadMoreButton = wx.Button(self.panel, -1, _("تحميل المزيد من السجل"))
        self.loadMoreButton.Hide()

        self.playButton = wx.Button(self.panel, -1, _("تشغيل (enter)"), name="controls")
        self.downloadButton = wx.Button(self.panel, -1, _("تنزيل"), name="controls")
        self.favCheck = wx.CheckBox(self.panel, -1, _("تفضيل الفيديو"))

        backButton = wx.Button(self.panel, -1, _("العودة إلى النافذة الرئيسية"))

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer1 = wx.BoxSizer(wx.HORIZONTAL)
        sizer1.Add(backButton, 1, wx.ALL)

        sizer2 = wx.BoxSizer(wx.HORIZONTAL)
        for control in self.panel.GetChildren():
            if control.Name == "controls":
                sizer2.Add(control, 1)

        sizer.Add(sizer1, 0, wx.EXPAND)
        sizer.Add(lbl, 0, wx.ALL, 5)
        sizer.Add(self.historyList, 1, wx.EXPAND | wx.ALL, 5)
        sizer.Add(self.loadMoreButton, 0, wx.ALIGN_CENTER | wx.ALL, 5)
        sizer.Add(sizer2, 0, wx.EXPAND | wx.ALL, 5)

        self.panel.SetSizer(sizer)
        apply_theme(self)
        self.contextSetup()

        results_shortcuts = wx.AcceleratorTable(
            [
                (0, wx.WXK_RETURN, self.audioPlayItemId),
                (wx.ACCEL_CTRL, wx.WXK_RETURN, self.videoPlayItemId),
            ]
        )
        self.historyList.SetAcceleratorTable(results_shortcuts)

        self.loadMoreButton.Bind(wx.EVT_BUTTON, self.onLoadMore)
        self.playButton.Bind(wx.EVT_BUTTON, lambda event: self.playAudio())
        self.downloadButton.Bind(wx.EVT_BUTTON, self.onDownload)
        self.favCheck.Bind(wx.EVT_CHECKBOX, self.onFavorite)
        backButton.Bind(wx.EVT_BUTTON, lambda event: self.backAction())

        self.Bind(
            wx.EVT_LISTBOX_DCLICK, lambda event: self.playAudio(), self.historyList
        )
        self.historyList.Bind(wx.EVT_CHAR_HOOK, self.onHistoryKeyDown)
        self.historyList.Bind(wx.EVT_LISTBOX, self.onListBox)
        self.Bind(wx.EVT_CLOSE, self.onClose)

        self.history_data = []
        self.continuation = None
        self._local_history = False
        self._loading_history = False
        self.favorites = Favorite()

        self.load_history()
        self.Show()
        self.Parent.Hide()

    def load_history(self, load_more=False):
        if self._loading_history or (load_more and not self.continuation):
            return

        self._loading_history = True
        continuation = self.continuation if load_more else None
        local = load_more and self._local_history
        if not load_more:
            self.historyList.Set([_("جاري تحميل السجل... يرجى الانتظار")])
            speak(_("جاري تحميل السجل..."), interrupt=True)
        else:
            speak(_("جاري تحميل المزيد من السجل"), interrupt=True)

        def _load():
            try:
                data = utils.get_watch_history(continuation, parent=self, local=local)
            except Exception:
                logger.exception("Unable to load watch history")
                data = {"error": _("حدث خطأ أثناء التحميل")}
            wx.CallAfter(self._update_history, data, load_more)

        Thread(target=_load, daemon=True).start()

    def _update_history(self, data, load_more=False):
        if not self or self.IsBeingDeleted():
            return
        self._loading_history = False

        if not isinstance(data, dict):
            data = {}
        if err_msg := data.get("error"):
            speak(err_msg, interrupt=True)
            if load_more and "videos" not in data:
                return
            wx.MessageBox(
                err_msg,
                _("تنبيه"),
                style=wx.OK | wx.ICON_WARNING,
                parent=self,
            )

        new_videos = data.get("videos", [])
        self.continuation = data.get("continuation")
        is_local = data.get("source") == "local"
        load_more = load_more and is_local == self._local_history
        self._local_history = is_local

        old_count = len(self.history_data)
        if load_more:
            self.history_data.extend(new_videos)
        else:
            self.history_data = new_videos

        self.history_results = SimpleResult(self.history_data)
        self.history_results.scraper = self.scraper
        self.scraper.set_results(self.history_results)

        titles = [f"{item['title']} - {item['author']}" for item in new_videos]
        if load_more and old_count:
            if titles:
                self.historyList.Append(titles)
        else:
            self.historyList.Set(titles or [_("لا يوجد سجل مشاهدة متاح")])

        if not load_more or self.loadMoreButton.HasFocus():
            self.historyList.SetFocus()
        self.loadMoreButton.Show(bool(self.continuation))
        self.Layout()
        if load_more:
            speak(_("تم تحميل المزيد من السجل"), interrupt=True)
            for i in range(old_count, self.history_results.count):
                self.scraper.add_item(i, priority=10)
        else:
            speak(_("تم تحميل السجل"), interrupt=True)
            for i in range(min(10, self.history_results.count)):
                self.scraper.add_item(i, priority=10)
        self.toggleFavorite()

    def onLoadMore(self, event):
        self.load_history(True)

    def onHistoryKeyDown(self, event):
        if event.GetKeyCode() == wx.WXK_END and not event.HasAnyModifiers():
            self.load_history(load_more=True)
        event.Skip()

    def playVideo(self, audio_mode=False):
        selection = self.historyList.GetSelection()
        if selection == wx.NOT_FOUND or not self.history_data:
            return
        video_data = self.history_data[selection]
        url = video_data["url"]
        title = video_data["title"]

        stream = self.history_results.get_stream(selection, audio_mode=audio_mode)
        if stream is None:
            if not utils.check_yt_dlp(self):
                return
            stream = LoadingDialog(
                self,
                _("جاري التشغيل"),
                utils.get_playable_stream,
                url,
                audio_mode,
            ).res

        if stream is None:
            utils.show_error(_("لا يمكن تشغيل الرابط"), parent=self)
            return

        MediaGui(
            self,
            title,
            stream,
            url,
            audio_mode=audio_mode,
            results=self.history_results,
        )
        self.Hide()

    def playAudio(self):
        self.playVideo(audio_mode=True)

    def onListBox(self, event):
        self.toggleFavorite()
        n = self.historyList.Selection
        if n != wx.NOT_FOUND:
            self.scraper.add_item(n, priority=0)
            if n > 0 and n % 10 == 0:
                for i in range(n, min(n + 10, self.history_results.count)):
                    self.scraper.add_item(i, priority=10)

    def backAction(self):
        self.Destroy()
        self.Parent.Show()

    def onClose(self, event):
        self.backAction()

    def contextSetup(self):
        self.contextMenu = wx.Menu()

        videoPlayItem = self.contextMenu.Append(-1, _("تشغيل"))
        self.videoPlayItemId = videoPlayItem.GetId()
        audioPlayItem = self.contextMenu.Append(-1, _("التشغيل كمقطع صوتي"))
        self.audioPlayItemId = audioPlayItem.GetId()

        self.downloadMenu = wx.Menu()
        videoSubMenu = wx.Menu()
        self.mp4ItemId = videoSubMenu.Append(-1, "mp4").GetId()
        self.mkvItemId = videoSubMenu.Append(-1, "mkv").GetId()
        self.downloadMenu.AppendSubMenu(videoSubMenu, _("فيديو"))

        audioSubMenu = wx.Menu()
        self.m4aItemId = audioSubMenu.Append(-1, "m4a").GetId()
        self.mp3ItemId = audioSubMenu.Append(-1, "mp3").GetId()
        self.wavItemId = audioSubMenu.Append(-1, "wav").GetId()
        self.flacItemId = audioSubMenu.Append(-1, "flac").GetId()
        self.downloadMenu.AppendSubMenu(audioSubMenu, _("صوت"))

        self.downloadId = self.contextMenu.AppendSubMenu(
            self.downloadMenu, _("تنزيل")
        ).GetId()

        copyItem = self.contextMenu.Append(-1, _("نسخ رابط المقطع"))
        webbrowserItem = self.contextMenu.Append(-1, _("الفتح من خلال متصفح الإنترنت"))

        def popup():
            if self.historyList.Strings != [] and self.history_data:
                self.historyList.PopupMenu(self.contextMenu)

        self.historyList.Bind(
            wx.EVT_MENU, lambda event: self.playVideo(), id=self.videoPlayItemId
        )
        self.historyList.Bind(
            wx.EVT_MENU, lambda event: self.playAudio(), id=self.audioPlayItemId
        )

        self.Bind(wx.EVT_MENU, self.onCopy, copyItem)
        self.Bind(wx.EVT_MENU, self.onOpenInBrowser, webbrowserItem)
        self.historyList.Bind(wx.EVT_CONTEXT_MENU, lambda event: popup())

        self.Bind(
            wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mp4"), id=self.mp4ItemId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mkv"), id=self.mkvItemId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "m4a"), id=self.m4aItemId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "mp3"), id=self.mp3ItemId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "wav"), id=self.wavItemId
        )
        self.Bind(
            wx.EVT_MENU, lambda e: self.onAudioDownload(e, "flac"), id=self.flacItemId
        )

    def onOpenInBrowser(self, event):
        selection = self.historyList.GetSelection()
        if selection != wx.NOT_FOUND and self.history_data:
            webbrowser.open(self.history_data[selection]["url"])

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

    def _download_media(self, format_type, url, dlg, title, path=None, quality=None):
        from download_handler.downloader import start_media_download

        start_media_download(
            url,
            format_type,
            self,
            path=path,
            title=title,
            quality=quality,
            folder=False,
        )

    def onAudioDownload(self, event, format_type):
        selection = self.historyList.GetSelection()
        if selection == wx.NOT_FOUND or not self.history_data:
            return
        url = self.history_data[selection]["url"]
        title = self.history_data[selection]["title"]
        dlg = DownloadProgress(self, title)
        self._download_media(format_type, url, dlg, title)

    def onVideoDownload(self, event, format_type):
        selection = self.historyList.GetSelection()
        if selection == wx.NOT_FOUND or not self.history_data:
            return
        url = self.history_data[selection]["url"]
        title = self.history_data[selection]["title"]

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
        dlg = DownloadProgress(self, title)
        self._download_media(format_type, url, dlg, title, quality=quality)

    def onCopy(self, event):
        selection = self.historyList.GetSelection()
        if selection != wx.NOT_FOUND and self.history_data:
            utils.copy_to_clipboard(self.history_data[selection]["url"])
            wx.MessageBox(_("تم نسخ رابط المقطع بنجاح"), _("اكتمال"), parent=self)

    def onFavorite(self, event):
        selection = self.historyList.GetSelection()
        if selection == wx.NOT_FOUND or not self.history_data:
            return
        video_data = self.history_data[selection]
        url = video_data["url"]
        if self.favCheck.Value:
            title = video_data["title"]
            author = video_data["author"]
            display_title = f"{title}. {author}"
            # History data might not have channel URL, we can omit it or try to find it
            data = {
                "title": title,
                "display_title": display_title,
                "url": url,
                "live": 1 if video_data.get("is_live") else 0,
                "channel_url": "",  # We don't have this in history easily
                "channel_name": author,
            }
            self.favorites.add_favorite(data)
            speak(_("تمت إضافة الفيديو إلى قائمة المفضلة"))
        else:
            self.favorites.remove_favorite(url)
            speak(_("تم حذف الفيديو من قائمة المفضلة"))

    def toggleFavorite(self):
        selection = self.historyList.GetSelection()
        if selection == wx.NOT_FOUND or not self.history_data:
            self.favCheck.Disable()
            return
        self.favCheck.Enable()
        url = self.history_data[selection]["url"]

        def check_url(target_url):
            found = self.favorites.is_favorite(target_url)

            def update():
                if self:
                    self.favCheck.SetValue(found)

            wx.CallAfter(update)

        Thread(target=check_url, args=[url], daemon=True).start()
