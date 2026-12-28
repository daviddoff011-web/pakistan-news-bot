import asyncio
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v27.0").strip()
HISTORY_FILE = Path(os.getenv("REEL_HISTORY_FILE", "posted_reels_history.json"))
SCHEDULE_FILE = Path(os.getenv("REEL_SCHEDULE_FILE", "reel_schedule_state.json"))
LOGO_PATH = Path(os.getenv("DPU_LOGO_PATH", "assets/dpu_logo.png"))

PKT = timezone(timedelta(hours=5))
DAILY_TARGET_REELS = int(os.getenv("DAILY_TARGET_REELS", "5"))
DEFAULT_REEL_HOURS_PKT = [9, 12, 15, 18, 21]

MIN_DURATION_SEC = float(os.getenv("MIN_REEL_DURATION_SEC", "90"))
MAX_DURATION_SEC = float(os.getenv("MAX_REEL_DURATION_SEC", "135"))

NEWS_FEEDS = [
    ("Geo", "https://www.geo.tv/rss/1/1"),
    ("ARY", "https://arynews.tv/feed/"),
    ("Dawn", "https://www.dawn.com/feeds/home"),
    ("Samaa", "https://www.samaa.tv/feeds/news/"),
    ("UrduPoint", "https://www.urdupoint.com/en/sitemap/news.xml"),
]

SOURCE_WORDS_TO_STRIP = [
    "geo news", "geo tv", "ary news", "ary", "dawn news", "dawn",
    "samaa tv", "samaa news", "samaa", "urdupoint", "express news",
    "جیو نیوز", "اے آر وائی", "ڈان نیوز", "سماء نیوز", "اردو پوائنٹ",
]


def require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def get_fb_token() -> str:
    token = (
        os.getenv("FB_PAGE_ACCESS_TOKEN", "").strip()
        or os.getenv("FB_PAGE_TOKEN", "").strip()
    )
    if not token:
        raise RuntimeError("Missing FB_PAGE_ACCESS_TOKEN (or FB_PAGE_TOKEN)")
    return token


