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
        f"Include an attention-grabbing Urdu headline at the top, 2-3 clear sentences of facts, "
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
        f"Include an attention-grabbing Urdu headline at the top, 2-3 clear sentences of facts, "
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
    from PIL import Image, ImageDraw, ImageFont

    w, h = 1200, 630
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, 90], fill=(185, 28, 28))

    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    banner_font = body_font = ImageFont.load_default()
    for path in font_paths:
        try:
            banner_font = ImageFont.truetype(path, 38)
            body_font = ImageFont.truetype(path, 48)
            break
        except OSError:
            continue

    draw.text((40, 24), "DAILY PAKISTAN UPDATE", fill=(255, 255, 255), font=banner_font)

    wrapped = textwrap.fill(title[:180].strip(), width=34)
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


def apply_news_overlay(img, headline_text, font_path="NotoNastaliqUrdu-Regular.ttf"):
    """Formats the photo to 1200x675 and stamps a news-channel lower-third banner + headline."""
    target_w, target_h = 1200, 675
    img = img.convert("RGB")

    # Resize/center-crop to 16:9 without stretching faces
    src_ratio = img.width / img.height
    dst_ratio = target_w / target_h
    if src_ratio > dst_ratio:
        new_w = int(img.height * dst_ratio)
        left = (img.width - new_w) // 2
        img = img.crop((left, 0, left + new_w, img.height))
    else:
        new_h = int(img.width / dst_ratio)
        top = (img.height - new_h) // 2
        img = img.crop((0, top, img.width, top + new_h))
    img = img.resize((target_w, target_h), Image.LANCZOS)

    overlay = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Dark lower-third gradient strip for readable text
    banner_top = target_h - 190
    for y in range(banner_top, target_h):
        alpha = int(165 + 75 * ((y - banner_top) / 190))
        draw.line([(0, y), (target_w, y)], fill=(10, 14, 18, alpha))

    # Top-left breaking badge
    draw.rectangle([(30, 26), (320, 70)], fill=(200, 20, 20, 240))
    try:
        badge_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 22)
    except Exception:
        badge_font = ImageFont.load_default()
    draw.text((46, 36), "DAILY PAKISTAN UPDATE", fill=(255, 255, 255, 255), font=badge_font)

    # Green accent line above the headline
    draw.rectangle([(0, banner_top), (target_w, banner_top + 6)], fill=(1, 121, 61, 255))

    # Headline text
    try:
        hl_font = ImageFont.truetype(font_path, 38)
    except Exception:
        try:
            hl_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 34)
        except Exception:
            hl_font = ImageFont.load_default()

    text = (headline_text or "").strip()
    if len(text) > 110:
        text = text[:107] + "..."
    draw.text((40, banner_top + 28), text, fill=(255, 255, 255, 255), font=hl_font)

    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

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

        # 3. Apply the news-channel headline banner onto whichever photo won
        if photo is not None:
            final_img = apply_news_overlay(photo, title)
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
