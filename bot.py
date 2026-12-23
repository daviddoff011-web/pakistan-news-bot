import base64
import hashlib
import json
import os
import re
import time
from io import BytesIO
from urllib.parse import urljoin

import feedparser
import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageDraw, ImageFont, ImageOps, features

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

CANVAS_W = 1080
CANVAS_H = 1080

YELLOW = (255, 212, 0, 255)
WHITE = (255, 255, 255, 255)
RED_ACCENT = (200, 24, 34, 255)

HISTORY_FILE = "posted_history.json"
FONT_CACHE = {}
LOGGED_FONTS = set()
RAQM_AVAILABLE = bool(features.check("raqm"))

RSS_SOURCES = [
    ("ARY News", "https://arynews.tv/feed/"),
    ("Geo News", "https://www.geo.tv/rss/1/1"),
    ("Dawn News", "https://www.dawn.com/feeds/home"),
    ("Samaa TV", "https://www.samaa.tv/feed/"),
    ("UrduPoint", "https://www.urdupoint.com/en/rss/pakistan.xml"),
    ("UrduPoint Urdu", "https://www.urdupoint.com/rss/pakistan.xml"),
]

PAKISTAN_IMPORTANT_KEYWORDS = [
    "pakistan", "islamabad", "lahore", "karachi", "peshawar", "quetta", "multan",
    "faisalabad", "rawalpindi", "sindh", "punjab", "kpk", "balochistan",
    "imf", "sbp", "state bank", "rupee", "pkr", "psx", "kse-100", "budget",
    "prime minister", "shehbaz", "asif zardari", "army chief", "supreme court",
    "parliament", "assembly", "election", "cabinet", "petroleum", "petrol", "diesel",
    "fuel", "tariff", "electricity", "nepra", "ogra", "border", "afghanistan",
    "india", "china", "cpec", "flood", "earthquake", "weather", "national assembly",
    "senate", "پاکستان", "اسلام آباد", "لاہور", "کراچی", "پیٹرول", "ڈیزل",
]

EXCLUDE_KEYWORDS = [
    "horoscope", "zodiac", "astrology", "celebrity", "gossip", "kardashian",
    "kendall", "bieber", "movie review", "box office", "fashion", "recipe",
]


def has_urdu_script(text):
    return bool(re.search(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]", text or ""))


def is_valid_font_file(path):
    if not path or not os.path.exists(path) or os.path.getsize(path) < 30000:
        return False
    try:
        with open(path, "rb") as f:
            header = f.read(4)
        return header in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1")
    except Exception:
        return False


def get_working_urdu_font_path():
    cache_dir = "/tmp/urdu_fonts"
    os.makedirs(cache_dir, exist_ok=True)
    candidates = [
        os.path.join(cache_dir, "NotoNastaliqUrdu-Regular.ttf"),
        os.path.join(cache_dir, "NotoNaskhArabic-Bold.ttf"),
        os.path.join(cache_dir, "NotoNaskhArabic-Regular.ttf"),
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNastaliqUrdu-Regular.ttf",
        os.path.join(cache_dir, "ScheherazadeNew-Regular.ttf"),
    ]
    for p in candidates:
        if is_valid_font_file(p):
            return p

    urls = [
        (
            "NotoNastaliqUrdu-Regular.ttf",
            "https://github.com/google/fonts/raw/main/ofl/notonastaliqurdu/static/NotoNastaliqUrdu-Regular.ttf",
        ),
        (
            "NotoNaskhArabic-Bold.ttf",
            "https://github.com/google/fonts/raw/main/ofl/notonaskharabic/static/NotoNaskhArabic-Bold.ttf",
        ),
        (
            "ScheherazadeNew-Regular.ttf",
            "https://github.com/google/fonts/raw/main/ofl/scheherazadenew/ScheherazadeNew-Regular.ttf",
        ),
    ]
    for fname, url in urls:
        target = os.path.join(cache_dir, fname)
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) > 30000:
                with open(target, "wb") as f:
                    f.write(r.content)
                if is_valid_font_file(target):
                    print(f"Downloaded font: {target}")
                    return target
        except Exception as e:
            print(f"Font download failed ({url}): {e}")
    return None


