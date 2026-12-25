import asyncio
import json
import os
import re
import subprocess
from io import BytesIO
from urllib.parse import urljoin

import edge_tts
import feedparser
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFilter, ImageFont

try:
    from google import genai
    from google.genai import types
    HAS_GENAI = True
except ImportError:
    genai = None
    types = None
    HAS_GENAI = False

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
FB_PAGE_ID = os.environ["FB_PAGE_ID"]
FB_PAGE_ACCESS_TOKEN = os.environ["FB_PAGE_ACCESS_TOKEN"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
PIXABAY_API_KEY = os.environ.get("PIXABAY_API_KEY", "")

GRAPH_VERSION = "v26.0"

# Gemini Native TTS voice:
# "Charon" (deep news anchor male) | "Kore" or "Aoede" (female)
GEMINI_TTS_VOICE = "Charon"
# Fallback edge-tts voice if Gemini TTS fails
FALLBACK_URDU_VOICE = "ur-PK-AsadNeural"

REEL_W, REEL_H = 1080, 1920
HISTORY_FILE = "posted_reels.json"

MIN_REEL_SEC = 60.0
MAX_REEL_SEC = 180.0
SEGMENT_SEC = 7.0  # Switch photo/video clip roughly every 7 seconds

# Authentic Pakistani news channels (RSS feeds)
RSS_FEEDS = [
    ("Dawn News", "https://www.dawn.com/feeds/home"),
    ("Geo News", "https://www.geo.tv/rss/1/1"),
    ("ARY News", "https://arynews.tv/feed/"),
]

# Keywords to ensure only IMPORTANT news is turned into a Reel
IMPORTANT_KEYWORDS = [
    "breaking", "urgent", "pm", "prime minister", "president", "cabinet",
    "parliament", "assembly", "senate", "supreme court", "high court", "verdict",
    "imf", "budget", "tax", "inflation", "petrol", "fuel", "electricity", "tariff",
    "state bank", "rupee", "dollar", "economy", "export", "investment", "cpec",
    "army", "military", "security", "police", "operation", "terror", "border",
    "attack", "blast", "flood", "earthquake", "emergency", "alert", "weather",
    "pakistan", "india", "china", "us", "un", "diplomatic", "minister",
    "election", "ecp", "ban", "strike", "protest", "lockdown",
    "cricket", "pcb", "world cup", "champions trophy", "final", "babar", "shaheen",
    "train", "pia", "flight", "crash", "dead", "killed", "injured",
]

SKIP_KEYWORDS = [
    "horoscope", "recipe", "fashion", "celebrity", "actor", "actress", "drama",
    "review:", "trailer", "box office", "quiz", "lifestyle", "zodiac", "makeup",
]


# ---------------------------------------------------------------------------
# History helpers
# ---------------------------------------------------------------------------
def load_history() -> set:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except Exception:
            return set()
    return set()


def save_history(seen: set):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(list(seen))[-200:], f, indent=2)


# ---------------------------------------------------------------------------
# News selection & article image scraping
# ---------------------------------------------------------------------------
def score_article(title: str, summary: str) -> int:
    text = f"{title} {summary}".lower()
    if any(bad in text for bad in SKIP_KEYWORDS):
        return -100
    score = 0
    for kw in IMPORTANT_KEYWORDS:
        if re.search(rf"\b{re.escape(kw)}\b", text):
            score += 2
    if "breaking" in text or "urgent" in text:
        score += 5
    return score


def pick_most_important_news(seen: set):
    candidates = []
    for source_name, feed_url in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_url)
            for entry in feed.entries[:15]:
                link = entry.get("link", "").strip()
                title = BeautifulSoup(entry.get("title", ""), "html.parser").get_text().strip()
                summary = BeautifulSoup(entry.get("summary", ""), "html.parser").get_text().strip()
                if not link or not title or link in seen:
                    continue
                score = score_article(title, summary)
                if score > 0:
                    candidates.append((score, source_name, title, summary, link))
        except Exception as e:
            print(f"Error reading {source_name}: {e}")

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0]


