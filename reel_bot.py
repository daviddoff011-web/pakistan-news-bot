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

GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v27.0").strip()
HISTORY_FILE = Path(os.getenv("REEL_HISTORY_FILE", "posted_reels_history.json"))
SCHEDULE_FILE = Path(os.getenv("REEL_SCHEDULE_FILE", "reel_schedule_state.json"))
LOGO_PATH = Path(os.getenv("DPU_LOGO_PATH", "assets/dpu_logo.png"))

PKT = timezone(timedelta(hours=5))
DAILY_TARGET_REELS = int(os.getenv("DAILY_TARGET_REELS", "5"))
DEFAULT_REEL_HOURS_PKT = [9, 12, 15, 18, 21]

NEWS_FEEDS = [
    ("Geo News", "https://www.geo.tv/rss/1/1"),
    ("ARY News", "https://arynews.tv/feed/"),
    ("Dawn News", "https://www.dawn.com/feeds/home"),
    ("Samaa News", "https://www.samaa.tv/feeds/news/"),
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
    return re.sub(r"\s+", " ", text).strip()


def fetch_latest_pakistan_news(limit: int = 8) -> list[dict]:
    items: list[dict] = []
    for source, url in NEWS_FEEDS:
        try:
            r = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if not r.ok:
                continue
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:5]:
                title = _clean_text(item.findtext("title", ""))
                desc = _clean_text(item.findtext("description", ""))
                if title:
                    items.append({"source": source, "title": title, "summary": desc[:240]})
        except Exception:
            continue

    random.shuffle(items)
    if items:
        return items[:limit]

    return [
        {
            "source": "Daily Pakistan Update",
            "title": "Pakistan Latest Headlines and National Updates",
            "summary": "Economy, sports, technology, and breaking developments across Pakistan.",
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
                    "model": "llama-3.1-8b-instant",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.6,
                },
                timeout=30,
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
                timeout=30,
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
    primary = news_items[0]
    headlines = " | ".join(f"{n['source']}: {n['title']}" for n in news_items[:5])

    prompt = (
        "You are a viral Urdu news reel producer for Daily Pakistan Update. "
        f"Based on these news items: {headlines}\n"
        "Return STRICT JSON with keys:\n"
        '- "hook_urdu": short 1-sentence curiosity hook in Urdu (max 12 words)\n'
        '- "narration_urdu": 4-5 short Urdu sentences (~45-65 seconds spoken) covering the news with a strong ending CTA\n'
        '- "clip_queries": list of 5 concise English stock-video search queries related to the news\n'
        '- "caption": Facebook Reel caption in Urdu + 1 short line + 5 hashtags'
    )
    parsed = _llm_generate_json(prompt)

    if parsed and isinstance(parsed.get("narration_urdu"), str):
        queries = parsed.get("clip_queries")
        if not isinstance(queries, list) or len(queries) < 4:
            queries = [
                "pakistan news broadcast studio",
                "islamabad city skyline",
                "stock market economy chart",
                "cricket stadium crowd",
                "press conference microphone",
            ]
        return {
            "hook_urdu": str(parsed.get("hook_urdu") or "پاکستان کی یہ بڑی خبر آپ کو حیران کر دے گی!").strip(),
            "narration_urdu": parsed["narration_urdu"].strip(),
            "clip_queries": [str(q) for q in queries[:5]],
            "caption": str(
                parsed.get("caption")
                or f"{primary['title']} #DailyPakistanUpdate #PakistanNews #BreakingNews #UrduNews #Reels"
            ).strip(),
        }

    return {
        "hook_urdu": "پاکستان کی یہ بڑی خبر آخر تک ضرور سنیں!",
        "narration_urdu": (
            f"ڈیلی پاکستان اپڈیٹ: {primary['title']}۔ "
            "ملکی معیشت، سیاست اور عوامی معاملات پر تازہ صورتحال سامنے آ گئی ہے۔ "
            "ماہرین کے مطابق آنے والے دنوں میں اس کے اثرات واضح ہوں گے۔ "
            "مزید خبروں اور اپنی رائے کے لیے پیج کو فالو اور کمنٹ ضرور کریں۔"
        ),
        "clip_queries": [
            "pakistan news studio",
            "city traffic aerial",
            "business office meeting",
            "newspaper headlines",
            "government building",
        ],
        "caption": (
            f"{primary['title']} — مکمل تفصیل ریِل میں دیکھیں۔ "
            "#DailyPakistanUpdate #PakistanNews #BreakingNews #UrduNews #Reels"
        ),
    }


def fetch_stock_clips_for_news(queries: list[str], out_dir: Path, target_count: int = 5) -> list[Path]:
    pexels_key = os.getenv("PEXELS_API_KEY", "").strip()
    clips: list[Path] = []

    if pexels_key:
        for idx, query in enumerate(queries[:target_count]):
            try:
                r = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers={"Authorization": pexels_key},
                    params={"query": query, "per_page": 3, "orientation": "portrait"},
                    timeout=20,
                )
                if not r.ok:
                    continue
                videos = r.json().get("videos", [])
                if not videos:
                    continue
                video_files = videos[0].get("video_files", [])
                hd_files = [
                    vf for vf in video_files
                    if (vf.get("height") or 0) >= 720 and vf.get("link")
                ]
                chosen = (hd_files or video_files)[0]
                url = chosen.get("link")
                if not url:
                    continue
                dst = out_dir / f"stock_{idx}.mp4"
                dl = requests.get(url, timeout=60)
                if dl.ok and len(dl.content) > 50_000:
                    dst.write_bytes(dl.content)
                    clips.append(dst)
            except Exception:
                continue

    # Fallback: generate 5 HD dark news motion segments locally if Pexels is unavailable
    palette = ["#0b1f3a", "#14281d", "#2b1215", "#1b1e3b", "#1f2421"]
    while len(clips) < target_count:
        idx = len(clips)
        color = palette[idx % len(palette)]
        dst = out_dir / f"fallback_{idx}.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=1080x1920:r=30:d=10",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=stereo",
                "-t",
                "10",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(dst),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        clips.append(dst)

    return clips[:target_count]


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