def load_font(size, prefer_urdu=True):
    size = max(14, int(size))
    key = ("urdu" if prefer_urdu else "latin", size)
    if key in FONT_CACHE:
        return FONT_CACHE[key]

    paths = []
    if prefer_urdu:
        p = get_working_urdu_font_path()
        if p:
            paths.append(p)
    paths.extend([
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ])

    for path in paths:
        for engine in ([ImageFont.Layout.RAQM, None] if RAQM_AVAILABLE else [None]):
            try:
                font = (
                    ImageFont.truetype(path, size, layout_engine=engine)
                    if engine is not None
                    else ImageFont.truetype(path, size)
                )
                FONT_CACHE[key] = font
                tag = f"{path} (raqm={engine is not None})"
                if tag not in LOGGED_FONTS:
                    LOGGED_FONTS.add(tag)
                    print(f"Loaded font: {tag}")
                return font
            except Exception as e:
                print(f"Font load failed ({path}): {e}")

    fallback = ImageFont.load_default()
    FONT_CACHE[key] = fallback
    return fallback


def shape_text(text, prefer_urdu=True):
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return ""
    if not prefer_urdu or not has_urdu_script(text):
        return text

    # If Pillow has RAQM (HarfBuzz/FriBidi), do NOT double-reshape
    if RAQM_AVAILABLE:
        return text

    shaped = text
    if HAS_ARABIC_RESHAPER and arabic_reshaper is not None:
        try:
            reshaper = arabic_reshaper.ArabicReshaper(configuration={"language": "ur"})
            shaped = reshaper.reshape(text)
        except Exception:
            shaped = text
    if HAS_BIDI and get_display is not None:
        try:
            shaped = get_display(shaped)
        except Exception:
            pass
    return shaped


def measure_text(draw, text, font):
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def wrap_lines(draw, text, max_w, font, prefer_urdu=True):
    words = (text or "").split()
    if not words:
        return []
    lines = []
    current = ""
    for w in words:
        candidate = f"{current} {w}".strip()
        w_px, _ = measure_text(draw, shape_text(candidate, prefer_urdu), font)
        if w_px <= max_w:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = w
    if current:
        lines.append(current)
    return lines


