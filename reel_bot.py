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

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
FB_PAGE_ID = os.environ["FB_PAGE_ID"]
FB_PAGE_ACCESS_TOKEN = os.environ["FB_PAGE_ACCESS_TOKEN"]
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

GRAPH_VERSION = "v26.0"
# Male: "ur-PK-AsadNeural" | Female: "ur-PK-UzmaNeural"
URDU_VOICE = "ur-PK-AsadNeural"

REEL_W, REEL_H = 1080, 1920
HISTORY_FILE = "posted_reels.json"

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

# Skip minor / non-urgent filler stories
SKIP_KEYWORDS = [
    "horoscope", "recipe", "fashion", "celebrity", "actor", "actress", "drama",
    "review:", "trailer", "box office", "quiz", "lifestyle", "zodiac", "makeup",
]


# ---------------------------------------------------------------------------
# History helpers (prevent duplicate Reels)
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
# News selection & image scraping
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
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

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

    # Pick the single highest-scoring important news story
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
# Urdu script generation (Gemini with Groq failover)
# ---------------------------------------------------------------------------
def generate_urdu_script(source_name: str, title: str, summary: str) -> str:
    prompt = (
        f"You are a Pakistani news anchor for 'Daily Pakistan Update'. "
        f"Write a detailed, natural Urdu breaking news bulletin voiceover script (140 to 210 words, "
        f"strictly in Urdu script, no hashtags, no emojis, no markdown) "
        f"based strictly on this news from {source_name}:\n"
        f"Headline: {title}\n"
        f"Summary: {summary}\n"
        f"Structure:\n"
        f"1. Opening hook (1 sentence): ask a sharp question or highlight immediate impact on viewers in Urdu.\n"
        f"2. Core facts: report only verified details from the headline and summary with no invented numbers.\n"
        f"3. Mid-bulletin retention line: include a brief Urdu pause/pivot before the final detail.\n"
        f"4. Closing CTA: end naturally with an Urdu follow call for Daily Pakistan Update."
    )

    if not GEMINI_API_KEY:
        print("Gemini script skipped: GEMINI_API_KEY is empty")
    else:
        for model in ("gemini-2.5-flash-lite", "gemini-2.5-flash"):
            try:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent?key={GEMINI_API_KEY}"
                )
                r = requests.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                    timeout=20,
                )
                if r.ok:
                    text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
                    if text:
                        return text
                print(f"Gemini ({model}) HTTP {r.status_code}: {r.text[:200]}")
            except Exception as e:
                print(f"Gemini ({model}) script error: {e}")

    if not GROQ_API_KEY:
        print("Groq script skipped: GROQ_API_KEY is empty")
    else:
        for model in ("llama-3.1-8b-instant", "llama-3.3-70b-versatile"):
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.4,
                    },
                    timeout=20,
                )
                if r.ok:
                    text = r.json()["choices"][0]["message"]["content"].strip()
                    if text:
                        return text
                print(f"Groq ({model}) HTTP {r.status_code}: {r.text[:200]}")
            except Exception as e:
                print(f"Groq ({model}) script error: {e}")

    # Safe fallback if AI keys fail
    return f"اہم خبر۔ {title}۔ مزید تازہ ترین خبروں کے لیے ڈیلی پاکستان اپ ڈیٹ کو فالو کریں۔"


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
    """Returns (trending_title, hashtags) tailored to the story."""
    fallback_tags = build_topic_hashtags(title, summary)
    fallback_title = title.strip()[:78]

    prompt = (
        f"You are a social media editor for 'Daily Pakistan Update' on Facebook Reels.\n"
        f"Source: {source_name}\n"
        f"Headline: {title}\n"
        f"Summary: {summary}\n\n"
        f"Return STRICT JSON with two keys:\n"
        f'1. "title": a short, high-CTR trending Reel headline (max 9 words, no emojis, '
        f'include the strongest searchable entity/keyword from the story).\n'
        f'2. "hashtags": 6 to 8 relevant trending hashtags (PascalCase, starting with #, '
        f'matching the actual topic—no generic spam).\n'
    )

    raw_text = ""
    if GEMINI_API_KEY:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.5-flash-lite:generateContent?key={GEMINI_API_KEY}"
            )
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=20,
            )
            if r.ok:
                raw_text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            print(f"Gemini metadata error: {e}")

    if not raw_text and GROQ_API_KEY:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={
                    "model": "llama-3.1-8b-instant",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.4,
                },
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
# Voiceover + Vertical 9:16 Video Rendering
# ---------------------------------------------------------------------------
async def make_urdu_voiceover(text: str, out_mp3: str = "voice.mp3") -> str:
    communicate = edge_tts.Communicate(text, URDU_VOICE, rate="+5%")
    await communicate.save(out_mp3)
    return out_mp3


