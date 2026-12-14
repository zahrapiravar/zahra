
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
from pathlib import Path
from urllib.parse import urlparse

import feedparser
import requests


FEEDS = (
    "https://www.sciencedaily.com/rss/all.xml",
    "https://www.nasa.gov/feed/",
    "https://phys.org/rss-feed/",
)

STATE_PATH = Path("data/posted.json")

HTTP = requests.Session()
HTTP.headers.update({
    "User-Agent": "PersianScienceNewsBot/1.0 (+https://github.com/zahrapiravar/zahra)"
})


class ImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag.lower() != "img":
            return

        values = dict(attrs)

        for key in ("src", "data-src"):
            value = values.get(key)
            if value:
                self.urls.append(value)


class TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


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
        return parsed.scheme == "https" and bool(parsed.netloc)
    except ValueError:
        return False


def image_url(entry: dict) -> str | None:
    candidates: list[str] = []

    for media in entry.get("media_content", []):
        if media.get("url"):
            candidates.append(media["url"])

    for media in entry.get("media_thumbnail", []):
        if media.get("url"):
            candidates.append(media["url"])

    for enclosure in entry.get("enclosures", []):
        if enclosure.get("href"):
            candidates.append(enclosure["href"])

    parser = ImageParser()
    parser.feed(entry.get("summary", ""))

    candidates.extend(parser.urls)

    return next(
        (
            candidate
            for candidate in candidates
            if valid_https_url(candidate)
        ),
        None
    )


def article_date(entry: dict) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")

    if parsed:
        return datetime(*parsed[:6], tzinfo=timezone.utc)

    value = entry.get("published") or entry.get("updated")

    if not value:
        return None

    try:
        result = parsedate_to_datetime(value)

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except (TypeError, ValueError, OverflowError):
        return None


def fetch_articles() -> list[dict[str, str]]:
    articles: dict[str, dict[str, str]] = {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=14)

    for feed_url in FEEDS:
        try:
            response = HTTP.get(feed_url, timeout=25)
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
            title = clean_text(entry.get("title", ""))
            description = clean_text(entry.get("summary", ""))
            photo = image_url(entry)

            if not (
                title
                and description
                and valid_https_url(link)
                and photo
            ):
                continue

            published = article_date(entry)

            if published and published < cutoff:
                continue

            article_id = entry.get("id") or link

            key = hashlib.sha256(
                article_id.encode("utf-8")
            ).hexdigest()

            articles.setdefault(key, {
                "id": key,
                "title": title[:500],
                "description": description[:4000],
                "url": link,
                "image": photo,
                "source": urlparse(link).netloc.removeprefix("www."),
                "published_at": (
                    published.isoformat() if published else ""
                ),
            })

    return sorted(
        articles.values(),
        key=lambda article: article["published_at"],
        reverse=True
    )


def translate(
    article: dict[str, str],
    api_key: str
) -> tuple[str, str]:

    model = os.getenv(
        "GEMINI_MODEL",
        "gemini-3.5-flash-lite"
    )

    endpoint = (
        f"https://generativelanguage.googleapis.com/"
        f"v1beta/models/{model}:generateContent"
    )

    prompt = (
        "Translate the headline into natural Persian and summarize "
        "the article in 2-3 concise Persian sentences. "
        "Use only facts in the supplied text; do not infer or add claims. "
        'Return only valid JSON with string fields "title" and "summary".\n\n'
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
                "responseMimeType": "application/json"
            }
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
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()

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
        json.JSONDecodeError,
        AttributeError
    ) as error:

        raise RuntimeError(
            f"Gemini returned an invalid translation response: {data}"
        ) from error


def response_succeeded(response: requests.Response) -> bool:
    if not response.ok:
        return False

    try:
        return response.json().get("ok") is True

    except ValueError:
        return False


def send_article(
    article: dict[str, str],
    title: str,
    summary: str,
    token: str,
    channel: str
) -> None:

    title = title[:180]

    source_line = f"منبع: {article['url']}"[:700]

    summary_limit = max(
        0,
        1024 - len(title) - len(source_line) - 4
    )

    caption = (
        f"{title}\n\n"
        f"{summary[:summary_limit]}\n\n"
        f"{source_line}"
    )

    endpoint = f"https://api.telegram.org/bot{token}"

    photo_response = HTTP.post(
        f"{endpoint}/sendPhoto",
        data={
            "chat_id": channel,
            "photo": article["image"],
            "caption": caption
        },
        timeout=45
    )

    if response_succeeded(photo_response):
        return

    print(
        f"Telegram could not send image for {article['url']}; "
        f"trying text-only delivery: {photo_response.text[:500]}",
        file=sys.stderr
    )

    message = (
        f"{title}\n\n"
        f"{summary[:3500]}\n\n"
        f"{source_line}"
    )

    message_response = HTTP.post(
        f"{endpoint}/sendMessage",
        data={
            "chat_id": channel,
            "text": message[:4096]
        },
        timeout=45
    )

    message_response.raise_for_status()

    if not response_succeeded(message_response):
        raise RuntimeError(
            f"Telegram rejected a message: "
            f"{message_response.text[:500]}"
        )


def load_state() -> list[str]:
    if not STATE_PATH.exists():
        return []

    data = json.loads(
        STATE_PATH.read_text(encoding="utf-8")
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
            {"posted_ids": posted_ids[-1000:]},
            ensure_ascii=False,
            indent=2
        ) + "\n",
        encoding="utf-8"
    )


def main() -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    channel = os.environ["TELEGRAM_CHANNEL_ID"]
    gemini_key = os.environ["GEMINI_API_KEY"]

    posted_ids = load_state()
    already_posted = set(posted_ids)

    print("Fetching science news...")

    candidates = [
        article
        for article in fetch_articles()
        if article["id"] not in already_posted
    ]

    print(f"Found {len(candidates)} new articles.")

    if len(candidates) < 5:
        raise RuntimeError(
            f"Only {len(candidates)} recent, unseen articles "
            f"with images were found; 5 are required"
        )

    sent = 0

    for article in candidates[:5]:

        print(f"Translating: {article['title']}")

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
            f"Posted {sent}/5: {article['url']}"
        )

        if sent < 5:
            time.sleep(2)

    print("Successfully published all five science stories.")


if __name__ == "__main__":
    main()
