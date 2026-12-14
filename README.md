# Persian Science News Telegram Bot

This scheduled GitHub Actions workflow publishes five science-news posts to a Telegram channel every day at 12:00 Tehran time. It reads RSS feeds from ScienceDaily, NASA, and Phys.org, uses Google Gemini to translate and summarize each story in Persian, and includes the article image and source link when the feed provides an image. Previously posted stories are recorded in `data/posted.json` to avoid repeats.

## Setup

1. Create a Telegram bot with [@BotFather](https://t.me/BotFather), add it as an administrator to your channel, and allow it to post messages.
2. Create a Gemini API key in [Google AI Studio](https://aistudio.google.com/apikey). The Gemini API has a free tier, but quotas and data-use terms can change; check Google's current terms before use.
3. In this repository, open **Settings → Secrets and variables → Actions → New repository secret** and add:
   - `TELEGRAM_BOT_TOKEN`: the token from BotFather.
   - `TELEGRAM_CHANNEL_ID`: the channel's `@username` or numeric chat ID.
   - `GEMINI_API_KEY`: the API key from Google AI Studio.
4. Under **Settings → Actions → General → Workflow permissions**, allow read and write permissions so the workflow can save its posted-story history.

The bot token and API key must only be stored as GitHub Actions secrets; do not commit them or post them in chat. Because the repository is public, the code and sent-story IDs are publicly visible, but secrets are not.

## Notes

- Each daily run sends five individual posts. Stories are selected from the latest 14 days, require an image in the RSS entry, and are not resent once recorded.
- If Telegram rejects an image, the bot logs the reason and falls back to a text post with the source link. If fewer than five eligible new stories are found, the workflow fails without sending any posts.
- The schedule is `08:30 UTC` (12:00 in Tehran). Change the cron expression in `.github/workflows/science-news.yml` to choose another time.
- The workflow needs `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHANNEL_ID` secrets before the scheduled run can publish. It is scheduled but cannot deliver until these are configured.
