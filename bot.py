#!/usr/bin/env python3
import os
import io
import logging
import textwrap
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from rembg import remove, new_session
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputSticker,
    InputFile,
)
import telegram.error
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
STICKER_SIZE = 512

# ── Conversation states ──────────────────────────────────────────────────────
(
    WAITING_IMAGE,
    ASK_REMOVE_BG,
    ASK_BG_QUALITY,
    ASK_ADD_TEXT,
    WAITING_TEXT,
    ASK_TEXT_POSITION,
    ASK_FONT_SIZE,
    ASK_TEXT_COLOR,
    ASK_TEXT_OUTLINE,
    ASK_TEXT_BG_BOX,
    ASK_PACK_NAME,
    ASK_PACK_TITLE,
    ASK_EMOJI,
) = range(13)

# ── Cached rembg sessions (avoids re-loading model on every call) ────────────
_SESSION_STANDARD: object = None
_SESSION_HQ: object = None


def _get_session(quality: str):
    global _SESSION_STANDARD, _SESSION_HQ
    if quality == "hq":
        if _SESSION_HQ is None:
            _SESSION_HQ = new_session("u2net")
        return _SESSION_HQ
    if _SESSION_STANDARD is None:
        _SESSION_STANDARD = new_session("u2net")
    return _SESSION_STANDARD

# ── System font search paths ─────────────────────────────────────────────────
FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/ubuntu/Ubuntu-B.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial Bold.ttf",
]

FONT_SIZES = {"small": 30, "medium": 46, "large": 62}

COLOR_MAP = {
    "clr_white":  ("White",  "#FFFFFF"),
    "clr_black":  ("Black",  "#000000"),
    "clr_yellow": ("Yellow", "#FFE600"),
    "clr_red":    ("Red",    "#FF3333"),
    "clr_blue":   ("Blue",   "#3399FF"),
    "clr_green":  ("Green",  "#33DD66"),
    "clr_orange": ("Orange", "#FF8800"),
    "clr_pink":   ("Pink",   "#FF66CC"),
}


# ── Image helpers ─────────────────────────────────────────────────────────────

def resize_to_sticker(img: Image.Image) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size
    # Scale so the LONGEST side is EXACTLY 512px (upscales small images too)
    scale = STICKER_SIZE / max(w, h)
    new_w = min(round(w * scale), STICKER_SIZE)
    new_h = min(round(h * scale), STICKER_SIZE)
    img = img.resize((new_w, new_h), Image.LANCZOS)
    # Center on a 512x512 transparent canvas
    canvas = Image.new("RGBA", (STICKER_SIZE, STICKER_SIZE), (0, 0, 0, 0))
    offset_x = (STICKER_SIZE - new_w) // 2
    offset_y = (STICKER_SIZE - new_h) // 2
    canvas.paste(img, (offset_x, offset_y), img)
    return canvas


def _feather_alpha(img: Image.Image, radius: float = 1.2) -> Image.Image:
    """Smooth the alpha channel edges with a subtle Gaussian feather."""
    r, g, b, a = img.split()
    a_smooth = a.filter(ImageFilter.GaussianBlur(radius=radius))
    return Image.merge("RGBA", (r, g, b, a_smooth))