def get_article_image(article_url: str) -> Image.Image | None:
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        resp = requests.get(article_url, headers=headers, timeout=12)
        if not resp.ok:
            return None
        soup = BeautifulSoup(resp.text, "html.parser")
        meta = (
            soup.find("meta", property="og:image")
            or soup.find("meta", attrs={"name": "twitter:image"})
        )
        if meta and meta.get("content"):
            img_url = urljoin(article_url, meta["content"].strip())
            img_resp = requests.get(img_url, headers=headers, timeout=12)
            if img_resp.ok:
                img = Image.open(BytesIO(img_resp.content)).convert("RGB")
                if img.width >= 300 and img.height >= 200:
                    print(f"Using original article photo: {img_url}")
                    return img
    except Exception as e:
        print(f"Image fetch failed: {e}")
    return None


# ---------------------------------------------------------------------------
# Pixabay multi-clip & multi-photo fetcher (same topic)
# ---------------------------------------------------------------------------
GENERIC_QUERY_BLOCKLIST = {"news", "breaking", "update", "report", "latest", "video", "pakistan"}


def build_visual_search_query(title: str, summary: str) -> str:
    """Returns 2-3 specific English search terms for Pixabay without generic news filler."""
    prompt = (
        "Extract 2 to 3 concrete visual nouns for stock footage from this news item "
        "(e.g. 'parliament building', 'fuel pump', 'cricket stadium', 'courtroom', 'flooded street'). "
        "Do NOT include the words news, breaking, report, update, or pakistan. "
        "Return ONLY those words.\n"
        f"Headline: {title}\nSummary: {summary}"
    )
    query = ""
    if GEMINI_API_KEY:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
            )
            r = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=15)
            if r.ok:
                raw = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                tokens = [
                    w for w in re.findall(r"[a-zA-Z]+", raw.lower())
                    if len(w) > 2 and w not in GENERIC_QUERY_BLOCKLIST
                ]
                query = " ".join(tokens[:3])
        except Exception as e:
            print(f"Keyword Gemini error: {e}")

    if not query:
        tokens = [
            w for w in re.findall(r"[a-zA-Z]+", f"{title} {summary}".lower())
            if len(w) > 4 and w not in GENERIC_QUERY_BLOCKLIST
        ]
        query = " ".join(tokens[:2]) or "government building"
    return query


def _matches_topic_tags(hit: dict, query_terms: set[str]) -> bool:
    tags = (hit.get("tags") or "").lower()
    if not tags or not query_terms:
        return True
    return any(term in tags for term in query_terms)


