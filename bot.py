import os
import json
import time
import hashlib
import base64
import requests
import feedparser
from bs4 import BeautifulSoup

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
        f"Realistic breaking news photojournalism illustration for: {title}. "
        "Clean modern newsroom style, high quality, no text overlay"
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
        img_path = generate_image_cloudflare(title, fallback_url=image_url)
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
