import logging
import time
import webbrowser
from threading import Lock, Thread

import wx

import application
import utils
from app_state.database import Continue
from app_state.settings_handler import config_get, config_set
from gui.activity_dialog import LoadingDialog
from gui.channel_actions import (
    ChannelActions,
    focused_control_in,
    open_live_player,
    restore_focus_in,
)
from gui.comments_dialog import CommentsDialog
from gui.custom_controls import CustomButton
from gui.description import DescriptionDialog
from gui.download_progress import DownloadProgress
from gui.quality_selection import QualitySelectionDialog
from gui.settings_dialog import SettingsDialog
from gui.sleep_timer_dialog import SleepTimerDialog
from gui.theme_handler import apply_theme
from integrations.sponsorblock_handler import (
    category_label,
    filter_skippable_segments,
    find_skip_segment,
    get_sponsorblock_segments,
    should_announce_skips,
)
from language_handler import _
from media_player.audio_output_dialog import AudioOutputDeviceDialog
from media_player.player import Player, State
from media_player.suggestions_service import SuggestionsService
from media_player.timecodes import format_timecode, parse_timecode
from speech_client import speak
from utils import get_playable_stream
from youtube_backend.youtube_url_utils import get_video_id

logger = logging.getLogger(__name__)


def has_player(method):
    def wrapper(self, *args, **kwargs):
        if self.player is not None:
            return method(self, *args, **kwargs)
        return None

    return wrapper


def diagnose_extraction_error(error_str: str) -> str:
    err_lower = str(error_str).lower()
    if "sign in" in err_lower or "confirm your age" in err_lower:
        return _(
            "هذا الفيديو يتطلب تسجيل الدخول أو إثبات العمر. يرجى ضبط ملف الكوكيز من الإعدادات."
        )
    if "private video" in err_lower or "video unavailable" in err_lower:
        return _("الفيديو غير متاح أو خاص.")
    return _("تعذر تشغيل المقطع: {}").format(error_str)


