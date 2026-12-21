import re
from urllib.parse import urljoin, urlparse


def normalize_url(value: str) -> str:
    value = value.strip()
    if "://" not in value:
        value = "https://" + value
    parsed = urlparse(value)
    if not parsed.hostname:
        return value
    path = parsed.path or "/"
    normalized = f"{parsed.scheme}://{parsed.netloc}{path}"
    if parsed.query:
        normalized += "?" + parsed.query
    return normalized


def origin_from_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def normalized_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def safe_domain(url: str) -> str:
    host = urlparse(url).hostname or "unknown"
    return host.lower().replace(":", "_")


def same_host(left: str, right: str) -> bool:
    return urlparse(left).hostname == urlparse(right).hostname


def absolute_url(base: str, href: str) -> str:
    if not href:
        return ""
    return urljoin(base, href)


def find_external_links(text: str) -> list[str]:
    return re.findall(r"https?://[^\s]+", text or "")
