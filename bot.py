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

def get_working_urdu_font_path():
    repo_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(repo_dir, "NotoNastaliqUrdu-Regular.ttf"),
        os.path.join(repo_dir, "NotoNastaliqUrdu-Bold.ttf"),
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/tmp/urdu_font.ttf",
    ]
    for p in candidates:
        if os.path.exists(p) and os.path.getsize(p) > 50000:
            return p

    urls = [
        "https://github.com/google/fonts/raw/main/ofl/notonaskharabic/static/NotoNaskhArabic-Regular.ttf",
        "https://github.com/google/fonts/raw/main/ofl/scheherazadenew/ScheherazadeNew-Regular.ttf",
    ]
    for u in urls:
        try:
            r = requests.get(u, timeout=20)
            if r.status_code == 200 and len(r.content) > 50000:
                with open("/tmp/urdu_font.ttf", "wb") as f:
                    f.write(r.content)
                return "/tmp/urdu_font.ttf"
        except Exception as e:
            print(f"Font download failed ({u}): {e}")
        return None

CANVAS_W = 1280
CANVAS_H = 720

YELLOW = (255, 212, 0, 255)
YELLOW_SOFT = (255, 232, 102, 255)
NAVY = (10, 28, 86, 255)
CRIMSON = (176, 16, 24, 255)
GREEN = (16, 108, 38, 255)
DARK = (14, 18, 28, 255)
WHITE = (255, 255, 255, 255)

HISTORY_FILE = "posted_history.json"
FONT_CACHE = {}
LOGGED_FONTS = set()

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
    "imf", "sbp", "state bank", " rupee", "pkr", "psx", "kse-100", "budget",
    "prime minister", "shehbaz", "asif zardari", "army chief", "isca", "supreme court",
    "parliament", "assembly", "election", "cabinet", "petroleum", "fuel", "tariff",
    "electricity", "nepra", "ográ", "border", "afghanistan", "india", "china", "cpec",
    "flood", "earthquake", "weather", "pm d", "national assembly", "senate",
]

EXCLUDE_KEYWORDS = [
    "horoscope", "zodiac", "astrology", "celebrity", "gossip", "kardashian",
    "kendall", "bieber", "movie review", "box office", "fashion", "recipe",
]

FONT_DOWNLOAD_URLS = [
    (
        "NotoNastaliqUrdu-Regular.ttf",
        "https://github.com/google/fonts/raw/main/ofl/notonastaliqurdu/NotoNastaliqUrdu%5Bwght%5D.ttf",
    ),
    (
        "NotoNaskhArabic-Regular.ttf",
        "https://github.com/google/fonts/raw/main/ofl/notonaskharabic/NotoNaskhArabic%5Bwght%5D.ttf",
    ),
]


def has_urdu_script(text):
    return bool(re.search(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]", text or ""))


def is_valid_font_file(path):
    if not os.path.exists(path) or os.path.getsize(path) < 20000:
        return False
    try:
        with open(path, "rb") as f:
            header = f.read(4)
        return header in (b"\x00\x01\x00\x00", b"OTTO", b"true", b"typ1", b"wOFF", b"wOF2")
    except Exception:
        return False


def ensure_runtime_fonts():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = "/tmp/urdu_fonts"
    os.makedirs(cache_dir, exist_ok=True)

    candidates = [
        os.path.join(base_dir, "NotoNastaliqUrdu-Regular.ttf"),
        os.path.join(base_dir, "NotoNastaliqUrdu-Bold.ttf"),
        os.path.join(cache_dir, "NotoNastaliqUrdu-Regular.ttf"),
        os.path.join(cache_dir, "NotoNaskhArabic-Regular.ttf"),
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansArabic-Regular.ttf",
    ]
    valid = [p for p in candidates if is_valid_font_file(p)]
    if valid:
        return valid

    for fname, url in FONT_DOWNLOAD_URLS:
        target = os.path.join(cache_dir, fname)
        try:
            r = requests.get(url, timeout=20)
            if r.status_code == 200 and len(r.content) > 20000:
                with open(target, "wb") as f:
                    f.write(r.content)
                if is_valid_font_file(target):
                    valid.append(target)
        except Exception:
            continue
    return valid


def load_font(size, prefer_urdu=False):
    size = max(12, int(size))
    key = ("urdu" if prefer_urdu else "latin", size)
    if key in FONT_CACHE:
        return FONT_CACHE[key]

    base_dir = os.path.dirname(os.path.abspath(__file__))
    if prefer_urdu:
        urdu_path = get_working_urdu_font_path()
        paths = [urdu_path] if urdu_path else []
    else:
        paths = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            os.path.join(base_dir, "NotoNaskhArabic-Regular.ttf"),
        ]

    raqm_ok = False
    try:
        from PIL import features

        raqm_ok = bool(features.check("raqm"))
    except Exception:
        raqm_ok = False

    for path in paths:
        for engine in ([ImageFont.Layout.RAQM, None] if raqm_ok else [None]):
            try:
                if engine is not None:
                    font = ImageFont.truetype(path, size, layout_engine=engine)
                else:
                    font = ImageFont.truetype(path, size)
                FONT_CACHE[key] = font
                tag = f"{path} (raqm={engine is not None})"
                if tag not in LOGGED_FONTS:
                    LOGGED_FONTS.add(tag)
                    print(f"Loaded font: {tag}")
                return font
            except Exception as e:
                tag = f"ERR:{path}:{engine}:{e}"
                if tag not in LOGGED_FONTS:
                    LOGGED_FONTS.add(tag)
                    print(f"Font load failed: {tag}")

    fallback = ImageFont.load_default()
    FONT_CACHE[key] = fallback
    return fallback


