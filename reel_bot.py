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
TARGET_DURATION_SEC = float(os.getenv("TARGET_REEL_DURATION_SEC", "110"))
MAX_DURATION_SEC = float(os.getenv("MAX_REEL_DURATION_SEC", "130"))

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
    urdu_chars = re.findall(r"[\u0600-\u06FF]", text or "")
    return len(urdu_chars) >= 40


def _shape_urdu(text: str) -> str:
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display

        reshaped = arabic_reshaper.reshape(text)
        return get_display(reshaped)
    except Exception:
        return text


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
            if len(" ".join(parts)) >= 700:
                break
        return strip_sources(" ".join(parts)[:700])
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
                    items.append({"title": title_clean, "detail": combined[:550]})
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
                    "temperature": 0.65,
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


def build_news_reel_package(news_items: list[dict]) -> dict:
    briefs = "\n".join(
        f"- {n['title']}: {n['detail']}" for n in news_items[:6]
    )

    prompt = (
        "You are an expert Pakistani Urdu news anchor.\n"
        "Convert the following news details into a 100% PURE URDU script (اردو رسم الخط ONLY).\n"
        "STRICT RULES:\n"
        "1. Do NOT write ANY English sentences in hook_urdu, narration_urdu, or caption.\n"
        "2. Translate every fact naturally into clear Pakistani Urdu (~200-240 words, 95-120 seconds spoken).\n"
        "3. Do NOT mention any channel, website, reporter, or source name.\n"
        "4. Only clip_queries must be in English.\n\n"
        f"News details:\n{briefs}\n\n"
        "Return STRICT JSON with keys:\n"
        '- "hook_urdu": 1 short punchy Urdu hook\n'
        '- "narration_urdu": full detailed Urdu narration (pure Urdu script)\n'
        '- "clip_queries": list of 5 concise English stock-video search queries\n'
        '- "caption": short Urdu caption + 5 hashtags'
    )

    for _ in range(2):
        parsed = _llm_generate_json(prompt)
        if parsed and isinstance(parsed.get("narration_urdu"), str):
            narration = strip_sources(parsed["narration_urdu"])
            hook = strip_sources(str(parsed.get("hook_urdu") or "پاکستان کی اہم خبریں، مکمل تفصیل آخر تک سنیں!"))
            if _has_urdu_script(narration):
                queries = parsed.get("clip_queries")
                if not isinstance(queries, list) or len(queries) < 4:
                    queries = [
                        "pakistan city traffic aerial",
                        "stock market trading screen",
                        "government building architecture",
                        "cricket stadium lights crowd",
                        "business office meeting room",
                    ]
                return {
                    "hook_urdu": hook if _has_urdu_script(hook) else "پاکستان کی یہ بڑی خبر ضرور سنیں!",
                    "narration_urdu": narration,
                    "clip_queries": [str(q) for q in queries[:5]],
                    "caption": strip_sources(
                        str(
                            parsed.get("caption")
                            or "پاکستان کی تازہ ترین اور اہم ترین خبروں کی مکمل تفصیل۔ #PakistanNews #UrduNews #BreakingNews #Reels #Pakistan"
                        )
                    ),
                }

    # Pure Urdu fallback (NO English text ever goes to voiceover)
    return {
        "hook_urdu": "پاکستان کی اہم پیش رفت، آخر تک ضرور سنیں!",
        "narration_urdu": (
            "السلام علیکم، تازہ ترین خبروں کی مکمل تفصیل کے ساتھ۔ "
            "ملک میں معاشی، سیاسی اور عوامی معاملات پر متعدد اہم پیش رفت سامنے آئی ہیں۔ "
            "حکومتی اور معاشی سطح پر جاری فیصلوں کا براہِ راست اثر مہنگائی، کاروبار اور روزمرہ زندگی پر پڑ رہا ہے۔ "
            "توانائی، تجارت اور عوامی سہولیات کے حوالے سے متعلقہ ادارے نئے اقدامات پر کام کر رہے ہیں "
            "تاکہ آنے والے دنوں میں شہریوں کو بہتر ریلیف فراہم کیا جا سکے۔ "
            "دوسری جانب کھیلوں، ٹیکنالوجی اور علاقائی صورتحال میں بھی اہم تبدیلیاں دیکھی جا رہی ہیں۔ "
            "ماہرین کا کہنا ہے کہ آنے والے ہفتے ملکی سمت کے لیے نہایت اہم ثابت ہوں گے۔ "
            "مزید تازہ ترین اور مستند خبروں کے لیے اس پیج کو فالو کریں، ویڈیو کو شیئر کریں اور کمنٹ میں اپنی رائے ضرور دیں۔"
        ),
        "clip_queries": [
            "city highway traffic night",
            "financial charts economy",
            "government press briefing",
            "business conference discussion",
            "urban skyline sunset",
        ],
        "caption": "پاکستان کی تازہ ترین خبروں کی مکمل تفصیل۔ #PakistanNews #UrduNews #BreakingNews #Reels #Pakistan",
    }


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


