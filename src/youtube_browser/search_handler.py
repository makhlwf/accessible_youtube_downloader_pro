import asyncio
import logging
import os
from urllib.parse import urlsplit, urlunsplit

from py_yt import (
    ChannelsSearch,
    CustomSearch,
    Playlist,
    PlaylistsSearch,
    Suggestions,
    VideosSearch,
)

try:
    from py_yt.core.constants import SearchMode, VideoSortOrder
except ImportError, AttributeError:

    class SearchMode:
        videos: str = "EgIQAQ%3D%3D"
        channels: str = "EgIQAg%3D%3D"
        playlists: str = "EgIQAw%3D%3D"
        livestreams: str = "EgJAAQ%3D%3D"

    class VideoSortOrder:
        relevance: str = "CAASAhAB"
        uploadDate: str = "CAISAhAB"
        viewCount: str = "CAMSAhAB"
        rating: str = "CAESAhAB"


import utils
from app_state.settings_handler import config_get
from language_handler import _, normalize_language_code
from utils import format_duration, time_to_seconds

logger = logging.getLogger(__name__)


SEARCH_FILTER_ALL = 0
SEARCH_FILTER_LIVE = 1
SEARCH_FILTER_UPLOAD_DATE = 2
SEARCH_FILTER_VIEW_COUNT = 3
SEARCH_FILTER_PLAYLIST = 4
SEARCH_FILTER_CHANNEL = 5

FILTER_STRING_MAP = {
    "all": SEARCH_FILTER_ALL,
    "none": SEARCH_FILTER_ALL,
    "no_filter": SEARCH_FILTER_ALL,
    "video": SEARCH_FILTER_ALL,
    "videos": SEARCH_FILTER_ALL,
    "live": SEARCH_FILTER_LIVE,
    "livestream": SEARCH_FILTER_LIVE,
    "livestreams": SEARCH_FILTER_LIVE,
    "stream": SEARCH_FILTER_LIVE,
    "streams": SEARCH_FILTER_LIVE,
    "upload_date": SEARCH_FILTER_UPLOAD_DATE,
    "date": SEARCH_FILTER_UPLOAD_DATE,
    "newest": SEARCH_FILTER_UPLOAD_DATE,
    "view_count": SEARCH_FILTER_VIEW_COUNT,
    "views": SEARCH_FILTER_VIEW_COUNT,
    "popular": SEARCH_FILTER_VIEW_COUNT,
    "playlist": SEARCH_FILTER_PLAYLIST,
    "playlists": SEARCH_FILTER_PLAYLIST,
    "channel": SEARCH_FILTER_CHANNEL,
    "channels": SEARCH_FILTER_CHANNEL,
}


CHANNEL_TAB_SUFFIXES = {
    "featured",
    "videos",
    "shorts",
    "streams",
    "live",
    "playlists",
    "community",
    "channels",
    "about",
}

CHANNEL_TABS = [
    ("home", _("الرئيسية")),
    ("videos", _("الفيديوهات")),
    ("shorts", _("المقاطع القصيرة")),
    ("live", _("البث المباشر")),
    ("playlists", _("قوائم التشغيل")),
    ("community", _("المجتمع")),
    ("channels", _("القنوات")),
    ("about", _("حول")),
]


def stream_key(audio_mode=False):
    return "audio_stream" if audio_mode else "video_stream"


def normalise_channel_url(url):
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = parts.scheme or "https"
    netloc = parts.netloc or "www.youtube.com"
    path = parts.path.rstrip("/")
    segments = [segment for segment in path.split("/") if segment]
    if segments and segments[-1].lower() in CHANNEL_TAB_SUFFIXES:
        segments = segments[:-1]
    path = "/" + "/".join(segments) if segments else ""
    return urlunsplit((scheme, netloc, path, "", ""))


def channel_tab_url(url, tab):
    base = normalise_channel_url(url)
    suffixes = {
        "home": "",
        "videos": "videos",
        "shorts": "shorts",
        "live": "streams",
        "playlists": "playlists",
        "community": "community",
        "channels": "channels",
        "about": "about",
    }
    suffix = suffixes.get(tab, "")
    return f"{base}/{suffix}" if suffix else base