def strip_background(img_bytes: bytes, quality: str = "standard") -> bytes:
    """Remove background. quality='standard' is fast; quality='hq' uses alpha matting."""
    session = _get_session(quality)
    if quality == "hq":
        result = remove(
            img_bytes,
            session=session,
            alpha_matting=True,
            alpha_matting_foreground_threshold=240,
            alpha_matting_background_threshold=10,
            alpha_matting_erode_size=10,
        )
    else:
        result = remove(img_bytes, session=session)

    img = Image.open(io.BytesIO(result)).convert("RGBA")
    img = _feather_alpha(img, radius=0.8 if quality == "standard" else 1.4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def get_font(size: int):
    for path in FONT_PATHS:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default(size=size)


def _wrap_text(text: str, font_size: int) -> str:
    """Wrap text so it fits within the sticker width."""
    chars_per_line = max(8, int(STICKER_SIZE / (font_size * 0.55)))
    return "\n".join(textwrap.wrap(text, width=chars_per_line))


def _draw_rounded_rect(
    draw: ImageDraw.ImageDraw,
    bbox: tuple,
    radius: int,
    fill: tuple,
) -> None:
    x1, y1, x2, y2 = bbox
    draw.rectangle([x1 + radius, y1, x2 - radius, y2], fill=fill)
    draw.rectangle([x1, y1 + radius, x2, y2 - radius], fill=fill)
    draw.ellipse([x1, y1, x1 + 2 * radius, y1 + 2 * radius], fill=fill)
    draw.ellipse([x2 - 2 * radius, y1, x2, y1 + 2 * radius], fill=fill)
    draw.ellipse([x1, y2 - 2 * radius, x1 + 2 * radius, y2], fill=fill)
    draw.ellipse([x2 - 2 * radius, y2 - 2 * radius, x2, y2], fill=fill)


def add_text_to_image(
    img: Image.Image,
    text: str,
    position: str,
    font_size_key: str,
    color_hex: str,
    outline: bool,
    text_bg_box: bool,
) -> Image.Image:
    draw = ImageDraw.Draw(img)
    font_size = FONT_SIZES.get(font_size_key, 46)
    font = get_font(font_size)
    wrapped = _wrap_text(text, font_size)
    spacing = max(4, font_size // 8)

    bbox = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=spacing)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    pad_x, pad_y = 18, 10
    x = (STICKER_SIZE - text_w) // 2
    if position == "top":
        y = pad_y * 2
    elif position == "bottom":
        y = STICKER_SIZE - text_h - pad_y * 2
    else:
        y = (STICKER_SIZE - text_h) // 2

    # Optional semi-transparent background box
    if text_bg_box:
        box = (
            x - pad_x,
            y - pad_y,
            x + text_w + pad_x,
            y + text_h + pad_y,
        )
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ov_draw = ImageDraw.Draw(overlay)
        _draw_rounded_rect(ov_draw, box, radius=16, fill=(0, 0, 0, 160))
        img = Image.alpha_composite(img, overlay)
        draw = ImageDraw.Draw(img)

    # Crisp outline: draw text at 12 offsets before the fill
    if outline:
        r, g, b = tuple(int(color_hex.lstrip("#")[i:i+2], 16) for i in (0, 2, 4))
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        outline_color = (0, 0, 0, 255) if lum > 128 else (255, 255, 255, 255)
        stroke = max(2, font_size // 18)
        offsets = [
            (-stroke, 0), (stroke, 0), (0, -stroke), (0, stroke),
            (-stroke, -stroke), (-stroke, stroke), (stroke, -stroke), (stroke, stroke),
            (-stroke * 2, 0), (stroke * 2, 0), (0, -stroke * 2), (0, stroke * 2),
        ]
        for dx, dy in offsets:
            draw.multiline_text(
                (x + dx, y + dy), wrapped, font=font,
                fill=outline_color, spacing=spacing,
            )

    draw.multiline_text((x, y), wrapped, font=font, fill=color_hex, spacing=spacing)
    return img


def pil_to_webp_bytes(img: Image.Image) -> bytes:
    """Convert to WEBP, auto-reducing quality to stay under Telegram's 512 KB limit."""
    limit = 512 * 1024
    for quality in (90, 80, 70, 60, 50, 40):
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=quality)
        if buf.tell() <= limit:
            buf.seek(0)
            return buf.getvalue()
    # Final fallback: lossless max compression
    buf = io.BytesIO()
    img.save(buf, format="WEBP", lossless=True, method=6)
    buf.seek(0)
    return buf.getvalue()


# ── Keyboard helpers ──────────────────────────────────────────────────────────

def kb_col(*buttons: tuple) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data)] for label, data in buttons]
    )


def kb_row(*buttons: tuple) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=data) for label, data in buttons]]
    )


# ── /start ────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 *StickerBot*\n\n"
        "🖼 `/sticker` — Turn any image into a Telegram sticker pack\n"
        "  • AI background removal (Standard or High Quality)\n"
        "  • Text overlay with font size, color, outline & background box\n"
        "  • Any image size or format\n\n"
        "❌ `/cancel` — Abort at any time\n\n"
        "_Send /sticker to begin!_",
        parse_mode="Markdown",
    )


# ── /sticker entry ────────────────────────────────────────────────────────────

async def cmd_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "📸 *Send me any image* — photo or document, any size, any format.\n"
        "I'll guide you through the rest!",
        parse_mode="Markdown",
    )
    return WAITING_IMAGE


# ── Step 1 — Receive image ────────────────────────────────────────────────────