def fetch_stock_clips_for_news(queries: list[str], out_dir: Path, target_count: int = 5) -> list[Path]:
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    pixabay_key = os.getenv("PIXABAY_API_KEY", "").strip()
    clips: list[Path] = []

    if pexels_key:
        for idx, query in enumerate(queries[:target_count]):
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": pexels_key},
                    params={"query": query, "per_page": 5, "orientation": "portrait"},
                    timeout=20,
                )
                if not r.ok:
                    continue
                for vid in r.json().get("videos", []):
                    files = sorted(
                        [vf for vf in vid.get("video_files", []) if vf.get("link")],
                        key=lambda x: (x.get("height") or 0),
                        reverse=True,
                    )
                    if not files:
                        continue
                    dst = out_dir / f"pexels_{idx}.mp4"
                    dl = requests.get(files[0]["link"], timeout=60)
                    if dl.ok and len(dl.content) > 200_000:
                        dst.write_bytes(dl.content)
                        if _probe_duration(dst) >= 3.0:
                            clips.append(dst)
                            break
            except Exception:
                continue

    if len(clips) < target_count and pixabay_key:
        for query in queries:
            if len(clips) >= target_count:
                break
            try:
                r = requests.get(
                    "https://pixabay.com/api/videos/",
                    params={"key": pixabay_key, "q": query, "per_page": 4},
                    timeout=20,
                )
                if not r.ok:
                    continue
                for hit in r.json().get("hits", []):
                    videos = hit.get("videos", {})
                    url = (videos.get("large") or videos.get("medium") or {}).get("url")
                    if not url:
                        continue
                    dst = out_dir / f"pixabay_{len(clips)}.mp4"
                    dl = requests.get(url, timeout=60)
                    if dl.ok and len(dl.content) > 200_000:
                        dst.write_bytes(dl.content)
                        if _probe_duration(dst) >= 3.0:
                            clips.append(dst)
                            break
            except Exception:
                continue

    themes = [
        ("#0a192f", "#172a45", "01"),
        ("#0f291e", "#1d4d38", "02"),
        ("#2a1116", "#591c26", "03"),
        ("#1b1636", "#352a69", "04"),
        ("#241b0b", "#4d3814", "05"),
    ]
    while len(clips) < target_count:
        i = len(clips)
        c1, c2, tag = themes[i % len(themes)]
        img_path = out_dir / f"card_{i}.png"
        img = Image.new("RGB", (1080, 1920), c1)
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, 1080, 1920], fill=c1)
        draw.ellipse([140, 560, 940, 1360], outline=c2, width=18)
        draw.rectangle([90, 920, 990, 1010], fill="#f59e0b")
        font = ImageFont.load_default()
        draw.text((490, 955), f"UPDATE {tag}", fill="#0b1120", font=font)
        img.save(img_path)

        dst = out_dir / f"motion_{i}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-loop", "1", "-i", str(img_path),
                "-t", "24",
                "-vf", "scale=1080:1920,zoompan=z='min(zoom+0.0012,1.18)':d=1:s=1080x1920:fps=30,format=yuv420p",
                "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                str(dst),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        clips.append(dst)

    return clips[:target_count]


async def _synth_urdu_tts(text: str, out_mp3: Path, voice: str = "ur-PK-AsadNeural") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice, rate="+0%")
    await communicate.save(str(out_mp3))


def generate_urdu_voiceover(text: str, out_mp3: Path) -> bool:
    for voice in ("ur-PK-AsadNeural", "ur-PK-UzmaNeural"):
        try:
            asyncio.run(_synth_urdu_tts(text, out_mp3, voice=voice))
            if out_mp3.exists() and out_mp3.stat().st_size > 10_000:
                return True
        except Exception as exc:
            print(f"edge-tts warning ({voice}): {exc}")
    return False