def _absolute_youtube_url(url, result_type, fallback_id=None):
    if url and url.startswith(("http://", "https://")):
        return url
    if url and url.startswith("/"):
        return f"https://www.youtube.com{url}"
    if result_type == "playlist":
        playlist_id = fallback_id or url
        return (
            f"https://www.youtube.com/playlist?list={playlist_id}"
            if playlist_id
            else ""
        )
    if result_type == "channel":
        channel_id = fallback_id or url
        if not channel_id:
            return ""
        if str(channel_id).startswith("@"):
            return f"https://www.youtube.com/{channel_id}"
        return f"https://www.youtube.com/channel/{channel_id}"
    video_id = fallback_id or url
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else ""


def _channel_from_data(data, default_name="", default_url=""):
    owner = data.get("channel")
    channel = owner if isinstance(owner, dict) else {}
    return {
        "name": (
            channel.get("name")
            or data.get("channel_name")
            or (owner if isinstance(owner, str) else None)
            or data.get("uploader")
            or default_name
            or _("غير معروف")
        ),
        "url": (
            channel.get("url")
            or channel.get("link")
            or data.get("channel_url")
            or data.get("uploader_url")
            or default_url
            or ""
        ),
    }


def _yt_dlp_flat_options(start=1, end=30):
    options = {
        "quiet": False,
        "verbose": True,
        "no_warnings": False,
        "logger": utils.YtDlpLogger(),
        "skip_download": True,
        "extract_flat": "in_playlist",
        "playliststart": start,
        "playlistend": end,
        "ignoreerrors": True,
        "nocheckcertificate": True,
    }
    cookies_path = config_get("cookiespath")
    if cookies_path and os.path.exists(cookies_path):
        options["cookiefile"] = cookies_path
    return options


def _flat_playlist_page(url, start, batch_size):
    next_start = start + batch_size
    options = _yt_dlp_flat_options(start, next_start)
    if start > 1:
        options["ignoreerrors"] = False
    with utils.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
    if not isinstance(info, dict):
        if start > 1:
            raise RuntimeError(_("تعذر تحميل المزيد"))
        return {}, [], False

    entries = info.get("entries") or []
    positions = info.get("requested_entries") or range(start, start + len(entries))
    page = [
        entry
        for position, entry in zip(positions, entries)
        if position < next_start and isinstance(entry, dict)
    ]
    total = info.get("playlist_count")
    has_more = any(position >= next_start for position in positions) or (
        isinstance(total, int) and total >= next_start
    )
    return info, page, has_more