def load_json(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return dict(default)


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = re.sub(r"&[a-zA-Z0-9#]+;", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def strip_sources(text: str) -> str:
    cleaned = text or ""
    for word in SOURCE_WORDS_TO_STRIP:
        cleaned = re.sub(rf"\b{re.escape(word)}\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.replace(word, "")
    cleaned = re.sub(r"\s+([।.,!?])", r"\1", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _has_urdu_script(text: str) -> bool:
    return len(re.findall(r"[\u0600-\u06FF]", text or "")) >= 20


def _has_raqm() -> bool:
    try:
        from PIL import features

        return bool(features.check("raqm"))
    except Exception:
        return False


def _shape_urdu(text: str) -> str:
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display

        reshaped = arabic_reshaper.reshape(text)
        return get_display(reshaped)
    except Exception:
        return text


def _load_urdu_font(size: int = 42) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoNastaliqUrdu-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
    ]
    for fp in candidates:
        if Path(fp).exists():
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _draw_urdu_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    box_w: int,
    box_h: int,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: str,
) -> None:
    clean = strip_sources(text).strip()
    if not clean:
        return

    if _has_raqm():
        try:
            bbox = draw.textbbox((0, 0), clean, font=font, direction="rtl", language="ur")
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x = max(24, (box_w - tw) // 2 - bbox[0])
            y = max(18, (box_h - th) // 2 - bbox[1])
            draw.text((x, y), clean, fill=fill, font=font, direction="rtl", language="ur")
            return
        except Exception:
            pass

    shaped = _shape_urdu(clean)
    bbox = draw.textbbox((0, 0), shaped, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = max(24, (box_w - tw) // 2 - bbox[0])
    y = max(18, (box_h - th) // 2 - bbox[1])
    draw.text((x, y), shaped, fill=fill, font=font)


def resolve_logo_path() -> Path | None:
    candidates = [
        LOGO_PATH,
        Path("dpu_logo.png"),
        Path("DPU Daily Pakistan Update Logo.png"),
        Path("DPU Daily Pakistan Update Logo_2.png"),
        Path("assets/logo.png"),
    ]
    for p in candidates:
        if p.exists() and p.is_file():
            return p
    print("WARNING: Logo file not found! Upload it to assets/dpu_logo.png")
    return None


def _is_checker_neutral(r: int, g: int, b: int) -> bool:
    # Matches baked light/dark grey checkerboard squares while preserving vivid brand colors
    max_c = max(r, g, b)
    min_c = min(r, g, b)
    is_grey = (max_c - min_c) <= 18
    return is_grey and 95 <= max_c <= 245


def prepare_clean_logo(raw_logo: Path, out_png: Path) -> Path:
    """Removes baked checkerboard backgrounds from the outer flood-filled region."""
    try:
        img = Image.open(raw_logo).convert("RGBA")
        w, h = img.size
        px = img.load()

        # Check corners to see if baked checkerboard is present
        corners = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)]
        checker_corners = sum(
            1 for x, y in corners if px[x, y][3] > 200 and _is_checker_neutral(*px[x, y][:3])
        )
        if checker_corners < 2:
            img.save(out_png)
            return out_png

        visited = bytearray(w * h)
        q: deque[tuple[int, int]] = deque()
        for x in range(w):
            q.append((x, 0))
            q.append((x, h - 1))
        for y in range(h):
            q.append((0, y))
            q.append((w - 1, y))

        while q:
            x, y = q.popleft()
            if x < 0 or y < 0 or x >= w or y >= h:
                continue
            idx = y * w + x
            if visited[idx]:
                continue
            visited[idx] = 1

            r, g, b, a = px[x, y]
            if a == 0 or _is_checker_neutral(r, g, b):
                px[x, y] = (0, 0, 0, 0)
                q.append((x + 1, y))
                q.append((x - 1, y))
                q.append((x, y + 1))
                q.append((x, y - 1))

        # Trim empty outer margins
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)
        img.save(out_png)
        return out_png
    except Exception as exc:
        print(f"WARNING: Logo cleanup fallback ({exc})")
        return raw_logo


def fetch_article_excerpt(url: str) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
        if not r.ok:
            return ""
        paras = re.findall(r"<p[^>]*>(.*?)</p>", r.text, flags=re.S | re.I)
        parts: list[str] = []
        for p in paras:
            t = _clean_text(p)
            if len(t) >= 45:
                parts.append(t)
            if len(" ".join(parts)) >= 650:
                break
        return strip_sources(" ".join(parts)[:650])
    except Exception:
        return ""


def fetch_latest_pakistan_news(limit: int = 10) -> list[dict]:
    items: list[dict] = []
    for _, url in NEWS_FEEDS:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
            nodes = root.findall(".//item")[:4] or root.findall(".//{*}url")[:4]
            for node in nodes:
                title = _clean_text(node.findtext("title", "") or node.findtext("{*}loc", ""))
                desc = _clean_text(node.findtext("description", ""))
                link = _clean_text(node.findtext("link", ""))
                detail = fetch_article_excerpt(link) if link.startswith("http") else ""
                combined = strip_sources(f"{desc} {detail}".strip())
                title_clean = strip_sources(title)
                if title_clean and not title_clean.startswith("http"):
                    items.append({"title": title_clean, "detail": combined[:500]})
        except Exception:
            continue

    random.shuffle(items)
    if items:
        return items[:limit]

    return [
        {
            "title": "پاکستان میں معاشی، سیاسی اور عوامی پیش رفت",
            "detail": "ملک کے مختلف شہروں میں مہنگائی، توانائی، تجارت اور عوامی سہولیات سے متعلق اہم فیصلے زیر غور ہیں۔",
        }
    ]


def _llm_generate_json(prompt: str) -> dict | None:
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}"},
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.6,
                },
                timeout=45,
            )
            if r.ok:
                content = r.json()["choices"][0]["message"]["content"].strip()
                match = re.search(r"\{.*\}", content, re.S)
                if match:
                    return json.loads(match.group(0))
        except Exception:
            pass

    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if gemini_key:
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}",
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=45,
            )
            if r.ok:
                parts = (
                    r.json()
                    .get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [])
                )
                content = "".join(p.get("text", "") for p in parts).strip()
                match = re.search(r"\{.*\}", content, re.S)
                if match:
                    return json.loads(match.group(0))
        except Exception:
            pass

    return None


