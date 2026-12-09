"""Keyboard-accessible actions for the YouTube channel in the current window."""

import logging
import os
from threading import Thread

import wx

import utils
from app_state.settings_handler import config_get
from language_handler import _
from speech_client import speak
from youtube_backend.channels import subscribe_to_channel
from youtube_backend.playback import get_channel_live_stream
from youtube_backend.youtube_url_utils import get_channel_url

logger = logging.getLogger(__name__)


class ChannelActions:
    def __init__(self, owner):
        self.owner = owner
        self._subscribing = None
        self._live_request = None

    def _can_report(self):
        return (
            bool(self.owner)
            and not getattr(self.owner, "_closing", False)
            and not self.owner.IsBeingDeleted()
            and self.owner.IsShown()
        )

    def subscribe(self, channel):
        url = get_channel_url(channel.get("url"))
        if not url:
            speak(_("The channel link is unavailable."), interrupt=True)
            return
        if self._subscribing is not None:
            if url != self._subscribing:
                speak(
                    _("A channel subscription is already in progress."), interrupt=True
                )
            return
        cookies_path = config_get("cookiespath")
        if not cookies_path or not os.path.isfile(cookies_path):
            self._announce_auth_required()
            return
        if not utils.ensure_deno_installed(
            parent=self.owner, feature_name=_("Subscribe to Channel")
        ):
            return
        if not self._can_report():
            return

        name = channel.get("name") or _("قناة")
        self._subscribing = url
        speak(_("Subscribing to {channel}...").format(channel=name), interrupt=True)

        def work():
            try:
                result = subscribe_to_channel(url, cookies_path)
            except Exception:
                logger.exception("Channel subscription failed")
                result = None
            wx.CallAfter(self._finish_subscription, name, result)

        Thread(target=work, daemon=True).start()

    def _finish_subscription(self, name, result):
        self._subscribing = None
        if not self._can_report():
            return
        if isinstance(result, dict) and result.get("success") is True:
            speak(_("Subscribed to {channel}.").format(channel=name), interrupt=True)
        elif isinstance(result, dict) and result.get("error") == "auth_required":
            self._announce_auth_required()
        else:
            logger.warning("Channel subscription did not succeed: %r", result)
            speak(
                _("Couldn't subscribe to {channel}. Please try again.").format(
                    channel=name
                ),
                interrupt=True,
            )

    @staticmethod
    def _announce_auth_required():
        speak(
            _("Import signed-in YouTube cookies in Settings to subscribe to channels."),
            interrupt=True,
        )

    def play_live(self, channel, *, audio_mode=True, on_play=None, is_current=None):
        url = get_channel_url(channel.get("url"))
        if not url:
            speak(_("The channel link is unavailable."), interrupt=True)
            return
        if self._live_request is not None:
            pending_url, pending_context = self._live_request
            if pending_url == url and (pending_context is None or pending_context()):
                return
        focus = focused_control_in(self.owner)
        if not utils.check_yt_dlp(self.owner) or not self._can_report():
            return
        if is_current is not None and not is_current():
            return

        name = channel.get("name") or _("قناة")
        request = self._live_request = (url, is_current)
        speak(
            _("Checking for a live broadcast from {channel}...").format(channel=name),
            interrupt=True,
        )

        def work():
            try:
                stream = get_channel_live_stream(url, audio_mode=audio_mode)
            except Exception:
                logger.exception("Live broadcast lookup failed")
                wx.CallAfter(finish, None, failed=True)
            else:
                wx.CallAfter(finish, stream)

        def finish(stream, *, failed=False):
            if self._live_request is not request:
                return
            self._live_request = None
            if (
                not self._can_report()
                or not self.owner.IsActive()
                or (is_current is not None and not is_current())
            ):
                return
            if failed:
                speak(
                    _("Couldn't check for a live broadcast from {channel}.").format(
                        channel=name
                    ),
                    interrupt=True,
                )
            elif stream is None:
                speak(
                    _("{channel} isn't live right now.").format(channel=name),
                    interrupt=True,
                )
            elif on_play is not None:
                on_play(stream)
            else:
                open_live_player(
                    self.owner, stream, audio_mode=audio_mode, return_focus=focus
                )

        Thread(target=work, daemon=True).start()


def focused_control_in(window):
    focus = wx.Window.FindFocus()
    if focus and wx.GetTopLevelParent(focus) is window:
        return focus
    return None


def restore_focus_in(window, focus):
    if (
        window
        and window.IsShown()
        and focus
        and focus.IsShownOnScreen()
        and focus.IsEnabled()
    ):
        focus.SetFocus()


def open_live_player(parent, stream, *, audio_mode, return_focus, replacing=None):
    from media_player.media_gui import MediaGui

    previous = replacing or parent
    while previous is not None and not isinstance(previous, MediaGui):
        previous = previous.GetParent()
    active_player = (
        previous if previous is not None and previous.player is not None else None
    )
    previous_focus = focused_control_in(replacing) if replacing is not None else None
    was_playing = active_player.suspend_for_live_broadcast() if active_player else False

    title = stream.title or _("Live Broadcast")
    speak(_("Opening live broadcast {title}.").format(title=title), interrupt=True)
    player = None
    try:
        player = MediaGui(
            parent,
            title,
            stream,
            stream.webpage_url,
            can_download=False,
            audio_mode=audio_mode,
            return_focus=return_focus,
            replacing=replacing,
        )
    finally:
        if (not player or player.player is None) and active_player is not None:
            active_player.resume_after_live_broadcast(was_playing)
            if previous_focus:
                wx.CallAfter(restore_focus_in, replacing, previous_focus)
    if not player or player.player is None:
        return

    if replacing is not None:
        player._suspended_player = replacing._suspended_player
        replacing.closeAction(return_to_parent=False)
    elif active_player is not None:
        player._suspended_player = (active_player, was_playing)
    if parent is not None:
        parent.Hide()