class PlaylistResult:
    def __init__(self, url):
        self.url = url
        self.videos = []
        self.count = 0
        self.new_videos = 0
        self.title = ""
        self.has_more = False
        self._playlist = None
        self._flat_start = 1
        self._flat_batch_size = 100

    async def init_async(self):
        try:
            self._playlist = Playlist(self.url)
            await self._load_playlist_page()
        except Exception:
            if not utils.YoutubeDL:
                raise
            logger.debug(
                "py_yt playlist extraction failed; retrying with yt-dlp. url=%s",
                self.url,
                exc_info=True,
            )
        if not self.videos and not self.has_more and utils.YoutubeDL:
            self._playlist = None
            await asyncio.to_thread(self.load_with_yt_dlp)
        return self

    async def _load_playlist_page(self):
        start = len(self._playlist.videos)
        await self._playlist.get_next_videos()
        info = (self._playlist.info or {}).get("info") or {}
        self.title = info.get("title") or self.title or _("قائمة تشغيل")
        self._append_videos(
            self._playlist.videos[start:], self.normalise_playlist_entry
        )
        self.has_more = self._playlist.hasMoreVideos

    def load_with_yt_dlp(self):
        info, entries, has_more = _flat_playlist_page(
            self.url, self._flat_start, self._flat_batch_size
        )
        self.title = (
            info.get("title")
            or info.get("playlist_title")
            or self.title
            or _("قائمة تشغيل")
        )
        self._append_videos(entries, self.normalise_yt_dlp_entry)
        self._flat_start += self._flat_batch_size
        self.has_more = has_more

    def _append_videos(self, entries, normalise):
        videos = [
            video
            for entry in entries
            if isinstance(entry, dict) and (video := normalise(entry))
        ]
        self.videos.extend(videos)
        self.new_videos = len(videos)
        self.count = len(self.videos)

    def normalise_yt_dlp_entry(self, entry):
        fallback_id = entry.get("id")
        url = _absolute_youtube_url(
            entry.get("webpage_url") or entry.get("url"),
            "video",
            fallback_id,
        )
        if not url:
            return None
        return {
            "id": fallback_id,
            "title": entry.get("title") or _("غير معروف"),
            "url": url,
            "duration": entry.get("duration") or entry.get("duration_string"),
            "channel": _channel_from_data(entry, default_name=self.title),
        }

    def normalise_playlist_entry(self, entry):
        video_id = entry.get("id")
        url = _absolute_youtube_url(entry.get("link"), "video", video_id)
        if not url:
            return None
        return {
            "id": video_id,
            "title": entry.get("title") or _("غير معروف"),
            "url": url,
            "duration": time_to_seconds(entry.get("duration")),
            "channel": _channel_from_data(entry),
        }

    async def load_more(self):
        if not self.has_more:
            return False
        if self._playlist is None:
            await asyncio.to_thread(self.load_with_yt_dlp)
        else:
            await self._load_playlist_page()
        return self.new_videos > 0

    def get_id(self, n):
        return self.videos[n]["id"]

    def get_title(self, n):
        return self.videos[n]["title"]

    def get_display_titles(self, start=0):
        titles = []
        for vid in self.videos[start:]:
            title = [
                vid["title"],
                format_duration(vid["duration"]),
                f"{_('بواسطة')} {vid['channel']['name']}",
            ]
            titles.append(", ".join([element for element in title if element != ""]))
        return titles

    def get_url(self, n):
        return self.videos[n]["url"]

    def get_channel(self, n):
        return self.videos[n]["channel"]

    def get_views(self, n):
        return None

    def get_history_data(self, n):
        video = self.videos[n]
        return {
            "title": video["title"],
            "url": video["url"],
            "channel_name": video["channel"]["name"],
            "channel_url": video["channel"]["url"],
        }

    def get_stream(self, n, audio_mode=False):
        try:
            return self.videos[n].get(stream_key(audio_mode))
        except IndexError, KeyError:
            return None

    def set_stream(self, n, stream, audio_mode=False):
        try:
            self.videos[n][stream_key(audio_mode)] = stream
        except IndexError:
            pass

    def get_type(self, n):
        return "video"


class SimpleResult:
    def __init__(self, data_list):
        self.data_list = data_list
        self.count = len(data_list)
        self.scraper = None

    def __len__(self):
        return self.count

    def get_url(self, n):
        return self.data_list[n]["url"]

    def get_title(self, n):
        return self.data_list[n].get("title", "")

    def get_stream(self, n, audio_mode=False):
        return self.data_list[n].get(stream_key(audio_mode))

    def set_stream(self, n, stream, audio_mode=False):
        self.data_list[n][stream_key(audio_mode)] = stream

    def get_type(self, n):
        return self.data_list[n].get("type", "video")

    def get_channel(self, n):
        return _channel_from_data(self.data_list[n])

    def get_views(self, n):
        return self.data_list[n].get("views")

    def get_history_data(self, n):
        data = self.data_list[n]
        channel = self.get_channel(n)
        return {
            "title": data.get("title", ""),
            "url": data.get("url", ""),
            "views": data.get("views"),
            "upload_date": data.get("uploadDate") or data.get("upload_date", ""),
            "channel_name": channel["name"],
            "channel_url": channel["url"],
        }