def shape_text(text, prefer_urdu=False):
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return ""
    if not prefer_urdu or not has_urdu_script(text):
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


def wrap_text_to_box(draw, text, max_w, max_h, start_size, min_size, prefer_urdu=False):
    words = (text or "").split()
    if not words:
        return [""], load_font(min_size, prefer_urdu=prefer_urdu)

    for size in range(start_size, min_size - 1, -2):
        font = load_font(size, prefer_urdu=prefer_urdu)
        lines = []
        current = ""
        for w in words:
            candidate = f"{current} {w}".strip()
            w_px, _ = measure_text(draw, shape_text(candidate, prefer_urdu=prefer_urdu), font)
            if w_px <= max_w:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = w
        if current:
            lines.append(current)

        line_h = int(size * (1.55 if prefer_urdu else 1.25))
        total_h = len(lines) * line_h
        max_line_w = max(
            measure_text(draw, shape_text(line, prefer_urdu=prefer_urdu), font)[0]
            for line in lines
        )
        if total_h <= max_h and max_line_w <= max_w:
            return lines, font

    # Hard fallback: truncate with ellipsis so nothing spills out
    font = load_font(min_size, prefer_urdu=prefer_urdu)
    trimmed = " ".join(words)
    while len(trimmed) > 3:
        candidate = trimmed + "…"
        w_px, _ = measure_text(draw, shape_text(candidate, prefer_urdu=prefer_urdu), font)
        if w_px <= max_w:
            return [candidate], font
        trimmed = trimmed[:-1].rstrip()
    return ["…"], font


def draw_pill_with_text(
    canvas,
    rect,
    text,
    fill_rgba,
    text_rgba=YELLOW,
    border_rgba=YELLOW,
    start_size=40,
    min_size=18,
    radius=28,
):
    x1, y1, x2, y2 = rect
    pad_x = 26
    pad_y = 18
    inner_w = max(40, (x2 - x1) - pad_x * 2)
    inner_h = max(30, (y2 - y1) - pad_y * 2)

    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.rounded_rectangle(
        [x1, y1, x2, y2],
        radius=radius,
        fill=fill_rgba,
        outline=border_rgba,
        width=4,
    )

    prefer_urdu = has_urdu_script(text)
    lines, font = wrap_text_to_box(
        odraw,
        text,
        max_w=inner_w,
        max_h=inner_h,
        start_size=start_size,
        min_size=min_size,
        prefer_urdu=prefer_urdu,
    )

    line_h = int(font.size * (1.55 if prefer_urdu else 1.25)) if hasattr(font, "size") else 24
    total_h = len(lines) * line_h
    start_y = y1 + max(pad_y, ((y2 - y1) - total_h) // 2)

    for idx, line in enumerate(lines):
        shaped = shape_text(line, prefer_urdu=prefer_urdu)
        w_px, _ = measure_text(odraw, shaped, font)
        tx = x1 + max(pad_x, ((x2 - x1) - w_px) // 2)
        ty = start_y + idx * line_h
        # Subtle dark shadow for crisp readability
        odraw.text((tx + 2, ty + 2), shaped, font=font, fill=(0, 0, 0, 210))
        odraw.text((tx, ty), shaped, font=font, fill=text_rgba)

    return Image.alpha_composite(canvas, overlay)


def fetch_image(url):
    if not url:
        return None
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code == 200:
            img = Image.open(BytesIO(r.content)).convert("RGB")
            return img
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
                items.append(
                    {
                        "id": uid,
                        "source": source_name,
                        "title": title,
                        "summary": summary[:260],
                        "link": link,
                        "image_url": img_url,
                    }
                )
        except Exception as e:
            print(f"RSS error ({source_name}): {e}")
    return items


def draft_urdu_copy(item):
    fallback_headline = f"پاکستان اہم خبر: {item['source']}"
    fallback_sub = item["title"][:120]
    fallback_tag = f"بریکنگ • {item['source']}"

    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return fallback_headline, fallback_sub, fallback_tag

    prompt = (
        "Translate and condense this important Pakistan news into concise Urdu broadcast card text.\n"
        "Return strict JSON with keys: headline, detail, ticker.\n"
        "Keep each value short (max 8-12 words) and strictly Urdu script.\n"
        f"Source: {item['source']}\nTitle: {item['title']}\nSummary: {item['summary']}"
    )
    try:
        resp = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}",
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=20,
        )
        if resp.status_code == 200:
            raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                data = json.loads(m.group(0))
                h = (data.get("headline") or "").strip()
                d = (data.get("detail") or "").strip()
                t = (data.get("ticker") or "").strip()
                if has_urdu_script(h) and has_urdu_script(d):
                    return h, d, (t if has_urdu_script(t) else fallback_tag)
    except Exception:
        pass
    return fallback_headline, fallback_sub, fallback_tag