MIN_REEL_SEC = 60.0
MAX_REEL_SEC = 180.0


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


def build_reel_frame(photo: Image.Image, source_name: str, headline: str, out_png: str = "frame.png") -> str:
    img = photo.convert("RGB")

    # Blurred full-screen vertical background
    bg = img.resize((REEL_W, REEL_H), Image.LANCZOS).filter(ImageFilter.GaussianBlur(radius=28))
    overlay = Image.new("RGBA", (REEL_W, REEL_H), (0, 0, 0, 125))
    bg = Image.alpha_composite(bg.convert("RGBA"), overlay)

    # Sharp centered news photo
    target_w = REEL_W - 60
    ratio = target_w / img.width
    target_h = min(820, int(img.height * ratio))
    fg = img.resize((target_w, target_h), Image.LANCZOS)
    fg_x = (REEL_W - target_w) // 2
    fg_y = (REEL_H - target_h) // 2 - 90
    bg.paste(fg, (fg_x, fg_y))

    draw = ImageDraw.Draw(bg)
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

    # Red accent bar below photo
    bar_y = fg_y + target_h + 45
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

    bg.convert("RGB").save(out_png, "PNG")
    return out_png


def render_reel_mp4(frame_png: str, audio_mp3: str, duration: float, out_mp4: str = "reel.mp4") -> str:
    frames = int(duration * 30)
    vf = (
        f"zoompan=z='min(zoom+0.0005,1.08)':d={frames}:"
        f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={REEL_W}x{REEL_H}:fps=30"
    )
    filter_complex = (
        f"[0:v]{vf}[vout];"
        f"[1:a]apad=whole_dur={duration:.2f},atrim=0:{duration:.2f},asetpts=PTS-STARTPTS[aout]"
    )
    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", frame_png,
        "-i", audio_mp3,
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-t", f"{duration:.2f}",
        "-movflags", "+faststart",
        out_mp4,
    ]
    subprocess.run(cmd, check=True)
    return out_mp4


def upload_and_publish_reel(mp4_path: str, caption: str):
    base_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"

    # Phase 1: Initialize Reel upload session
    start_resp = requests.post(
        base_url,
        data={
            "upload_phase": "start",
            "access_token": FB_PAGE_ACCESS_TOKEN,
        },
        timeout=60,
    )
    start_resp.raise_for_status()
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = (
        start_data.get("upload_url")
        or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

    # Phase 2: Upload MP4 binary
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

    # Phase 3: Publish Reel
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

    urdu_script = generate_urdu_script(source_name, title, summary)
    print("Urdu Script:", urdu_script)

    reel_title, hashtags = generate_reel_metadata(source_name, title, summary)
    print("Trending Reel Title:", reel_title)
    print("Trending Hashtags:", " ".join(hashtags))

    caption = f"{reel_title}\n\n{urdu_script}\n\nSource: {source_name}\n{' '.join(hashtags)}"

    audio_path = asyncio.run(make_urdu_voiceover(urdu_script, "voice.mp3"))
    if not os.path.exists(audio_path) or os.path.getsize(audio_path) < 15_000:
        raise RuntimeError(f"TTS audio too small/missing: {audio_path}")

    raw_audio_sec = get_raw_audio_duration(audio_path)
    print(f"Voiceover raw duration: {raw_audio_sec:.2f}s | words: {len(urdu_script.split())}")
    if raw_audio_sec < 20.0:
        raise RuntimeError(f"Voiceover unexpectedly short ({raw_audio_sec:.2f}s); aborting publish.")

    duration = get_audio_duration(audio_path)
    frame_path = build_reel_frame(photo, source_name, reel_title, "frame.png")
    mp4_path = render_reel_mp4(frame_path, audio_path, duration, "reel.mp4")

    upload_and_publish_reel(mp4_path, caption)
    seen.add(link)
    save_history(seen)
    print("Done! Reel saved to history.")


if __name__ == "__main__":
    main()
