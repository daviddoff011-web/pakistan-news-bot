import os
import re
import json
import time
import base64
import hashlib
import textwrap
from io import BytesIO
from urllib.parse import urljoin

import requests
import feedparser
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

try:
    import arabic_reshaper
    HAS_ARABIC_RESHAPER = True
except ImportError:
    arabic_reshaper = None
    HAS_ARABIC_RESHAPER = False

try:
    from bidi.algorithm import get_display
    HAS_BIDI = True
except ImportError:
    get_display = None
    HAS_BIDI = False

URDU_FONT_CACHE = {}
LOGGED_URDU_FONTS = set()


def load_urdu_font(size, bold=False):
    key = (int(size), bool(bold))
    if key in URDU_FONT_CACHE:
        return URDU_FONT_CACHE[key]

    base_dir = os.path.dirname(os.path.abspath(__file__))
    names = (
        ["NotoNastaliqUrdu-Bold.ttf", "NotoNastaliqUrdu-Regular.ttf"]
        if bold
        else ["NotoNastaliqUrdu-Regular.ttf", "NotoNastaliqUrdu-Bold.ttf"]
    )
    search_dirs = [
        base_dir,
        os.path.join(base_dir, ".github"),
        os.path.join(base_dir, ".github", "fonts"),
        os.path.abspath(os.path.join(base_dir, "..", ".github")),
        os.path.abspath(os.path.join(base_dir, "..", ".github", "fonts")),
        "/usr/share/fonts/truetype/noto",
    ]

    for folder in search_dirs:
        for name in names:
            path = os.path.join(folder, name)
            if os.path.exists(path) and os.path.getsize(path) > 10000:
                try:
                    font = ImageFont.truetype(path, int(size))
                    URDU_FONT_CACHE[key] = font
                    if path not in LOGGED_URDU_FONTS:
                        LOGGED_URDU_FONTS.add(path)
                        print(f"Loaded Urdu font: {path}")
                    return font
                except Exception:
                    continue

    fallback = ImageFont.load_default()
    URDU_FONT_CACHE[key] = fallback
    return fallback


def load_latin_font(size):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, int(size))
            except Exception:
                continue
    return ImageFont.load_default()