def fetch_pixabay_media(query: str, max_videos: int = 2, max_photos: int = 2) -> list[tuple[str, str]]:
    """Downloads topic-matched, portrait/square-friendly Pixabay clips and photos."""
    if not PIXABAY_API_KEY:
        print("PIXABAY_API_KEY missing; using article photo only.")
        return []

    media_items: list[tuple[str, str]] = []
    query_terms = {t for t in query.lower().split() if len(t) > 2}
    os.makedirs("media_assets", exist_ok=True)
    headers = {"User-Agent": "Mozilla/5.0"}

    # 1) Stock videos: require tag match, decent resolution, and vertical/near-square framing
    try:
        r = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "per_page": 12, "safesearch": "true"},
            timeout=15,
        )
        if r.ok:
            for idx, hit in enumerate(r.json().get("hits", [])):
                if len([m for m in media_items if m[0] == "video"]) >= max_videos:
                    break
                if not _matches_topic_tags(hit, query_terms):
                    continue
                videos = hit.get("videos") or {}
                variant = videos.get("medium") or videos.get("large") or videos.get("small") or {}
                vid_url = variant.get("url")
                vw, vh = int(variant.get("width") or 0), int(variant.get("height") or 0)
                if not vid_url or vw < 640 or vh < 360:
                    continue
                if vw > 0 and vh > 0 and (vw / vh) > 1.85:
                    continue
                local_path = f"media_assets/vid_{idx}.mp4"
                vr = requests.get(vid_url, headers=headers, timeout=30)
                if vr.ok and len(vr.content) > 100_000:
                    with open(local_path, "wb") as f:
                        f.write(vr.content)
                    media_items.append(("video", local_path))
                    print(f"Kept Pixabay video: {local_path} ({vw}x{vh}, tags={hit.get('tags')})")
    except Exception as e:
        print(f"Pixabay video fetch error: {e}")

    # 2) Photos: require tag match and clean resolution
    try:
        r = requests.get(
            "https://pixabay.com/api/",
            params={
                "key": PIXABAY_API_KEY,
                "q": query,
                "image_type": "photo",
                "per_page": 12,
                "safesearch": "true",
            },
            timeout=15,
        )
        if r.ok:
            for idx, hit in enumerate(r.json().get("hits", [])):
                if len([m for m in media_items if m[0] == "image"]) >= max_photos:
                    break
                if not _matches_topic_tags(hit, query_terms):
                    continue
                iw = int(hit.get("imageWidth") or 0)
                ih = int(hit.get("imageHeight") or 0)
                if iw < 800 or ih < 500:
                    continue
                img_url = hit.get("largeImageURL") or hit.get("webformatURL")
                if not img_url:
                    continue
                local_path = f"media_assets/img_{idx}.jpg"
                ir = requests.get(img_url, headers=headers, timeout=20)
                if ir.ok and len(ir.content) > 30_000:
                    try:
                        with Image.open(BytesIO(ir.content)) as im:
                            im.verify()
                    except Exception:
                        continue
                    with open(local_path, "wb") as f:
                        f.write(ir.content)
                    media_items.append(("image", local_path))
                    print(f"Kept Pixabay photo: {local_path} ({iw}x{ih}, tags={hit.get('tags')})")
    except Exception as e:
        print(f"Pixabay photo fetch error: {e}")

    return media_items
# ---------------------------------------------------------------------------
def generate_urdu_script(source_name: str, title: str, summary: str) -> str:
    prompt = (
        f"You are a senior Pakistani news anchor for 'Daily Pakistan Update'. "
        f"Write a full Urdu breaking news bulletin voiceover script strictly in Urdu script "
        f"(NO English words, NO hashtags, NO emojis, NO markdown). "
        f"Length requirement: MINIMUM 150 words, TARGET 175 to 210 words so it reads for about 65-85 seconds.\n"
        f"Source facts:\n"
        f"Headline: {title}\n"
        f"Summary: {summary}\n"
        f"Include these 4 parts smoothly:\n"
        f"1. Hook: 1-2 sentences asking viewers about the immediate significance of this news.\n"
        f"2. Details: 4-5 sentences expanding on the verified facts, officials/institutions involved, and public impact without inventing numbers.\n"
        f"3. Mid-bulletin pivot: 1-2 sentences transitioning to additional context.\n"
        f"4. Closing: 1-2 sentences asking viewers to follow Daily Pakistan Update for live coverage."
    )

    def _is_usable_script(txt: str) -> bool:
        cleaned = re.sub(r"\s+", " ", (txt or "").strip())
        urdu_chars = len(re.findall(r"[\u0600-\u06FF]", cleaned))
        return len(cleaned.split()) >= 95 and urdu_chars >= 250

    if GEMINI_API_KEY:
        for model in ("gemini-3.5-flash-lite",):
            try:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent?key={GEMINI_API_KEY}"
                )
                r = requests.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.5, "maxOutputTokens": 1200},
                    },
                    timeout=25,
                )
                if r.ok:
                    text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if _is_usable_script(text):
                        return text
                    print(f"Gemini script too short ({len(text.split())} words); trying failover.")
            except Exception as e:
                print(f"Gemini ({model}) script error: {e}")

    if GROQ_API_KEY:
        for model in ("qwen/qwen3.8-27b", "llama-3.3-70b-versatile"):
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.4,
                        "max_tokens": 1200,
                    },
                    timeout=25,
                )
                if r.ok:
                    text = r.json()["choices"][0]["message"]["content"].strip()
                    if _is_usable_script(text):
                        return text
            except Exception as e:
                print(f"Groq ({model}) script error: {e}")

    # Expanded fallback so TTS still clears the 20s gate if both LLMs return short text
    base_fact = summary.strip() or title.strip()
    return (
        f"خواتین و حضرات، کیا آپ جانتے ہیں کہ اس خبر کے پاکستان کے عوام اور اداروں پر کیا اثرات مرتب ہو سکتے ہیں؟ "
        f"اہم تفصیلات کے مطابق، {title}۔ "
        f"رپورٹس میں بتایا گیا ہے کہ {base_fact}۔ "
        f"ملکی سطح پر اس معاملے کو سنجیدگی سے دیکھا جا رہا ہے اور متعلقہ حلقوں کی جانب سے ردعمل اور اقدامات کا سلسلہ جاری ہے۔ "
        f"ناظرین، مزید تفصیلات اور لمحہ بہ لمحہ اپ ڈیٹس سامنے آ رہی ہیں جن پر ہماری ٹیم نظر رکھے ہوئے ہے۔ "
        f"مزید مستند اور تازہ ترین خبروں کے لیے ڈیلی پاکستان اپ ڈیٹ کو فالو اور سبسکرائب ضرور کیجیے۔"
    )