def build_broadcast_card(item, headline_ur, detail_ur, ticker_ur):
    account_id = os.getenv("CF_ACCOUNT_ID", "").strip()
    api_token = os.getenv("CF_API_TOKEN", "").strip()
    out_path = "news_card.jpg"

    prompt = (
        "1280x720 Pakistani TV breaking news thumbnail graphic, broadcast style. "
        "Top-left badge: green and white Pakistan crescent flag icon with bold text 'Daily Pakistan Update'. "
        "Left side: Pakistani official cutout portrait over a green flag glow, with a small red pill badge at bottom-left. "
        "Right side: news collage with flags and subtle troops silhouette. "
        "Center stack of 4 rounded brushed-edge cards with thin white/yellow outlines: "
        "1) red brush banner with bold white Urdu headline, "
        "2) bright yellow brush banner (#FFD400) with bold red/black Urdu subheadline, "
        "3) dark navy box with crisp white Urdu summary, "
        "4) bottom-left red card and bottom-right green card with white/yellow Urdu tickers. "
        f"Topic context: {item['title']} ({item['source']}). "
        "Clean connected Urdu Nastaliq calligraphy, high contrast, no gibberish boxes."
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
                    json={"prompt": prompt, "width": 1280, "height": 720},
                    timeout=60,
                )
                if resp.status_code == 200:
                    content_type = resp.headers.get("Content-Type", "")
                    if "image" in content_type:
                        img = Image.open(BytesIO(resp.content)).convert("RGB")
                    else:
                        data = resp.json()
                        b64 = (data.get("result") or {}).get("image", "")
                        if not b64:
                            continue
                        img = Image.open(BytesIO(base64.b64decode(b64))).convert("RGB")
                    img = ImageOps.fit(img, (CANVAS_W, CANVAS_H), method=Image.Resampling.LANCZOS)
                    img.save(out_path, "JPEG", quality=92)
                    print(f"Generated card via {model}")
                    return out_path
            except Exception as e:
                print(f"CF image error ({model}): {e}")

    # Fallback: keep your bounded yellow/navy/crimson/green card
    bg_img = fetch_image(item.get("image_url", "")) or Image.new("RGB", (CANVAS_W, CANVAS_H), (12, 24, 62))
    bg = ImageOps.fit(bg_img, (CANVAS_W, CANVAS_H), method=Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(radius=8))
    canvas = bg.convert("RGBA")
    canvas = draw_pill_with_text(canvas, (42, 24, 430, 96), "DAILY PAKISTAN UPDATE", NAVY, YELLOW, YELLOW, 24, 16, 16)
    canvas = draw_pill_with_text(canvas, (320, 112, 960, 252), headline_ur, CRIMSON, YELLOW, YELLOW, 38, 20, 28)
    canvas = draw_pill_with_text(canvas, (280, 272, 1000, 515), detail_ur, NAVY, WHITE, YELLOW, 36, 20, 28)
    canvas = draw_pill_with_text(canvas, (42, 542, 740, 692), item["title"], CRIMSON, YELLOW_SOFT, YELLOW, 28, 16, 26)
    canvas = draw_pill_with_text(canvas, (762, 542, 1238, 692), ticker_ur, GREEN, YELLOW, YELLOW, 30, 18, 26)
    canvas.convert("RGB").save(out_path, "JPEG", quality=92)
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
    # Strict 1 post per hour guard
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

    caption = f"{headline_ur}\n\n{detail_ur}\n\nSource: {chosen['source']}\n{chosen['link']}"
    posted = post_to_facebook(card_path, caption)
    if posted or not os.getenv("FB_PAGE_ACCESS_TOKEN"):
        history["posted_ids"] = (history["posted_ids"] + [chosen["id"]])[-300:]
        history["last_posted_ts"] = now
        save_history(history)


if __name__ == "__main__":
    main()
