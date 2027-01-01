<div align="center">

# 🎬 OWO Downloader Bot

**Universal, Fast & Free-Tier Ready Telegram Video & Audio Downloader Bot**

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![yt-dlp](https://img.shields.io/badge/Engine-yt--dlp-FF0000?style=for-the-badge&logo=youtube&logoColor=white)](https://github.com/yt-dlp/yt-dlp)
[![Telegram Bot API](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://core.telegram.org/bots/api)
[![Render Free Tier](https://img.shields.io/badge/Deploy-Render%20Free-46E3B7?style=for-the-badge&logo=render&logoColor=black)](https://render.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

*Download videos & MP3 audio from YouTube, TikTok (no watermark), Instagram, Facebook, X/Twitter, Reddit, and **1000+ websites** — engineered with a 3-tier fallback pipeline and multi-layer Render Free Tier keep-alive!*

⭐ **If you find this project useful, please give it a Star!** ⭐

</div>

---

## ✨ Why OWO Downloader Bot?

Most Telegram downloader bots break when a single extractor fails or crash on free hosting due to memory/disk limits and 15-minute idle spin-downs. **OWO Downloader Bot** solves all of that out of the box:

- 🌐 **Universal 1000+ Site Support** — YouTube, Shorts, TikTok, Instagram Reels/Posts, Facebook, X/Twitter, Reddit, Vimeo, Twitch, and any site with `og:video` or direct MP4 streams.
- 🛡️ **3-Tier Resilient Fallback Engine** — Never relies on a single point of failure:
  1. **Tier 1 (`yt-dlp`)**: Primary extractor with smart `< 49 MB` format selection + `ffmpeg` auto-compression fallback.
  2. **Tier 2 (`Cobalt API`)**: Automatic fallback to configurable Cobalt instances (`COBALT_API_URLS`).
  3. **Tier 3 (`TikWM` & `OpenGraph`)**: No-watermark TikTok API fallback + generic HTML `og:video` / direct stream extraction.
- ⚡ **Instant Repeat Delivery (`file_id` Cache)** — SQLite-backed Telegram `file_id` cache serves previously downloaded URLs instantaneously with zero re-downloading.
- 🎛️ **Interactive Quality & Audio Modes** — Paste any link for instant auto-download, use `/quality <url>` for resolution selection (`Best`, `720p`, `480p`, `360p`, `Audio MP3`), or `/audio <url>` for MP3 extraction.
- 🔋 **Multi-Layer Render Free Tier Keep-Alive** — Built specifically to stay alive 24/7 on `$0/month` hosting.

---

## 🎯 Supported Platforms

| Platform | Video | Audio (MP3) | Fallback Support | Notes |
| :--- | :---: | :---: | :---: | :--- |
| **YouTube & Shorts** | ✅ | ✅ | `yt-dlp` → `Cobalt` | Auto-fits under Telegram's 50 MB limit |
| **TikTok** | ✅ | ✅ | `yt-dlp` → `Cobalt` → `TikWM` | No-watermark HD/SD support |
| **Instagram Reels / Posts** | ✅ | ✅ | `yt-dlp` → `Cobalt` → `OpenGraph` | Optional `COOKIES_TEXT` for restricted posts |
| **Facebook & fb.watch** | ✅ | ✅ | `yt-dlp` → `Cobalt` → `OpenGraph` | Public videos & Reels |
| **X / Twitter & Reddit** | ✅ | ✅ | `yt-dlp` → `Cobalt` | Supports v.redd.it audio+video merging |
| **1000+ Other Sites** | ✅ | ✅ | `yt-dlp` → `OpenGraph` | Direct `.mp4` & `og:video` tags |

---

## 🔋 Multi-Layer Self-Pinging & Keep-Alive (Render Free Tier)

Render Free Web Services spin down after **15 minutes** of no inbound HTTP traffic. OWO Downloader Bot combines **4 independent keep-alive layers**:

1. **Built-in `aiohttp` Health Server** — Exposes `/`, `/health`, `/ping`, and `/stats` on `0.0.0.0:$PORT`.
2. **Async Internal Self-Pinger (`SelfPinger`)** — Rotates requests across `/health`, `/ping`, and `/` on `RENDER_EXTERNAL_URL`, `SELF_PING_URL`, `EXTRA_PING_URLS`, and `127.0.0.1:$PORT` every ~8 minutes with randomized jitter.
3. **GitHub Actions External Cron (`.github/workflows/keepalive.yml`)** — Pings your Render URL externally every 10 minutes so Render's edge router resets the idle timer 24/7.
4. **Webhook Auto-Wake (`USE_WEBHOOK=true`)** — Optional Telegram Webhook mode on `/webhook` so incoming Telegram updates automatically wake the service if it ever sleeps.

> 💡 **Bonus:** You can also point free external monitors like [UptimeRobot](https://uptimerobot.com/) or [Cron-job.org](https://cron-job.org/) at `https://<your-app>.onrender.com/ping`!

---

## 🚀 Deploy to Render Free Tier (1-Click Blueprint)

1. **Fork or Clone** this repository to your GitHub account.
2. Create a Telegram bot via [@BotFather](https://t.me/BotFather) and copy your `BOT_TOKEN`.
3. In [Render](https://render.com/), click **New → Blueprint** and connect your GitHub repo (uses [`render.yaml`](render.yaml) + [`Dockerfile`](Dockerfile) with `ffmpeg` pre-installed).
4. Set `BOT_TOKEN` in Render's Environment Variables.
5. *(Recommended)* In your GitHub repo **Settings → Secrets and variables → Actions → Variables**, add `RENDER_URL` = `https://<your-app>.onrender.com` so the included GitHub Actions workflow pings your bot every 10 minutes.

---

## 💻 Local Development

```bash
# 1. Clone the repository
git clone https://github.com/<your-username>/owo-downloader-bot.git
cd owo-downloader-bot

# 2. Create virtual environment & install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. Configure environment
cp .env.example .env
# Edit .env and set your BOT_TOKEN

# 4. Run the bot
python main.py
```

---

## 🧪 Running Tests

```bash
.venv/bin/pytest -v
```

---

## 🤖 Bot Commands

| Command | Description |
| :--- | :--- |
| `<paste any URL>` | Auto-downloads best quality under 49 MB |
| `/quality <url>` | Interactive quality picker (`Best`, `720p`, `480p`, `360p`, `MP3`) |
| `/audio <url>` | Extracts and sends MP3 audio |
| `/status` | Shows uptime, download stats, and self-ping health |
| `/help` | Shows usage guide |

---

## 🤝 Contributing

Contributions, issues, and feature requests are welcome!
1. Fork the Project
2. Create your Feature Branch (`git checkout -b feature/AmazingFeature`)
3. Commit your Changes (`git commit -m 'Add some AmazingFeature'`)
4. Push to the Branch (`git push origin feature/AmazingFeature`)
5. Open a Pull Request

---

## 📄 License

Distributed under the MIT License. See [`LICENSE`](LICENSE) for more information.