BASE_HASHTAGS = [
    "#PakistanNews",
    "#BreakingNews",
    "#DailyPakistanUpdate",
    "#UrduNews",
    "#Reels",
]

TOPIC_HASHTAGS = [
    (r"\b(imf|budget|tax|inflation|rupee|dollar|state bank|economy)\b", ["#PakistanEconomy", "#IMF", "#Inflation"]),
    (r"\b(petrol|fuel|diesel|electricity|tariff|power)\b", ["#PetrolPrice", "#ElectricityBill", "#EnergyCrisis"]),
    (r"\b(supreme court|high court|verdict|chief justice|bench)\b", ["#SupremeCourt", "#PakistanJudiciary"]),
    (r"\b(pm|prime minister|cabinet|parliament|senate|assembly|minister)\b", ["#PakistanPolitics", "#Islamabad"]),
    (r"\b(cricket|pcb|world cup|champions trophy|babar|shaheen|match)\b", ["#PakistanCricket", "#PCB", "#CricketNews"]),
    (r"\b(army|military|security|border|operation)\b", ["#PakistanArmy", "#NationalSecurity"]),
    (r"\b(flood|earthquake|weather|rain|alert|emergency)\b", ["#WeatherAlert", "#PakistanWeather"]),
    (r"\b(election|ecp|protest|strike)\b", ["#Elections", "#PakistanUpdates"]),
]


def build_topic_hashtags(title: str, summary: str) -> list[str]:
    text = f"{title} {summary}".lower()
    tags = []
    for pattern, extra in TOPIC_HASHTAGS:
        if re.search(pattern, text):
            for t in extra:
                if t not in tags:
                    tags.append(t)
    for t in BASE_HASHTAGS:
        if t not in tags:
            tags.append(t)
    return tags[:8]


def generate_reel_metadata(source_name: str, title: str, summary: str) -> tuple[str, list[str]]:
    fallback_tags = build_topic_hashtags(title, summary)
    fallback_title = title.strip()[:78]

    prompt = (
        f"You are a social media editor for 'Daily Pakistan Update' on Facebook Reels.\n"
        f"Source: {source_name}\nHeadline: {title}\nSummary: {summary}\n\n"
        f'Return STRICT JSON with two keys:\n'
        f'1. "title": short, high-CTR trending Reel headline (max 9 words, no emojis).\n'
        f'2. "hashtags": 6 to 8 relevant trending hashtags (PascalCase, starting with #).\n'
    )

    raw_text = ""
    if GEMINI_API_KEY:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-3.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
            )
            r = requests.post(url, json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=20)
            if r.ok:
                raw_text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            print(f"Gemini metadata error: {e}")

    if not raw_text and GROQ_API_KEY:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={"model": "qwen/qwen3.8-27b", "messages": [{"role": "user", "content": prompt}], "temperature": 0.4},
                timeout=20,
            )
            if r.ok:
                raw_text = r.json()["choices"][0]["message"]["content"].strip()
        except Exception as e:
            print(f"Groq metadata error: {e}")

    if raw_text:
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if match:
            try:
                data = json.loads(match.group(0))
                ai_title = str(data.get("title", "")).strip()
                ai_tags = [
                    t if t.startswith("#") else f"#{t}"
                    for t in (data.get("hashtags") or [])
                    if isinstance(t, str) and t.strip()
                ]
                merged_tags = []
                for t in ai_tags + fallback_tags:
                    clean = re.sub(r"[^\w#]", "", t)
                    if clean and clean.lower() not in {x.lower() for x in merged_tags}:
                        merged_tags.append(clean)
                return (ai_title[:85] or fallback_title), merged_tags[:8]
            except Exception as e:
                print(f"Metadata JSON parse fallback: {e}")

    return fallback_title, fallback_tags


