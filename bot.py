import os
import json
import time
import hashlib
import base64
import requests
import feedparser
from bs4 import BeautifulSoup
import re
from io import BytesIO
from urllib.parse import urljoin
from PIL import Image, ImageDraw, ImageFont

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    HAS_URDU_SHAPING = True
except ImportError:
    HAS_URDU_SHAPING = False


def shape_urdu(text):
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    cleaned = re.sub(r"[▯□■▪▫【】『』]", "", cleaned).strip()
    if not cleaned:
        return ""
    if not HAS_URDU_SHAPING:
        return cleaned
    try:
        reshaped = URDU_RESHAPER.reshape(cleaned) if URDU_RESHAPER else arabic_reshaper.reshape(cleaned)
        return reshaped
    except Exception:
        return cleaned


import subprocess


def load_urdu_font(size, bold=False):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        ["NotoNastaliqUrdu-Bold.ttf", "NotoNastaliqUrdu-Regular.ttf"]
        if bold
        else ["NotoNastaliqUrdu-Regular.ttf", "NotoNastaliqUrdu-Bold.ttf"]
    )
    for name in candidates:
        path = os.path.join(base_dir, name)
        if os.path.exists(path):
            try:
                print(f"Loaded Urdu font: {path}")
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def load_latin_font(size):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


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
    words = (text or "").split()
    if not words:
        return []
    lines, cur = [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        shaped = shape_urdu(test)
        bbox = draw.textbbox((0, 0), shaped, font=font)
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

    # 1. Check RSS entry media fields first
    if getattr(entry, "media_content", None):
        img_url = entry.media_content[0].get("url")
    elif getattr(entry, "media_thumbnail", None):
        img_url = entry.media_thumbnail[0].get("url")
    elif getattr(entry, "enclosures", None):
        for enc in entry.enclosures:
            if enc.get("type", "").startswith("image/"):
                img_url = enc.get("href") or enc.get("url")
                break

    # 2. Fallback: scrape og:image from the news article URL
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

    # 3. Download and verify it's a valid image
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
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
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
    import textwrap

    w, h = 1080, 1080
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, 100], fill=(185, 28, 28))

    banner_font = load_latin_font(38)
    body_font = load_latin_font(48)

    draw.text((40, 28), "DAILY PAKISTAN UPDATE", fill=(255, 255, 255), font=banner_font)

    wrapped = textwrap.fill(title[:180].strip(), width=30)
    bbox = draw.multiline_textbbox((0, 0), wrapped, font=body_font, spacing=16)
    text_h = bbox[3] - bbox[1]
    y = 100 + max(40, (h - 100 - text_h) // 2)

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


def strip_emojis(text):
    cleaned = re.sub(
        r"[\uFE0E\uFE0F\u200D\u2600-\u27BF\U0001F000-\U0001FAFF▯□■▪▫【】『』]",
        "",
        text or "",
    )
    
    return re.sub(r"\s+", " ", cleaned).strip()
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

    chosen_font = load_urdu_font(base_size)
    shaped_lines = []
    line_boxes = []
    step = int(base_size * line_ratio)

    for size in range(base_size, min_size - 1, -2):
        font = load_urdu_font(size)
        wrapped = wrap_text_lines(draw, cleaned, font, inner_w)[:max_lines]
        shaped = [shape_urdu(ln) for ln in wrapped if ln.strip()]
        if not shaped:
            shaped_lines, chosen_font, line_boxes = [], font, []
            break

        boxes = [draw.textbbox((0, 0), ln, font=font) for ln in shaped]
        max_w = max((b[2] - b[0]) for b in boxes)
        max_glyph_h = max((b[3] - b[1]) for b in boxes)
        step = max(int(size * line_ratio), int(max_glyph_h * 1.05))
        total_h = (len(shaped) - 1) * step + max_glyph_h

        chosen_font = font
        shaped_lines = shaped
        line_boxes = boxes
        if max_w <= inner_w and total_h <= inner_h:
            break

    if not shaped_lines:
        return

    first_b = line_boxes[0]
    last_b = line_boxes[-1]
    total_h = (len(shaped_lines) - 1) * step + (last_b[3] - last_b[1])

    top_limit = y0 + pad_y - first_b[1]
    bottom_limit = y1 - pad_y - last_b[3]
    y = y0 + pad_y + max(0, (inner_h - total_h) // 2) + y_bias
    y = max(top_limit, min(y, bottom_limit))

    for idx, (shaped, bbox) in enumerate(zip(shaped_lines, line_boxes)):
        lw = bbox[2] - bbox[0]
        if align == "right":
            x = (x1 - pad_x) - bbox[2]
        else:
            x = x0 + ((x1 - x0) - lw) // 2 - bbox[0]

        x = max(x0 + pad_x - bbox[0], min(x, (x1 - pad_x) - bbox[2]))

        is_last = idx == len(shaped_lines) - 1 and len(shaped_lines) > 1
        fill = colors[-1] if (is_last and len(colors) > 1) else colors[0]

        sx, sy = shadow_offset
        draw.text((x + sx, y + sy), shaped, fill=shadow_color, font=chosen_font)
        draw.text((x, y), shaped, fill=fill, font=chosen_font)
        y += step

def apply_news_overlay(img, urdu_hook, urdu_sub=""):
    """Renders a 1080x1080 TV-style broadcast news graphic with dual Urdu cards."""
    W, H = 1080, 1080
    img = img.convert("RGB")

    # 1. Center-crop the news photo into the top portion (54% of frame)
    photo_h = 560
    src_ratio = img.width / img.height
    dst_ratio = W / photo_h
    if src_ratio > dst_ratio:
        new_w = int(img.height * dst_ratio)
        left = (img.width - new_w) // 2
        img = img.crop((left, 0, left + new_w, img.height))
    else:
        new_h = int(img.width / dst_ratio)
        top = (img.height - new_h) // 2
        img = img.crop((0, top, img.width, top + new_h))
    fg = img.resize((W, photo_h), Image.LANCZOS).convert("RGBA")

    # 2. Deep royal-blue broadcast background + top news photo
    canvas = Image.new("RGBA", (W, H), (8, 38, 155, 255))
    canvas.paste(fg, (0, 0))

    # 3. Left/right electric blue ribbons + bottom gold/orange/red broadcast sweep
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.polygon([(0, 0), (42, 0), (18, H), (0, H)], fill=(0, 130, 255, 225))
    gd.polygon([(W - 42, 0), (W, 0), (W, H), (W - 18, H)], fill=(0, 130, 255, 225))
    gd.polygon([(0, H - 125), (W, H - 185), (W, H), (0, H)], fill=(245, 165, 0, 240))
    gd.polygon([(0, H - 68), (W, H - 102), (W, H), (0, H)], fill=(205, 20, 24, 245))
    canvas = Image.alpha_composite(canvas, glow)

    # 4. Top-left slanted brand badge ("DAILY PAKISTAN UPDATE")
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

    # 5. Card 1: Dark navy pill with thick white border (Urdu Hook)
    card1_box = (24, 510, W - 24, 725)
    canvas = draw_rounded_card(
        canvas,
        card1_box,
        fill=(6, 20, 82, 248),
        border_fill=(255, 255, 255, 255),
        radius=78,
        border_w=10,
    )

    # 6. Card 2: Crimson card with thick white border (Urdu Subheadline / Details)
    card2_box = (24, 745, W - 24, 995)
    canvas = draw_rounded_card(
        canvas,
        card2_box,
        fill=(188, 14, 22, 250),
        border_fill=(255, 255, 255, 255),
        radius=58,
        border_w=10,
    )

    draw = ImageDraw.Draw(canvas)
    hook_font = load_urdu_font(78)
    sub_font = load_urdu_font(56)

        # Helper to fit Nastaliq text strictly inside a rounded box
    def fit_and_draw_card(lines, base_size, min_size, max_lines, box, step_ratio, y_bias, colors, shadow_alpha):
        box_w = (box[2] - box[0]) - 96
        box_h = (box[3] - box[1]) - 36
        chosen_font = load_urdu_font(base_size)
        shaped_lines = []

        for size in range(base_size, min_size - 1, -4):
            test_font = load_urdu_font(size)
            raw_text = " ".join(lines) if isinstance(lines, (list, tuple)) else lines
            wrapped = wrap_text_lines(draw, strip_emojis(raw_text), test_font, box_w)[:max_lines]
            shaped = [shape_urdu(ln) for ln in wrapped]
            step = max(48, int(size * step_ratio))
            total_h = len(shaped) * step
            max_line_w = max((draw.textbbox((0, 0), s, font=test_font)[2] - draw.textbbox((0, 0), s, font=test_font)[0]) for s in shaped) if shaped else 0
            chosen_font = test_font
            shaped_lines = shaped
            if total_h <= box_h and max_line_w <= box_w:
                break

        step = max(48, int(chosen_font.size * step_ratio))
        if len(shaped_lines) * step > box_h and shaped_lines:
            step = max(42, box_h // len(shaped_lines))
        total_h = len(shaped_lines) * step
        y = box[1] + max(16, (box[3] - box[1] - total_h) // 2) + y_bias
        max_y = box[3] - int(chosen_font.size * 1.15)
        y = min(y, max(box[1] + 14, max_y - (len(shaped_lines) - 1) * step))

        for idx, shaped in enumerate(shaped_lines):
            bbox = draw.textbbox((0, 0), shaped, font=chosen_font)
            line_w = bbox[2] - bbox[0]
            x = box[0] + max(36, ((box[2] - box[0]) - line_w) // 2)
            fill = colors[-1] if (idx == len(shaped_lines) - 1 and len(shaped_lines) > 1 and len(colors) > 1) else colors[0]
            draw.text((x + 3, y + 3), shaped, fill=(0, 0, 0, shadow_alpha), font=chosen_font)
            draw.text((x, y), shaped, fill=fill, font=chosen_font)
            y += step

    # Render Card 1 (blue box)
        draw_aligned_urdu_box(
        draw,
        urdu_hook,
        box=card1_box,
        base_size=74,
        min_size=44,
        max_lines=2,
        align="center",
        pad_x=44,
        pad_y=24,
        line_ratio=1.18,
        y_bias=-8,
        colors=((255, 234, 20, 255),),
    )

    # Render Card 2 (red box)
        draw_aligned_urdu_box(
        draw,
        urdu_sub,
        box=card2_box,
        base_size=56,
        min_size=32,
        max_lines=3,
        align="center",
        pad_x=42,
        pad_y=22,
        line_ratio=1.12,
        y_bias=-10,
        colors=((255, 255, 255, 255), (255, 234, 20, 255)),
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

        # 1. Try the original news photo URL extracted from the RSS feed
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

        # 2. If no original photo was found, fall back to photorealistic AI
        if photo is None:
            print("No original photo found — using photorealistic AI fallback...")
            raw_ai_path = generate_image_cloudflare(title, fallback_url=image_url)
            if raw_ai_path and os.path.exists(raw_ai_path):
                photo = Image.open(raw_ai_path).convert("RGB")

        # 3. Apply the TV-style dual-card Urdu broadcast overlay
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