def strip_emojis(text):
    cleaned = re.sub(
        r"[\uFE0E\uFE0F\u200D\u2600-\u27BF\U0001F000-\U0001FAFF▯□■▪▫【】『』]",
        "",
        text or "",
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def shape_urdu(text, for_draw=False):
    cleaned = strip_emojis(re.sub(r"\*+", "", text or ""))
    if not cleaned:
        return ""
    shaped = cleaned
    if HAS_ARABIC_RESHAPER and arabic_reshaper is not None:
        try:
            reshaper = arabic_reshaper.ArabicReshaper(
                configuration={"language": "ur", "delete_harakat": False}
            )
            shaped = reshaper.reshape(cleaned)
        except Exception:
            try:
                shaped = arabic_reshaper.reshape(cleaned)
            except Exception:
                shaped = cleaned
    if for_draw and HAS_BIDI and get_display is not None:
        try:
            shaped = get_display(shaped)
        except Exception:
            pass
    return shaped


def draw_rounded_card(base_rgba, box, fill, border_fill, radius=56, border_w=10):
    x0, y0, x1, y1 = box
    layer = Image.new("RGBA", base_rgba.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill)
    d.rounded_rectangle(
        [x0, y0, x1, y1],
        radius=radius,
        outline=border_fill,
        width=border_w,
    )
    return Image.alpha_composite(base_rgba, layer)


def wrap_text_lines(draw, text, font, max_w):
    words = strip_emojis(text or "").split()
    if not words:
        return []
    lines, cur = [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        measured = shape_urdu(test, for_draw=True)
        bbox = draw.textbbox((0, 0), measured, font=font)
        if (bbox[2] - bbox[0]) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def split_urdu_cards(urdu_text, fallback_title):
    """Extracts a punchy Urdu hook and 1-2 sentence detail line from the generated Urdu post."""
    raw_lines = [
        ln.strip()
        for ln in (urdu_text or "").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    if not raw_lines:
        return "اہم خبر!", (fallback_title or "").strip()[:100]

    hook = re.sub(r"[#*]+", "", raw_lines[0]).strip()
    if len(hook) > 48:
        hook = hook[:45].rsplit(" ", 1)[0]

    body = " ".join(re.sub(r"[#*]+", "", ln).strip() for ln in raw_lines[1:3]).strip()
    if not body:
        parts = [p.strip() for p in re.split(r"[۔!?]+", hook) if p.strip()]
        if len(parts) > 1:
            hook = parts[0]
            body = " ".join(parts[1:3])
        else:
            body = (fallback_title or "").strip()

    if len(body) > 110:
        body = body[:107].rsplit(" ", 1)[0]
    return hook or "اہم خبر!", body


def get_original_article_image(entry, article_url):
    """Tries to download the real photo from the RSS entry or the article's og:image tag."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    img_url = None

    if getattr(entry, "media_content", None):
        img_url = entry.media_content[0].get("url")
    elif getattr(entry, "media_thumbnail", None):
        img_url = entry.media_thumbnail[0].get("url")
    elif getattr(entry, "enclosures", None):
        for enc in entry.enclosures:
            if enc.get("type", "").startswith("image/"):
                img_url = enc.get("href") or enc.get("url")
                break

    if not img_url and article_url:
        try:
            r = requests.get(article_url, headers=headers, timeout=10)
            if r.ok:
                m = re.search(
                    r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
                    r.text,
                    re.I,
                )
                if not m:
                    m = re.search(
                        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                        r.text,
                        re.I,
                    )
                if m:
                    img_url = urljoin(article_url, m.group(1))
        except Exception as e:
            print(f"og:image fetch failed: {e}")

    if img_url:
        try:
            img_resp = requests.get(img_url, headers=headers, timeout=12)
            if img_resp.ok:
                img = Image.open(BytesIO(img_resp.content)).convert("RGB")
                if img.width >= 300 and img.height >= 200:
                    return img
        except Exception as e:
            print(f"Original image download failed: {e}")

    return None


# Load environment variables from GitHub Secrets
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_API_TOKEN = os.getenv("CF_API_TOKEN")
FB_PAGE_ID = os.getenv("FB_PAGE_ID")
FB_PAGE_ACCESS_TOKEN = os.getenv("FB_PAGE_ACCESS_TOKEN")

POSTS_PER_HOUR = int(os.getenv("POSTS_PER_HOUR", "2"))
DELAY_BETWEEN_POSTS = int(os.getenv("DELAY_BETWEEN_POSTS_SECONDS", "900"))
HISTORY_FILE = "posted_history.json"

RSS_FEEDS = [
    "https://www.dawn.com/feeds/home",
    "https://www.geo.tv/rss/1/1",
    "https://arynews.tv/feed/",
]


def load_history():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history[-200:], f, indent=2)


def clean_html(raw_html):
    return BeautifulSoup(raw_html or "", "html.parser").get_text(separator=" ", strip=True)


def generate_urdu_post_gemini(title, summary):
    if not GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is missing")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
    )
    prompt = (
        f"Write a short, engaging breaking news Facebook post in Urdu based on this Pakistan news:\n"
        f"Headline: {title}\n"
        f"Details: {summary}\n\n"
        f"Include an attention-grabbing Urdu headline at the top (4-7 words), 2-3 clear sentences of facts, "
        f"and 3-5 relevant hashtags at the bottom. Return ONLY the Urdu post text."
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    for attempt in range(2):
        resp = requests.post(url, json=payload, timeout=30)
        if resp.status_code != 503:
            break
        time.sleep(2)
    resp.raise_for_status()
    return resp.json()["candidates"][0]["content"]["parts"][0]["text"].strip()


def generate_urdu_post_groq(title, summary):
    if not GROQ_API_KEY:
        raise ValueError("GROQ_API_KEY is missing")
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    prompt = (
        f"Write a short, engaging breaking news Facebook post in Urdu based on this Pakistan news:\n"
        f"Headline: {title}\n"
        f"Details: {summary}\n\n"
        f"Include an attention-grabbing Urdu headline at the top (4-7 words), 2-3 clear sentences of facts, "
        f"and 3-5 relevant hashtags at the bottom. Return ONLY the Urdu post text."
    )
    payload = {
        "model": "qwen/qwen3.8-27b",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"].strip()


def generate_urdu_post(title, summary):
    try:
        print("Generating Urdu post with Gemini...")
        return generate_urdu_post_gemini(title, summary)
    except Exception as e:
        print(f"Gemini failed ({e}), failing over to Groq...")
        return generate_urdu_post_groq(title, summary)


def generate_local_news_card(title, out_path="news_card.png"):
    w, h = 1280, 720
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, 90], fill=(185, 28, 28))

    banner_font = load_latin_font(36)
    body_font = load_latin_font(42)

    draw.text((40, 24), "DAILY PAKISTAN UPDATE", fill=(255, 255, 255), font=banner_font)
    wrapped = textwrap.fill(title[:180].strip(), width=42)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=body_font, spacing=16)
    text_h = bbox[3] - bbox[1]
    y = 90 + max(40, (h - 90 - text_h) // 2)
    draw.multiline_text((60, y), wrapped, fill=(248, 250, 252), font=body_font, spacing=16)
    img.save(out_path)
    return out_path


def generate_image_cloudflare(title, fallback_url=None):
    cf_models = [
        "@cf/black-forest-labs/flux-1-schnell",
        "@cf/bytedance/sdxl-lightning",
    ]
    prompt = (
        f"Editorial photojournalism photograph for a news channel: {title}. "
        "Shot on a 35mm DSLR camera, realistic lighting, real people, candid documentary style, "
        "natural colors, sharp focus, authentic Pakistan news photography. "
        "NO cartoon, NO anime, NO illustration, NO 3D render, NO painting, NO animated style, NO text or watermark."
    )

    if CF_ACCOUNT_ID and CF_API_TOKEN:
        headers = {"Authorization": f"Bearer {CF_API_TOKEN}"}
        for model in cf_models:
            url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/{model}"
            try:
                resp = requests.post(url, headers=headers, json={"prompt": prompt}, timeout=60)
                print(f"Cloudflare ({model}) image response status: {resp.status_code}")
                if resp.status_code == 200:
                    img_path = "news_image.png"
                    ctype = resp.headers.get("Content-Type", "")
                    if "image" in ctype:
                        with open(img_path, "wb") as f:
                            f.write(resp.content)
                        return img_path
                    if "application/json" in ctype:
                        b64 = resp.json().get("result", {}).get("image")
                        if b64:
                            with open(img_path, "wb") as f:
                                f.write(base64.b64decode(b64))
                            return img_path
            except Exception as e:
                print(f"Cloudflare image generation failed ({model}): {e}")
    else:
        print("Cloudflare credentials missing; skipping image generation.")

    if fallback_url:
        try:
            r = requests.get(fallback_url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and "image" in r.headers.get("Content-Type", ""):
                img_path = "fallback_news.jpg"
                with open(img_path, "wb") as f:
                    f.write(r.content)
                return img_path
        except Exception as e:
            print(f"Fallback image download failed: {e}")

    return generate_local_news_card(title)


def post_to_facebook(message, image_path=None):
    message = re.sub(r"\*\*", "", message or "").strip()
    if image_path and os.path.exists(image_path):
        url = f"https://graph.facebook.com/v27.0/{FB_PAGE_ID}/photos"
        with open(image_path, "rb") as img:
            resp = requests.post(
                url,
                data={"caption": message, "access_token": FB_PAGE_ACCESS_TOKEN},
                files={"source": img},
                timeout=60,
            )
    else:
        url = f"https://graph.facebook.com/v27.0/{FB_PAGE_ID}/feed"
        resp = requests.post(
            url,
            data={"message": message, "access_token": FB_PAGE_ACCESS_TOKEN},
            timeout=60,
        )
    print(f"Facebook API status: {resp.status_code} | Response: {resp.text}")
    resp.raise_for_status()


def extract_entry_image(entry):
    for media in entry.get("media_content") or []:
        if media.get("url"):
            return media["url"]
    for thumb in entry.get("media_thumbnail") or []:
        if thumb.get("url"):
            return thumb["url"]
    for enc in entry.get("enclosures") or []:
        if enc.get("href") and "image" in (enc.get("type") or "image"):
            return enc["href"]
    return None


def fetch_unposted_articles(history):
    articles = []
    for feed_url in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_url)
            for entry in feed.entries[:5]:
                link = entry.get("link", "")
                title = entry.get("title", "").strip()
                summary = clean_html(entry.get("summary", ""))
                image_url = extract_entry_image(entry)
                article_id = hashlib.md5((link or title).encode("utf-8")).hexdigest()
                if article_id not in history and title:
                    articles.append((article_id, title, summary, image_url))
        except Exception as e:
            print(f"Error parsing feed {feed_url}: {e}")
    return articles


def _crop_portrait(img, size, focus_y=0.22):
    img = ImageOps.exif_transpose(img.convert("RGBA"))
    return ImageOps.fit(
        img,
        size,
        method=Image.Resampling.LANCZOS,
        centering=(0.5, focus_y),
    )


def _round_rect_mask(size, radius):
    w, h = size
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    return mask


def build_faceoff_canvas(
    left_img,
    right_img,
    bg_img=None,
    map_img=None,
    badge_img=None,
    width=1280,
    height=720,
):
    canvas = Image.new("RGBA", (width, height), (14, 24, 46, 255))

    if bg_img is not None:
        bg = _crop_portrait(bg_img, (width, height), focus_y=0.45).filter(
            ImageFilter.GaussianBlur(radius=2)
        )
        canvas.alpha_composite(bg)

    panel_w = int(width * 0.44)
    if left_img is not None:
        lp = _crop_portrait(left_img, (panel_w, height), focus_y=0.20)
        canvas.alpha_composite(lp, (0, 0))
    if right_img is not None:
        rp = _crop_portrait(right_img, (panel_w, height), focus_y=0.20)
        canvas.alpha_composite(rp, (width - panel_w, 0))

    if map_img is not None:
        mw, mh = int(width * 0.23), int(height * 0.34)
        mp = _crop_portrait(map_img, (mw, mh), focus_y=0.5)
        mask = _round_rect_mask((mw, mh), radius=28)
        canvas.paste(mp, (width - mw - 12, height - mh - 12), mask)

    if badge_img is not None:
        bw, bh = int(width * 0.21), int(height * 0.14)
        bp = _crop_portrait(badge_img, (bw, bh), focus_y=0.5)
        canvas.alpha_composite(bp, (14, 14))

    boxes = {
        "top_red": (int(width * 0.26), 14, int(width * 0.74), int(height * 0.34)),
        "mid_navy": (int(width * 0.25), int(height * 0.40), int(width * 0.75), int(height * 0.76)),
        "bot_red": (18, int(height * 0.76), int(width * 0.49), height - 14),
        "bot_green": (int(width * 0.51), int(height * 0.76), int(width * 0.79), height - 14),
    }

    draw = ImageDraw.Draw(canvas)
    pill_styles = [
        ("top_red", (195, 10, 18, 245), 42),
        ("mid_navy", (8, 28, 118, 245), 46),
        ("bot_red", (175, 8, 16, 245), 42),
        ("bot_green", (10, 115, 22, 245), 42),
    ]
    for key, fill, rad in pill_styles:
        x0, y0, x1, y1 = boxes[key]
        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=rad,
            fill=fill,
            outline=(255, 255, 255, 235),
            width=4,
        )

    return canvas, boxes


def draw_aligned_urdu_box(
    draw,
    text,
    box,
    base_size,
    min_size,
    max_lines,
    align="center",
    pad_x=36,
    pad_y=22,
    line_ratio=1.15,
    y_bias=-6,
    colors=((255, 255, 255, 255),),
    shadow_color=(0, 0, 0, 220),
    shadow_offset=(3, 3),
):
    x0, y0, x1, y1 = box
    inner_w = max(40, (x1 - x0) - pad_x * 2)
    inner_h = max(40, (y1 - y0) - pad_y * 2)

    raw_text = " ".join(text) if isinstance(text, (list, tuple)) else (text or "")
    cleaned = strip_emojis(raw_text)
    if not cleaned:
        return

    chosen_font = load_urdu_font(base_size)
    display_lines = []
    line_boxes = []
    step = int(base_size * line_ratio)

    for size in range(base_size, min_size - 1, -2):
        font = load_urdu_font(size)
        wrapped = wrap_text_lines(draw, cleaned, font, inner_w)[:max_lines]
        rendered = [shape_urdu(ln, for_draw=True) for ln in wrapped if ln.strip()]
        if not rendered:
            display_lines, chosen_font, line_boxes = [], font, []
            break

        boxes = [draw.textbbox((0, 0), ln, font=font) for ln in rendered]
        max_w = max((b[2] - b[0]) for b in boxes)
        max_glyph_h = max((b[3] - b[1]) for b in boxes)
        step = max(int(size * line_ratio), int(max_glyph_h * 1.15))
        total_h = (len(rendered) - 1) * step + max_glyph_h

        chosen_font = font
        display_lines = rendered
        line_boxes = boxes
        if max_w <= inner_w and total_h <= inner_h:
            break

    if not display_lines:
        return

    first_b = line_boxes[0]
    last_b = line_boxes[-1]
    total_h = (len(display_lines) - 1) * step + (last_b[3] - last_b[1])

    top_limit = y0 + pad_y - first_b[1]
    bottom_limit = y1 - pad_y - last_b[3]
    y = y0 + pad_y + max(0, (inner_h - total_h) // 2) + y_bias
    y = max(top_limit, min(y, bottom_limit))

    for idx, (rendered, bbox) in enumerate(zip(display_lines, line_boxes)):
        lw = bbox[2] - bbox[0]
        if align == "right":
            x = (x1 - pad_x) - bbox[2]
        else:
            x = x0 + ((x1 - x0) - lw) // 2 - bbox[0]

        x = max(x0 + pad_x - bbox[0], min(x, (x1 - pad_x) - bbox[2]))

        is_last = idx == len(display_lines) - 1 and len(display_lines) > 1
        fill = colors[-1] if (is_last and len(colors) > 1) else colors[0]

        sx, sy = shadow_offset
        draw.text((x + sx, y + sy), rendered, fill=shadow_color, font=chosen_font)
        draw.text((x, y), rendered, fill=fill, font=chosen_font)
        y += step


def apply_news_overlay(img, urdu_hook, urdu_sub=""):
    """Renders a 1280x720 TV-style broadcast news graphic with four Urdu pills."""
    img = img.convert("RGB")

    canvas, boxes = build_faceoff_canvas(
        left_img=img,
        right_img=img,
        bg_img=img,
        width=1280,
        height=720,
    )
    W, H = canvas.size

    # Left/right electric blue ribbons
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.polygon([(0, 0), (42, 0), (18, H), (0, H)], fill=(0, 130, 255, 225))
    gd.polygon([(W - 42, 0), (W, 0), (W, H), (W - 18, H)], fill=(0, 130, 255, 225))
    canvas = Image.alpha_composite(canvas, glow)

    # Top-left slanted brand badge ("DAILY PAKISTAN UPDATE")
    badge_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(badge_layer)
    bd.polygon([(0, 0), (445, 0), (405, 108), (0, 108)], fill=(250, 252, 255, 255))
    bd.polygon([(0, 0), (445, 0), (434, 22), (0, 22)], fill=(12, 85, 215, 255))
    bd.polygon([(0, 108), (405, 108), (397, 122), (0, 122)], fill=(248, 195, 0, 255))
    badge_font = load_latin_font(28)
    sub_badge_font = load_latin_font(18)
    bd.text((22, 34), "DAILY PAKISTAN", fill=(8, 45, 150, 255), font=badge_font)
    bd.text((22, 68), "UPDATE", fill=(200, 20, 24, 255), font=sub_badge_font)
    canvas = Image.alpha_composite(canvas, badge_layer)

    draw = ImageDraw.Draw(canvas)

    urdu_hook_clean = re.sub(r"\*+", "", urdu_hook or "").strip()
    urdu_sub_clean = re.sub(r"\*+", "", urdu_sub or "").strip()

    draw_aligned_urdu_box(
        draw, urdu_hook_clean, box=boxes["top_red"],
        base_size=56, min_size=34, max_lines=2, align="center",
        pad_x=32, pad_y=16, line_ratio=1.25, y_bias=-4,
        colors=((255, 234, 20, 255),),
    )
    draw_aligned_urdu_box(
        draw, urdu_sub_clean, box=boxes["mid_navy"],
        base_size=48, min_size=30, max_lines=2, align="center",
        pad_x=36, pad_y=18, line_ratio=1.25, y_bias=-4,
        colors=((255, 234, 20, 255),),
    )
    draw_aligned_urdu_box(
        draw, urdu_sub_clean, box=boxes["bot_red"],
        base_size=40, min_size=26, max_lines=2, align="center",
        pad_x=24, pad_y=12, line_ratio=1.20, y_bias=-2,
        colors=((255, 255, 255, 255),),
    )
    draw_aligned_urdu_box(
        draw, urdu_hook_clean, box=boxes["bot_green"],
        base_size=38, min_size=26, max_lines=2, align="center",
        pad_x=24, pad_y=12, line_ratio=1.20, y_bias=-2,
        colors=((255, 255, 255, 255),),
    )
    return canvas.convert("RGB")


def main():
    history = load_history()
    articles = fetch_unposted_articles(history)
    if not articles:
        print("No new articles found.")
        return

    posted_count = 0
    for article_id, title, summary, image_url in articles:
        if posted_count >= POSTS_PER_HOUR:
            break
        print(f"Processing: {title}")
        urdu_text = generate_urdu_post(title, summary)
        urdu_hook, urdu_sub = split_urdu_cards(urdu_text, title)
        photo = None

        if image_url:
            try:
                r = requests.get(
                    image_url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                    timeout=12,
                )
                if r.ok:
                    candidate = Image.open(BytesIO(r.content)).convert("RGB")
                    if candidate.width >= 300 and candidate.height >= 200:
                        photo = candidate
                        print(f"Using original article photo: {image_url}")
            except Exception as e:
                print(f"Original photo download failed: {e}")

        if photo is None:
            print("No original photo found — using photorealistic AI fallback...")
            raw_ai_path = generate_image_cloudflare(title, fallback_url=image_url)
            if raw_ai_path and os.path.exists(raw_ai_path):
                photo = Image.open(raw_ai_path).convert("RGB")

        if photo is not None:
            final_img = apply_news_overlay(photo, urdu_hook, urdu_sub) or photo
            img_path = "post_image.jpg"
            final_img.save(img_path, "JPEG", quality=92)
        else:
            img_path = None

        post_to_facebook(urdu_text, img_path)

        history.append(article_id)
        save_history(history)
        posted_count += 1

        if posted_count < POSTS_PER_HOUR and posted_count < len(articles):
            print(f"Waiting {DELAY_BETWEEN_POSTS} seconds before next post...")
            time.sleep(DELAY_BETWEEN_POSTS)

    print(f"Done. Posted {posted_count} article(s).")


if __name__ == "__main__":
    main()