# ---------------------------------------------------------------------------
# Natural Pakistani Urdu Voiceover (Gemini Native TTS + edge-tts fallback)
# ---------------------------------------------------------------------------
def make_gemini_urdu_voiceover(urdu_script: str, out_mp3: str = "voice.mp3") -> str | None:
    if not GEMINI_API_KEY:
        return None
    try:
        prompt = (
            "Read the following Urdu news script aloud in a clear, natural, "
            "human-like Pakistani Urdu news-anchor tone with proper Urdu pronunciation, "
            "natural breathing, and brief pauses at full stops:\n\n"
            f"{urdu_script}"
        )
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"gemini-2.5-flash-preview-tts:generateContent?key={GEMINI_API_KEY}"
        )
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": GEMINI_TTS_VOICE
                        }
                    }
                },
            },
        }
        r = requests.post(url, json=payload, timeout=60)
        if not r.ok:
            print(f"Gemini TTS HTTP {r.status_code}: {r.text[:300]}")
            return None

        import base64
        data = r.json()
        b64_audio = data["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        audio_bytes = base64.b64decode(b64_audio)

        raw_path = "voice_gemini.pcm"
        with open(raw_path, "wb") as f:
            f.write(audio_bytes)

        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", raw_path, "-c:a", "libmp3lame", "-b:a", "128k", out_mp3],
                check=True,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            subprocess.run(
                [
                    "ffmpeg", "-y",
                    "-f", "s16le", "-ar", "24000", "-ac", "1",
                    "-i", raw_path,
                    "-c:a", "libmp3lame", "-b:a", "128k",
                    out_mp3,
                ],
                check=True,
            )

        if os.path.exists(out_mp3) and os.path.getsize(out_mp3) > 15_000:
            print(f"Using Gemini Native TTS voice ({GEMINI_TTS_VOICE})")
            return out_mp3
    except Exception as e:
        print(f"Gemini TTS failed, falling back to edge-tts: {e}")
    return None


async def make_edge_tts_fallback(text: str, out_mp3: str = "voice.mp3") -> str:
    cleaned = (
        text.replace("۔", "۔\n")
        .replace("،", "، ")
        .replace(":", " — ")
        .strip()
    )
    communicate = edge_tts.Communicate(cleaned, FALLBACK_URDU_VOICE, rate="+2%", pitch="-2Hz")
    await communicate.save(out_mp3)
    print(f"Using edge-tts fallback voice ({FALLBACK_URDU_VOICE})")
    return out_mp3


def make_urdu_voiceover(text: str, out_mp3: str = "voice.mp3") -> str:
    gemini_out = make_gemini_urdu_voiceover(text, out_mp3)
    if gemini_out:
        return gemini_out
    return asyncio.run(make_edge_tts_fallback(text, out_mp3))


def get_raw_audio_duration(mp3_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        mp3_path,
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return float(out)


def get_audio_duration(mp3_path: str) -> float:
    raw = get_raw_audio_duration(mp3_path)
    return max(MIN_REEL_SEC, min(MAX_REEL_SEC, raw + 1.0))


# ---------------------------------------------------------------------------
# Multi-Clip / Multi-Photo Vertical 9:16 Video Rendering
# ---------------------------------------------------------------------------
def build_overlay_png(source_name: str, headline: str, out_png: str = "overlay.png") -> str:
    """Transparent 1080x1920 overlay with brand badge, source tag, accent bar, and headline."""
    bg = Image.new("RGBA", (REEL_W, REEL_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(bg)

    # Dark gradient band behind bottom headline so text is readable over any clip
    for y in range(int(REEL_H * 0.62), REEL_H):
        alpha = int(200 * ((y - REEL_H * 0.62) / (REEL_H * 0.38)))
        draw.line([(0, y), (REEL_W, y)], fill=(0, 0, 0, alpha))

    try:
        badge_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 38)
        sub_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 28)
        title_font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48)
    except Exception:
        badge_font = sub_font = title_font = ImageFont.load_default()

    # Top brand badge
    draw.rectangle([40, 110, 625, 185], fill=(0, 102, 51, 240))
    draw.text((65, 127), "DAILY PAKISTAN UPDATE", fill=(255, 255, 255), font=badge_font)

    # Source tag
    draw.rectangle([40, 198, 390, 248], fill=(220, 38, 38, 240))
    draw.text((60, 208), f"SOURCE: {source_name.upper()}", fill=(255, 255, 255), font=sub_font)

    # Red accent bar near bottom
    bar_y = 1380
    draw.rectangle([40, bar_y, REEL_W - 40, bar_y + 10], fill=(220, 38, 38, 255))

    # Wrapped headline
    words = headline.split()
    lines, cur = [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if len(test) <= 30:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)

    y = bar_y + 35
    for line in lines[:4]:
        draw.text((55, y), line, fill=(255, 255, 255), font=title_font)
        y += 62

    bg.save(out_png, "PNG")
    return out_png


def make_image_frame(photo_path: str, out_png: str):
    img = Image.open(photo_path).convert("RGB")
    bg = img.resize((REEL_W, REEL_H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(radius=28))
    overlay = Image.new("RGBA", (REEL_W, REEL_H), (0, 0, 0, 115))
    bg = Image.alpha_composite(bg.convert("RGBA"), overlay)

    target_w = REEL_W - 40
    ratio = target_w / img.width
    target_h = min(1050, int(img.height * ratio))
    fg = img.resize((target_w, target_h), Image.LANCZOS)
    fg_x = (REEL_W - target_w) // 2
    fg_y = (REEL_H - target_h) // 2 - 120
    bg.paste(fg, (fg_x, fg_y))
    bg.convert("RGB").save(out_png, "PNG")


def render_segment_mp4(kind: str, src_path: str, dur: float, out_mp4: str):
    if kind == "video":
        vf = (
            f"scale={REEL_W}:{REEL_H}:force_original_aspect_ratio=increase,"
            f"crop={REEL_W}:{REEL_H},setsar=1,fps=30"
        )
        cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", src_path,
            "-vf", vf,
            "-t", f"{dur:.2f}",
            "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            out_mp4,
        ]
    else:
        frame_png = out_mp4.replace(".mp4", "_frame.png")
        make_image_frame(src_path, frame_png)
        frames = max(30, int(dur * 30))
        vf = (
            f"zoompan=z='min(zoom+0.0008,1.08)':d={frames}:"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={REEL_W}x{REEL_H}:fps=30"
        )
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", frame_png,
            "-vf", vf,
            "-t", f"{dur:.2f}",
            "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            out_mp4,
        ]
    subprocess.run(cmd, check=True)


