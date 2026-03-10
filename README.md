# StickerBot 🎨

A sophisticated Telegram bot that turns any image into a sticker pack with AI-powered background removal and text overlays, plus an AI image generator.

---

## Features

| Command | Description |
|---|---|
| `/sticker` | Upload any image → remove BG (optional) → add text (optional) → create/expand sticker pack |
| `/image <prompt>` | Generate an AI image → regenerate or convert to a sticker |
| `/cancel` | Abort the current operation at any time |

### `/sticker` full flow
1. Send any image (photo or document, any size/format)
2. **Remove background?** — AI-powered background removal via `rembg`
3. **Add text?** — Optional text overlay with:
   - Custom text content
   - Position: Top / Center / Bottom
   - Color: White / Black / Yellow / Red / Blue / Green
4. **Pack short name** — unique ID (letters, numbers, underscores)
5. **Pack display title** — shown to Telegram users
6. **Emoji** — single emoji associated with the sticker
7. Bot creates the pack (or adds to it if it already exists) and sends you the link

### `/image` full flow
1. Bot sends prompt to Hugging Face Inference API (free)
2. You see the result and can:
   - 🔄 **Regenerate** — re-run the same prompt
   - ✅ **Use as Sticker** — runs through the full sticker creation flow above

---

## Setup

### 1. Clone & install dependencies

```bash
git clone <this repo>
cd STICKERBOT

python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt
```

> **Note:** `rembg` downloads the U2Net ONNX model (~170 MB) on first use. This happens automatically.

### 2. Configure environment

```bash
cp .env.example .env
```

Edit `.env`:

```
BOT_TOKEN=your_telegram_bot_token
HF_TOKEN=your_huggingface_token
```

- **BOT_TOKEN** → get from [@BotFather](https://t.me/BotFather) (`/newbot`)
- **HF_TOKEN** → free at [huggingface.co](https://huggingface.co) → Settings → Access Tokens → New token (Read)

### 3. Run

```bash
python bot.py
```

---

## Requirements

- Python 3.10+
- A Telegram Bot Token (free from @BotFather)
- A Hugging Face token (free account) for `/image`

### Key packages

| Package | Purpose |
|---|---|
| `python-telegram-bot` | Telegram Bot API wrapper |
| `rembg` | AI background removal (U2Net, runs locally) |
| `Pillow` | Image resizing, text overlay |
| `onnxruntime` | Runs the rembg model locally |
| `requests` | Hugging Face API calls |

---

## Notes

- **Background removal** runs 100% locally via `rembg` — no external API required.
- **AI image generation** uses the free Hugging Face Inference API. Rate limits apply on the free tier; the bot will report errors clearly.
- Sticker packs belong to the user who created them — the bot just manages them via the Telegram API.
- The bot must be running when you use it (it uses polling, not webhooks).
- To run as a background service, use `systemd`, `screen`, `tmux`, or `nohup`.
