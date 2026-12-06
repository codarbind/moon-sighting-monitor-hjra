"""RSS retrieval and parsing using Python's standard library only."""
from __future__ import annotations

import re
import urllib.request
import xml.etree.ElementTree as ET
from html import unescape


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(item: ET.Element, wanted: str) -> str:
    for child in item:
        if _local_name(child.tag) == wanted.lower():
            value = "".join(child.itertext()).strip()
            return unescape(value)
    return ""


def _clean_html(value: str) -> str:
    value = re.sub(r"<[^>]*>", " ", value)
    return re.sub(r"\s+", " ", unescape(value)).strip()


def fetch_recent_tweets(url: str, limit: int = 10) -> list[dict]:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Hijra-Reminder-Bot/1.0",
            "Accept": "application/rss+xml, application/xml, text/xml",
        },
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        raw = response.read()

    root = ET.fromstring(raw)
    results = []
    for item in root.iter():
        if _local_name(item.tag) != "item":
            continue
        title = _child_text(item, "title")
        link = _child_text(item, "link")
        pub_date = _child_text(item, "pubDate")
        description = _clean_html(_child_text(item, "description"))
        guid = _child_text(item, "guid")
        text = " ".join(part for part in (title, description) if part).strip()
        if text:
            results.append({
                "id": guid or link,
                "title": title,
                "link": link,
                "pubDate": pub_date,
                "description": description,
                "text": text,
            })
        if len(results) >= limit:
            break
    return results