async def _synth_urdu_tts(text: str, out_mp3: Path, voice: str = "ur-PK-AsadNeural") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(out_mp3))


def generate_urdu_voiceover(text: str, out_mp3: Path) -> bool:
    for voice in ("ur-PK-AsadNeural", "ur-PK-UzmaNeural"):
        try:
            asyncio.run(_synth_urdu_tts(text, out_mp3, voice=voice))
            if out_mp3.exists() and out_mp3.stat().st_size > 0:
                return True
        except Exception as exc:
            print(f"edge-tts warning ({voice}): {exc}")
    return False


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
        ).strip()
        val = float(out)
        return val if val > 0 else 45.0
    except Exception:
        return 45.0


def build_vertical_news_reel(
    clip_paths: list[Path],
    out_path: Path,
    voice_mp3: Path | None,
    hook_text: str,
) -> None:
    work_dir = out_path.parent
    total_dur = _probe_duration(voice_mp3) if (voice_mp3 and voice_mp3.exists()) else 45.0
    clip_count = max(4, min(5, len(clip_paths)))
    selected = clip_paths[:clip_count]
    seg_dur = max(6.0, total_dur / clip_count)

    normalized: list[Path] = []
    for idx, src in enumerate(selected):
        seg = work_dir / f"seg_{idx}.mp4"
        zoom = "zoompan=z='min(zoom+0.0008,1.15)':d=1:s=1080x1920:fps=30"
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1,fps=30,"
            f"{zoom}"
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(src),
                "-t",
                f"{seg_dur:.2f}",
                "-vf",
                vf,
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                str(seg),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        normalized.append(seg)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in normalized) + "\n",
        encoding="utf-8",
    )

    merged_video = work_dir / "merged.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(merged_video),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    # Top-left DPU logo overlay + hook banner (if logo exists)
    safe_hook = hook_text.replace("'", "").replace(":", " -")
    if LOGO_PATH.exists():
        filter_complex = (
            "[1:v]scale=140:-1,format=rgba,colorchannelmixer=aa=0.92[logo];"
            "[0:v][logo]overlay=28:28:format=auto[vlogo];"
            "[vlogo]drawbox=x=28:y=1680:w=1024:h=120:color=black@0.65:t=fill,"
            "drawtext=fontfile=/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf:"
            f"text='{safe_hook}':fontcolor=yellow:fontsize=38:x=(w-text_w)/2:y=1718[vout]"
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(merged_video),
            "-i",
            str(LOGO_PATH),
        ]
        if voice_mp3 and voice_mp3.exists():
            cmd.extend(["-i", str(voice_mp3)])
            filter_complex += ";[2:a]loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
            cmd.extend([
                "-filter_complex",
                filter_complex,
                "-map",
                "[vout]",
                "-map",
                "[aout]",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-movflags",
                "+faststart",
                str(out_path),
            ])
        else:
            cmd.extend([
                "-filter_complex",
                filter_complex,
                "-map",
                "[vout]",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(out_path),
            ])
        subprocess.run(cmd, check=True)
    else:
        if voice_mp3 and voice_mp3.exists():
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(merged_video),
                    "-i",
                    str(voice_mp3),
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "copy",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    str(out_path),
                ],
                check=True,
            )
        else:
            out_path.write_bytes(merged_video.read_bytes())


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


def main() -> None:
    page_id = require_env("FB_PAGE_ID")
    page_token = get_fb_token()
    force_run = os.getenv("FORCE_RUN", "false").lower() == "true"

    post_now, current_hour, state = should_post_now(page_id, page_token, force_run)
    if not post_now:
        print(
            f"Not a scheduled slot or daily target ({DAILY_TARGET_REELS}) reached "
            f"({current_hour}:00 PKT). Skipping."
        )
        return

    history = load_json(HISTORY_FILE, {"posted_hashes": [], "runs": []})
    posted_hashes = set(history.get("posted_hashes", []) if isinstance(history.get("posted_hashes"), list) else [])

    news_items = fetch_latest_pakistan_news(limit=8)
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

        video_id = upload_and_publish_reel(page_id, page_token, out_reel, package["caption"])
        print(f"Published Daily Pakistan Update Reel ID: {video_id}")

    posted_hashes.add(digest)
    history["posted_hashes"] = list(posted_hashes)[-200:]
    runs = history.get("runs") if isinstance(history.get("runs"), list) else []
    runs.append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pkt_hour": current_hour,
            "video_id": video_id,
            "queries": package["clip_queries"],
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