class ChannelTabResult:
    def __init__(self, url, tab="videos", title=""):
        self.source_url = normalise_channel_url(url)
        self.tab = tab
        self.title = title
        self.items = []
        self.videos = self.items
        self.count = 0
        self.new_videos = 0
        self.batch_size = 30
        self._next_start = 1
        self.has_more = tab != "about"
        self.load()

    def load(self):
        if self.tab == "about":
            self.load_about()
            return
        if not utils.YoutubeDL:
            raise RuntimeError(_("yt-dlp is not installed"))

        url = channel_tab_url(self.source_url, self.tab)
        info, entries, has_more = _flat_playlist_page(
            url, self._next_start, self.batch_size
        )

        self.title = (
            self.title
            or info.get("channel")
            or info.get("uploader")
            or info.get("title")
            or _("قناة")
        )
        current = len(self.items)
        seen_urls = {item["url"] for item in self.items}
        new_items = []
        for entry in entries:
            item = self.normalise_entry(entry)
            if item and item["url"] not in seen_urls:
                new_items.append(item)
                seen_urls.add(item["url"])

        self.items.extend(new_items)
        self.count = len(self.items)
        self.new_videos = self.count - current
        self._next_start += self.batch_size
        self.has_more = has_more

    def load_about(self):
        self.has_more = False
        info = {}
        if utils.YoutubeDL:
            try:
                with utils.YoutubeDL(_yt_dlp_flat_options(1, 1)) as ydl:
                    info = ydl.extract_info(
                        channel_tab_url(self.source_url, "about"), download=False
                    )
            except Exception:
                info = {}
        if not isinstance(info, dict):
            info = {}
        self.title = (
            self.title
            or info.get("channel")
            or info.get("uploader")
            or info.get("title")
            or _("قناة")
        )
        rows = [
            _("القناة: {}").format(self.title),
            _("الرابط: {}").format(self.source_url),
        ]
        for key, label in (
            ("channel_follower_count", _("عدد المشتركين: {}")),
            ("view_count", _("عدد المشاهدات: {}")),
            ("description", _("الوصف: {}")),
        ):
            value = info.get(key)
            if value:
                rows.append(label.format(value))
        self.items = [
            {
                "type": "info",
                "title": row,
                "url": self.source_url,
                "duration": None,
                "views": None,
                "uploadDate": "",
                "channel": {"name": self.title, "url": self.source_url},
            }
            for row in rows
        ]
        self.videos = self.items
        self.count = len(self.items)
        self.new_videos = self.count

    def normalise_entry(self, entry):
        result_type = self.result_type(entry)
        fallback_id = entry.get("id")
        url = _absolute_youtube_url(
            entry.get("webpage_url") or entry.get("url"),
            result_type,
            fallback_id,
        )
        if not url:
            return None
        title = entry.get("title") or entry.get("channel") or entry.get("uploader")
        if not title:
            title = _("غير معروف")
        channel = _channel_from_data(
            entry,
            default_name=self.title,
            default_url=self.source_url,
        )
        if result_type == "channel":
            channel = {"name": title, "url": url}
        return {
            "type": result_type,
            "id": fallback_id,
            "title": title,
            "url": url,
            "duration": entry.get("duration") or entry.get("duration_string"),
            "views": entry.get("view_count"),
            "uploadDate": entry.get("upload_date") or entry.get("timestamp") or "",
            "elements": entry.get("playlist_count") or entry.get("n_entries"),
            "channel": channel,
            "audio_stream": None,
            "video_stream": None,
        }

    def result_type(self, entry):
        url = str(entry.get("webpage_url") or entry.get("url") or "")
        ie_key = str(entry.get("ie_key") or "")
        if self.tab == "playlists" or "playlist" in ie_key.lower() or "list=" in url:
            return "playlist"
        if self.tab == "channels" or "/channel/" in url or "/@" in url:
            return "channel"
        return "video"

    def load_more(self):
        if not self.has_more:
            return False
        self.load()
        return self.new_videos > 0

    def get_display_titles(self, start=0):
        return [self.get_display_title(item) for item in self.items[start:]]

    def get_display_title(self, item):
        if item["type"] == "video":
            parts = [
                item["title"],
                format_duration(item["duration"]) if item["duration"] else "",
                f"{_('بواسطة')} {item['channel']['name']}",
                self.views_part(item["views"]),
                str(item.get("uploadDate", "")),
            ]
        elif item["type"] == "playlist":
            parts = [
                item["title"],
                _("قائمة تشغيل"),
                f"{_('بواسطة')} {item['channel']['name']}",
                _("تحتوي على {} من الفيديوهات").format(item["elements"])
                if item.get("elements")
                else "",
            ]
        elif item["type"] == "channel":
            parts = [item["title"], _("قناة")]
        else:
            parts = [item["title"]]
        return ", ".join([part for part in parts if part])

    def get_id(self, n):
        return self.items[n].get("id")

    def get_title(self, n):
        return self.items[n]["title"]

    def get_url(self, n):
        return self.items[n]["url"]

    def get_type(self, n):
        return self.items[n]["type"]

    def get_channel(self, n):
        return self.items[n]["channel"]

    def get_views(self, n):
        return self.items[n]["views"]

    def get_stream(self, n, audio_mode=False):
        return self.items[n].get(stream_key(audio_mode))

    def set_stream(self, n, stream, audio_mode=False):
        self.items[n][stream_key(audio_mode)] = stream

    def get_history_data(self, n):
        item = self.items[n]
        return {
            "title": item["title"],
            "url": item["url"],
            "views": item["views"],
            "upload_date": item.get("uploadDate", ""),
            "channel_name": item["channel"]["name"],
            "channel_url": item["channel"]["url"],
        }

    def views_part(self, data):
        if data is not None:
            return _("عدد المشاهدات {}").format(data)
        return ""