def draw_broadcast_text_overlay(canvas, headline_ur, detail_ur, ticker_ur):
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Smooth dark gradient fade on lower half (no box)
    fade_start = int(CANVAS_H * 0.36)
    fade_span = max(1, CANVAS_H - fade_start)
    for y in range(fade_start, CANVAS_H):
        ratio = (y - fade_start) / fade_span
        alpha = max(0, min(255, int(245 * (ratio ** 1.25))))
        draw.line([(0, y), (CANVAS_W, y)], fill=(6, 12, 24, alpha))

    # Subtle bottom accent bar
    draw.rectangle([0, CANVAS_H - 14, CANVAS_W, CANVAS_H], fill=YELLOW)

    margin_x = 64
    max_w = CANVAS_W - margin_x * 2

    # 1) Small red ticker tag centered above headline
    if ticker_ur:
        t_font = load_font(30, prefer_urdu=has_urdu_script(ticker_ur))
        t_shaped = shape_text(ticker_ur, has_urdu_script(ticker_ur))
        tw, th = measure_text(draw, t_shaped, t_font)
        pad_x, pad_y = 26, 10
        tag_w = tw + pad_x * 2
        tag_h = th + pad_y * 2
        tx1 = (CANVAS_W - tag_w) // 2
        ty1 = int(CANVAS_H * 0.48)
        draw.rounded_rectangle([tx1, ty1, tx1 + tag_w, ty1 + tag_h], radius=12, fill=RED_ACCENT)
        draw.text((tx1 + pad_x, ty1 + pad_y - 2), t_shaped, font=t_font, fill=WHITE)
        cursor_y = ty1 + tag_h + 26
    else:
        cursor_y = int(CANVAS_H * 0.52)

    # 2) Large bold Urdu headline (white + yellow alternating lines, shadow only)
    prefer_urdu_h = has_urdu_script(headline_ur)
    h_font = load_font(56, prefer_urdu=prefer_urdu_h)
    h_lines = []
    for size in (58, 52, 46, 42, 38):
        h_font = load_font(size, prefer_urdu=prefer_urdu_h)
        h_lines = wrap_lines(draw, headline_ur, max_w, h_font, prefer_urdu_h)
        if len(h_lines) <= 3:
            break

    h_line_step = int(h_font.size * (1.75 if prefer_urdu_h else 1.25))
    for idx, line in enumerate(h_lines[:3]):
        shaped = shape_text(line, prefer_urdu_h)
        lw, _ = measure_text(draw, shaped, h_font)
        lx = (CANVAS_W - lw) // 2
        color = WHITE if idx == 0 else YELLOW
        draw.text((lx + 3, cursor_y + 3), shaped, font=h_font, fill=(0, 0, 0, 220))
        draw.text((lx, cursor_y), shaped, font=h_font, fill=color)
        cursor_y += h_line_step

    # 3) Short Urdu detail line(s)
    if detail_ur:
        short_detail = detail_ur.split("۔")[0].strip()
        if len(short_detail) > 110:
            short_detail = short_detail[:107].rsplit(" ", 1)[0] + "…"
        prefer_urdu_d = has_urdu_script(short_detail)
        d_font = load_font(30, prefer_urdu=prefer_urdu_d)
        d_lines = wrap_lines(draw, short_detail, max_w - 40, d_font, prefer_urdu_d)
        d_step = int(d_font.size * (1.65 if prefer_urdu_d else 1.25))
        cursor_y += 12
        for line in d_lines[:2]:
            if cursor_y + d_step > CANVAS_H - 36:
                break
            shaped = shape_text(line, prefer_urdu_d)
            lw, _ = measure_text(draw, shaped, d_font)
            lx = (CANVAS_W - lw) // 2
            draw.text((lx + 2, cursor_y + 2), shaped, font=d_font, fill=(0, 0, 0, 200))
            draw.text((lx, cursor_y), shaped, font=d_font, fill=(235, 240, 248, 255))
            cursor_y += d_step

    return Image.alpha_composite(canvas, overlay)


def fetch_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            return Image.open(BytesIO(r.content)).convert("RGB")
    except Exception:
        return None
    return None


def is_important_pakistan_news(title, summary):
    blob = f"{title} {summary}".lower()
    if any(bad in blob for bad in EXCLUDE_KEYWORDS):
        return False
    return any(kw in blob for kw in PAKISTAN_IMPORTANT_KEYWORDS)


def fetch_news_items():
    items = []
    for source_name, url in RSS_SOURCES:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:12]:
                title = (entry.get("title") or "").strip()
                summary = BeautifulSoup(entry.get("summary") or "", "html.parser").get_text(" ", strip=True)
                link = (entry.get("link") or "").strip()
                if not title or not is_important_pakistan_news(title, summary):
                    continue

                img_url = ""
                if entry.get("media_content"):
                    img_url = entry["media_content"][0].get("url", "")
                elif entry.get("links"):
                    for l in entry["links"]:
                        if "image" in (l.get("type") or ""):
                            img_url = l.get("href", "")
                            break
                if not img_url and entry.get("summary"):
                    soup = BeautifulSoup(entry["summary"], "html.parser")
                    img_tag = soup.find("img")
                    if img_tag and img_tag.get("src"):
                        img_url = urljoin(link, img_tag["src"])

                uid = hashlib.sha256(f"{title}|{link}".encode("utf-8")).hexdigest()[:16]
                items.append({
                    "id": uid,
                    "source": source_name,
                    "title": title,
                    "summary": summary[:300],
                    "link": link,
                    "image_url": img_url,
                })
        except Exception as e:
            print(f"RSS error ({source_name}): {e}")
    return items


