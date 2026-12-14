
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urljoin

import feedparser
import requests

from PIL import Image, UnidentifiedImageError


# ---------------- CONFIGURATION ----------------

FEEDS = (
    "https://www.sciencedaily.com/rss/all.xml",
    "https://www.nasa.gov/feed/",
    "https://phys.org/rss-feed/",
)

STATE_PATH = Path("data/posted.json")

# Image settings
MIN_IMAGE_WIDTH = 600
PREFERRED_IMAGE_WIDTH = 800
MAX_IMAGE_BYTES = 9 * 1024 * 1024
MAX_IMAGE_CANDIDATES = 8

# Number of news articles
ARTICLES_PER_RUN = 5

# Gemini model
GEMINI_MODEL = os.getenv(
    "GEMINI_MODEL",
    "gemini-3.5-flash-lite"
)

HTTP = requests.Session()

HTTP.headers.update({
    "User-Agent": (
        "PersianScienceNewsBot/1.0 "
        "(+https://github.com/zahrapiravar/zahra)"
    )
})


# ---------------- HTML PARSERS ----------------

class ImageParser(HTMLParser):

    def __init__(self) -> None:
        super().__init__()
        self.urls: list[tuple[str, int]] = []

    def handle_starttag(self, tag, attrs) -> None:

        if tag.lower() != "img":
            return

        values = dict(attrs)

        for key in (
            "src",
            "data-src",
            "data-original",
            "data-lazy-src",
        ):
            value = values.get(key)

            if value:
                self.urls.append((value, 0))

        srcset = values.get("srcset", "")

        for item in srcset.split(","):

            parts = item.strip().split()

            if not parts:
                continue

            url = parts[0]
            width = 0

            if len(parts) > 1:
                match = re.match(r"(\d+)w", parts[1])

                if match:
                    width = int(match.group(1))

            self.urls.append((url, width))


class TextParser(HTMLParser):

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


# ---------------- TEXT UTILITIES ----------------

def clean_text(value: str) -> str:

    parser = TextParser()
    parser.feed(value or "")

    return re.sub(
        r"\s+",
        " ",
        unescape(" ".join(parser.parts))
    ).strip()


def valid_https_url(value: str) -> bool:

    try:
        parsed = urlparse(value)

        return (
            parsed.scheme == "https"
            and bool(parsed.netloc)
        )

    except ValueError:
        return False


# ---------------- IMAGE DISCOVERY ----------------

def image_candidates(entry: dict) -> list[tuple[str, int]]:

    candidates: list[tuple[str, int]] = []

    for media in entry.get("media_content", []):

        url = media.get("url")

        if url:
            try:
                width = int(media.get("width", 0))
            except (TypeError, ValueError):
                width = 0

            candidates.append((url, width))

    for media in entry.get("media_thumbnail", []):

        url = media.get("url")

        if url:
            try:
                width = int(media.get("width", 0))
            except (TypeError, ValueError):
                width = 0

            candidates.append((url, width))

    for enclosure in entry.get("enclosures", []):

        url = enclosure.get("href", "")

        if url and "image" in enclosure.get("type", ""):
            candidates.append((url, 0))

    parser = ImageParser()
    parser.feed(entry.get("summary", ""))

    base_url = entry.get("link", "")

    for url, width in parser.urls:

        absolute_url = urljoin(base_url, url)

        candidates.append((absolute_url, width))

    unique: dict[str, int] = {}

    for url, width in candidates:

        if not valid_https_url(url):
            continue

        unique[url] = max(
            unique.get(url, 0),
            width
        )

    return sorted(
        unique.items(),
        key=lambda item: (
            item[1] >= PREFERRED_IMAGE_WIDTH,
            item[1]
        ),
        reverse=True
    )


# ---------------- IMAGE QUALITY CHECK ----------------

