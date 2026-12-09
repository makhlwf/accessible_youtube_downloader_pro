"""Authenticated YouTube channel subscriptions."""

from youtube_backend.deno_service import deno_service
from youtube_backend.region import get_windows_region


def subscribe_to_channel(channel_url, cookies_path):
    """Subscribe to a channel using the installed YouTube service."""
    return deno_service.send_command(
        "subscribe_to_channel",
        {
            "channelUrl": channel_url,
            "cookiesPath": cookies_path,
            "location": get_windows_region(),
        },
    )