def parse_json_urdu(raw_text):
    m = re.search(r"\{.*\}", raw_text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        h = (data.get("headline") or "").strip()
        d = (data.get("detail") or "").strip()
        t = (data.get("ticker") or "تازہ ترین").strip()
        if has_urdu_script(h) and has_urdu_script(d):
            return h, d, (t if has_urdu_script(t) else "تازہ ترین")
    except Exception:
        return None
    return None

def translate_en_to_ur_free(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    try:
        resp = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": text[:450], "langpair": "en|ur"},
            timeout=15,
        )
        if resp.status_code == 200:
            translated = (
                (resp.json().get("responseData") or {}).get("translatedText") or ""
            ).strip()
            if translated and "MYMEMORY WARNING" not in translated.upper():
                return translated
    except Exception:
        pass
    return ""
    
def draft_urdu_copy(item):
    prompt = (
        "Write strictly in natural Pakistani Urdu script (NO English words). "
        "Do NOT mention any news channel, website, or source name.\n"
        "Return strict JSON ONLY with keys: headline, detail, ticker.\n"
        "headline: punchy Urdu news headline (6-12 words).\n"
        "detail: clear Urdu explanation of the news (2-3 short sentences).\n"
        "ticker: 2-word Urdu tag like اہم خبر or تازہ ترین.\n"
        f"Title: {item['title']}\nSummary: {item['summary']}"
    )

    # 1) Try Gemini API
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    if gemini_key:
        try:
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{gemini_model}:generateContent?key={gemini_key}",
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=25,
            )
            if resp.status_code == 200:
                raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                parsed = parse_json_urdu(raw)
                if parsed and has_urdu_script(str(parsed[0])) and has_urdu_script(str(parsed[1])):
                    return parsed
            else:
                print(f"Gemini error: {resp.status_code} {resp.text[:200]}")
        except Exception as e:
            print(f"Gemini exception: {e}")

    # 2) Fallback to Groq API
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.3,
                },
                timeout=25,
            )
            if resp.status_code == 200:
                raw = resp.json()["choices"][0]["message"]["content"]
                parsed = parse_json_urdu(raw)
                if parsed:
                    return parsed
            else:
                print(f"Groq error: {resp.status_code} {resp.text[:200]}")
        except Exception as e:
            print(f"Groq exception: {e}")

    return "پاکستان اہم خبر", item["title"][:120], "تازہ ترین"

def scrape_og_image(url: str):
    url = (url or "").strip()
    if not url:
        return None
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=12,
        )
        if resp.status_code != 200 or not resp.text:
            return None
        html = resp.text[:250000]
        for pat in (
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        ):
            m = re.search(pat, html, re.IGNORECASE)
            if m:
                img_url = m.group(1).strip()
                if img_url.startswith("//"):
                    img_url = "https:" + img_url
                img = fetch_image(img_url)
                if img is not None:
                    return img
    except Exception:
        pass
    return None


def generate_clean_photo(item):
    account_id = os.getenv("CF_ACCOUNT_ID", "").strip()
    api_token = os.getenv("CF_API_TOKEN", "").strip()

    # Keep AI image pure (NO text/logo inside photo — Urdu text is drawn cleanly by Pillow)
    photo_prompt = (
        "Photorealistic editorial news photograph, sharp focus, dramatic lighting, "
        "no text, no words, no letters, no watermark, no logo, no banner, clean top composition. "
        f"Scene representing: {item['title']}."
    )

    if account_id and api_token:
        for model in (
            "@cf/black-forest-labs/flux-1-schnell",
            "@cf/bytedance/sdxl-lightning",
        ):
            try:
                url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/run/{model}"
                resp = requests.post(
                    url,
                    headers={"Authorization": f"Bearer {api_token}"},
                    json={"prompt": photo_prompt, "width": 1024, "height": 1024},
                    timeout=60,
                )
                if resp.status_code == 200:
                    ct = resp.headers.get("Content-Type", "")
                    if "image" in ct:
                        print(f"CF image OK ({model})")
                        return Image.open(BytesIO(resp.content)).convert("RGB")
                    data = resp.json()
                    b64 = (data.get("result") or {}).get("image", "")
                    if b64:
                        print(f"CF image OK b64 ({model})")
                        return Image.open(BytesIO(base64.b64decode(b64))).convert("RGB")
                    print(f"CF empty image ({model}): {resp.text[:200]}")
                else:
                    print(f"CF image error ({model}): {resp.status_code} {resp.text[:200]}")
            except Exception as e:
                print(f"CF image exception ({model}): {e}")

    print("Using RSS / og:image / free fallback photo.")
    return (
        fetch_image(item.get("image_url", ""))
        or scrape_og_image(item.get("link", ""))
        or fetch_pollinations_photo(photo_prompt)
        or Image.new("RGB", (CANVAS_W, CANVAS_H), (12, 24, 62))
    )
