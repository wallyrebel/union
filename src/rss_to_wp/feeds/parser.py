"""RSS feed parsing."""

from __future__ import annotations

from datetime import date, datetime
import os
import re
from typing import Any, Optional

import feedparser
import requests
from feedparser.exceptions import CharacterEncodingOverride, NonXMLContentType

from rss_to_wp.feeds.golf import FEED as GOLF_FEED, local_golf
from rss_to_wp.utils import get_logger
from rss_to_wp.feeds.school_calendar import DISTRICT, district_calendar
from rss_to_wp.feeds.museum import CALENDAR, ZONE, closure_notices
from rss_to_wp.feeds.sanitation import STREETS, thanksgiving_routes
from rss_to_wp.feeds.parade import PARADE, participant_instructions
from rss_to_wp.feeds.holiday_forecast import travel_forecast
from rss_to_wp.source_content import clean_source_content

FORECAST = "https://api.weather.gov/gridpoints/MEG/81,39/forecast"
MEMA = "https://fetchrss.com/feed/1vcaujD2G3c21vcd2xFDTBzm.rss"
PUBLIC_RECORDS = "https://raw.githubusercontent.com/wallyrebel/MississippiNewsGroup/main/data/public-records/union.xml"

logger = get_logger("feeds.parser")


def expired_storm_outlook(entry: dict[str, Any], today: date) -> bool:
    """Recognize the single-day MEMA severe-storm outlook with a daytime window."""
    text = clean_source_content(get_entry_content(entry))
    weekdays = r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"
    match = re.search(
        rf"risk of severe storms on ({weekdays})\s*\((\d{{1,2}}/\d{{1,2}}/(?:\d{{4}}|\d{{2}}))\)",
        text, re.I,
    )
    if not match or len(re.findall(rf"\b(?:{weekdays})\b", text, re.I)) != 1:
        return False
    if not re.search(r"Timing:\s*\d{1,2}(?::\d{2})?\s*a\.?m\.?\s*[-–—]\s*\d{1,2}(?::\d{2})?\s*p\.?m\.?\s*(?:Potential Threats:|$)", text, re.I):
        return False
    if len(re.findall(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", text)) != 1 or re.search(r"\b(?:tomorrow|overnight|extended|extension|another round|next day)\b", text, re.I):
        return False
    value = match[2]
    try:
        day = datetime.strptime(value, "%m/%d/%Y" if len(value.rsplit("/", 1)[1]) == 4 else "%m/%d/%y").date()
    except ValueError:
        return False
    return day < today and day.strftime("%A").lower() == match[1].lower()


def parse_feed(url: str) -> Optional[dict[str, Any]]:
    """Parse an RSS/Atom feed from URL.

    Args:
        url: URL of the RSS feed.

    Returns:
        Parsed feed dictionary or None if parsing failed.
    """
    logger.info("parsing_feed", url=url)

    try:
        if url == FORECAST:
            return travel_forecast(FORECAST, "New Albany", "https://forecast.weather.gov/MapClick.php?lat=34.49&lon=-89.01")
        if url == DISTRICT:
            return district_calendar()
        if url == PARADE and (datetime.now(ZONE).year, datetime.now(ZONE).month) != (2026, 11):
            return feedparser.FeedParserDict(entries=[], feed={})
        local_calendars = {CALENDAR: closure_notices, STREETS: thanksgiving_routes, PARADE: participant_instructions}
        if url in local_calendars:
            response = requests.get(url, timeout=(5, 15), allow_redirects=False,
                                    headers={"Accept-Encoding": "gzip, deflate", "User-Agent": feedparser.USER_AGENT})
            if response.status_code != 200:
                raise ValueError("Local calendar unavailable")
            return local_calendars[url](response.content, datetime.now(ZONE))
        fetch_url = url
        if url == PUBLIC_RECORDS and (revision := os.getenv("PUBLIC_RECORDS_COMMIT")):
            if not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise ValueError("Public records commit must be a full Git commit SHA")
            fetch_url = url.replace("/main/", f"/{revision}/")
        response = requests.get(fetch_url, timeout=(10, 30), headers={"User-Agent": feedparser.USER_AGENT})
        response.raise_for_status()
        headers = {key.lower(): value for key, value in response.headers.items()}
        headers.setdefault("content-location", response.url)
        headers.setdefault("content-type", "application/xml")
        feed = feedparser.parse(response.content, response_headers=headers)
        header_warning = isinstance(feed.get("bozo_exception"), (CharacterEncodingOverride, NonXMLContentType))
        if not feed.version or (feed.bozo and not feed.entries and not header_warning):
            logger.error("feed_invalid", url=url)
            return None

        # Check for parsing errors
        if feed.bozo and feed.bozo_exception:
            logger.warning(
                "feed_parse_warning",
                url=url,
                error=str(feed.bozo_exception),
            )
            # Continue anyway - feedparser often recovers

        if url == MEMA:
            today = datetime.now(ZONE).date()
            feed.entries = [entry for entry in feed.entries if not expired_storm_outlook(entry, today)]
        if url == GOLF_FEED:
            return local_golf(feed, {
                "New Albany Bulldogs": "New Albany", "West Union Eagles": "West Union",
                "Ingomar Falcons": "Ingomar", "Myrtle Hawks": "Myrtle", "East Union Urchins": "East Union",
            })

        if not feed.entries:
            logger.info("feed_empty", url=url)
            return feed

        logger.info(
            "feed_parsed",
            url=url,
            entry_count=len(feed.entries),
            feed_title=feed.feed.get("title", "Unknown"),
        )

        return feed

    except Exception as e:
        logger.error("feed_parse_error", url=url, error=str(e))
        return None


def get_entry_content(entry: dict[str, Any]) -> str:
    """Extract the best available content from an RSS entry.

    Prefers full content over summary.

    Args:
        entry: RSS entry dictionary.

    Returns:
        Content string (may be HTML).
    """
    # Try content first (usually full article)
    if "content" in entry and entry["content"]:
        # content is usually a list
        contents = entry["content"]
        if isinstance(contents, list) and len(contents) > 0:
            return contents[0].get("value", "")

    # Fall back to summary
    if "summary" in entry:
        return entry.get("summary", "")

    # Last resort: description
    return entry.get("description", "")


def get_entry_link(entry: dict[str, Any]) -> Optional[str]:
    """Get the link URL from an RSS entry.

    Args:
        entry: RSS entry dictionary.

    Returns:
        Link URL or None.
    """
    # Direct link attribute
    if "link" in entry and entry["link"]:
        return entry["link"]

    # Links list
    if "links" in entry and entry["links"]:
        for link in entry["links"]:
            if link.get("rel") == "alternate" or link.get("type") == "text/html":
                return link.get("href")
        # Return first link as fallback
        return entry["links"][0].get("href")

    return None


def get_entry_title(entry: dict[str, Any]) -> str:
    """Get the title from an RSS entry.

    Args:
        entry: RSS entry dictionary.

    Returns:
        Title string.
    """
    return entry.get("title", "Untitled")
