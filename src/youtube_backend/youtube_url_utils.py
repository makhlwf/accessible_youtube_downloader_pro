import re
from urllib.parse import parse_qs, unquote, urlparse


def youtube_regexp(string):
    pattern = re.compile(
        r"^((?:https?:)?\/\/)?((?:www|m)\.)?((?:youtube\.com|youtu.be))(\/(?:[\w\-]+.*[?&]v=|embed\/|v\/|shorts\/|watch\?.*list=|))([\w\-]{11,34})(.*)?$"
    )
    return pattern.search(string)


def _normalise_url_candidate(value):
    if not isinstance(value, str):
        return ""
    value = value.strip().strip("\"'")
    if value.startswith("//"):
        return f"https:{value}"
    if re.match(
        r"^(?:[\w-]+\.)?(?:youtube\.com|youtu\.be)(?:[/:?#]|$)", value, re.IGNORECASE
    ):
        return f"https://{value}"
    return value


def _youtube_host(host):
    host = host.lower().split("@")[-1].split(":")[0]
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def is_supported_youtube_url(value):
    value = _normalise_url_candidate(value)
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not _youtube_host(parsed.netloc):
        return False

    host = parsed.netloc.lower().split("@")[-1].split(":")[0]
    path = parsed.path or ""
    segments = [segment for segment in path.split("/") if segment]
    query = parse_qs(parsed.query)

    if host == "youtu.be":
        return bool(segments)

    if path == "/watch":
        return bool(query.get("v") or query.get("list"))
    if path == "/playlist":
        return bool(query.get("list"))
    if not segments:
        return False

    first_segment = segments[0]
    if first_segment.startswith("@"):
        return len(first_segment) > 1
    if first_segment in {
        "shorts",
        "embed",
        "v",
        "live",
        "clip",
        "channel",
        "c",
        "user",
    }:
        return len(segments) > 1

    return youtube_regexp(value) is not None


def extract_supported_youtube_url(value):
    value = _normalise_url_candidate(value)
    if is_supported_youtube_url(value):
        return value

    if not isinstance(value, str):
        return ""
    pattern = re.compile(
        r"(?i)(https?:\/\/(?:[\w-]+\.)?(?:youtube\.com|youtu\.be)\/[^\s<>\"']+)"
    )
    for match in pattern.finditer(value):
        candidate = match.group(1).rstrip(".,;)]}")
        if is_supported_youtube_url(candidate):
            return candidate
    return ""


def extract_launch_youtube_url(value):
    if not isinstance(value, str):
        return ""

    value = value.strip().strip("\"'")
    parsed = urlparse(value)
    if parsed.scheme.lower() == "hexplayer":
        candidates = []
        query = parse_qs(parsed.query)
        candidates.extend(query.get("url", []))
        if parsed.path:
            candidates.append(parsed.path.lstrip("/"))
        if parsed.netloc and parsed.netloc not in {"open", "url"}:
            candidates.append(parsed.netloc)

        for candidate in candidates:
            url = extract_supported_youtube_url(unquote(candidate))
            if url:
                return url
        return ""

    return extract_supported_youtube_url(value)


def get_video_id(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    url = _normalise_url_candidate(value)
    if not is_supported_youtube_url(url):
        return None
    parsed = urlparse(url)
    parts = parsed.path.strip("/").split("/")
    if parsed.hostname == "youtu.be":
        candidate = parts[0]
    elif parsed.path == "/watch":
        candidate = next(iter(parse_qs(parsed.query).get("v", [])), "")
    elif len(parts) == 2 and parts[0] in {"shorts", "embed", "live", "v"}:
        candidate = parts[1]
    else:
        return None
    return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else None


def get_channel_url(value):
    """Return the base YouTube channel URL for a handle, ID or legacy URL."""
    url = _normalise_url_candidate(value)
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", url):
        return f"https://www.youtube.com/channel/{url}"
    if url.startswith(("/", "@")):
        url = f"https://www.youtube.com/{url.lstrip('/')}"
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ""
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not (
        host == "youtube.com" or host.endswith(".youtube.com")
    ):
        return ""

    parts = parsed.path.strip("/").split("/")
    if parts[0].startswith("@") and len(parts[0]) > 1:
        return f"https://www.youtube.com/{parts[0]}"
    if (
        len(parts) >= 2
        and parts[0] in {"channel", "user", "c"}
        and parts[1]
        and unquote(parts[1]) not in {".", ".."}
    ):
        return f"https://www.youtube.com/{parts[0]}/{parts[1]}"
    return ""