class Search:
    @staticmethod
    def normalize_filter(filter_val):
        if isinstance(filter_val, int):
            return filter_val
        if isinstance(filter_val, str):
            clean = filter_val.strip().lower()
            if clean.isdigit():
                return int(clean)
            return FILTER_STRING_MAP.get(clean, SEARCH_FILTER_ALL)
        return SEARCH_FILTER_ALL

    def __init__(self, query, filter=0):
        self.query = query
        self.filter = self.normalize_filter(filter)
        self.results = {}
        self.count = 0
        self.new_videos = 0

        lang = normalize_language_code(config_get("lang") or "ar")
        region = utils.get_windows_region()
        if not region or not isinstance(region, str) or len(region) != 2:
            region = "US"

        if self.filter == SEARCH_FILTER_ALL:  # Videos / No filter
            self.search = VideosSearch(
                self.query, limit=20, language=lang, region=region
            )
        elif self.filter == SEARCH_FILTER_LIVE:  # Live Stream
            self.search = CustomSearch(
                self.query,
                SearchMode.livestreams,
                limit=20,
                language=lang,
                region=region,
            )
            self.search.searchMode = (True, False, False)
        elif self.filter == SEARCH_FILTER_UPLOAD_DATE:  # Upload Date
            self.search = CustomSearch(
                self.query,
                VideoSortOrder.uploadDate,
                limit=20,
                language=lang,
                region=region,
            )
            self.search.searchMode = (True, False, False)
        elif self.filter == SEARCH_FILTER_VIEW_COUNT:  # View Count
            self.search = CustomSearch(
                self.query,
                VideoSortOrder.viewCount,
                limit=20,
                language=lang,
                region=region,
            )
            self.search.searchMode = (True, False, False)
        elif self.filter == SEARCH_FILTER_PLAYLIST:  # Playlists
            self.search = PlaylistsSearch(
                self.query, limit=20, language=lang, region=region
            )
        elif self.filter == SEARCH_FILTER_CHANNEL:  # Channels
            self.search = ChannelsSearch(
                self.query, limit=20, language=lang, region=region
            )
        else:
            self.search = VideosSearch(
                self.query, limit=20, language=lang, region=region
            )

    async def init_async(self):
        await self.parse_results(await self.search.next())
        return self

    async def parse_results(self, result):
        filtered_type = {
            SEARCH_FILTER_PLAYLIST: "playlist",
            SEARCH_FILTER_CHANNEL: "channel",
        }.get(self.filter)
        for item in result.get("result") or ():
            if not isinstance(item, dict):
                continue
            item_type = filtered_type or item.get("type", "video")
            channel = item.get("channel")
            if not isinstance(channel, dict):
                channel = {}
            title = item.get("title")
            url = item.get("link")
            data = {
                "type": item_type,
                "title": title or _("غير معروف"),
                "url": url,
                "duration": None,
                "channel": {"name": channel.get("name"), "url": channel.get("link")},
                "views": None,
            }
            if item_type == "playlist":
                try:
                    data["elements"] = int(str(item.get("videoCount")).split()[0])
                except ValueError, IndexError:
                    data["elements"] = 0
            elif item_type == "channel":
                data["title"] = title or channel.get("name") or data["title"]
                data["url"] = url or _absolute_youtube_url(
                    None, "channel", item.get("id")
                )
                data["elements"] = item.get("videoCount")
                data["subscribers"] = item.get("subscribers")
                data["channel"] = {"name": data["title"], "url": data["url"]}
            else:
                views = item.get("viewCount")
                if isinstance(views, dict):
                    views = views.get("short") or views.get("text")
                elif views is None:
                    views = item.get("view_count")
                data.update(
                    type="video",
                    duration=item.get("duration"),
                    uploadDate=item.get("publishedTime"),
                    elements=None,
                    views=views,
                    audio_stream=None,
                    video_stream=None,
                )
            self.count += 1
            self.results[self.count] = data

    def _format_item_title(self, data):
        cached = data.get("_display_title")
        if cached is not None:
            return cached
        title = [data["title"]]
        if data["type"] == "video":
            channel_name = data.get("channel", {}).get("name") or _("غير معروف")
            duration_part = self.get_duration(data.get("duration"))
            views_part = self.views_part(data.get("views"))
            upload_date = str(data["uploadDate"]) if data.get("uploadDate") else ""
            if data.get("duration") is None and views_part == _("بث مباشر"):
                views_part = ""
            title += [
                duration_part,
                f"{_('بواسطة')} {channel_name}",
                views_part,
                upload_date,
            ]
        elif data["type"] == "playlist":
            channel_name = data.get("channel", {}).get("name") or _("غير معروف")
            title += [
                _("قائمة تشغيل"),
                f"{_('بواسطة')} {channel_name}",
                _("تحتوي على {} من الفيديوهات").format(data["elements"]),
            ]
        elif data["type"] == "channel":
            title += [
                _("قناة"),
                data.get("subscribers") or "",
                _("تحتوي على {} من الفيديوهات").format(data["elements"])
                if data.get("elements")
                else "",
            ]
        formatted = ", ".join([element for element in title if element != ""])
        data["_display_title"] = formatted
        return formatted

    def get_titles(self):
        return [
            self._format_item_title(self.results[number])
            for number in sorted(self.results.keys())
        ]

    def get_last_titles(self):
        keys = sorted(self.results.keys())
        last_keys = keys[len(keys) - self.new_videos :] if self.new_videos > 0 else []
        return [self._format_item_title(self.results[k]) for k in last_keys]

    def get_title(self, number):
        return self.results[number + 1]["title"]

    def get_url(self, number):
        return self.results[number + 1]["url"]

    def get_type(self, number):
        return self.results[number + 1]["type"]

    def get_channel(self, number):
        return self.results[number + 1]["channel"]

    def get_stream(self, number, audio_mode=False):
        return self.results[number + 1].get(stream_key(audio_mode))

    def set_stream(self, number, stream, audio_mode=False):
        self.results[number + 1][stream_key(audio_mode)] = stream

    @property
    def has_more(self):
        return bool(self.search.continuationKey)

    async def load_more(self):
        if not self.has_more:
            return False
        current = self.count
        await self.parse_results(await self.search.next())
        self.new_videos = self.count - current
        return True

    def get_views(self, number):
        return self.results[number + 1]["views"]

    def views_part(self, data):
        if data is not None:
            return _("عدد المشاهدات {}").format(data)
        else:
            return _("بث مباشر")

    def get_duration(self, data):  # get the duration of the video
        return format_duration(data)