class MediaGui(wx.Frame):
    def __init__(
        self,
        parent,
        title,
        stream,
        url,
        can_download=True,
        results=None,
        audio_mode=False,
        shorts_mode=False,
        mix_mode=False,
        mix_playlist_id=None,
        playlist_mode=False,
        start_index=None,
        return_focus=None,
        replacing=None,
    ):
        wx.Frame.__init__(self, parent, title=f"{title} - {application.name}")
        self._return_focus = return_focus or focused_control_in(parent)
        self._suspended_player = None
        self._deferred_playback_updates = None
        self.title = title
        self.is_live = not can_download
        self.can_download = can_download
        self.seek = int(config_get("seek"))
        self.results = results
        self.audio_mode = audio_mode
        self.shorts_mode = shorts_mode
        self.mix_mode = mix_mode
        self.playlist_mode = playlist_mode
        self.mix_playlist_id = mix_playlist_id
        self.current_index = 0
        if start_index is not None:
            try:
                self.current_index = int(start_index)
            except TypeError, ValueError:
                self.current_index = 0
        elif isinstance(self.results, list):
            self.current_index = self._find_result_index(url) or 0
        self.preloaded_streams = {}
        self._preloading_in_progress = set()
        self._fetching_more_shorts = False
        if hasattr(self.results, "scraper") and self.results.scraper:
            self.results.scraper.audio_mode = self.audio_mode
        self.current_quality = getattr(stream, "quality", None)
        self.path = config_get("path")
        self.Centre()
        self.SetSize(wx.DisplaySize())
        self.Maximize(True)
        self.SetBackgroundColour(wx.BLACK)
        self.player = None
        self._closing = False
        self._track_request_id = 0
        self._stream_switch_request = None
        self._media_token = object()
        self.extracting_description = False
        self.url = url
        self.current_channel = self._resolve_channel(stream, url)
        self.channel_actions = ChannelActions(self)
        self.rating = None
        self._rating_revision = 0
        self.rating_request_pending = False
        self.like_count = None
        self.available_subtitles = []
        self.current_subtitle_language = None
        self.current_subtitle_label = ""
        self.subtitle_cues = []
        self.subtitle_cues_language = None
        self.subtitles_enabled = False
        self.subtitle_loading = False
        self.subtitle_loading_key = None
        self.last_spoken_subtitle_index = -1
        self.subtitle_language_items = {}
        previousButton = CustomButton(self, -1, _("المقطع السابق"), name="controls")
        previousButton.Show() if self.results is not None else previousButton.Hide()
        beginingButton = CustomButton(self, -1, _("بداية المقطع"), name="controls")
        rewindButton = CustomButton(self, -1, _("إرجاع المقطع <"), name="controls")
        playButton = CustomButton(self, -1, _(r"تشغيل\إيقاف"), name="controls")
        forwardButton = CustomButton(self, -1, _("تقديم المقطع >"), name="controls")
        nextButton = CustomButton(self, -1, _("المقطع التالي"), name="controls")
        nextButton.Show() if self.results is not None else nextButton.Hide()
        self._previous_button = previousButton
        self._next_button = nextButton
        self._player_controls = [
            previousButton,
            beginingButton,
            rewindButton,
            playButton,
            forwardButton,
            nextButton,
        ]
        self.suggestions_data = []
        self.suggestions_continuation = None
        self._suggestions_lock = Lock()

        self.suggestions_list = wx.ListBox(
            self, -1, name="suggestions_list", style=wx.LB_SINGLE
        )
        self.suggestions_list.Bind(wx.EVT_SET_FOCUS, self.on_suggestions_set_focus)
        self.suggestions_list.Bind(wx.EVT_CHAR_HOOK, self.on_suggestions_char_hook)
        self.suggestions_list.Bind(wx.EVT_KEY_DOWN, self.on_suggestions_key_down)
        self.suggestions_list.Bind(
            wx.EVT_LISTBOX_DCLICK,
            lambda event: self.on_activate_suggestion(audio_mode=False),
        )
        self.suggestions_list.Bind(
            wx.EVT_CONTEXT_MENU, self.on_suggestions_context_menu
        )
        self.load_more_suggestions_btn = CustomButton(
            self, -1, _("تحميل المزيد من الاقتراحات"), name="controls"
        )
        self.load_more_suggestions_btn.Bind(
            wx.EVT_BUTTON, self.on_load_more_suggestions
        )
        self.load_more_suggestions_btn.Hide()

        sizer = wx.BoxSizer(wx.VERTICAL)
        sizer1 = wx.BoxSizer(wx.HORIZONTAL)
        for control in self._player_controls:
            sizer1.Add(control, 1)
        sizer.AddStretchSpacer(1)
        sizer.Add(self.suggestions_list, 0, wx.EXPAND | wx.ALL, 5)
        sizer.Add(self.load_more_suggestions_btn, 0, wx.ALIGN_CENTER | wx.ALL, 5)
        sizer.Add(sizer1, 0, wx.EXPAND)
        self.SetSizer(sizer)
        apply_theme(self)
        if not self.audio_mode:
            self.SetBackgroundColour(wx.BLACK)
        menuBar = wx.MenuBar()
        trackOptions = wx.Menu()
        downloadMenu = wx.Menu()
        videoSubMenu = wx.Menu()
        mp4Item = videoSubMenu.Append(-1, "mp4")
        mkvItem = videoSubMenu.Append(-1, "mkv")
        downloadMenu.AppendSubMenu(videoSubMenu, _("فيديو"))

        audioMenu = wx.Menu()
        m4aItem = audioMenu.Append(-1, "m4a")
        mp3Item = audioMenu.Append(-1, "mp3")
        wavItem = audioMenu.Append(-1, "wav")
        flacItem = audioMenu.Append(-1, "flac")
        downloadMenu.AppendSubMenu(audioMenu, _("صوت"))

        downloadId = trackOptions.AppendSubMenu(downloadMenu, _("تنزيل")).GetId()
        trackOptions.Enable(downloadId, can_download)
        directDownloadItem = trackOptions.Append(-1, _("التنزيل المباشر...\tctrl+d"))
        directDownloadItem.Enable(can_download)
        self.qualityMenu = wx.Menu()
        self.qualityMenu.Append(-1, _("جاري التحميل...")).Enable(False)
        self.qualitySubMenu = trackOptions.AppendSubMenu(
            self.qualityMenu, _("جودة التشغيل")
        )
        self.audioTracksMenu = wx.Menu()
        self.audioTracksMenu.Append(-1, _("جاري التحميل...")).Enable(False)
        self.audioTracksSubMenu = trackOptions.AppendSubMenu(
            self.audioTracksMenu, _("المسارات الصوتية")
        )
        self.available_audio_tracks = []
        self.current_audio_track_id = None
        self.audio_track_items = {}
        self.chaptersMenu = wx.Menu()
        self.chaptersMenu.Append(-1, _("جاري التحميل...")).Enable(False)
        self.chaptersSubMenu = trackOptions.AppendSubMenu(
            self.chaptersMenu, _("الفصول")
        )
        self.subtitlesMenu = wx.Menu()
        self.subtitlesEnableItem = self.subtitlesMenu.AppendCheckItem(
            -1, _("تشغيل الترجمة")
        )
        self.subtitlesLanguageMenu = wx.Menu()
        self.subtitlesLanguageMenu.Append(-1, _("جاري التحميل...")).Enable(False)
        self.subtitlesMenu.AppendSubMenu(self.subtitlesLanguageMenu, _("لغة الترجمة"))
        trackOptions.AppendSubMenu(self.subtitlesMenu, _("الترجمة"))

        # Sleep timer submenu. Off/15/30/45/60/finish/custom form one consecutive
        # radio group (mutually exclusive), so the screen reader announces which
        # option is active. The separator ends the group; the announce item follows.
        self.sleepTimerMenu = wx.Menu()
        self.sleepOffItem = self.sleepTimerMenu.AppendRadioItem(-1, _("إيقاف"))
        self.sleep15Item = self.sleepTimerMenu.AppendRadioItem(-1, _("‏15 دقيقة"))  # noqa: PLE2502
        self.sleep30Item = self.sleepTimerMenu.AppendRadioItem(-1, _("‏30 دقيقة"))  # noqa: PLE2502
        self.sleep45Item = self.sleepTimerMenu.AppendRadioItem(-1, _("‏45 دقيقة"))  # noqa: PLE2502
        self.sleep60Item = self.sleepTimerMenu.AppendRadioItem(-1, _("‏60 دقيقة"))  # noqa: PLE2502
        self.sleepFinishItem = self.sleepTimerMenu.AppendRadioItem(
            -1, _("إيقاف بعد انتهاء المقطع الحالي")
        )
        self.sleepCustomItem = self.sleepTimerMenu.AppendRadioItem(
            -1, _("مدة مخصصة...")
        )
        self.sleepTimerMenu.AppendSeparator()
        self.sleepAnnounceItem = self.sleepTimerMenu.Append(
            -1, _("الوقت المتبقي لمؤقت النوم\tctrl+shift+s")
        )
        self.sleepOffItem.Check(True)
        trackOptions.AppendSubMenu(self.sleepTimerMenu, _("مؤقت النوم"))

        descriptionItem = trackOptions.Append(-1, _("وصف الفيديو\tctrl+shift+d"))
        commentsItem = trackOptions.Append(-1, _("تعليقات الفيديو\tctrl+shift+m"))
        jumpToTimeItem = trackOptions.Append(-1, _("الانتقال إلى وقت...\tctrl+g"))
        fullScreenItem = trackOptions.Append(-1, _("ملء الشاشة\tf11"))
        equalizerItem = trackOptions.Append(-1, _("المعادل... \tctrl+e"))
        audioOutputDeviceItem = trackOptions.Append(-1, _("جهاز إخراج الصوت...\tf12"))
        self.likeItem = trackOptions.Append(-1, _("إعجاب (L)"))
        self.dislikeItem = trackOptions.Append(-1, _("عدم إعجاب (D)"))
        copyItem = trackOptions.Append(-1, _("نسخ رابط المقطع\tctrl+l"))
        browserItem = trackOptions.Append(-1, _("الفتح من خلال متصفح الإنترنت\tctrl+b"))
        channelItem = trackOptions.Append(-1, _("الانتقال إلى القناة\tctrl+shift+c"))
        subscribeItem = trackOptions.Append(-1, _("Subscribe to Channel\tCtrl+Shift+A"))
        liveBroadcastItem = trackOptions.Append(
            -1, _("Play Live Broadcast\tCtrl+Shift+J")
        )
        settingsItem = trackOptions.Append(-1, _("الإعدادات...\talt+s"))
        self.trackOptionsMenu = trackOptions
        hotKeys = wx.AcceleratorTable(
            [
                (wx.ACCEL_CTRL, ord("D"), directDownloadItem.GetId()),
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("D"), descriptionItem.GetId()),
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("M"), commentsItem.GetId()),
                (wx.ACCEL_CTRL, ord("G"), jumpToTimeItem.GetId()),
                (wx.ACCEL_CTRL, ord("E"), equalizerItem.GetId()),
                (wx.ACCEL_NORMAL, wx.WXK_F11, fullScreenItem.GetId()),
                (wx.ACCEL_NORMAL, wx.WXK_F12, audioOutputDeviceItem.GetId()),
                (wx.ACCEL_CTRL, ord("L"), copyItem.GetId()),
                (wx.ACCEL_CTRL, ord("B"), browserItem.GetId()),
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("C"), channelItem.GetId()),
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("A"), subscribeItem.GetId()),
                (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, ord("J"), liveBroadcastItem.GetId()),
                (wx.ACCEL_ALT, ord("S"), settingsItem.GetId()),
                (
                    wx.ACCEL_CTRL | wx.ACCEL_SHIFT,
                    ord("S"),
                    self.sleepAnnounceItem.GetId(),
                ),
            ]
        )
        self.SetAcceleratorTable(hotKeys)
        menuBar.Append(trackOptions, _("خيارات المقطع"))
        self.SetMenuBar(menuBar)
        self.Bind(wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mp4"), mp4Item)
        self.Bind(wx.EVT_MENU, lambda e: self.onVideoDownload(e, "mkv"), mkvItem)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "m4a"), m4aItem)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "mp3"), mp3Item)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "wav"), wavItem)
        self.Bind(wx.EVT_MENU, lambda e: self.onAudioDownload(e, "flac"), flacItem)
        self.Bind(wx.EVT_MENU, self.onDirect, directDownloadItem)
        self.Bind(wx.EVT_MENU, self.onToggleSubtitles, self.subtitlesEnableItem)
        self.Bind(wx.EVT_MENU, self.onDescription, descriptionItem)
        self.Bind(wx.EVT_MENU, self.onComments, commentsItem)
        self.Bind(wx.EVT_MENU, self.onJumpToTime, jumpToTimeItem)
        self.Bind(wx.EVT_MENU, lambda event: self.toggleFullScreen(), fullScreenItem)
        self.Bind(wx.EVT_MENU, self.onEqualizer, equalizerItem)
        self.Bind(wx.EVT_MENU, self.onAudioOutputDevice, audioOutputDeviceItem)
        self.Bind(wx.EVT_MENU, self.onLike, self.likeItem)
        self.Bind(wx.EVT_MENU, self.onDislike, self.dislikeItem)
        self.Bind(wx.EVT_MENU, self.onCopy, copyItem)
        self.Bind(wx.EVT_MENU, self.onBrowser, browserItem)
        self.Bind(wx.EVT_MENU, self.onOpenChannel, channelItem)
        self.Bind(wx.EVT_MENU, self.on_subscribe_to_channel, subscribeItem)
        self.Bind(wx.EVT_MENU, self.on_play_live_broadcast, liveBroadcastItem)
        self.Bind(wx.EVT_MENU, lambda event: SettingsDialog(self), settingsItem)
        self.Bind(wx.EVT_MENU, lambda e: self.set_sleep_timer(0), self.sleepOffItem)
        self.Bind(wx.EVT_MENU, lambda e: self.set_sleep_timer(15), self.sleep15Item)
        self.Bind(wx.EVT_MENU, lambda e: self.set_sleep_timer(30), self.sleep30Item)
        self.Bind(wx.EVT_MENU, lambda e: self.set_sleep_timer(45), self.sleep45Item)
        self.Bind(wx.EVT_MENU, lambda e: self.set_sleep_timer(60), self.sleep60Item)
        self.Bind(wx.EVT_MENU, self.on_sleep_finish_current, self.sleepFinishItem)
        self.Bind(wx.EVT_MENU, self.on_sleep_custom, self.sleepCustomItem)
        self.Bind(wx.EVT_MENU, self.announce_sleep_remaining, self.sleepAnnounceItem)
        self.Bind(wx.EVT_KEY_DOWN, self.onKeyDown)
        self.Bind(wx.EVT_CHAR_HOOK, self.onCharHook)
        self.Bind(wx.EVT_CONTEXT_MENU, self.onContextMenu)
        self.prev_id = 100
        self.play_pause_id = 150
        self.next_id = 200
        for hot_id in [self.prev_id, self.play_pause_id, self.next_id]:
            self.Bind(wx.EVT_HOTKEY, self.onHot, id=hot_id)
        for control in self.GetChildren():
            if control is self.suggestions_list:
                continue
            control.Bind(wx.EVT_KEY_DOWN, self.onKeyDown)
            control.Bind(wx.EVT_CONTEXT_MENU, self.onContextMenu)
        previousButton.Bind(wx.EVT_BUTTON, lambda event: self.previous())
        beginingButton.Bind(wx.EVT_BUTTON, lambda event: self.beginingAction())
        rewindButton.Bind(wx.EVT_BUTTON, lambda event: self.rewindAction())
        playButton.Bind(wx.EVT_BUTTON, lambda event: self.playAction())
        forwardButton.Bind(wx.EVT_BUTTON, lambda event: self.forwardAction())
        nextButton.Bind(wx.EVT_BUTTON, lambda event: self.next())
        self.Bind(wx.EVT_CLOSE, self.onClose)
        self.Bind(wx.EVT_ACTIVATE, self.onActivate)
        self.Show()
        # Focus the frame, not a control button: a focused wx.Button consumes the
        # space bar to activate itself, which toggles playback a second time on top
        # of onKeyDown and cancels the first toggle out. The frame also keeps focus
        # when the controls are hidden in fullscreen.
        self.SetFocus()
        if stream is None:
            utils.show_error(
                diagnose_extraction_error("No playable stream"), parent=self
            )
            self.closeAction(return_to_parent=replacing is None)
            return
        try:
            # Always register the frame's window handle with mpv, even in audio
            # mode. mpv only reads `wid` at initialization, so if we passed None
            # here an audio-started session could never embed video later: playing
            # a recommendation/track in video mode (which drops `:no-video`) would
            # leave mpv with no window to draw into and it would spawn its own
            # top-level "index.m3u8 - mpv" window outside the app. With the handle
            # set, audio playback still shows nothing (`:no-video` => vid=no) and a
            # later switch to video renders into this frame instead of popping out.
            self.player = Player(
                stream.url,
                self.GetHandle(),
                self,
                options=self._stream_options(stream),
            )
        except Exception as e:
            logger.exception("Failed to initialize media player")
            utils.show_error(diagnose_extraction_error(str(e)), parent=self)
            self.closeAction(return_to_parent=replacing is None)
            return
        self.registerHotKey()
        if config_get("player_fullscreen_default"):
            wx.CallAfter(self.toggleFullScreen, True)
        self.current_audio_track_id = getattr(stream, "audio_track_id", None)
        Thread(target=self.fetch_qualities, daemon=True).start()
        Thread(target=self.fetch_audio_tracks, daemon=True).start()
        Thread(target=self.fetch_chapters, daemon=True).start()
        Thread(target=self.fetch_subtitles, daemon=True).start()
        self.fetch_like_count()
        all_continue = Continue.get_all() or {}
        if not self.is_live and self.url in all_continue and config_get("continue"):
            self.player.media.set_position(all_continue[self.url])
        Thread(target=self.extract_description, daemon=True).start()
        Thread(target=self.fetch_suggestions, daemon=True).start()
        self.history_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_history_timer, self.history_timer)
        self.history_timer.Start(10000)  # 10 seconds
        self._update_discord_presence(is_paused=False)
        self.subtitle_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_subtitle_timer, self.subtitle_timer)
        # Sleep timer (per-window). One-shot wx.Timer; a monotonic deadline drives
        # the "time remaining" announcement.
        self.sleep_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_sleep_timer, self.sleep_timer)
        self.sleep_deadline = None  # time.monotonic() target while armed, else None
        self.sleep_minutes = None  # armed duration in minutes, else None
        self.sleep_finish_current = False  # pause at end of current video, no advance
        self.sponsorblock_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_sponsorblock_timer, self.sponsorblock_timer)
        self._load_sponsorblock_segments(stream)
        watched_seconds = (
            self.player.media.get_time() / 1000
            if self.player.media.get_time() != -1
            else 0
        )
        self._report_watch_history(watched_seconds)
        if getattr(self, "shorts_mode", False):
            self._preload_next_shorts()

    def on_theme_applied(self, theme_name=None):
        if not self.audio_mode:
            self.SetBackgroundColour(wx.BLACK)

    def _resolve_channel(self, stream=None, url=None, index=None):
        channel_name = getattr(stream, "channel_name", "") if stream else ""
        channel_url = getattr(stream, "channel_url", "") if stream else ""
        if channel_url:
            return {"name": channel_name or _("قناة"), "url": channel_url}

        if index is None:
            index = self._find_result_index(url or self.url)

        if index is not None:
            try:
                if hasattr(self.results, "get_channel"):
                    channel = self.results.get_channel(index) or {}
                    channel_name = channel_name or channel.get("name")
                    channel_url = channel.get("url") or ""
                elif isinstance(self.results, list) and 0 <= index < len(self.results):
                    row = self.results[index]
                    channel = row.get("channel") or {}
                    channel_name = (
                        channel_name
                        or row.get("channel_name")
                        or channel.get("name")
                        or row.get("author")
                    )
                    channel_url = row.get("channel_url") or channel.get("url") or ""
            except AttributeError, IndexError, KeyError, TypeError:
                logger.debug(
                    "Could not resolve channel for current media", exc_info=True
                )
        return {"name": channel_name or _("قناة"), "url": channel_url}

    def _find_result_index(self, url):
        if not url or self.results is None:
            return None
        try:
            if hasattr(self.results, "count") and hasattr(self.results, "get_url"):
                for index in range(self.results.count):
                    if self.results.get_url(index) == url:
                        return index
            if isinstance(self.results, list):
                for index, item in enumerate(self.results):
                    if item.get("url") == url:
                        return index
        except Exception:
            logger.debug("Could not find result index for %s", url, exc_info=True)
        return None

    def _history_metadata(self):
        channel = self.current_channel or {}
        return {
            "title": self.title,
            "channel_name": channel.get("name", ""),
            "channel_url": channel.get("url", ""),
            "is_live": self.is_live,
        }

    def _report_watch_history(self, watched_seconds=0):
        try:
            Thread(
                target=utils.update_watch_history,
                args=(self.url, watched_seconds),
                kwargs=self._history_metadata(),
                daemon=True,
            ).start()
        except Exception:
            pass

    def fetch_chapters(self):
        token = self._media_token
        url = self.url
        import logging

        logging.getLogger(__name__).debug(f"Fetching chapters for {url}")
        chapters = utils.get_video_chapters(url)
        logging.getLogger(__name__).debug(f"Fetched {len(chapters)} chapters")
        if self._closing:
            return
        wx.CallAfter(
            self._apply_media_metadata, token, self.populate_chapters_menu, chapters
        )

    def fetch_subtitles(self):
        token = self._media_token
        url = self.url
        subtitles = utils.get_available_subtitles(url)
        if self._closing:
            return
        wx.CallAfter(
            self._apply_media_metadata, token, self.populate_subtitles_menu, subtitles
        )

    def _apply_media_metadata(self, token, callback, value):
        if self.can_update_player_ui() and token is self._media_token:
            callback(value)

    def can_update_player_ui(self):
        try:
            return not self._closing and not self.IsBeingDeleted()
        except RuntimeError:
            return False

    def populate_chapters_menu(self, chapters):
        if not self.can_update_player_ui():
            return
        # Clear existing items
        try:
            for item in self.chaptersMenu.GetMenuItems():
                self.chaptersMenu.DestroyItem(item)

            if not chapters:
                self.chaptersMenu.Append(-1, _("لا توجد فصول متاحة")).Enable(False)
                return

            for chapter in chapters:
                title = chapter.get("title", _("فصل بدون عنوان"))
                time_ms = chapter.get("time_ms", 0)
                time_str = utils.time_formatting(time_ms // 1000)
                label = f"{title} ({time_str})"
                item = self.chaptersMenu.Append(-1, label)
                self.Bind(
                    wx.EVT_MENU,
                    lambda event, t=time_ms, n=title: self.on_seek_to_chapter(t, n),
                    item,
                )
        except RuntimeError:
            logger.debug(
                "Skipping chapter menu update after player close", exc_info=True
            )

    def on_seek_to_chapter(self, time_ms, title):
        if self.player:
            self.player.media.set_time(time_ms)
            time_str = utils.time_formatting(time_ms // 1000)
            speak(_("الانتقال إلى {} في {}").format(title, time_str))

    def populate_subtitles_menu(self, subtitles):
        if not self.can_update_player_ui():
            return
        try:
            for item in self.subtitlesLanguageMenu.GetMenuItems():
                self.subtitlesLanguageMenu.DestroyItem(item)

            self.available_subtitles = list(subtitles or [])
            self.subtitle_language_items = {}

            if not self.available_subtitles:
                self.subtitlesLanguageMenu.Append(-1, _("لا توجد ترجمات متاحة")).Enable(
                    False
                )
                self.current_subtitle_language = None
                self.current_subtitle_label = ""
                self._set_subtitles_enabled(False, announce=False)
                return

            for subtitle in self.available_subtitles:
                label = subtitle.get("label") or subtitle.get("code") or ""
                item = self.subtitlesLanguageMenu.AppendCheckItem(-1, label)
                code = subtitle.get("code")
                self.subtitle_language_items[code] = item
                if code == self.current_subtitle_language:
                    item.Check(True)
                self.Bind(
                    wx.EVT_MENU,
                    lambda event, lang=code: self.onSelectSubtitleLanguage(lang),
                    item,
                )

            selected_available = (
                self.current_subtitle_language in self.subtitle_language_items
            )
            if self.current_subtitle_language and not selected_available:
                self.current_subtitle_language = None
                self.current_subtitle_label = ""
                self._set_subtitles_enabled(False, announce=False)
                return

            if self.subtitles_enabled and self.current_subtitle_language:
                self._load_selected_subtitle_cues()
        except RuntimeError:
            logger.debug(
                "Skipping subtitle menu update after player close", exc_info=True
            )

    def onToggleSubtitles(self, event=None):
        enabled = (
            self.subtitlesEnableItem.IsChecked()
            if hasattr(self.subtitlesEnableItem, "IsChecked")
            else not self.subtitles_enabled
        )
        if not enabled:
            self._set_subtitles_enabled(False)
            return

        if not self.available_subtitles:
            self._check_subtitles_enable_item(False)
            speak(_("لا توجد ترجمات متاحة"))
            return

        if not self.current_subtitle_language:
            if len(self.available_subtitles) == 1:
                self.onSelectSubtitleLanguage(self.available_subtitles[0]["code"])
            else:
                self._check_subtitles_enable_item(False)
                speak(_("اختر لغة الترجمة من القائمة"))
            return

        has_loaded_cues = (
            self.subtitle_cues
            and self.subtitle_cues_language == self.current_subtitle_language
        )
        self._set_subtitles_enabled(True, announce=has_loaded_cues)
        if not has_loaded_cues:
            speak(_("جاري تحميل الترجمة: {}").format(self.current_subtitle_label))
        self._load_selected_subtitle_cues()

    def onSelectSubtitleLanguage(self, language_code):
        subtitle = next(
            (
                subtitle
                for subtitle in self.available_subtitles
                if subtitle.get("code") == language_code
            ),
            None,
        )
        if subtitle is None:
            speak(_("لغة الترجمة غير متاحة"))
            return

        self.current_subtitle_language = language_code
        self.current_subtitle_label = subtitle.get("label") or language_code
        for code, item in self.subtitle_language_items.items():
            item.Check(code == language_code)
        self.subtitle_cues = []
        self.subtitle_cues_language = None
        self.subtitle_loading = False
        self.subtitle_loading_key = None
        self.last_spoken_subtitle_index = -1
        self._set_subtitles_enabled(True, announce=False)
        speak(_("جاري تحميل الترجمة: {}").format(self.current_subtitle_label))
        self._load_selected_subtitle_cues()

    def _set_subtitles_enabled(self, enabled, announce=True):
        self.subtitles_enabled = enabled
        self._check_subtitles_enable_item(enabled)
        if hasattr(self, "subtitle_timer"):
            if enabled and self.subtitle_cues:
                self.subtitle_timer.Start(250)
            else:
                self.subtitle_timer.Stop()
        if announce:
            if enabled:
                label = self.current_subtitle_label or _("الترجمة")
                speak(_("الترجمة مفعلة: {}").format(label))
            else:
                speak(_("الترجمة متوقفة"))

    def _check_subtitles_enable_item(self, checked):
        try:
            self.subtitlesEnableItem.Check(checked)
        except AttributeError:
            pass

    def _load_selected_subtitle_cues(self):
        if (
            not self.subtitles_enabled
            or not self.current_subtitle_language
            or self.subtitle_loading
        ):
            return
        if (
            self.subtitle_cues
            and self.subtitle_cues_language == self.current_subtitle_language
        ):
            self._set_subtitles_enabled(True, announce=False)
            return

        language_code = self.current_subtitle_language
        media_url = self.url
        self.subtitle_loading = True
        self.subtitle_loading_key = (media_url, language_code)

        def _task():
            cues = utils.get_subtitle_cues(media_url, language_code)
            if self._closing:
                return
            wx.CallAfter(self._on_subtitle_cues_loaded, media_url, language_code, cues)

        Thread(target=_task, daemon=True).start()

    def _on_subtitle_cues_loaded(self, media_url, language_code, cues):
        load_key = (media_url, language_code)
        if self.subtitle_loading_key == load_key:
            self.subtitle_loading = False
            self.subtitle_loading_key = None
        if (
            self._closing
            or media_url != self.url
            or language_code != self.current_subtitle_language
            or not self.subtitles_enabled
        ):
            return
        self.subtitle_cues = list(cues or [])
        self.subtitle_cues_language = language_code if self.subtitle_cues else None
        self.last_spoken_subtitle_index = -1
        if not self.subtitle_cues:
            self._set_subtitles_enabled(False, announce=False)
            speak(_("تعذر تحميل نص الترجمة"))
            return
        self._set_subtitles_enabled(True, announce=False)
        speak(_("تم تفعيل الترجمة: {}").format(self.current_subtitle_label))

    def on_subtitle_timer(self, event):
        if not self.subtitles_enabled or not self.subtitle_cues or self.player is None:
            return
        try:
            if self.player.media.get_state() != State.Playing:
                return
            current_ms = self.player.media.get_time()
        except Exception:
            return
        self._speak_due_subtitle(current_ms)

    def _speak_due_subtitle(self, current_ms):
        if current_ms is None or current_ms < 0:
            return
        if self.last_spoken_subtitle_index >= 0:
            last_cue = self.subtitle_cues[self.last_spoken_subtitle_index]
            if current_ms < last_cue["start_ms"]:
                self.last_spoken_subtitle_index = -1

        for index, cue in enumerate(self.subtitle_cues):
            if current_ms < cue["start_ms"]:
                break
            if cue["start_ms"] <= current_ms <= cue["end_ms"]:
                if index != self.last_spoken_subtitle_index:
                    self.last_spoken_subtitle_index = index
                    speak(cue["text"])
                break

    def reset_subtitles_for_media(self):
        self.available_subtitles = []
        self.subtitle_cues = []
        self.subtitle_cues_language = None
        self.subtitle_loading = False
        self.subtitle_loading_key = None
        self.last_spoken_subtitle_index = -1
        self.subtitle_language_items = {}
        if hasattr(self, "subtitle_timer"):
            self.subtitle_timer.Stop()
        try:
            for item in self.subtitlesLanguageMenu.GetMenuItems():
                self.subtitlesLanguageMenu.DestroyItem(item)
            self.subtitlesLanguageMenu.Append(-1, _("جاري التحميل...")).Enable(False)
        except RuntimeError:
            logger.debug(
                "Skipping subtitle menu reset after player close", exc_info=True
            )

    def on_history_timer(self, event):
        try:
            if self.player and self.player.media.get_state() == State.Playing:
                watched_seconds = self.player.media.get_time() / 1000
                if watched_seconds > 0:
                    self._report_watch_history(watched_seconds)
                self._update_discord_presence(is_paused=False)
        except Exception:
            pass

    def _update_discord_presence(self, is_paused=None):
        if not getattr(self, "player", None) or getattr(self, "_closing", False):
            return
        try:
            from integrations import discord_presence

            media = getattr(self.player, "media", None)
            if not media:
                return

            if is_paused is None:
                get_state = getattr(media, "get_state", None)
                if callable(get_state):
                    is_paused = get_state() != State.Playing
                else:
                    is_paused = False

            time_ms = None
            get_time = getattr(media, "get_time", None)
            if callable(get_time):
                try:
                    time_ms = get_time()
                except Exception:
                    time_ms = None

            elapsed_sec = (
                max(0, int(time_ms / 1000))
                if (time_ms is not None and time_ms > 0)
                else 0
            )

            length_ms = None
            get_length = getattr(self.player, "get_length", None)
            if callable(get_length):
                try:
                    length_ms = get_length()
                except Exception:
                    length_ms = None

            duration_sec = (
                max(0, int(length_ms / 1000))
                if (length_ms is not None and length_ms > 0)
                else 0
            )

            raw_channel = getattr(self, "current_channel", None)
            if isinstance(raw_channel, dict):
                channel_name = raw_channel.get("name") or raw_channel.get(
                    "channel_name"
                )
            else:
                channel_name = str(raw_channel) if raw_channel else None

            discord_presence.update_media(
                title=getattr(self, "title", ""),
                channel=channel_name,
                elapsed=elapsed_sec,
                duration=duration_sec,
                is_paused=is_paused,
                url=getattr(self, "url", None),
                audio_mode=getattr(self, "audio_mode", False),
            )
        except Exception:
            logger.debug(
                "Failed to update discord presence from MediaGui", exc_info=True
            )

    def _load_sponsorblock_segments(self, stream):
        self.sponsorblock_segments = []
        self._last_sponsorblock_skip_time = 0
        self._last_sponsorblock_target = None
        token = self._sponsorblock_request = object()
        if not config_get("sponsorblock"):
            return
        if not self.sponsorblock_timer.IsRunning():
            self.sponsorblock_timer.Start(150)
        segments = getattr(stream, "sponsorblock_segments", None)
        if segments is not None:
            self.sponsorblock_segments = filter_skippable_segments(segments)
            return

        url = self.url

        def apply(segments):
            if self.can_update_player_ui() and token is self._sponsorblock_request:
                self.sponsorblock_segments = filter_skippable_segments(segments)

        def fetch():
            try:
                segments = get_sponsorblock_segments(url)
            except Exception:
                logger.debug("Could not fetch SponsorBlock segments", exc_info=True)
                return
            wx.CallAfter(apply, segments)

        Thread(target=fetch, daemon=True).start()

    def on_sponsorblock_timer(self, event):
        if (
            not config_get("sponsorblock")
            or not self.sponsorblock_segments
            or self.player is None
            or self._closing
        ):
            return
        try:
            if self.player.media.get_state() != State.Playing:
                return
            current_ms = self.player.media.get_time()
        except Exception:
            return
        if current_ms is None or current_ms < 0:
            return
        current_sec = current_ms / 1000.0
        self._check_sponsorblock_skip(current_sec)

    def _announce_sponsorblock_skip(self, category=""):
        """Tell the user which kind of segment was just skipped, if enabled."""
        if not should_announce_skips():
            return
        label = category_label(category)
        if label:
            speak(_("تم تخطي مقطع {category}").format(category=label))
        else:
            speak(_("تم تخطي مقطع SponsorBlock"))

    def _check_sponsorblock_skip(self, current_sec):
        if self._last_sponsorblock_target is not None:
            if (
                time.time() - self._last_sponsorblock_skip_time < 1.0
                and current_sec < self._last_sponsorblock_target
            ):
                return
            self._last_sponsorblock_target = None

        match = find_skip_segment(current_sec, self.sponsorblock_segments)
        if match is not None:
            target, category = match
            logger.info("SponsorBlock: skipping at %.2fs to %.2fs", current_sec, target)
            self._last_sponsorblock_skip_time = time.time()
            self._last_sponsorblock_target = target
            self.player.media.set_time(int(target * 1000))
            self._announce_sponsorblock_skip(category)

    def fetch_qualities(self):
        token = self._media_token
        url = self.url
        qualities = utils.get_available_qualities(url, audio_mode=self.audio_mode)
        if self._closing:
            return
        wx.CallAfter(
            self._apply_media_metadata, token, self.populate_quality_menu, qualities
        )

    def fetch_audio_tracks(self):
        token = self._media_token
        url = self.url
        try:
            tracks = utils.get_available_audio_tracks(url, audio_mode=self.audio_mode)
        except Exception:
            logger.debug("Failed to fetch audio tracks", exc_info=True)
            tracks = []
        if self._closing:
            return
        wx.CallAfter(
            self._apply_media_metadata, token, self.populate_audio_tracks_menu, tracks
        )

    def _format_suggestion_display(self, v):
        """Build the screen-reader label for one panel item.

        Handles both related-video items ({title, duration, channel}) and
        mix items ({title, author}).
        """
        title = v.get("title", "")
        duration = v.get("duration", "")
        channel_name = (v.get("channel") or {}).get("name", "") or v.get("author", "")
        parts = [title]
        if duration:
            parts.append(duration)
        if channel_name:
            parts.append(f"{_('بواسطة')} {channel_name}")
        return ", ".join(p for p in parts if p)

    def fetch_suggestions(self, load_more=False):
        target_url = self.url
        # A track refresh in a worker waits until the current page is applied.
        wait_for_page = not load_more and not wx.IsMainThread()
        if not self._suggestions_lock.acquire(blocking=wait_for_page):
            return
        if self._closing or (not self.mix_mode and self.url != target_url):
            self._suggestions_lock.release()
            return
        self._fetch_suggestions(load_more)

    def _fetch_suggestions(self, load_more):
        try:
            if self._closing:
                return
            continuation = self.suggestions_continuation if load_more else None
            if load_more and not continuation:
                return
            if not load_more and not self.suggestions_data:

                def _set_placeholder():
                    if not self or getattr(self, "_closing", False):
                        return
                    if not self.suggestions_data:
                        self.suggestions_list.Set(
                            [_("جاري تحميل الاقتراحات... يرجى الانتظار")]
                        )

                if wx.IsMainThread():
                    _set_placeholder()
                else:
                    wx.CallAfter(_set_placeholder)

            target_url = self.url
            if getattr(self, "mix_mode", False):
                seed = None
                if load_more and isinstance(self.results, list) and self.results:
                    seed = self.results[-1].get("id")
                res = utils.get_mix(
                    self.mix_playlist_id,
                    video_id=seed,
                    continuation=continuation,
                )
            else:
                res = SuggestionsService.fetch_related(
                    target_url, limit=20, continuation=continuation
                )
            if getattr(self, "_closing", False) or (
                not getattr(self, "mix_mode", False) and self.url != target_url
            ):
                return

            videos = res.get("videos", [])
            new_continuation = res.get("continuation")

            def _update_ui():
                if not self or getattr(self, "_closing", False):
                    return
                if not getattr(self, "mix_mode", False) and self.url != target_url:
                    return
                try:
                    self.suggestions_continuation = new_continuation
                    is_mix = getattr(self, "mix_mode", False)

                    if load_more:
                        if is_mix:
                            existing = {
                                item.get("id")
                                for item in self.suggestions_data
                                if isinstance(item, dict)
                            }
                            videos_to_add = [
                                v
                                for v in videos
                                if isinstance(v, dict) and v.get("id") not in existing
                            ]
                        else:
                            videos_to_add = videos
                        had_suggestions = bool(self.suggestions_data)
                        self.suggestions_data.extend(videos_to_add)
                        new_titles = [
                            self._format_suggestion_display(v) for v in videos_to_add
                        ]
                        if new_titles:
                            if had_suggestions:
                                self.suggestions_list.Append(new_titles)
                            else:
                                self.suggestions_list.Set(new_titles)
                                self.suggestions_list.SetSelection(0)
                        if self.IsShown():
                            speak(
                                _("More items loaded: {count}.").format(
                                    count=len(new_titles)
                                ),
                                interrupt=True,
                            )
                    else:
                        self.suggestions_data = list(videos)
                        if is_mix:
                            # In mix mode the panel list IS the playback queue.
                            self.results = self.suggestions_data
                            self.current_index = self._find_result_index(self.url) or 0
                        if not self.suggestions_data:
                            items = [_("لا تتوفر اقتراحات لهذا المقطع")]
                        else:
                            items = [
                                self._format_suggestion_display(v)
                                for v in self.suggestions_data
                            ]
                        self.suggestions_list.Set(items)
                        if (
                            is_mix
                            and self.suggestions_data
                            and 0 <= self.current_index < len(self.suggestions_data)
                        ):
                            self.suggestions_list.SetSelection(self.current_index)

                    self._update_suggestions_load_more()
                except Exception:
                    logger.debug("Could not update suggestions list UI", exc_info=True)

            wx.CallAfter(_update_ui)
        except Exception as e:
            logger.debug(f"Error in fetch_suggestions: {e}", exc_info=True)

            def _set_error():
                if not self or getattr(self, "_closing", False):
                    return
                if not self.suggestions_data:
                    self.suggestions_list.Set([_("تعذر تحميل الاقتراحات")])
                if load_more and self.IsShown():
                    speak(_("تعذر تحميل المزيد"), interrupt=True)

            wx.CallAfter(_set_error)
        finally:
            wx.CallAfter(self._suggestions_lock.release)

    def _update_suggestions_load_more(self):
        if self.IsFullScreen():
            return
        has_more = bool(self.suggestions_continuation)
        if not has_more and self.load_more_suggestions_btn.HasFocus():
            self.suggestions_list.SetFocus()
        self.load_more_suggestions_btn.Show(has_more)
        self.Layout()

    def fetch_like_count(self, *, refresh_rating=True):
        url = self.url
        token = self._media_token
        revision = self._rating_revision

        def apply(info):
            if not self.can_update_player_ui() or token is not self._media_token:
                return
            likes = info.get("likes")
            if likes is not None:
                self.like_count = likes
            if (
                refresh_rating
                and not self.rating_request_pending
                and revision == self._rating_revision
            ):
                self.rating = info.get("rating")

        def fetch():
            wx.CallAfter(apply, utils.get_video_like_info(url))

        Thread(target=fetch, daemon=True).start()

    def populate_quality_menu(self, qualities):
        if not self.can_update_player_ui():
            return
        # Clear existing items
        try:
            for item in self.qualityMenu.GetMenuItems():
                self.qualityMenu.DestroyItem(item)

            self.quality_items = {}
            if not qualities:
                self.qualityMenu.Append(-1, _("لا توجد جودات متاحة")).Enable(False)
                return

            for q in qualities:
                label = f"{q}{_('ك.ب/ث')}" if self.audio_mode else f"{q}{_('ب')}"
                item = self.qualityMenu.AppendCheckItem(-1, label)
                self.quality_items[q] = item
                if q == self.current_quality:
                    item.Check(True)
                self.Bind(
                    wx.EVT_MENU, lambda event, h=q: self.on_change_quality(h), item
                )
        except RuntimeError:
            logger.debug(
                "Skipping quality menu update after player close", exc_info=True
            )

    def on_change_quality(self, height):
        label = f"{height}{_('ك.ب/ث')}" if self.audio_mode else f"{height}{_('ب')}"
        speak(_("جاري تغيير الجودة إلى {}").format(label))
        token = self._stream_switch_request = object()
        track_request = self._track_request_id
        url = self.url
        audio_mode = self.audio_mode
        audio_track_id = self.current_audio_track_id

        def update_player(new_stream):
            if (
                not self.can_update_player_ui()
                or self.player is None
                or token is not self._stream_switch_request
                or track_request != self._track_request_id
            ):
                return
            if self.defer_playback_update(update_player, new_stream):
                return
            if new_stream is None:
                speak(_("تعذر تغيير الجودة"))
            else:
                self._replace_stream(new_stream)
                self.current_quality = height
            for quality, item in self.quality_items.items():
                item.Check(quality == self.current_quality)

        def resolve():
            try:
                stream = utils.get_specific_quality_stream(
                    url, height, audio_mode=audio_mode, audio_track_id=audio_track_id
                )
            except Exception:
                logger.debug("Could not resolve replacement quality", exc_info=True)
                stream = None
            wx.CallAfter(update_player, stream)

        Thread(target=resolve, daemon=True).start()

    def _replace_stream(self, stream):
        media = self.player.media
        position = media.get_position()
        was_paused = media.get_state() == State.Paused
        self.player.set_media(stream.url, self._stream_options(stream))
        media.play()
        if position >= 0:
            media.set_position(position)
        if was_paused:
            media.pause()

    def _stream_options(self, stream):
        options = []
        ua = (getattr(stream, "headers", None) or {}).get("User-Agent")
        if ua:
            options.append(f":http-user-agent={ua}")
        if getattr(stream, "audio_url", None):
            options.append(f":input-slave={stream.audio_url}")
        if self.audio_mode:
            options.append(":no-video")
        if getattr(self, "shorts_mode", False):
            options.append("loop-file=inf")
        return options

    def populate_audio_tracks_menu(self, tracks):
        if not self.can_update_player_ui():
            return
        try:
            for item in self.audioTracksMenu.GetMenuItems():
                self.audioTracksMenu.DestroyItem(item)

            self.available_audio_tracks = list(tracks or [])
            self.audio_track_items = {}

            if not self.available_audio_tracks and self.player:
                player_tracks = self.player.get_audio_tracks()
                if player_tracks:
                    for tr in player_tracks:
                        tr_id = str(tr.get("id"))
                        title = tr.get("title") or ""
                        lang = tr.get("lang") or ""
                        name = utils.get_language_display_name(lang, title)
                        label = (
                            f"{name} ({lang})"
                            if lang and name != lang
                            else (name or f"Track {tr_id}")
                        )
                        self.available_audio_tracks.append(
                            {
                                "id": tr_id,
                                "mpv_id": tr_id,
                                "lang": lang,
                                "label": label,
                                "name": name,
                                "selected": tr.get("selected", False),
                            }
                        )

            if not self.available_audio_tracks:
                self.audioTracksMenu.Append(-1, _("لا توجد مسارات صوتية متاحة")).Enable(
                    False
                )
                return

            selected_track_id = self.current_audio_track_id
            if selected_track_id is None:
                sel_track = next(
                    (t for t in self.available_audio_tracks if t.get("selected")),
                    next(
                        (
                            t
                            for t in self.available_audio_tracks
                            if t.get("is_original")
                        ),
                        self.available_audio_tracks[0],
                    ),
                )
                selected_track_id = sel_track["id"]
                self.current_audio_track_id = selected_track_id

            for track in self.available_audio_tracks:
                track_id = track["id"]
                label = track.get("label") or track.get("name") or str(track_id)
                item = self.audioTracksMenu.AppendCheckItem(-1, label)
                self.audio_track_items[track_id] = item
                if track_id == selected_track_id:
                    item.Check(True)
                if hasattr(self, "Bind"):
                    self.Bind(
                        wx.EVT_MENU,
                        lambda event, t=track: self.on_change_audio_track(t),
                        item,
                    )
        except RuntimeError:
            logger.debug(
                "Skipping audio tracks menu update after player close",
                exc_info=True,
            )

    def on_change_audio_track(self, track):
        if not self.player or self._closing:
            return
        track_id = track.get("id")
        label = track.get("label") or track.get("name") or str(track_id)
        if track_id == self.current_audio_track_id:
            speak(_("المسار الصوتي {name} محدد بالفعل").format(name=label))
            return

        speak(_("جاري التبديل إلى المسار الصوتي: {name}").format(name=label))
        track_url = track.get("url")
        lang = track.get("lang") or ""
        player = self.player
        token = self._stream_switch_request = object()
        track_request = self._track_request_id
        url = self.url
        quality = self.current_quality
        audio_mode = self.audio_mode

        def is_current():
            return (
                not self._closing
                and player is self.player
                and token is self._stream_switch_request
                and track_request == self._track_request_id
            )

        def finish(switched, replacement):
            if not is_current() or not self.can_update_player_ui():
                return
            if self.defer_playback_update(finish, switched, replacement):
                return
            if replacement is not None:
                self._replace_stream(replacement)
                switched = True
            if switched:
                self.current_audio_track_id = track_id
                speak(_("تم التبديل إلى المسار الصوتي: {name}").format(name=label))
            else:
                speak(_("تعذر تغيير المسار الصوتي"))
            for tid, item in self.audio_track_items.items():
                item.Check(tid == self.current_audio_track_id)

        def switch():
            if not is_current():
                return
            switched = False
            replacement = None
            try:
                if "mpv_id" in track:
                    switched = player.set_audio_track(track["mpv_id"])
                elif track_url:
                    existing = next(
                        (
                            item
                            for item in player.get_audio_tracks()
                            if item.get("external-filename") == track_url
                        ),
                        None,
                    )
                    if existing and is_current():
                        switched = player.set_audio_track(existing["id"])
                    if not switched and is_current():
                        switched = player.add_audio_track(
                            track_url, select=True, title=label, lang=lang
                        )
                    if not switched and is_current():
                        replacement = utils.get_specific_quality_stream(
                            url, quality, audio_mode=audio_mode, audio_track_id=track_id
                        )
            except Exception:
                logger.debug("Could not switch audio track", exc_info=True)
            wx.CallAfter(finish, switched, replacement)

        Thread(target=switch, daemon=True).start()

    def _download_media(
        self, format_type, url, dlg, path=None, quality=None, title=None
    ):
        from download_handler.downloader import start_media_download

        start_media_download(
            url,
            format_type,
            self,
            path=path,
            title=title or self.title,
            quality=quality,
            folder=False,
        )

    @has_player
    def playAction(self):
        state = self.player.media.get_state()
        if state in (State.NothingSpecial, State.Stopped, State.Ended, State.Error):
            if state == State.Ended:
                self.player.media.set_position(0.0)
            self.player.media.play()
            self._update_discord_presence(is_paused=False)
        elif state in (State.Playing, State.Paused):
            if not self.is_live:
                self.player.media.pause()
                self._update_discord_presence(is_paused=(state == State.Playing))
            else:
                self.player.media.stop()
                self._update_discord_presence(is_paused=True)

    @has_player
    def forwardAction(self):
        position = self.player.media.get_position()
        self.player.media.set_position(position + self.player.seek(self.seek))
        self._update_discord_presence()

    @has_player
    def rewindAction(self):
        position = self.player.media.get_position()
        self.player.media.set_position(position - self.player.seek(self.seek))
        self._update_discord_presence()

    @has_player
    def set_position(self, key):
        step = int(chr(key)) / 10
        self.player.media.set_position(step)
        speak(_("الوقت المنقضي: {}").format(self.player.get_elapsed()))
        self._update_discord_presence()

    @has_player
    def beginingAction(self):
        self.player.media.set_position(0.0)
        speak(_("بداية المقطع"))
        if self.player.media.get_state() in (
            State.NothingSpecial,
            State.Stopped,
            State.Ended,
        ):
            self.player.media.play()
        self._update_discord_presence()

    @has_player
    def seek_to_seconds(self, seconds, label=None):
        try:
            seconds = max(0, int(seconds))
        except TypeError, ValueError:
            speak(_("صيغة الوقت غير صحيحة"))
            return False

        milliseconds = seconds * 1000
        self.player.media.set_time(milliseconds)
        self.last_spoken_subtitle_index = -1
        label = label or format_timecode(seconds)
        speak(_("الانتقال إلى {}").format(label))
        self._update_discord_presence()
        return True

    @has_player
    def seek_to_timecode(self, value):
        seconds = parse_timecode(value)
        if seconds is None:
            speak(_("صيغة الوقت غير صحيحة. استخدم مثلًا 2:47 أو 1:02:03"))
            return False
        return self.seek_to_seconds(seconds, format_timecode(seconds))

    @has_player
    def onJumpToTime(self, event=None):
        current_value = ""
        try:
            current_ms = self.player.media.get_time()
            if current_ms >= 0:
                current_value = format_timecode(current_ms // 1000)
        except Exception:
            current_value = ""

        dlg = wx.TextEntryDialog(
            self,
            _("أدخل الوقت بصيغة 2:47 أو 1:02:03"),
            _("الانتقال إلى وقت"),
            current_value,
        )
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            self.seek_to_timecode(dlg.GetValue())
        finally:
            dlg.Destroy()

    def onActivate(self, event):
        if getattr(self, "_closing", False):
            event.Skip()
            return
        if event.GetActive():
            # Return focus to the video canvas (the frame itself) on window activation
            # (such as when switching back via Alt+Tab) instead of wxWidgets defaulting
            # to focusing the first focusable child control (self.suggestions_list).
            self.SetFocus()
            wx.CallAfter(self._ensure_canvas_focus)
            return
        event.Skip()

    def _ensure_canvas_focus(self):
        try:
            if not self or getattr(self, "_closing", False):
                return
            self.SetFocus()
        except RuntimeError:
            pass

    def onClose(self, event):
        self.closeAction()

    def _get_first_visible_player_control(self):
        for control in getattr(self, "_player_controls", []):
            if control.IsShown():
                return control
        return None

    def on_suggestions_set_focus(self, event):
        event.Skip()
        if (
            self.suggestions_list.GetCount() > 0
            and self.suggestions_list.GetSelection() == wx.NOT_FOUND
        ):
            self.suggestions_list.SetSelection(0)

    def on_load_more_suggestions(self, event=None):
        if (
            self._closing
            or not self.suggestions_continuation
            or not self._suggestions_lock.acquire(blocking=False)
        ):
            return
        speak(_("جاري تحميل المزيد من النتائج"), interrupt=True)
        Thread(target=self._fetch_suggestions, args=(True,), daemon=True).start()

    def on_activate_suggestion(self, audio_mode=False, index=None):
        if index is None:
            idx = self.suggestions_list.GetSelection()
        else:
            idx = index
        if idx == wx.NOT_FOUND or not (0 <= idx < len(self.suggestions_data)):
            return
        if not getattr(self, "mix_mode", False):
            # In mix mode the panel already is the queue; don't switch into
            # the generic suggestions queue mode.
            self._suggestions_mode = True
        self.results = self.suggestions_data
        self.current_index = idx
        self._previous_button.Show(True)
        self._next_button.Show(True)
        self.Layout()
        self.audio_mode = audio_mode
        self.changeTrack(idx)

    def create_suggestions_context_menu(self, idx):
        if idx == wx.NOT_FOUND or not (0 <= idx < len(self.suggestions_data)):
            return None

        video = self.suggestions_data[idx]
        video_url = video.get("url") or (
            f"https://www.youtube.com/watch?v={video.get('id')}"
            if video.get("id")
            else ""
        )
        video_title = video.get("title", "")
        channel = video.get("channel") or {}
        channel_name = channel.get("name", "")
        channel_url = channel.get("url", "")

        menu = wx.Menu()
        play_item = menu.Append(-1, _("تشغيل"))
        play_audio_item = menu.Append(-1, _("التشغيل كمقطع صوتي"))

        download_menu = wx.Menu()
        video_sub_menu = wx.Menu()
        mp4_item = video_sub_menu.Append(-1, "mp4")
        mkv_item = video_sub_menu.Append(-1, "mkv")
        download_menu.AppendSubMenu(video_sub_menu, _("فيديو"))

        audio_sub_menu = wx.Menu()
        m4a_item = audio_sub_menu.Append(-1, "m4a")
        mp3_item = audio_sub_menu.Append(-1, "mp3")
        wav_item = audio_sub_menu.Append(-1, "wav")
        flac_item = audio_sub_menu.Append(-1, "flac")
        download_menu.AppendSubMenu(audio_sub_menu, _("صوت"))

        download_item = menu.AppendSubMenu(download_menu, _("تنزيل"))
        can_dl = getattr(self, "can_download", True)
        download_item.Enable(can_dl)

        direct_download_item = menu.Append(-1, _("التنزيل المباشر..."))
        direct_download_item.Enable(can_dl)

        copy_link_item = menu.Append(-1, _("نسخ رابط المقطع"))
        channel_item = menu.Append(-1, _("الانتقال إلى القناة"))
        browser_item = menu.Append(-1, _("الفتح من خلال متصفح الإنترنت"))

        self.Bind(
            wx.EVT_MENU,
            lambda e: self.on_activate_suggestion(audio_mode=False, index=idx),
            play_item,
        )
        self.Bind(
            wx.EVT_MENU,
            lambda e: self.on_activate_suggestion(audio_mode=True, index=idx),
            play_audio_item,
        )

        def _on_dl_video(fmt):
            if not utils.check_yt_dlp(self):
                return
            loading = LoadingDialog(
                self,
                _("جاري جلب الجودات المتاحة..."),
                utils.get_available_qualities,
                video_url,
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
            dlg = DownloadProgress(wx.GetApp().GetTopWindow(), video_title)
            self._download_media(
                fmt, video_url, dlg, path=self.path, quality=quality, title=video_title
            )

        def _on_dl_audio(fmt):
            dlg = DownloadProgress(wx.GetApp().GetTopWindow(), video_title)
            self._download_media(fmt, video_url, dlg, path=self.path, title=video_title)

        def _on_direct(e):
            dlg = DownloadProgress(wx.GetApp().GetTopWindow(), video_title)
            self._download_media(
                int(config_get("defaultformat")),
                video_url,
                dlg,
                path=self.path,
                title=video_title,
            )

        def _on_copy(e):
            utils.copy_to_clipboard(video_url)

        def _on_channel(e):
            if not channel_url:
                speak(_("رابط القناة غير متوفر"))
                return
            from gui.channel_dialog import ChannelDialog

            ChannelDialog(self, channel_url, channel_name or _("قناة"))

        def _on_browser(e):
            webbrowser.open(video_url)

        self.Bind(wx.EVT_MENU, lambda e: _on_dl_video("mp4"), mp4_item)
        self.Bind(wx.EVT_MENU, lambda e: _on_dl_video("mkv"), mkv_item)
        self.Bind(wx.EVT_MENU, lambda e: _on_dl_audio("m4a"), m4a_item)
        self.Bind(wx.EVT_MENU, lambda e: _on_dl_audio("mp3"), mp3_item)
        self.Bind(wx.EVT_MENU, lambda e: _on_dl_audio("wav"), wav_item)
        self.Bind(wx.EVT_MENU, lambda e: _on_dl_audio("flac"), flac_item)
        self.Bind(wx.EVT_MENU, _on_direct, direct_download_item)
        self.Bind(wx.EVT_MENU, _on_copy, copy_link_item)
        self.Bind(wx.EVT_MENU, _on_channel, channel_item)
        self.Bind(wx.EVT_MENU, _on_browser, browser_item)

        return menu

    def on_suggestions_context_menu(self, event=None):
        if not self.suggestions_data:
            return
        idx = self.suggestions_list.GetSelection()
        if idx == wx.NOT_FOUND or not (0 <= idx < len(self.suggestions_data)):
            return
        menu = self.create_suggestions_context_menu(idx)
        if menu:
            self.suggestions_list.PopupMenu(menu)
            menu.Destroy()

    def on_suggestions_char_hook(self, event):
        key_code = event.GetKeyCode()
        if key_code == wx.WXK_ESCAPE:
            self.SetFocus()
            return
        if key_code == wx.WXK_TAB and event.ShiftDown():
            self.SetFocus()
            return
        if key_code == wx.WXK_TAB and not event.ShiftDown():
            target = (
                self.load_more_suggestions_btn
                if self.load_more_suggestions_btn.IsShown()
                else self._get_first_visible_player_control()
            )
            if target:
                target.SetFocus()
                return
        if key_code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if event.ControlDown():
                self.on_activate_suggestion(audio_mode=True)
            else:
                self.on_activate_suggestion(audio_mode=False)
            return
        if self._is_context_menu_key(event):
            self.on_suggestions_context_menu(event)
            return
        if key_code == wx.WXK_END and not event.HasAnyModifiers():
            self.on_load_more_suggestions()
        event.Skip()

    def on_suggestions_key_down(self, event):
        key_code = event.GetKeyCode()
        if key_code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if event.ControlDown():
                self.on_activate_suggestion(audio_mode=True)
            else:
                self.on_activate_suggestion(audio_mode=False)
            return
        if (
            event.ControlDown()
            and not event.ShiftDown()
            and not event.AltDown()
            and (
                event.GetKeyCode() in (ord("B"), ord("b"))
                or event.GetUnicodeKey() in (ord("B"), ord("b"))
            )
        ):
            event.Skip(False)
            self.onBrowser(event)
            return
        event.Skip()

    def onCharHook(self, event):
        key_code = event.GetKeyCode()
        focused = self.FindFocus()

        if focused == self.suggestions_list and (
            key_code
            in (
                wx.WXK_ESCAPE,
                wx.WXK_TAB,
                wx.WXK_RETURN,
                wx.WXK_NUMPAD_ENTER,
            )
            or self._is_context_menu_key(event)
        ):
            self.on_suggestions_char_hook(event)
            return

        if key_code == wx.WXK_ESCAPE:
            self.closeAction()
            return

        if key_code == wx.WXK_TAB:
            if not event.ShiftDown():
                if focused == self:
                    if self.suggestions_list.IsShown():
                        self.suggestions_list.SetFocus()
                        return
                elif focused == self.load_more_suggestions_btn:
                    first_ctrl = self._get_first_visible_player_control()
                    if first_ctrl:
                        first_ctrl.SetFocus()
                        return
            else:
                if focused == self.load_more_suggestions_btn:
                    self.suggestions_list.SetFocus()
                    return
                elif focused and focused == self._get_first_visible_player_control():
                    target = (
                        self.load_more_suggestions_btn
                        if self.load_more_suggestions_btn.IsShown()
                        else self.suggestions_list
                    )
                    if target and target.IsShown():
                        target.SetFocus()
                        return

        if self._is_context_menu_key(event):
            event.Skip(False)
            self.onContextMenu(event)
            return
        event.Skip()

    def closeAction(self, *, return_to_parent=True):
        if self._closing:
            return
        self._closing = True
        self._deferred_playback_updates = None
        if hasattr(self, "history_timer"):
            try:
                self.history_timer.Stop()
            except Exception:
                logger.debug("Could not stop history timer during close", exc_info=True)
        if hasattr(self, "subtitle_timer"):
            try:
                self.subtitle_timer.Stop()
            except Exception:
                logger.debug(
                    "Could not stop subtitle timer during close", exc_info=True
                )
        if hasattr(self, "sponsorblock_timer"):
            try:
                self.sponsorblock_timer.Stop()
            except Exception:
                logger.debug(
                    "Could not stop sponsorblock timer during close", exc_info=True
                )
        if hasattr(self, "sleep_timer"):
            try:
                self.sleep_timer.Stop()
            except Exception:
                logger.debug("Could not stop sleep timer during close", exc_info=True)
        # Prevent a late in-flight Player.reset thread from acting on this window.
        self.sleep_finish_current = False
        player = self.player
        self.player = None
        if player is not None:
            try:
                position = player.media.get_position()
                all_continue = Continue.get_all() or {}
                if position in (0.0, -1) and self.url in all_continue:
                    Continue.remove_continue(self.url)
                elif self.url in all_continue:
                    Continue.update(self.url, position)
                else:
                    Continue.new_continue(self.url, position)
            except Exception:
                logger.debug(
                    "Could not save playback position during close", exc_info=True
                )

            # Final history update
            try:
                watched_seconds = player.media.get_time() / 1000
                if watched_seconds > 0:
                    self._report_watch_history(watched_seconds)
            except Exception:
                pass

            player.close()
        if not return_to_parent:
            self.Destroy()
            return

        parent = self.GetParent()
        if parent is not None:
            try:
                parent.Show()
            except Exception:
                logger.debug("Could not show parent after media close", exc_info=True)
            focus = getattr(self, "_return_focus", None)
            if focus:
                wx.CallAfter(restore_focus_in, parent, focus)

        try:
            from integrations import discord_presence

            discord_presence.update_idle()
        except Exception:
            pass

        suspended_player = getattr(self, "_suspended_player", None)
        if suspended_player is not None:
            self._unregister_media_hotkeys()
            previous, was_playing = suspended_player
            previous.resume_after_live_broadcast(was_playing)
        self.Destroy()

    def registerHotKey(self):
        self.RegisterHotKey(self.prev_id, 0, wx.WXK_MEDIA_PREV_TRACK)
        self.RegisterHotKey(self.play_pause_id, 0, wx.WXK_MEDIA_PLAY_PAUSE)
        self.RegisterHotKey(self.next_id, 0, wx.WXK_MEDIA_NEXT_TRACK)

    def _unregister_media_hotkeys(self):
        for hotkey_id in (self.prev_id, self.play_pause_id, self.next_id):
            self.UnregisterHotKey(hotkey_id)

    def suspend_for_live_broadcast(self):
        self._deferred_playback_updates = []
        media = self.player.media
        was_playing = media.get_state() in (
            State.Playing,
            State.Opening,
            State.Buffering,
        )
        if was_playing:
            media.pause(True)
        self._unregister_media_hotkeys()
        return was_playing

    def resume_after_live_broadcast(self, was_playing):
        if not self.can_update_player_ui() or self.player is None:
            return
        deferred_updates = self._deferred_playback_updates
        self._deferred_playback_updates = None
        self.registerHotKey()
        media = self.player.media
        if was_playing and media.get_state() in (
            State.Paused,
            State.Opening,
            State.Buffering,
        ):
            try:
                media.play()
            except Exception as error:
                logger.exception("Failed to resume media after live broadcast")
                speak(diagnose_extraction_error(str(error)), interrupt=True)
        self._update_discord_presence()
        for update, args in deferred_updates or ():
            wx.CallAfter(update, *args)

    def defer_playback_update(self, update, *args):
        deferred_updates = getattr(self, "_deferred_playback_updates", None)
        if deferred_updates is None:
            return False
        deferred_updates.append((update, args))
        return True

    def onHot(self, event):
        if getattr(self, "_deferred_playback_updates", None) is not None:
            return
        if event.Id == self.prev_id:
            self.previous()
        elif event.Id == self.play_pause_id:
            self.playAction()
        elif event.Id == self.next_id:
            self.next()

    def onContextMenu(self, event=None):
        if hasattr(self, "trackOptionsMenu"):
            if (
                hasattr(self, "audioTracksMenu")
                and not self.available_audio_tracks
                and self.player
            ):
                p_tracks = self.player.get_audio_tracks()
                if p_tracks:
                    self.populate_audio_tracks_menu([])
            self.PopupMenu(self.trackOptionsMenu)

    def toggleRepeatTracks(self, event=None):
        if config_get("repeatTracks"):
            config_set("repeatTracks", False)
            speak(_("التكرار متوقف"))
            return

        config_set("repeatTracks", True)
        config_set("autonext", False)
        speak(_("التكرار مفعل"))

    def toggleAutoNext(self, event=None):
        if config_get("autonext"):
            config_set("autonext", False)
            speak(_("تشغيل المقطع التالي تلقائيًا متوقف"))
            return

        config_set("autonext", True)
        config_set("repeatTracks", False)
        speak(_("تشغيل المقطع التالي تلقائيًا مفعل"))

    def set_sleep_timer(self, minutes):
        """Arm or disarm a duration-based sleep timer. ``minutes == 0`` disarms."""
        self.sleep_finish_current = False
        if self.sleep_timer.IsRunning():
            self.sleep_timer.Stop()
        if not minutes:
            self.sleep_deadline = None
            self.sleep_minutes = None
            self._sync_sleep_menu()
            speak(_("تم إيقاف مؤقت النوم"))
            return
        minutes = int(minutes)
        ms = minutes * 60 * 1000
        self.sleep_minutes = minutes
        self.sleep_deadline = time.monotonic() + ms / 1000.0
        self.sleep_timer.StartOnce(ms)
        config_set("sleep_timer_last_minutes", minutes)
        self._sync_sleep_menu()
        speak(_("مؤقت النوم: {}").format(utils.time_formatting(minutes * 60)))

    def on_sleep_finish_current(self, event=None):
        if self.sleep_timer.IsRunning():
            self.sleep_timer.Stop()
        self.sleep_deadline = None
        self.sleep_minutes = None
        self.sleep_finish_current = True
        self._sync_sleep_menu()
        speak(_("سيتم الإيقاف بعد انتهاء المقطع الحالي"))

    def on_sleep_custom(self, event=None):
        default_minutes = 30
        try:
            default_minutes = int(config_get("sleep_timer_last_minutes"))
        except TypeError, ValueError:
            pass
        dialog = SleepTimerDialog(self, max(1, default_minutes))
        try:
            if dialog.ShowModal() == wx.ID_OK:
                minutes = dialog.get_minutes()
                if minutes and minutes > 0:
                    self.set_sleep_timer(minutes)
                    return
            # Cancelled or invalid: leave state unchanged, restore the radio check.
            self._sync_sleep_menu()
        finally:
            dialog.Destroy()

    def on_sleep_timer(self, event=None):
        """One-shot expiry handler; runs on the GUI thread."""
        self.sleep_deadline = None
        self.sleep_minutes = None
        self._sync_sleep_menu()
        self._sleep_pause_now()

    @has_player
    def _sleep_pause_now(self):
        # Guaranteed pause: act only if actually playing (never a blind toggle).
        try:
            if self.player.media.get_state() != State.Playing:
                return
            if self.is_live:
                self.player.media.stop()  # mirrors playAction for live streams
            else:
                self.player.media.pause()  # toggle, gated so Playing -> Paused only
        except Exception:
            logger.debug("Sleep timer could not pause playback", exc_info=True)
            return
        speak(_("انتهى مؤقت النوم. تم إيقاف التشغيل"))
        self._update_discord_presence(is_paused=True)

    def announce_sleep_remaining(self, event=None):
        if self.sleep_finish_current:
            speak(_("مؤقت النوم مضبوط للإيقاف بعد انتهاء المقطع الحالي"))
            return
        if self.sleep_deadline is None:
            speak(_("مؤقت النوم غير مفعل"))
            return
        remaining = max(0, int(self.sleep_deadline - time.monotonic()))
        speak(
            _("الوقت المتبقي لمؤقت النوم: {}").format(utils.time_formatting(remaining))
        )

    def _sync_sleep_menu(self):
        """Reflect the current sleep-timer state in the radio group."""
        if self.sleep_finish_current:
            self.sleepFinishItem.Check(True)
            return
        if self.sleep_minutes is None:
            self.sleepOffItem.Check(True)
            return
        presets = {
            15: self.sleep15Item,
            30: self.sleep30Item,
            45: self.sleep45Item,
            60: self.sleep60Item,
        }
        presets.get(self.sleep_minutes, self.sleepCustomItem).Check(True)

    def _on_sleep_finish_reached(self):
        """Called via wx.CallAfter from Player.reset when finish-current fires."""
        self.sleep_finish_current = False
        self._sync_sleep_menu()
        speak(_("انتهى المقطع. تم الإيقاف بسبب مؤقت النوم"))

    def _is_context_menu_key(self, event):
        key = event.GetKeyCode()
        f10_key = getattr(wx, "WXK_F10", None)
        if isinstance(f10_key, int) and key == f10_key and event.ShiftDown():
            return True
        for key_name in ("WXK_MENU", "WXK_WINDOWS_MENU"):
            key_code = getattr(wx, key_name, None)
            if isinstance(key_code, int) and key == key_code:
                return True
        return False

    def onLike(self, event=None):
        if self.rating == "like":
            action = "remove_like"
            msg = _("تمت إزالة التقييم")
            new_rating = None
        else:
            action = "like"
            msg = _("تم الإعجاب")
            new_rating = "like"

        self._submit_rating_change(action, new_rating, msg)

    def onDislike(self, event=None):
        if self.rating == "dislike":
            action = "remove_like"
            msg = _("تمت إزالة التقييم")
            new_rating = None
        else:
            action = "dislike"
            msg = _("تم عدم الإعجاب")
            new_rating = "dislike"

        self._submit_rating_change(action, new_rating, msg)

    def _submit_rating_change(self, action, new_rating, success_message):
        if self.rating_request_pending:
            speak(_("جاري تحديث التقييم"))
            return

        if self._closing:
            return
        token = self._media_token
        url = self.url
        error = utils.validate_video_reaction(self)
        if self._closing or token is not self._media_token:
            return
        if error:
            speak(error, interrupt=True)
            return

        cookies_path = config_get("cookiespath") or ""
        self.rating_request_pending = True
        self._rating_revision += 1
        speak(_("جاري تحديث التقييم"), interrupt=True)

        def apply(result):
            if not self.can_update_player_ui() or token is not self._media_token:
                return
            self.rating_request_pending = False
            if result.get("success"):
                self.rating = new_rating
                speak(success_message, interrupt=True)
                self.fetch_like_count(refresh_rating=False)
            else:
                speak(result.get("error") or _("تعذر تحديث التقييم"), interrupt=True)

        def submit():
            wx.CallAfter(
                apply, utils.like_video(url, action, cookies_path=cookies_path)
            )

        Thread(target=submit, daemon=True).start()

    def onKeyDown(self, event):
        event.Skip()
        if self._is_context_menu_key(event):
            event.Skip(False)
            self.onContextMenu(event)
        elif event.GetKeyCode() in (wx.WXK_SPACE, wx.WXK_PAUSE):
            # Consume the key so a control button that has focus (after a mouse
            # click, say) does not also activate and undo the toggle.
            event.Skip(False)
            self.playAction()
        elif event.GetKeyCode() == wx.WXK_RIGHT and not event.HasAnyModifiers():
            self.forwardAction()
        elif event.GetKeyCode() == wx.WXK_LEFT and not event.HasAnyModifiers():
            self.rewindAction()
        elif event.ControlDown() and event.GetKeyCode() == wx.WXK_RIGHT:
            self.next()
        elif event.ControlDown() and event.GetKeyCode() == wx.WXK_LEFT:
            self.previous()
        elif (
            getattr(self, "shorts_mode", False)
            and event.GetKeyCode() == wx.WXK_UP
            and event.ShiftDown()
        ):
            self.increase_volume()
        elif (
            getattr(self, "shorts_mode", False)
            and event.GetKeyCode() == wx.WXK_DOWN
            and event.ShiftDown()
        ):
            self.decrease_volume()
        elif (
            getattr(self, "shorts_mode", False)
            and event.GetKeyCode() == wx.WXK_UP
            and not event.HasAnyModifiers()
        ):
            self.previous()
        elif (
            getattr(self, "shorts_mode", False)
            and event.GetKeyCode() == wx.WXK_DOWN
            and not event.HasAnyModifiers()
        ):
            self.next()
        elif event.GetKeyCode() == wx.WXK_UP and not event.HasAnyModifiers():
            self.increase_volume()
        elif event.GetKeyCode() == wx.WXK_DOWN and not event.HasAnyModifiers():
            self.decrease_volume()
        elif event.GetKeyCode() == wx.WXK_F12:
            event.Skip(False)
            self.onAudioOutputDevice(event)
        elif event.GetKeyCode() == wx.WXK_F11:
            event.Skip(False)
            self.toggleFullScreen()
        elif (
            event.ControlDown()
            and not event.ShiftDown()
            and event.GetKeyCode() == ord("G")
        ):
            event.Skip(False)
            self.onJumpToTime(event)
        elif (
            event.ControlDown()
            and not event.ShiftDown()
            and not event.AltDown()
            and (
                event.GetKeyCode() in (ord("B"), ord("b"))
                or event.GetUnicodeKey() in (ord("B"), ord("b"))
            )
        ):
            event.Skip(False)
            self.onBrowser(event)
        elif event.GetKeyCode() == ord("L") and not event.HasAnyModifiers():
            event.Skip(False)
            self.onLike()
        elif event.GetKeyCode() == ord("D") and not event.HasAnyModifiers():
            event.Skip(False)
            self.onDislike()
        elif event.ShiftDown() and (
            event.GetKeyCode() in (ord("."), ord(">"))
            or event.GetUnicodeKey() in (ord("."), ord(">"))
        ):
            if self.player is not None:
                rate = round(
                    self.player.media.get_rate() + config_get("playback_speed_step"), 2
                )
                self.player.media.set_rate(rate)
                speak(f"{rate}x")
        elif event.ShiftDown() and (
            event.GetKeyCode() in (ord(","), ord("<"))
            or event.GetUnicodeKey() in (ord(","), ord("<"))
        ):
            if self.player is not None:
                rate = round(
                    self.player.media.get_rate() - config_get("playback_speed_step"), 2
                )
                rate = max(rate, 0.1)
                self.player.media.set_rate(rate)
                speak(f"{rate}x")
        elif event.GetKeyCode() == wx.WXK_HOME:
            self.beginingAction()
        elif event.GetKeyCode() in range(49, 58):
            self.set_position(event.GetKeyCode())
        elif (
            event.ControlDown() and event.ShiftDown() and event.GetKeyCode() == ord("L")
        ):
            self.get_duration()
        elif event.ShiftDown() and event.GetKeyCode() == ord("L"):
            if self.like_count is not None:
                speak(_("{} إعجاب").format(self.like_count))
            else:
                speak(_("معلومات الإعجابات غير متوفرة بعد"))
        elif (
            event.ControlDown() and event.ShiftDown() and event.GetKeyCode() == ord("T")
        ):
            if self.player is not None:
                elapsed = self.player.get_elapsed()
                if elapsed == "":
                    speak(_("جاري جلب المعلومات..."))
                else:
                    speak(_("الوقت المنقضي: {}").format(elapsed))
        elif event.GetKeyCode() in (ord("-"), wx.WXK_NUMPAD_SUBTRACT):
            self.seek -= 1

            self.seek = max(self.seek, 1)

            speak("{} {} {}".format(_("تحريك المقطع"), self.seek, _("ثانية/ثواني")))

            config_set("seek", self.seek)

        elif event.GetKeyCode() in (ord("="), wx.WXK_NUMPAD_ADD):
            self.seek += 1

            self.seek = min(self.seek, 10)

            speak("{} {} {}".format(_("تحريك المقطع"), self.seek, _("ثانية/ثواني")))

            config_set("seek", self.seek)

        elif event.GetKeyCode() == ord("R") and event.ControlDown():
            self.toggleRepeatTracks()

        elif event.GetKeyCode() == ord("R"):
            if self.player is not None:
                remaining = self.player.get_remaining()
                if remaining == "":
                    speak(_("جاري جلب المعلومات..."))
                else:
                    speak(_("المتبقي: {}").format(remaining))

        elif event.GetKeyCode() == ord("E"):
            if self.player is not None:
                elapsed = self.player.get_elapsed()
                if elapsed == "":
                    speak(_("جاري جلب المعلومات..."))
                else:
                    speak(_("المنقضي: {}").format(elapsed))

        elif event.GetKeyCode() == ord("T"):
            if self.player is not None:
                duration = self.player.get_duration()
                if duration == "":
                    speak(_("جاري جلب المعلومات..."))
                else:
                    speak(_("الإجمالي: {}").format(duration))

        elif event.GetKeyCode() == ord("P"):
            if self.player is not None:
                percentage = self.player.get_position_percentage()
                if percentage < 0:
                    speak(_("جاري جلب المعلومات..."))
                else:
                    speak(_("{} بالمائة").format(percentage))

        elif event.GetKeyCode() == ord("N"):
            self.toggleAutoNext()

        elif event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.toggleFullScreen()

        elif event.GetKeyCode() == wx.WXK_ALT:
            if self.IsFullScreen():
                self.toggleFullScreen(False)

        elif event.GetKeyCode() == wx.WXK_ESCAPE:
            self.closeAction()

    @has_player
    def get_duration(self):
        duration = self.player.get_duration()
        if duration == "":
            speak(_("جاري جلب المعلومات..."))
        else:
            speak(_("المدة: {}").format(duration))

    @has_player
    def increase_volume(self):
        self.player.volume = self.player.volume + 5 if self.player.volume < 350 else 350
        self.player.media.audio_set_volume(self.player.volume)
        speak(f"{self.player.volume}%")
        config_set("volume", self.player.volume)

    @has_player
    def decrease_volume(self):
        self.player.volume = self.player.volume - 5 if self.player.volume > 0 else 0
        self.player.media.audio_set_volume(self.player.volume)
        speak(f"{self.player.volume}%")
        config_set("volume", self.player.volume)

    @has_player
    def onAudioOutputDevice(self, event=None):
        devices = self.player.get_audio_output_devices()
        selected_device = self.player.get_selected_audio_output_device()
        dlg = AudioOutputDeviceDialog(self, devices, selected_device)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            device = dlg.get_selected_device()
            if self.player.select_audio_output_device(device["id"]):
                speak(
                    _("تم تغيير جهاز إخراج الصوت إلى {}").format(device["description"])
                )
            else:
                speak(
                    _(
                        "جهاز إخراج الصوت المحدد غير متاح. سيتم استخدام جهاز إخراج الصوت الافتراضي"
                    )
                )
        finally:
            dlg.Destroy()

    def on_audio_output_fallback(self):
        wx.CallAfter(
            speak,
            _(
                "جهاز إخراج الصوت المحدد غير متاح. سيتم استخدام جهاز إخراج الصوت الافتراضي"
            ),
        )

    def _preload_next_shorts(self):
        if (
            not getattr(self, "shorts_mode", False)
            or not isinstance(getattr(self, "results", None), list)
            or getattr(self, "_closing", False)
        ):
            return

        curr = self.current_index
        targets = []
        for offset in (-1, 1, 2):
            idx = curr + offset
            if 0 <= idx < len(self.results):
                item_url = self.results[idx].get("url")
                if (
                    item_url
                    and item_url not in self.preloaded_streams
                    and item_url not in self._preloading_in_progress
                ):
                    targets.append((idx, item_url))

        if curr >= len(self.results) - 3:
            self._fetch_more_shorts()

        for idx, item_url in targets:
            self._preloading_in_progress.add(item_url)

            def _preload_job(target_idx=idx, target_url=item_url):
                try:
                    s = get_playable_stream(target_url, audio_mode=self.audio_mode)
                    if s and not getattr(self, "_closing", False):
                        self.preloaded_streams[target_url] = s
                        if (
                            hasattr(s, "title")
                            and s.title
                            and s.title.strip()
                            and isinstance(self.results, list)
                            and 0 <= target_idx < len(self.results)
                        ):
                            self.results[target_idx]["title"] = s.title
                except Exception as e:
                    logger.debug(f"Preloading stream failed for {target_url}: {e}")
                finally:
                    self._preloading_in_progress.discard(target_url)

            Thread(target=_preload_job, daemon=True).start()

    def _fetch_more_shorts(self):
        if (
            getattr(self, "_fetching_more_shorts", False)
            or not isinstance(self.results, list)
            or not self.results
        ):
            return
        self._fetching_more_shorts = True

        def _task():
            try:
                last_id = self.results[-1].get("id")
                more_shorts = utils.get_shorts_feed(seed_video_id=last_id)
                if more_shorts and not self._closing:
                    existing_ids = {
                        item.get("id")
                        for item in self.results
                        if isinstance(item, dict)
                    }
                    new_items = [
                        s
                        for s in more_shorts
                        if isinstance(s, dict) and s.get("id") not in existing_ids
                    ]
                    if new_items:
                        self.results.extend(new_items)
                        self._preload_next_shorts()
            except Exception as e:
                logger.debug(f"Failed to fetch more shorts: {e}")
            finally:
                self._fetching_more_shorts = False

        Thread(target=_task, daemon=True).start()

    def _fetch_more_mix(self):
        if (
            not getattr(self, "mix_mode", False)
            or not isinstance(self.results, list)
            or not self.results
            or not self._suggestions_lock.acquire(blocking=False)
        ):
            return
        results = self.results
        continuation = self.suggestions_continuation

        def _task():
            try:
                res = utils.get_mix(
                    self.mix_playlist_id,
                    video_id=results[-1].get("id"),
                    continuation=continuation,
                )
                more = res.get("videos") or []
                new_continuation = res.get("continuation")
                if not self._closing:
                    existing_ids = {
                        item.get("id") for item in results if isinstance(item, dict)
                    }
                    new_items = [
                        v
                        for v in more
                        if isinstance(v, dict) and v.get("id") not in existing_ids
                    ]

                    def _apply():
                        if not self or self._closing or results is not self.results:
                            return
                        self.suggestions_continuation = new_continuation
                        if new_items:
                            results.extend(new_items)
                            try:
                                self.suggestions_list.Append(
                                    [
                                        self._format_suggestion_display(v)
                                        for v in new_items
                                    ]
                                )
                            except Exception:
                                logger.debug(
                                    "Could not append mix items to panel", exc_info=True
                                )
                        self._update_suggestions_load_more()

                    wx.CallAfter(_apply)
            except Exception as e:
                logger.debug(f"Failed to fetch more mix items: {e}")
            finally:
                wx.CallAfter(self._suggestions_lock.release)

        Thread(target=_task, daemon=True).start()

    def _set_player_controls_visible(self, visible):
        for control in getattr(self, "_player_controls", []):
            show = bool(visible)
            if control in (self._previous_button, self._next_button):
                show = show and self.results is not None
            try:
                control.Show(show)
            except RuntimeError:
                logger.debug("Could not update fullscreen controls", exc_info=True)
        try:
            self.suggestions_list.Show(bool(visible))
            self.load_more_suggestions_btn.Show(
                bool(visible) and (self.suggestions_continuation is not None)
            )
        except (RuntimeError, AttributeError):  # fmt: skip
            pass
        try:
            self.Layout()
        except RuntimeError:
            logger.debug("Could not lay out fullscreen controls", exc_info=True)

    def toggleFullScreen(self, show=None):
        if show is None:
            show = not self.IsFullScreen()
        try:
            self.ShowFullScreen(show, wx.FULLSCREEN_ALL)
        except TypeError:
            self.ShowFullScreen(show)
        self._set_player_controls_visible(not show)
        if self.IsFullScreen():
            speak(_("وضع ملء الشاشة مفعل"))
        else:
            speak(_("وضع ملء الشاشة متوقف"))

    def _has_parent_listbox(self):
        if not self.Parent:
            return False
        return any(
            hasattr(self.Parent, attr)
            for attr in (
                "searchResults",
                "videosBox",
                "itemsBox",
                "home_feed_list",
                "historyList",
                "favList",
            )
        )

    def changeTrack(self, index):
        if self._closing or self.player is None:
            return
        self._track_request_id += 1
        request_id = self._track_request_id
        self.current_index = index
        if getattr(self.results, "scraper", None):
            self.results.scraper.add_item(index, priority=0)
        if not isinstance(self.results, list):
            url = self.results.get_url(index)
            title = self.results.get_title(index)
        else:
            url = self.results[index]["url"]
            title = self.results[index]["title"]
            if getattr(self, "shorts_mode", False) and url in self.preloaded_streams:
                ps = self.preloaded_streams[url]
                if hasattr(ps, "title") and ps.title and ps.title.strip():
                    title = ps.title
                    self.results[index]["title"] = title
        if hasattr(self, "description"):
            del self.description

        speak(_("جاري تشغيل {}").format(title))

        if getattr(self, "shorts_mode", False):
            self._preload_next_shorts()

        if getattr(self, "shorts_mode", False) and url in getattr(
            self, "preloaded_streams", {}
        ):
            stream = self.preloaded_streams.get(url)
            if stream:
                self.player.media.stop()
                self._perform_track_change(stream, url, title, index)
                return

        # Snapshot the requested queue/mode; do not read changing GUI state in
        # a worker or let an older extraction stop a newly started track.
        results = self.results
        audio_mode = self.audio_mode
        self.player.media.stop()

        def _task():
            try:
                if self._closing or request_id != self._track_request_id:
                    return
                stream = None
                if getattr(self, "shorts_mode", False) and url in getattr(
                    self, "preloaded_streams", {}
                ):
                    stream = self.preloaded_streams.get(url)

                if stream is None and hasattr(results, "get_stream"):
                    stream = results.get_stream(index, audio_mode=audio_mode)

                if stream is None:
                    stream = get_playable_stream(url, audio_mode=audio_mode)

                error = None if stream else "No playable stream URL returned"
                wx.CallAfter(
                    self._on_track_resolved,
                    request_id,
                    stream,
                    url,
                    title,
                    index,
                    error,
                )
            except Exception as error:
                logger.debug("Background stream extraction failed: %s", error)
                wx.CallAfter(
                    self._on_track_resolved,
                    request_id,
                    None,
                    url,
                    title,
                    index,
                    str(error),
                )

        Thread(target=_task, daemon=True).start()

    def _on_track_resolved(self, request_id, stream, url, title, index, error):
        if (
            self._closing
            or not self
            or self.player is None
            or request_id != self._track_request_id
        ):
            return
        if self.defer_playback_update(
            self._on_track_resolved, request_id, stream, url, title, index, error
        ):
            return
        if stream:
            self._perform_track_change(stream, url, title, index)
        elif self.IsShown():
            utils.show_error(diagnose_extraction_error(error), parent=self)
        else:
            speak(diagnose_extraction_error(error), interrupt=True)

    def _perform_track_change(self, stream, url, title, index=None):
        if self._closing or self.player is None:
            return
        if hasattr(stream, "title") and stream.title and stream.title.strip():
            title = stream.title
            if (
                getattr(self, "shorts_mode", False)
                and isinstance(self.results, list)
                and index is not None
                and 0 <= index < len(self.results)
            ):
                self.results[index]["title"] = title
        self.player.set_media(stream.url, options=self._stream_options(stream))
        self._stream_switch_request = None
        self._media_token = object()
        self.current_quality = getattr(stream, "quality", None)
        self.url = url
        self.title = title
        self.current_audio_track_id = getattr(stream, "audio_track_id", None)
        self.reset_subtitles_for_media()
        self.current_channel = self._resolve_channel(stream, url, index)
        self.SetTitle(f"{title} - {application.name}")
        self.like_count = None
        self.rating = None
        self.rating_request_pending = False
        self.fetch_like_count()
        self.player.media.play()
        self.player.media.audio_set_volume(self.player.volume)
        self._update_discord_presence(is_paused=False)
        self._load_sponsorblock_segments(stream)
        if not getattr(self, "shorts_mode", False):
            Thread(target=self.extract_description, daemon=True).start()
            for item in self.qualityMenu.GetMenuItems():
                self.qualityMenu.DestroyItem(item)
            self.qualityMenu.Append(-1, _("جاري التحميل...")).Enable(False)
            Thread(target=self.fetch_qualities, daemon=True).start()
            for item in self.audioTracksMenu.GetMenuItems():
                self.audioTracksMenu.DestroyItem(item)
            self.audioTracksMenu.Append(-1, _("جاري التحميل...")).Enable(False)
            Thread(target=self.fetch_audio_tracks, daemon=True).start()
            for item in self.chaptersMenu.GetMenuItems():
                self.chaptersMenu.DestroyItem(item)
            self.chaptersMenu.Append(-1, _("جاري التحميل...")).Enable(False)
            Thread(target=self.fetch_chapters, daemon=True).start()
            Thread(target=self.fetch_subtitles, daemon=True).start()
            if getattr(self, "mix_mode", False):
                # Mix mode: the panel already holds the mix queue; keep the
                # currently playing item highlighted instead of refetching.
                if index is not None:
                    wx.CallAfter(self._highlight_mix_selection, index)
            else:
                self.suggestions_continuation = None
                Thread(target=self.fetch_suggestions, daemon=True).start()
        # Report new track to history
        self._report_watch_history(0)

    def _highlight_mix_selection(self, index):
        try:
            if 0 <= index < self.suggestions_list.GetCount():
                self.suggestions_list.SetSelection(index)
        except Exception:
            pass

    def next(self):
        if self.results is None:
            return

        if (
            getattr(self, "shorts_mode", False)
            or getattr(self, "mix_mode", False)
            or getattr(self, "_suggestions_mode", False)
            or getattr(self, "playlist_mode", False)
            or (isinstance(self.results, list) and not self._has_parent_listbox())
        ):
            count = len(self.results)
            if getattr(self, "mix_mode", False) and self.current_index >= count - 3:
                self._fetch_more_mix()
            if self.current_index >= count - 1:
                speak(_("نهاية القائمة"))
                return
            self.current_index += 1
            self.changeTrack(self.current_index)
            return

        if hasattr(self.Parent, "searchResults"):
            box = self.Parent.searchResults
        elif hasattr(self.Parent, "videosBox"):
            box = self.Parent.videosBox
        elif hasattr(self.Parent, "itemsBox"):
            box = self.Parent.itemsBox
        elif hasattr(self.Parent, "home_feed_list"):
            box = self.Parent.home_feed_list
        elif hasattr(self.Parent, "historyList"):
            box = self.Parent.historyList
        elif hasattr(self.Parent, "favList"):
            box = self.Parent.favList
        else:
            return

        index = box.Selection
        if index == wx.NOT_FOUND or index >= box.GetCount() - 1:
            speak(_("نهاية القائمة"))
            return

        index += 1
        box.Selection = index
        self.changeTrack(index)

        # Reuse the parent list's pagination so its request and selection state
        # stay synchronized with playback navigation.
        count = (
            self.results.count if hasattr(self.results, "count") else len(self.results)
        )
        if index >= count - 2 and self.results is getattr(self.Parent, "search", None):
            self.Parent.loadMore()

    def previous(self):
        if self.results is None:
            return

        if (
            getattr(self, "shorts_mode", False)
            or getattr(self, "mix_mode", False)
            or getattr(self, "_suggestions_mode", False)
            or getattr(self, "playlist_mode", False)
            or (isinstance(self.results, list) and not self._has_parent_listbox())
        ):
            if self.current_index <= 0:
                speak(_("بداية القائمة"))
                return
            self.current_index -= 1
            self.changeTrack(self.current_index)
            return

        if hasattr(self.Parent, "searchResults"):
            box = self.Parent.searchResults
        elif hasattr(self.Parent, "videosBox"):
            box = self.Parent.videosBox
        elif hasattr(self.Parent, "itemsBox"):
            box = self.Parent.itemsBox
        elif hasattr(self.Parent, "home_feed_list"):
            box = self.Parent.home_feed_list
        elif hasattr(self.Parent, "historyList"):
            box = self.Parent.historyList
        elif hasattr(self.Parent, "favList"):
            box = self.Parent.favList
        else:
            return

        index = box.Selection
        if index == wx.NOT_FOUND or index <= 0:
            speak(_("بداية القائمة"))
            return

        index -= 1
        box.Selection = index
        self.changeTrack(index)

    def onCopy(self, event):
        utils.copy_to_clipboard(self.url)
        wx.MessageBox(_("تم نسخ رابط المقطع بنجاح"), _("اكتمال"), parent=self)

    def onBrowser(self, event=None):
        if not getattr(self, "url", None):
            return
        speak(_("جاري الفتح"))
        webbrowser.open(self.url)

    def onOpenChannel(self, event):
        channel = self.current_channel or {}
        if not channel.get("url"):
            speak(_("رابط القناة غير متوفر"))
            return
        from gui.channel_dialog import ChannelDialog

        ChannelDialog(self, channel["url"], channel.get("name") or _("قناة"))

    def on_subscribe_to_channel(self, event):
        self.channel_actions.subscribe(self.current_channel)

    def on_play_live_broadcast(self, event):
        token = self._media_token
        request_id = self._track_request_id
        self.channel_actions.play_live(
            self.current_channel,
            audio_mode=self.audio_mode,
            on_play=self._open_channel_broadcast,
            is_current=lambda: (
                token is self._media_token and request_id == self._track_request_id
            ),
        )

    def _open_channel_broadcast(self, stream):
        if (
            self.is_live
            and get_video_id(self.url) == get_video_id(stream.webpage_url)
            and self.player is not None
            and self.player.media.get_state()
            in (State.Playing, State.Opening, State.Buffering)
        ):
            speak(_("This live broadcast is already playing."), interrupt=True)
            return

        open_live_player(
            self.GetParent(),
            stream,
            audio_mode=self.audio_mode,
            return_focus=self._return_focus,
            replacing=self,
        )

    def onAudioDownload(self, event, format_type):
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), self.title)
        self._download_media(format_type, self.url, dlg, path=self.path)

    def onVideoDownload(self, event, format_type):
        if not utils.check_yt_dlp(self):
            return
        loading = LoadingDialog(
            self,
            _("جاري جلب الجودات المتاحة..."),
            utils.get_available_qualities,
            self.url,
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
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), self.title)
        self._download_media(
            format_type, self.url, dlg, path=self.path, quality=quality
        )

    def onDirect(self, event):
        dlg = DownloadProgress(wx.GetApp().GetTopWindow(), self.title)
        self._download_media(
            int(config_get("defaultformat")), self.url, dlg, path=self.path
        )

    def onDescription(self, event):
        if hasattr(self, "description"):
            DescriptionDialog(self, self.description)
            return

        def extract_description_sync():
            try:
                speak(_("يتم الآن جلب وصف الفيديو"))
                info = utils.get_media_info(self.url)
                if info and "description" in info:
                    self.description = info["description"]
                    wx.CallAfter(DescriptionDialog, self, self.description)
                else:
                    speak(_("تعذر جلب وصف الفيديو"))
            except Exception as e:
                import logging

                logging.getLogger(__name__).error(
                    f"Manual description extraction failed: {e}"
                )
                speak(_("هناك خطأ ما أدى إلى منع جلب وصف الفيديو"))

        Thread(target=extract_description_sync, daemon=True).start()

    def onComments(self, event):
        CommentsDialog(
            self,
            video_url=self.url,
            title=self.title,
            timestamp_callback=self.seek_to_seconds,
        )

    def onEqualizer(self, event):
        from gui.equalizer_dialog import EqualizerDialog
        from media_player.equalizer import EqualizerService

        # Bind the dialog to the live player's own equalizer service so edits
        # persist on the player. Create one lazily if the equalizer was off when
        # the player started.
        if self.player:
            if self.player.eq is None:
                self.player.eq = EqualizerService()
                self.player.eq.load_settings()
            service = self.player.eq
        else:
            service = EqualizerService()

        EqualizerDialog(self, service).Show()

    def extract_description(self):
        if self.extracting_description or hasattr(self, "description"):
            return
        self.extracting_description = True
        try:
            info = utils.get_media_info(self.url)
            if info and "description" in info:
                self.description = info["description"]
        except Exception as e:
            import logging

            logging.getLogger(__name__).debug(
                f"Background description extraction failed: {e}"
            )
        finally:
            self.extracting_description = False


def _prepare_mix_playback(playlist_id, seed_video_id, audio_mode):
    """Fetch the initial mix items and resolve the first track's stream.

    Runs on the LoadingDialog background thread. Returns a dict describing the
    mix, or None on failure. Each item URL is a plain ``watch?v=<id>`` link
    (no ``&list=``) so per-track extraction never recurses into mix handling.
    """
    mix = utils.get_mix(playlist_id, video_id=seed_video_id or None)
    videos = mix.get("videos") if isinstance(mix, dict) else None
    if not videos:
        return None
    first = videos[0]
    first_url = first.get("url")
    if not first_url:
        return None
    stream = get_playable_stream(first_url, audio_mode)
    if stream is None:
        return None
    mix_title = (mix.get("mixTitle") if isinstance(mix, dict) else None) or first.get(
        "title"
    )
    return {
        "stream": stream,
        "url": first_url,
        "videos": videos,
        "continuation": mix.get("continuation") if isinstance(mix, dict) else None,
        "title": mix_title or _("قائمة تشغيل مختلطة"),
    }


def play_mix(parent, playlist_id, seed_video_id=None, audio_mode=False):
    """Open a YouTube Mix as an infinite, continuation-driven player queue.

    Shared entry point used by the home feed, pasted/clipboard URLs and search
    results. Plays the first track immediately and lets the recommendation panel
    browse the (growing) mix tracklist.
    """
    if not playlist_id:
        utils.show_error(_("لا يمكن تشغيل الرابط"), parent=parent)
        return None
    if not utils.check_yt_dlp(parent):
        return None
    logger.info(
        "play_mix: opening mix playlist=%s seed=%s audio_mode=%s",
        playlist_id,
        seed_video_id,
        audio_mode,
    )
    data = LoadingDialog(
        parent,
        _("جاري التشغيل"),
        _prepare_mix_playback,
        playlist_id,
        seed_video_id,
        audio_mode,
    ).res
    if not data:
        logger.error("play_mix: could not prepare mix playlist=%s", playlist_id)
        utils.show_error(_("تعذر تشغيل قائمة التشغيل المختلطة"), parent=parent)
        return None
    logger.info(
        "play_mix: prepared %d items, title=%r, continuation=%s",
        len(data["videos"]),
        data["title"],
        "yes" if data.get("continuation") else "no",
    )
    speak(_("جاري تشغيل قائمة مختلطة: {name}").format(name=data["title"]))
    gui = MediaGui(
        parent,
        data["title"],
        data["stream"],
        data["url"],
        audio_mode=audio_mode,
        results=data["videos"],
        mix_mode=True,
        mix_playlist_id=playlist_id,
    )
    # Seed the panel's continuation so infinite growth works from the first item.
    gui.suggestions_continuation = data.get("continuation")
    return gui