def download_large_image(
    candidates: list[tuple[str, int]]
) -> dict[str, Any] | None:

    checked = 0

    for image_url, declared_width in candidates:

        if checked >= MAX_IMAGE_CANDIDATES:
            break

        if declared_width and declared_width < MIN_IMAGE_WIDTH:
            continue

        checked += 1

        response = None

        try:

            response = HTTP.get(
                image_url,
                timeout=25,
                stream=True
            )

            response.raise_for_status()

            content_type = response.headers.get(
                "Content-Type",
                ""
            ).lower()

            if content_type and not content_type.startswith("image/"):
                continue

            content_length = response.headers.get(
                "Content-Length"
            )

            if content_length:

                try:
                    if int(content_length) > MAX_IMAGE_BYTES:
                        continue
                except ValueError:
                    pass

            chunks = []
            total = 0

            for chunk in response.iter_content(64 * 1024):

                if not chunk:
                    continue

                total += len(chunk)

                if total > MAX_IMAGE_BYTES:
                    break

                chunks.append(chunk)

            if total > MAX_IMAGE_BYTES:
                continue

            image_data = b"".join(chunks)

            if not image_data:
                continue

            try:

                with Image.open(BytesIO(image_data)) as image:

                    width, height = image.size
                    image_format = image.format

                    if width < MIN_IMAGE_WIDTH:
                        print(
                            f"Rejected small image: {width}x{height}"
                        )
                        continue

                    if width + height > 10000:
                        continue

                    if image_format not in (
                        "JPEG",
                        "PNG",
                        "WEBP"
                    ):
                        continue

                    image.verify()

            except (
                UnidentifiedImageError,
                OSError,
                Image.DecompressionBombError
            ):
                continue

            extension = {
                "JPEG": "jpg",
                "PNG": "png",
                "WEBP": "webp",
            }[image_format]

            print(
                f"Accepted image: {width}x{height}"
            )

            return {
                "url": image_url,
                "data": image_data,
                "width": width,
                "height": height,
                "filename": f"science-news.{extension}",
            }

        except requests.RequestException as error:

            print(
                f"Image download failed: {error}",
                file=sys.stderr
            )

        finally:

            if response is not None:
                response.close()

    return None


# ---------------- ARTICLE DATE ----------------

def article_date(entry: dict) -> datetime | None:

    parsed = (
        entry.get("published_parsed")
        or entry.get("updated_parsed")
    )

    if parsed:

        return datetime(
            *parsed[:6],
            tzinfo=timezone.utc
        )

    value = (
        entry.get("published")
        or entry.get("updated")
    )

    if not value:
        return None

    try:

        result = parsedate_to_datetime(value)

        if result.tzinfo is None:
            result = result.replace(
                tzinfo=timezone.utc
            )

        return result.astimezone(timezone.utc)

    except (TypeError, ValueError, OverflowError):
        return None


# ---------------- FETCH ARTICLES ----------------

def fetch_articles() -> list[dict[str, Any]]:

    articles: dict[str, dict[str, Any]] = {}

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(days=14)
    )

    for feed_url in FEEDS:

        try:

            response = HTTP.get(
                feed_url,
                timeout=25
            )

            response.raise_for_status()

        except requests.RequestException as error:

            print(
                f"Could not fetch RSS feed {feed_url}: {error}",
                file=sys.stderr
            )

            continue

        feed = feedparser.parse(response.content)

        if feed.bozo and not feed.entries:

            print(
                f"Could not parse RSS feed: {feed_url}",
                file=sys.stderr
            )

            continue

        for entry in feed.entries:

            link = entry.get("link", "").strip()

            title = clean_text(
                entry.get("title", "")
            )

            description = clean_text(
                entry.get("summary", "")
            )

            if not (
                title
                and description
                and valid_https_url(link)
            ):
                continue

            published = article_date(entry)

            if published and published < cutoff:
                continue

            article_id = entry.get("id") or link

            key = hashlib.sha256(
                article_id.encode("utf-8")
            ).hexdigest()

            if key in articles:
                continue

            candidates = image_candidates(entry)

            photo = None

            if candidates:
                photo = download_large_image(candidates)

            if photo is None:
                print(
                    f"No suitable image; article will be sent without photo: {link}"
                )

            articles[key] = {
                "id": key,
                "title": title[:500],
                "description": description[:4000],
                "url": link,
                "image": photo,
                "source": urlparse(link).netloc.removeprefix("www."),
                "published_at": (
                    published.isoformat()
                    if published else ""
                ),
            }

    return sorted(
        articles.values(),
        key=lambda article: article["published_at"],
        reverse=True
    )


# ---------------- GEMINI TRANSLATION ----------------