def build_segmented_reel_package(news_items: list[dict]) -> dict:
    briefs = "\n".join(f"- {n['title']}: {n['detail']}" for n in news_items[:6])

    prompt = (
        "You are an expert Pakistani Urdu news reel producer.\n"
        "Create a 5-segment Urdu news reel script (~100-120 seconds total spoken).\n"
        "STRICT RULES:\n"
        "1. Every segment MUST have its own matching clip_query (concrete English stock video search query).\n"
        "2. text_urdu and label_urdu MUST be 100% PURE URDU script (no English sentences).\n"
        "3. NEVER mention any channel, website, reporter, or source name.\n"
        "4. Segment 1 = strong hook + first story. Segments 2-4 = detailed news points. Segment 5 = impact + CTA.\n\n"
        f"News details:\n{briefs}\n\n"
        "Return STRICT JSON:\n"
        "{\n"
        '  "segments": [\n'
        '    {"label_urdu": "بڑی خبر", "text_urdu": "...", "clip_query": "..."},\n'
        '    {"label_urdu": "معیشت", "text_urdu": "...", "clip_query": "..."},\n'
        '    {"label_urdu": "حکومتی فیصلہ", "text_urdu": "...", "clip_query": "..."},\n'
        '    {"label_urdu": "عوامی اثر", "text_urdu": "...", "clip_query": "..."},\n'
        '    {"label_urdu": "آگے کیا ہوگا", "text_urdu": "...", "clip_query": "..."}\n'
        "  ],\n"
        '  "caption": "اردو کیپشن + 5 ہیش ٹیگز"\n'
        "}"
    )

    parsed = _llm_generate_json(prompt)
    segments: list[dict] = []
    if parsed and isinstance(parsed.get("segments"), list):
        for seg in parsed["segments"][:5]:
            if not isinstance(seg, dict):
                continue
            txt = strip_sources(str(seg.get("text_urdu") or "").strip())
            lbl = strip_sources(str(seg.get("label_urdu") or "تازہ اپڈیٹ").strip())
            qry = str(seg.get("clip_query") or "pakistan city traffic").strip()
            if _has_urdu_script(txt):
                segments.append({"label_urdu": lbl, "text_urdu": txt, "clip_query": qry})

    fallback_segments = [
        {
            "label_urdu": "یہ خبر آخر تک سنیں",
            "text_urdu": "پاکستان کی اہم خبروں کی مکمل تفصیل جو ہر شہری کے لیے جاننا ضروری ہے۔ پہلی بڑی پیش رفت ملکی معیشت اور روزمرہ اخراجات سے جڑی ہے۔",
            "clip_query": "city highway traffic aerial",
        },
        {
            "label_urdu": "معاشی صورتحال",
            "text_urdu": "مارکیٹ اور تجارتی حلقوں کے مطابق قیمتوں، ڈالر اور درآمدات کے حوالے سے نئی صورتحال سامنے آئی ہے جس کا اثر کاروبار پر پڑ رہا ہے۔",
            "clip_query": "stock market trading screen",
        },
        {
            "label_urdu": "انتظامی اقدامات",
            "text_urdu": "متعلقہ اداروں کی جانب سے توانائی، ٹرانسپورٹ اور عوامی سہولیات کو بہتر بنانے کے لیے نئے اقدامات اور بریفنگز جاری ہیں۔",
            "clip_query": "government building architecture",
        },
        {
            "label_urdu": "علاقائی و سماجی اثر",
            "text_urdu": "مختلف شہروں میں شہریوں اور ماہرین کا کہنا ہے کہ پالیسیوں پر بروقت عملدرآمد سے ہی مہنگائی میں کمی ممکن ہو سکتی ہے۔",
            "clip_query": "business office meeting discussion",
        },
        {
            "label_urdu": "اپنی رائے دیں",
            "text_urdu": "آنے والے دنوں میں مزید اپڈیٹس کے لیے اس پیج کو فالو کریں، ویڈیو شیئر کریں اور کمنٹ میں اپنی رائے ضرور لکھیں۔",
            "clip_query": "city skyline sunset",
        },
    ]

    while len(segments) < 5:
        segments.append(fallback_segments[len(segments)])

    caption = strip_sources(
        str(
            (parsed or {}).get("caption")
            or "پاکستان کی تازہ ترین اور اہم خبروں کی مکمل تفصیل۔ #PakistanNews #UrduNews #BreakingNews #Reels #Pakistan"
        )
    )

    return {"segments": segments[:5], "caption": caption}