def render_multiclip_reel_mp4(
    assets: list[tuple[str, str]],
    overlay_png: str,
    audio_mp3: str,
    total_duration: float,
    out_mp4: str = "reel.mp4",
) -> str:
    os.makedirs("segments", exist_ok=True)
    num_segments = max(1, int((total_duration + SEGMENT_SEC - 1) // SEGMENT_SEC))
    seg_dur = total_duration / num_segments

    concat_list_path = "segments/concat.txt"
    with open(concat_list_path, "w", encoding="utf-8") as cf:
        for i in range(num_segments):
            kind, src_path = assets[i % len(assets)]
            seg_mp4 = f"segments/seg_{i:02d}.mp4"
            render_segment_mp4(kind, src_path, seg_dur, seg_mp4)
            cf.write(f"file '{os.path.abspath(seg_mp4)}'\n")

    # Concatenate segments, add overlay + audio
    filter_complex = (
        f"[0:v][1:v]overlay=0:0[vout];"
        f"[2:a]apad=whole_dur={total_duration:.2f},atrim=0:{total_duration:.2f},asetpts=PTS-STARTPTS[aout]"
    )
    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0", "-i", concat_list_path,
        "-i", overlay_png,
        "-i", audio_mp3,
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-t", f"{total_duration:.2f}",
        "-movflags", "+faststart",
        out_mp4,
    ]
    subprocess.run(cmd, check=True)
    return out_mp4


def upload_and_publish_reel(mp4_path: str, caption: str):
    base_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"

    start_resp = requests.post(
        base_url,
        data={"upload_phase": "start", "access_token": FB_PAGE_ACCESS_TOKEN},
        timeout=60,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = (
        start_data.get("upload_url")
        or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

    file_size = os.path.getsize(mp4_path)
    with open(mp4_path, "rb") as f:
        upload_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {FB_PAGE_ACCESS_TOKEN}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=f.read(),
            timeout=120,
        )
    upload_resp.raise_for_status()
    print("Reel video uploaded:", upload_resp.text)

    finish_resp = requests.post(
        base_url,
        data={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": caption,
            "access_token": FB_PAGE_ACCESS_TOKEN,
        },
        timeout=60,
    )
    finish_resp.raise_for_status()
    print("Reel published:", finish_resp.text)
    return finish_resp.json()


def main():
    seen = load_history()
    pick = pick_most_important_news(seen)
    if not pick:
        print("No new important news found for a Reel right now.")
        return

    score, source_name, title, summary, link = pick
    print(f"Selected (score={score}) [{source_name}]: {title}")

    photo = get_article_image(link)
    if photo is None:
        print("No authentic article photo found — skipping this Reel cycle.")
        return

    article_photo_path = "article_photo.jpg"
    photo.save(article_photo_path, "JPEG", quality=92)

    # Gather multiple visuals for the same topic (article photo + Pixabay clips/photos)
    assets: list[tuple[str, str]] = [("image", article_photo_path)]
    search_query = build_visual_search_query(title, summary)
    print(f"Pixabay search query for topic: '{search_query}'")
    assets.extend(fetch_pixabay_media(search_query, max_videos=2, max_photos=3))
    print(f"Total visual assets assembled: {len(assets)}")

    urdu_script = generate_urdu_script(source_name, title, summary)
    print("Urdu Script:", urdu_script)

    reel_title, hashtags = generate_reel_metadata(source_name, title, summary)
    print("Trending Reel Title:", reel_title)
    print("Trending Hashtags:", " ".join(hashtags))

    caption = f"{reel_title}\n\n{urdu_script}\n\nSource: {source_name}\n{' '.join(hashtags)}"

    audio_path = make_urdu_voiceover(urdu_script, "voice.mp3")
    if not os.path.exists(audio_path) or os.path.getsize(audio_path) < 15_000:
        raise RuntimeError(f"TTS audio too small/missing: {audio_path}")

    raw_audio_sec = get_raw_audio_duration(audio_path)
    print(f"Voiceover raw duration: {raw_audio_sec:.2f}s | words: {len(urdu_script.split())}")
    if raw_audio_sec < 20.0:
        raise RuntimeError(f"Voiceover unexpectedly short ({raw_audio_sec:.2f}s); aborting publish.")

    duration = get_audio_duration(audio_path)
    overlay_png = build_overlay_png(source_name, reel_title, "overlay.png")
    mp4_path = render_multiclip_reel_mp4(assets, overlay_png, audio_path, duration, "reel.mp4")

    upload_and_publish_reel(mp4_path, caption)
    seen.add(link)
    save_history(seen)
    print("Done! Multi-clip Reel saved to history.")


if __name__ == "__main__":
    main()