def translate(
    article: dict[str, Any],
    api_key: str
) -> tuple[str, str]:

    endpoint = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{GEMINI_MODEL}:generateContent"
    )

    prompt = (
        "Translate the headline into natural Persian and "
        "summarize the article in 2-3 concise Persian sentences. "
        "Use only facts in the supplied text; do not infer "
        "or add claims. "
        'Return only valid JSON with string fields '
        '"title" and "summary".\n\n'
        f"Headline: {article['title']}\n"
        f"Article text: {article['description']}"
    )

    response = HTTP.post(
        endpoint,
        headers={
            "x-goog-api-key": api_key
        },
        json={
            "contents": [
                {
                    "parts": [
                        {"text": prompt}
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        },
        timeout=45
    )

    if not response.ok:

        raise RuntimeError(
            f"Gemini API error ({response.status_code}): "
            f"{response.text[:1000]}"
        )

    data = response.json()

    try:

        text = (
            data["candidates"][0]
            ["content"]["parts"][0]["text"].strip()
        )

        text = re.sub(
            r"^```(?:json)?\s*|\s*```$",
            "",
            text
        )

        translated = json.loads(text)

        title = translated["title"].strip()
        summary = translated["summary"].strip()

        if not title or not summary:
            raise ValueError(
                "Gemini returned an empty title or summary"
            )

        return title, summary

    except (
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        AttributeError
    ) as error:

        raise RuntimeError(
            "Gemini returned an invalid translation response"
        ) from error


# ---------------- TELEGRAM ----------------

def response_succeeded(
    response: requests.Response
) -> bool:

    if not response.ok:
        return False

    try:
        return response.json().get("ok") is True

    except ValueError:
        return False


def send_article(
    article: dict[str, Any],
    title: str,
    summary: str,
    token: str,
    channel: str
) -> None:

    title = title[:180]

    source_line = (
        f"منبع: {article['url']}"
    )[:700]

    endpoint = (
        f"https://api.telegram.org/bot{token}"
    )

    photo = article.get("image")

    if photo is not None:

        caption = (
            f"{title}\n\n"
            f"{summary[:max(0, 1024 - len(title) - len(source_line) - 4)]}\n\n"
            f"{source_line}"
        )

        photo_response = HTTP.post(
            f"{endpoint}/sendPhoto",

            data={
                "chat_id": channel,
                "caption": caption,
            },

            files={
                "photo": (
                    photo["filename"],
                    photo["data"],
                    "image/jpeg" if photo["filename"].endswith(".jpg")
                    else "image/png" if photo["filename"].endswith(".png")
                    else "image/webp",
                )
            },

            timeout=60
        )

        if response_succeeded(photo_response):
            return

        print(
            f"Telegram image upload failed: "
            f"{photo_response.text[:500]}",
            file=sys.stderr
        )

    # Send text if no image exists or image upload fails.

    message = (
        f"{title}\n\n"
        f"{summary[:3500]}\n\n"
        f"{source_line}"
    )

    message_response = HTTP.post(
        f"{endpoint}/sendMessage",

        data={
            "chat_id": channel,
            "text": message[:4096],
        },

        timeout=45
    )

    message_response.raise_for_status()

    if not response_succeeded(message_response):

        raise RuntimeError(
            f"Telegram rejected message: "
            f"{message_response.text[:500]}"
        )


# ---------------- POSTED HISTORY ----------------

def load_state() -> list[str]:

    if not STATE_PATH.exists():
        return []

    data = json.loads(
        STATE_PATH.read_text(
            encoding="utf-8"
        )
    )

    posted = data.get("posted_ids")

    if (
        not isinstance(posted, list)
        or not all(isinstance(item, str) for item in posted)
    ):

        raise ValueError(
            "data/posted.json must contain a posted_ids string array"
        )

    return posted


def save_state(posted_ids: list[str]) -> None:

    STATE_PATH.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    STATE_PATH.write_text(
        json.dumps(
            {
                "posted_ids": posted_ids[-1000:]
            },
            ensure_ascii=False,
            indent=2
        ) + "\n",
        encoding="utf-8"
    )


# ---------------- MAIN ----------------

def main() -> None:

    token = os.environ["TELEGRAM_BOT_TOKEN"]
    channel = os.environ["TELEGRAM_CHANNEL_ID"]
    gemini_key = os.environ["GEMINI_API_KEY"]

    posted_ids = load_state()
    already_posted = set(posted_ids)

    print("Fetching science news...")

    all_articles = fetch_articles()

    candidates = [
        article
        for article in all_articles
        if article["id"] not in already_posted
    ]

    print(
        f"Found {len(candidates)} new articles ready for publishing."
    )

    if not candidates:
        raise RuntimeError(
            "No recent, unseen articles were found."
        )

    selected = candidates[:ARTICLES_PER_RUN]

    sent = 0

    for article in selected:

        print(
            f"Translating: {article['title']}"
        )

        title, summary = translate(
            article,
            gemini_key
        )

        send_article(
            article,
            title,
            summary,
            token,
            channel
        )

        posted_ids.append(article["id"])
        save_state(posted_ids)

        sent += 1

        print(
            f"Posted {sent}/{len(selected)}: {article['url']}"
        )

        if sent < len(selected):
            time.sleep(2)

    print(
        f"Successfully published {sent} science stories."
    )


if __name__ == "__main__":
    main()