async def receive_image(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg.photo:
        file = await msg.photo[-1].get_file()
    elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
        file = await msg.document.get_file()
    else:
        await msg.reply_text("❌ That doesn't look like an image. Please send a photo or image file.")
        return WAITING_IMAGE

    buf = io.BytesIO()
    await file.download_to_memory(buf)
    context.user_data["image_bytes"] = buf.getvalue()

    return await ask_remove_bg(msg, context)


# ── Step 2 — Remove background ────────────────────────────────────────────────

async def ask_remove_bg(message, context: ContextTypes.DEFAULT_TYPE):
    await message.reply_text(
        "🪄 *Remove the background?*\n_(AI-powered — works best on clear subjects)_",
        reply_markup=kb_col(
            ("✅ Yes — Standard (fast)", "rm_bg_standard"),
            ("✨ Yes — High Quality (better edges, slower)", "rm_bg_hq"),
            ("🚫 No — Keep original", "rm_bg_no"),
        ),
        parse_mode="Markdown",
    )
    return ASK_REMOVE_BG


async def cb_remove_bg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    choice = query.data
    if choice == "rm_bg_standard":
        context.user_data["remove_bg"] = "standard"
        await query.edit_message_text("✅ Background removal: *Standard*", parse_mode="Markdown")
    elif choice == "rm_bg_hq":
        context.user_data["remove_bg"] = "hq"
        await query.edit_message_text("✨ Background removal: *High Quality*", parse_mode="Markdown")
    else:
        context.user_data["remove_bg"] = None
        await query.edit_message_text("🚫 Background removal: *Off*", parse_mode="Markdown")
    return await ask_add_text(query.message, context)


# ── Step 3 — Add text ─────────────────────────────────────────────────────────

async def ask_add_text(message, context: ContextTypes.DEFAULT_TYPE):
    await message.reply_text(
        "✍️ *Add text to your sticker?*",
        reply_markup=kb_row(("✍️ Yes, add text", "txt_yes"), ("🚫 No text", "txt_no")),
        parse_mode="Markdown",
    )
    return ASK_ADD_TEXT


async def cb_add_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["add_text"] = query.data == "txt_yes"

    if context.user_data["add_text"]:
        await query.edit_message_text("✍️ Text overlay: *ON*", parse_mode="Markdown")
        await query.message.reply_text(
            "⌨️ *Type the text* you want on the sticker:\n"
            "_(It will be auto-wrapped to fit)_",
            parse_mode="Markdown",
        )
        return WAITING_TEXT
    else:
        await query.edit_message_text("🚫 Text overlay: *OFF*", parse_mode="Markdown")
        return await ask_pack_name(query.message, context)


# ── Step 4 — Text content ─────────────────────────────────────────────────────

async def receive_text_content(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["text_content"] = update.message.text.strip()
    await update.message.reply_text(
        "📍 *Where should the text appear?*",
        reply_markup=kb_col(
            ("⬆️ Top", "pos_top"),
            ("↔️ Center", "pos_center"),
            ("⬇️ Bottom", "pos_bottom"),
        ),
        parse_mode="Markdown",
    )
    return ASK_TEXT_POSITION


async def cb_text_position(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pos_map = {"pos_top": "top", "pos_center": "center", "pos_bottom": "bottom"}
    pos = pos_map[query.data]
    context.user_data["text_position"] = pos
    await query.edit_message_text(f"📍 Position: *{pos.capitalize()}*", parse_mode="Markdown")

    await query.message.reply_text(
        "🔡 *Font size?*",
        reply_markup=kb_col(
            ("🔸 Small", "fs_small"),
            ("🔶 Medium", "fs_medium"),
            ("🔷 Large", "fs_large"),
        ),
        parse_mode="Markdown",
    )
    return ASK_FONT_SIZE


async def cb_font_size(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    size_map = {"fs_small": "small", "fs_medium": "medium", "fs_large": "large"}
    label_map = {"fs_small": "Small", "fs_medium": "Medium", "fs_large": "Large"}
    context.user_data["font_size"] = size_map[query.data]
    await query.edit_message_text(
        f"🔡 Font size: *{label_map[query.data]}*", parse_mode="Markdown"
    )
    await query.message.reply_text(
        "🎨 *Text color:*",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("⬜ White", callback_data="clr_white"),
             InlineKeyboardButton("⬛ Black", callback_data="clr_black")],
            [InlineKeyboardButton("🟡 Yellow", callback_data="clr_yellow"),
             InlineKeyboardButton("🔴 Red", callback_data="clr_red")],
            [InlineKeyboardButton("🔵 Blue", callback_data="clr_blue"),
             InlineKeyboardButton("🟢 Green", callback_data="clr_green")],
            [InlineKeyboardButton("🟠 Orange", callback_data="clr_orange"),
             InlineKeyboardButton("🩷 Pink", callback_data="clr_pink")],
        ]),
        parse_mode="Markdown",
    )
    return ASK_TEXT_COLOR


async def cb_text_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    label, hex_color = COLOR_MAP[query.data]
    context.user_data["text_color"] = hex_color
    await query.edit_message_text(f"🎨 Text color: *{label}*", parse_mode="Markdown")

    await query.message.reply_text(
        "✏️ *Add a crisp text outline?*\n"
        "_(Automatically picks black or white outline based on your text color)_",
        reply_markup=kb_row(("✅ Yes, add outline", "outline_yes"), ("🚫 No outline", "outline_no")),
        parse_mode="Markdown",
    )
    return ASK_TEXT_OUTLINE


async def cb_text_outline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["text_outline"] = query.data == "outline_yes"
    label = "✅ Outline: *ON*" if context.user_data["text_outline"] else "🚫 Outline: *OFF*"
    await query.edit_message_text(label, parse_mode="Markdown")

    await query.message.reply_text(
        "📦 *Add a text background box?*\n"
        "_(Semi-transparent dark box behind the text for maximum readability)_",
        reply_markup=kb_row(("✅ Yes, add box", "textbg_yes"), ("🚫 No box", "textbg_no")),
        parse_mode="Markdown",
    )
    return ASK_TEXT_BG_BOX


async def cb_text_bg_box(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data["text_bg_box"] = query.data == "textbg_yes"
    label = "✅ Text box: *ON*" if context.user_data["text_bg_box"] else "🚫 Text box: *OFF*"
    await query.edit_message_text(label, parse_mode="Markdown")
    return await ask_pack_name(query.message, context)


# ── Step 5 — Pack name & title ────────────────────────────────────────────────

async def ask_pack_name(message, context: ContextTypes.DEFAULT_TYPE):
    await message.reply_text(
        "📦 *Sticker pack short name* (unique ID):\n\n"
        "• Letters, numbers and underscores only\n"
        "• Example: `my_cool_pack`\n"
        "• Telegram will append `_by_<botname>` automatically",
        parse_mode="Markdown",
    )
    return ASK_PACK_NAME


async def receive_pack_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    sanitized = "".join(c for c in raw if c.isalnum() or c == "_").strip("_")
    if not sanitized:
        await update.message.reply_text(
            "❌ Invalid name — use only letters, numbers and underscores. Try again:"
        )
        return ASK_PACK_NAME
    if not sanitized[0].isalpha():
        sanitized = "s" + sanitized
    context.user_data["pack_name"] = sanitized[:48]

    await update.message.reply_text(
        "🏷️ *Sticker pack display title:*\n_(The full name shown to Telegram users)_",
        parse_mode="Markdown",
    )
    return ASK_PACK_TITLE


async def receive_pack_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    title = update.message.text.strip()
    if not title:
        await update.message.reply_text("❌ Title can't be empty. Try again:")
        return ASK_PACK_TITLE
    context.user_data["pack_title"] = title[:64]

    await update.message.reply_text(
        "😀 *Send a single emoji* that best represents this sticker pack:\n_(e.g. 🔥, 😂, 🐱)_",
        parse_mode="Markdown",
    )
    return ASK_EMOJI


async def receive_emoji(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    context.user_data["emoji"] = text if text else "🎨"
    return await build_and_send_sticker(update, context)


# ── Sticker builder ───────────────────────────────────────────────────────────

async def build_and_send_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    status = await msg.reply_text("⚙️ *Building your sticker…*", parse_mode="Markdown")

    try:
        img_bytes = context.user_data["image_bytes"]
        bg_quality = context.user_data.get("remove_bg")

        if bg_quality:
            label = "High Quality" if bg_quality == "hq" else "Standard"
            await status.edit_text(
                f"🪄 *Removing background ({label})…*\n_This may take a moment_",
                parse_mode="Markdown",
            )
            img_bytes = strip_background(img_bytes, quality=bg_quality)

        img = Image.open(io.BytesIO(img_bytes))
        img = resize_to_sticker(img)

        if context.user_data.get("add_text") and context.user_data.get("text_content"):
            img = add_text_to_image(
                img,
                context.user_data["text_content"],
                context.user_data.get("text_position", "bottom"),
                context.user_data.get("font_size", "medium"),
                context.user_data.get("text_color", "#FFFFFF"),
                context.user_data.get("text_outline", True),
                context.user_data.get("text_bg_box", False),
            )

        webp_bytes = pil_to_webp_bytes(img)
        bot = context.bot
        bot_info = await bot.get_me()
        user_id = update.effective_user.id

        pack_short = f"{context.user_data['pack_name']}_by_{bot_info.username}"
        pack_title = context.user_data["pack_title"]
        emoji = context.user_data.get("emoji", "🎨")

        # Step 1 — Upload the WebP file to Telegram and get back a file_id string.
        # InputSticker.sticker must be a file_id string, NOT a raw file object.
        await status.edit_text("📤 *Uploading sticker file…*", parse_mode="Markdown")
        uploaded = await bot.upload_sticker_file(
            user_id=user_id,
            sticker=InputFile(io.BytesIO(webp_bytes), filename="sticker.webp"),
            sticker_format="static",
        )

        # Step 2 — Build InputSticker using the returned file_id string.
        input_sticker = InputSticker(
            sticker=uploaded.file_id,
            emoji_list=[emoji],
            format="static",
        )

        # Step 3 — Add to existing pack or create a new one.
        await status.edit_text("📦 *Finalising sticker pack…*", parse_mode="Markdown")
        pack_exists = False
        try:
            await bot.add_sticker_to_set(
                user_id=user_id,
                name=pack_short,
                sticker=input_sticker,
            )
            pack_exists = True
        except telegram.error.BadRequest as e:
            err = str(e).lower()
            if not any(k in err for k in ("stickerset_invalid", "not found", "invalid")):
                raise  # Re-raise real errors (format / dimension / permission)

        if not pack_exists:
            await bot.create_new_sticker_set(
                user_id=user_id,
                name=pack_short,
                title=pack_title,
                stickers=[input_sticker],
            )
            await status.edit_text(
                f"🎉 *Sticker pack created!*\n\n"
                f"📦 Title: *{pack_title}*\n"
                f"🔑 Short name: `{pack_short}`\n"
                f"🔗 [Add to Telegram](https://t.me/addstickers/{pack_short})",
                parse_mode="Markdown",
                disable_web_page_preview=False,
            )
        else:
            await status.edit_text(
                f"✅ *Sticker added to your pack!*\n\n"
                f"🔗 [View pack](https://t.me/addstickers/{pack_short})",
                parse_mode="Markdown",
                disable_web_page_preview=False,
            )

    except Exception as e:
        logger.error("Sticker build error", exc_info=True)
        await status.edit_text(f"❌ *Something went wrong:*\n`{str(e)[:300]}`", parse_mode="Markdown")

    context.user_data.clear()
    return ConversationHandler.END



# ── /cancel ───────────────────────────────────────────────────────────────────

async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "❌ *Cancelled.* Use /sticker to start again.",
        parse_mode="Markdown",
    )
    return ConversationHandler.END


async def fallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❓ Unexpected input. Use /cancel to abort or keep following the steps."
    )


STICKER_STATES = {
    ASK_REMOVE_BG:    [CallbackQueryHandler(cb_remove_bg,      pattern="^rm_bg_")],
    ASK_ADD_TEXT:     [CallbackQueryHandler(cb_add_text,       pattern="^txt_")],
    WAITING_TEXT:     [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text_content)],
    ASK_TEXT_POSITION:[CallbackQueryHandler(cb_text_position,  pattern="^pos_")],
    ASK_FONT_SIZE:    [CallbackQueryHandler(cb_font_size,      pattern="^fs_")],
    ASK_TEXT_COLOR:   [CallbackQueryHandler(cb_text_color,     pattern="^clr_")],
    ASK_TEXT_OUTLINE: [CallbackQueryHandler(cb_text_outline,   pattern="^outline_")],
    ASK_TEXT_BG_BOX:  [CallbackQueryHandler(cb_text_bg_box,    pattern="^textbg_")],
    ASK_PACK_NAME:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_pack_name)],
    ASK_PACK_TITLE:   [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_pack_title)],
    ASK_EMOJI:        [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_emoji)],
}

FALLBACKS = [
    CommandHandler("cancel", cmd_cancel),
    MessageHandler(filters.ALL, fallback),
]


# ── Application bootstrap ─────────────────────────────────────────────────────

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set — create a .env file with your token.")

    app = Application.builder().token(BOT_TOKEN).build()

    sticker_conv = ConversationHandler(
        entry_points=[CommandHandler("sticker", cmd_sticker)],
        states={
            WAITING_IMAGE: [
                MessageHandler(
                    filters.PHOTO | filters.Document.IMAGE, receive_image
                )
            ],
            **STICKER_STATES,
        },
        fallbacks=FALLBACKS,
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(sticker_conv)

    if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
        port = int(os.environ.get("PORT", 10000))

        class _Health(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
            def log_message(self, *a):
                pass

        srv = HTTPServer(("0.0.0.0", port), _Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        logger.info("Render: health server on port %s, bot polling…", port)

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