SEARCH_SUGGESTIONS_TIMEOUT_SECONDS = 5.0


async def fetch_search_suggestions_async(
    query: str, language: str | None = None, region: str | None = None
) -> list[str]:
    clean_query = query.strip() if query else ""
    if not clean_query:
        return []

    if language is None:
        language = config_get("lang") or "en"
    language = normalize_language_code(language)

    if region is None:
        region = utils.get_windows_region()
    if not region or not isinstance(region, str) or len(region) != 2:
        region = "US"

    try:
        data = await asyncio.wait_for(
            Suggestions.get(clean_query, language=language, region=region),
            timeout=SEARCH_SUGGESTIONS_TIMEOUT_SECONDS,
        )
        if isinstance(data, dict):
            res = data.get("result", [])
            if isinstance(res, list):
                return [str(item) for item in res if item]
        return []
    except Exception as e:
        logger.debug(f"Failed to fetch search suggestions for '{clean_query}': {e}")
        return []


def fetch_search_suggestions(
    query: str, language: str | None = None, region: str | None = None
) -> list[str]:
    if not query or not query.strip():
        return []
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(
                fetch_search_suggestions_async(query, language=language, region=region)
            )
        finally:
            loop.close()
            asyncio.set_event_loop(None)
    except Exception as e:
        logger.debug(f"Failed in fetch_search_suggestions: {e}")
        return []