def draw_top_left_brand_badge(canvas, label="DAILY PAKISTAN UPDATE"):
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    prefer_ur = has_urdu_script(label)
    font = load_font(24, prefer_urdu=prefer_ur)
    shaped = shape_text(label, prefer_urdu=prefer_ur)
    tw, th = measure_text(draw, shaped, font)

    x1, y1 = 28, 28
    pad_x, pad_y = 18, 10
    draw.rounded_rectangle(
        [x1, y1, x1 + tw + pad_x * 2, y1 + th + pad_y * 2],
        radius=10,
        fill=(10, 28, 86, 235),
        outline=YELLOW,
        width=2,
    )
    draw.text((x1 + pad_x, y1 + pad_y - 1), shaped, font=font, fill=WHITE)
    return Image.alpha_composite(canvas, overlay)
def build_broadcast_card(item, headline_ur, detail_ur, ticker_ur):
    out_path = "news_card.jpg"
    bg_img = generate_clean_photo(item)
    canvas = ImageOps.fit(bg_img, (CANVAS_W, CANVAS_H), method=Image.Resampling.LANCZOS).convert("RGBA")
    canvas = draw_broadcast_text_overlay(canvas, headline_ur, detail_ur, ticker_ur)
    canvas = draw_top_left_brand_badge(canvas, "DAILY PAKISTAN UPDATE")
    canvas.convert("RGB").save(out_path, "JPEG", quality=94)
    print(f"Saved broadcast card v3: {out_path}")
    return out_path


def load_history():
    if not os.path.exists(HISTORY_FILE):
        return {"posted_ids": [], "last_posted_ts": 0}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "posted_ids": data.get("posted_ids", []),
                "last_posted_ts": float(data.get("last_posted_ts", 0)),
            }
    except Exception:
        return {"posted_ids": [], "last_posted_ts": 0}


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


def post_to_facebook(image_path, caption):
    page_id = os.getenv("FB_PAGE_ID", "").strip()
    token = os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
    if not page_id or not token:
        print("FB credentials missing; skipped upload.")
        return False

    url = f"https://graph.facebook.com/v27.0/{page_id}/photos"
    with open(image_path, "rb") as img_f:
        resp = requests.post(
            url,
            data={"caption": caption, "access_token": token},
            files={"source": img_f},
            timeout=30,
        )
    print("FB response:", resp.status_code, resp.text[:300])
    return resp.status_code in (200, 201)


def main():
    history = load_history()
    now = time.time()
    if os.getenv("FORCE_POST", "0") != "1" and now - history["last_posted_ts"] < 3500:
        print("Rate limit active: already posted within the last hour.")
        return

    items = fetch_news_items()
    posted_set = set(history["posted_ids"])
    candidates = [it for it in items if it["id"] not in posted_set]
    if not candidates:
        print("No new important Pakistan news found.")
        return

    chosen = candidates[0]
    headline_ur, detail_ur, ticker_ur = draft_urdu_copy(chosen)
    card_path = build_broadcast_card(chosen, headline_ur, detail_ur, ticker_ur)

    caption = f"{headline_ur}\n\n{detail_ur}\n\n#پاکستان #تازہ_ترین_خبریں"
    posted = post_to_facebook(card_path, caption)
    if posted or not os.getenv("FB_PAGE_ACCESS_TOKEN"):
        history["posted_ids"] = (history["posted_ids"] + [chosen["id"]])[-300:]
        history["last_posted_ts"] = now
        save_history(history)


if __name__ == "__main__":
    main()