def pad_voice_to_min_duration(voice_mp3: Path, out_mp3: Path, min_sec: float) -> Path:
    dur = _probe_duration(voice_mp3)
    if dur >= min_sec:
        return voice_mp3
    pad_sec = max(1.0, min_sec - dur)
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(voice_mp3),
            "-af", f"apad=pad_dur={pad_sec:.2f},atrim=0:{min_sec:.2f}",
            "-c:a", "aac", "-b:a", "192k", str(out_mp3),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_mp3


def render_hook_overlay_png(hook_text: str, out_png: Path) -> None:
    img = Image.new("RGBA", (1024, 150), (10, 15, 28, 215))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, 1024, 12], fill="#f59e0b")

    font = ImageFont.load_default()
    for fp in (
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    ):
        if Path(fp).exists():
            font = ImageFont.truetype(fp, 44)
            break

    display_text = _shape_urdu(hook_text)
    bbox = draw.textbbox((0, 0), display_text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = max(20, (1024 - tw) // 2)
    y = max(24, (150 - th) // 2)
    draw.text((x, y), display_text, fill="#fde047", font=font)
    img.save(out_png)


def build_vertical_news_reel(
    clip_paths: list[Path],
    out_path: Path,
    voice_mp3: Path | None,
    hook_text: str,
) -> None:
    work_dir = out_path.parent
    voice_dur = _probe_duration(voice_mp3) if (voice_mp3 and voice_mp3.exists()) else TARGET_DURATION_SEC
    total_dur = min(MAX_DURATION_SEC, max(MIN_DURATION_SEC, voice_dur))

    audio_input = voice_mp3
    if voice_mp3 and voice_mp3.exists() and voice_dur < MIN_DURATION_SEC:
        padded = work_dir / "voice_padded.m4a"
        audio_input = pad_voice_to_min_duration(voice_mp3, padded, MIN_DURATION_SEC)

    clip_count = 5
    selected = [clip_paths[i % len(clip_paths)] for i in range(clip_count)]
    seg_dur = total_dur / clip_count

    normalized: list[Path] = []
    for idx, src in enumerate(selected):
        seg = work_dir / f"seg_{idx}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(src),
                "-t", f"{seg_dur:.2f}",
                "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30,format=yuv420p",
                "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "20",
                str(seg),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        normalized.append(seg)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in normalized) + "\n", encoding="utf-8")

    merged_video = work_dir / "merged.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
            "-c", "copy", "-movflags", "+faststart", str(merged_video),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    hook_png = work_dir / "hook_banner.png"
    render_hook_overlay_png(hook_text, hook_png)

    inputs = ["-i", str(merged_video), "-i", str(hook_png)]
    has_logo = LOGO_PATH.exists()
    if has_logo:
        inputs.extend(["-i", str(LOGO_PATH)])
    if audio_input and audio_input.exists():
        inputs.extend(["-i", str(audio_input)])

    if has_logo:
        fc = (
            "[1:v]format=rgba[hook];"
            "[2:v]scale=140:-1,format=rgba,colorchannelmixer=aa=0.92[logo];"
            "[0:v][logo]overlay=28:28:format=auto[v1];"
            "[v1][hook]overlay=28:1670:format=auto[vout]"
        )
        audio_idx = 3
    else:
        fc = (
            "[1:v]format=rgba[hook];"
            "[0:v][hook]overlay=28:1670:format=auto[vout]"
        )
        audio_idx = 2

    cmd = ["ffmpeg", "-y", *inputs, "-filter_complex", fc, "-map", "[vout]"]
    if audio_input and audio_input.exists():
        cmd.extend(["-map", f"{audio_idx}:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"])
    cmd.extend([
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out_path),
    ])
    subprocess.run(cmd, check=True)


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
    package = build_news_reel_package(news_items)

    digest = hashlib.sha256(package["narration_urdu"].encode("utf-8")).hexdigest()[:16]
    if digest in posted_hashes and not force_run:
        print("Duplicate news reel package detected. Skipping.")
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        voice_mp3 = tmp_dir / "urdu_voice.mp3"
        has_voice = generate_urdu_voiceover(package["narration_urdu"], voice_mp3)

        clips = fetch_stock_clips_for_news(package["clip_queries"], tmp_dir, target_count=5)
        out_reel = tmp_dir / "daily_pakistan_reel.mp4"
        build_vertical_news_reel(
            clips,
            out_reel,
            voice_mp3 if has_voice else None,
            package["hook_urdu"],
        )
        final_dur = _probe_duration(out_reel)
        print(f"Generated reel duration: {final_dur:.1f}s")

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