def _probe_duration(media_path: Path) -> float:
    try:
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(media_path),
            ],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        val = float(out)
        return val if val > 0 else 0.0
    except Exception:
        return 0.0


def fetch_clip_for_query(query: str, out_path: Path, idx: int) -> Path:
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    pixabay_key = os.getenv("PIXABAY_API_KEY", "").strip()

    if pexels_key:
        try:
            r = requests.get(
                "https://api.pexels.com/videos/search",
                headers={"Authorization": pexels_key},
                params={"query": query, "per_page": 5, "orientation": "portrait"},
                timeout=20,
            )
            if r.ok:
                for vid in r.json().get("videos", []):
                    files = sorted(
                        [vf for vf in vid.get("video_files", []) if vf.get("link")],
                        key=lambda x: (x.get("height") or 0),
                        reverse=True,
                    )
                    if not files:
                        continue
                    dl = requests.get(files[0]["link"], timeout=60)
                    if dl.ok and len(dl.content) > 200_000:
                        out_path.write_bytes(dl.content)
                        if _probe_duration(out_path) >= 3.0:
                            return out_path
        except Exception:
            pass

    if pixabay_key:
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                params={"key": pixabay_key, "q": query, "per_page": 4},
                timeout=20,
            )
            if r.ok:
                for hit in r.json().get("hits", []):
                    videos = hit.get("videos", {})
                    url = (videos.get("large") or videos.get("medium") or {}).get("url")
                    if not url:
                        continue
                    dl = requests.get(url, timeout=60)
                    if dl.ok and len(dl.content) > 200_000:
                        out_path.write_bytes(dl.content)
                        if _probe_duration(out_path) >= 3.0:
                            return out_path
        except Exception:
            pass

    themes = [
        ("#0a192f", "#1d4ed8", "01"),
        ("#0f291e", "#16a34a", "02"),
        ("#2a1116", "#dc2626", "03"),
        ("#1b1636", "#7c3aed", "04"),
        ("#241b0b", "#f59e0b", "05"),
    ]
    c1, c2, tag = themes[idx % len(themes)]
    img_path = out_path.parent / f"card_{idx}.png"
    img = Image.new("RGB", (1080, 1920), c1)
    draw = ImageDraw.Draw(img)
    draw.ellipse([140, 560, 940, 1360], outline=c2, width=18)
    draw.rectangle([90, 920, 990, 1010], fill="#f59e0b")
    font = ImageFont.load_default()
    draw.text((490, 955), f"UPDATE {tag}", fill="#0b1120", font=font)
    img.save(img_path)

    subprocess.run(
        [
            "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
            "-t", "25",
            "-vf", "scale=1080:1920,zoompan=z='min(zoom+0.001,1.15)':d=1:s=1080x1920:fps=30,format=yuv420p",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            str(out_path),
        ],
        check=True,
    )
    return out_path


async def _synth_urdu_tts(text: str, out_mp3: Path, voice: str = "ur-PK-AsadNeural") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice, rate="+0%")
    await communicate.save(str(out_mp3))


def generate_urdu_voiceover(text: str, out_mp3: Path) -> bool:
    for voice in ("ur-PK-AsadNeural", "ur-PK-UzmaNeural"):
        try:
            asyncio.run(_synth_urdu_tts(text, out_mp3, voice=voice))
            if out_mp3.exists() and out_mp3.stat().st_size > 4_000:
                return True
        except Exception as exc:
            print(f"edge-tts warning ({voice}): {exc}")
    return False


def render_segment_banner_png(label_urdu: str, out_png: Path) -> None:
    img = Image.new("RGBA", (1024, 150), (10, 15, 28, 225))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 1024, 12], fill="#f59e0b")
    font = _load_urdu_font(44)
    _draw_urdu_centered(draw, label_urdu, 1024, 150, font, "#fde047")
    img.save(out_png)


def _prepare_segment_audio(
    voice_mp3: Path,
    has_voice: bool,
    seg_dur: float,
    work_dir: Path,
    idx: int,
) -> Path:
    out_audio = work_dir / f"seg_audio_{idx}.m4a"
    if has_voice and voice_mp3.exists() and _probe_duration(voice_mp3) > 0.5:
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(voice_mp3),
                    "-af", f"aformat=sample_rates=48000:channel_layouts=stereo,apad=pad_dur={seg_dur:.2f},atrim=0:{seg_dur:.2f}",
                    "-c:a", "aac", "-b:a", "192k",
                    str(out_audio),
                ],
                check=True,
            )
            return out_audio
        except subprocess.CalledProcessError as exc:
            print(f"WARNING: voice normalize failed on seg {idx}: {exc}")

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-t", f"{seg_dur:.2f}",
            "-c:a", "aac", "-b:a", "192k",
            str(out_audio),
        ],
        check=True,
    )
    return out_audio


def build_synced_vertical_reel(segments: list[dict], out_path: Path, logo_path: Path | None) -> None:
    work_dir = out_path.parent
    clean_logo: Path | None = None
    if logo_path is not None:
        clean_logo = prepare_clean_logo(logo_path, work_dir / "clean_logo.png")

    rendered_segments: list[Path] = []

    for idx, seg in enumerate(segments[:5]):
        voice_mp3 = work_dir / f"voice_{idx}.mp3"
        has_voice = generate_urdu_voiceover(seg["text_urdu"], voice_mp3)
        seg_dur = _probe_duration(voice_mp3) if has_voice else 20.0
        seg_dur = max(12.0, min(32.0, seg_dur))

        raw_clip = work_dir / f"raw_{idx}.mp4"
        fetch_clip_for_query(seg["clip_query"], raw_clip, idx)
        if _probe_duration(raw_clip) <= 0.5:
            raw_clip.unlink(missing_ok=True)
            fetch_clip_for_query("fallback", raw_clip, idx)

        banner_png = work_dir / f"banner_{idx}.png"
        render_segment_banner_png(seg["label_urdu"], banner_png)

        seg_audio = _prepare_segment_audio(voice_mp3, has_voice, seg_dur, work_dir, idx)

        inputs = [
            "-stream_loop", "-1", "-i", str(raw_clip),
            "-i", str(banner_png),
        ]
        if clean_logo is not None:
            inputs.extend(["-i", str(clean_logo)])
            fc = (
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30,format=rgba[v0];"
                "[2:v]scale=150:-1,format=rgba,colorchannelmixer=aa=0.95[logo];"
                "[v0][logo]overlay=28:28:format=auto[v1];"
                "[v1][1:v]overlay=28:1670:format=auto,format=yuv420p[vout]"
            )
            audio_input_idx = 3
        else:
            fc = (
                "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30,format=rgba[v0];"
                "[v0][1:v]overlay=28:1670:format=auto,format=yuv420p[vout]"
            )
            audio_input_idx = 2

        inputs.extend(["-i", str(seg_audio)])
        seg_out = work_dir / f"seg_{idx}.mp4"

        cmd = [
            "ffmpeg", "-y", *inputs,
            "-t", f"{seg_dur:.2f}",
            "-filter_complex", fc,
            "-map", "[vout]",
            "-map", f"{audio_input_idx}:a:0",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k",
            "-shortest",
            str(seg_out),
        ]
        subprocess.run(cmd, check=True)
        rendered_segments.append(seg_out)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in rendered_segments) + "\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-t", f"{MAX_DURATION_SEC:.0f}",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", str(out_path),
        ],
        check=True,
    )


def _raise_with_body(resp: requests.Response, phase: str) -> None:
    if not resp.ok:
        print(f"FB Reels {phase} error ({resp.status_code}): {resp.text}", file=sys.stderr)
        resp.raise_for_status()


def upload_and_publish_reel(page_id: str, token: str, video_path: Path, description: str) -> str:
    reels_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/video_reels"

    start_resp = requests.post(
        reels_url,
        params={"upload_phase": "start", "access_token": token},
        timeout=30,
    )
    _raise_with_body(start_resp, "start")
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data.get("upload_url") or (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

    file_size = video_path.stat().st_size
    with video_path.open("rb") as fh:
        transfer_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=fh,
            timeout=300,
        )
    _raise_with_body(transfer_resp, "transfer")

    finish_resp = requests.post(
        reels_url,
        params={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": description,
            "access_token": token,
        },
        timeout=60,
    )
    _raise_with_body(finish_resp, "finish")
    return str(video_id)


def should_post_now(page_id: str, token: str, force: bool) -> tuple[bool, int, dict]:
    now_pkt = datetime.now(PKT)
    today = now_pkt.strftime("%Y-%m-%d")
    state = load_json(SCHEDULE_FILE, {})

    if state.get("date") != today:
        state = {
            "date": today,
            "target_slots_pkt": DEFAULT_REEL_HOURS_PKT[:DAILY_TARGET_REELS],
            "posted_hours": [],
            "posted_count": 0,
        }
        save_json(SCHEDULE_FILE, state)

    posted_hours = state.get("posted_hours") if isinstance(state.get("posted_hours"), list) else []
    slots = state.get("target_slots_pkt") if isinstance(state.get("target_slots_pkt"), list) else DEFAULT_REEL_HOURS_PKT

    if force:
        return True, now_pkt.hour, state

    if len(posted_hours) >= DAILY_TARGET_REELS:
        return False, now_pkt.hour, state

    if now_pkt.hour in slots and now_pkt.hour not in posted_hours:
        return True, now_pkt.hour, state

    return False, now_pkt.hour, state


def main() -> None:
    page_id = require_env("FB_PAGE_ID")
    page_token = get_fb_token()
    force_run = os.getenv("FORCE_RUN", "false").lower() == "true"

    post_now, current_hour, state = should_post_now(page_id, page_token, force_run)
    if not post_now:
        print(f"Not a scheduled slot or daily target reached ({current_hour}:00 PKT). Skipping.")
        return

    history = load_json(HISTORY_FILE, {"posted_hashes": [], "runs": []})
    posted_hashes = set(history.get("posted_hashes", []) if isinstance(history.get("posted_hashes"), list) else [])

    news_items = fetch_latest_pakistan_news(limit=10)
    package = build_segmented_reel_package(news_items)
    segments = package["segments"]

    full_script = " ".join(s["text_urdu"] for s in segments)
    digest = hashlib.sha256(full_script.encode("utf-8")).hexdigest()[:16]
    if digest in posted_hashes and not force_run:
        print("Duplicate news reel package detected. Skipping.")
        return

    logo_path = resolve_logo_path()

    with tempfile.TemporaryDirectory() as tmp:
        out_reel = Path(tmp) / "daily_pakistan_reel.mp4"
        build_synced_vertical_reel(segments, out_reel, logo_path)
        final_dur = _probe_duration(out_reel)
        print(f"Generated synced reel duration: {final_dur:.1f}s")

        video_id = upload_and_publish_reel(page_id, page_token, out_reel, package["caption"])
        print(f"Published Reel ID: {video_id}")

    posted_hashes.add(digest)
    history["posted_hashes"] = list(posted_hashes)[-200:]
    runs = history.get("runs") if isinstance(history.get("runs"), list) else []
    runs.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pkt_hour": current_hour,
            "video_id": video_id,
            "duration_sec": round(final_dur, 1),
        }
    )
    history["runs"] = runs[-100:]
    save_json(HISTORY_FILE, history)

    posted_hours = state.get("posted_hours") if isinstance(state.get("posted_hours"), list) else []
    if current_hour not in posted_hours:
        posted_hours.append(current_hour)
    state["posted_hours"] = posted_hours
    state["posted_count"] = len(posted_hours)
    save_json(SCHEDULE_FILE, state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
