import asyncio
import json
import os
import random
import subprocess

import edge_tts
import requests

FB_PAGE_ID = os.environ["FB_PAGE_ID"]
FB_PAGE_ACCESS_TOKEN = os.environ["FB_PAGE_ACCESS_TOKEN"]
PIXABAY_API_KEY = os.environ.get("PIXABAY_API_KEY", "")

GRAPH_VERSION = "v26.0"
REEL_W, REEL_H = 1080, 1920
HISTORY_FILE = "posted_asmr_reels.json"

ASMR_QUERIES = [
    ("Kinetic Sand", "kinetic sand satisfying"),
    ("Rain on Glass", "rain window relaxing"),
    ("Pottery Wheel", "clay pottery wheel"),
    ("Ocean Waves", "calm ocean waves"),
    ("Fireplace", "cozy fireplace flames"),
    ("Water Droplets", "water droplets macro"),
]

VOICE_HOOKS = [
    "Deep breath in... let your shoulders drop and enjoy this moment.",
    "Take a slow breath... listen closely and unwind.",
]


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
        json.dump(sorted(list(seen))[-300:], f, indent=2)


def pick_asmr_clip(seen: set):
    topics = ASMR_QUERIES.copy()
    random.shuffle(topics)
    os.makedirs("asmr_assets", exist_ok=True)

    for label, query in topics:
        r = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": query, "per_page": 10, "safesearch": "true"},
            timeout=20,
        )
        if not r.ok:
            continue
        for hit in r.json().get("hits", []):
            vid_id = str(hit.get("id"))
            if not vid_id or vid_id in seen:
                continue
            videos = hit.get("videos") or {}
            variant = videos.get("large") or videos.get("medium") or {}
            url = variant.get("url")
            if not url:
                continue
            local_mp4 = f"asmr_assets/{vid_id}.mp4"
            vr = requests.get(url, timeout=40)
            if vr.ok and len(vr.content) > 200_000:
                with open(local_mp4, "wb") as f:
                    f.write(vr.content)
                return vid_id, label, local_mp4
    return None


def has_audio_stream(mp4_path: str) -> bool:
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=index",
        "-of", "csv=p=0",
        mp4_path,
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return bool(out)


async def make_soft_hook(text: str, out_mp3: str = "asmr_hook.mp3"):
    comm = edge_tts.Communicate(text, "en-US-AriaNeural", rate="-18%", pitch="-4Hz")
    await comm.save(out_mp3)


def render_asmr_reel(src_mp4: str, hook_mp3: str, out_mp4: str = "asmr_reel.mp4", duration: int = 30):
    vf = (
        f"scale={REEL_W}:{REEL_H}:force_original_aspect_ratio=increase,"
        f"crop={REEL_W}:{REEL_H},setsar=1,fps=30"
    )
    if has_audio_stream(src_mp4):
        filter_complex = (
            f"[0:v]{vf}[vout];"
            f"[0:a]volume=0.85,afade=t=in:st=0:d=1,afade=t=out:st={duration-2}:d=2[bg];"
            f"[1:a]adelay=500|500,volume=0.45[vo];"
            f"[bg][vo]amix=inputs=2:duration=first[aout]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", src_mp4,
            "-i", hook_mp3,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-t", str(duration),
            "-movflags", "+faststart",
            out_mp4,
        ]
    else:
        filter_complex = (
            f"[0:v]{vf}[vout];"
            f"[1:a]adelay=500|500,volume=0.65,apad=whole_dur={duration}[aout]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-stream_loop", "-1", "-i", src_mp4,
            "-i", hook_mp3,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-t", str(duration),
            "-movflags", "+faststart",
            out_mp4,
        ]
    subprocess.run(cmd, check=True)


def publish_reel(mp4_path: str, caption: str):
    base_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"
    start = requests.post(
        base_url,
        data={"upload_phase": "start", "access_token": FB_PAGE_ACCESS_TOKEN},
        timeout=60,
    )
    start.raise_for_status()
    data = start.json()
    video_id = data["video_id"]
    upload_url = data.get("upload_url") or f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"

    file_size = os.path.getsize(mp4_path)
    with open(mp4_path, "rb") as f:
        up = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {FB_PAGE_ACCESS_TOKEN}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=f.read(),
            timeout=120,
        )
    up.raise_for_status()

    fin = requests.post(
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
    fin.raise_for_status()
    print("Published ASMR Reel:", fin.text)


def main():
    seen = load_history()
    picked = pick_asmr_clip(seen)
    if not picked:
        print("No new ASMR clip found.")
        return
    vid_id, label, src_mp4 = picked
    asyncio.run(make_soft_hook(random.choice(VOICE_HOOKS), "asmr_hook.mp3"))
    render_asmr_reel(src_mp4, "asmr_hook.mp3", "asmr_reel.mp4", duration=30)

    caption = (
        f"{label} ASMR — Pure Relaxation\n\n"
        "Daily ASMR Update\n"
        "#ASMR #Satisfying #Relaxation #SleepSounds #DailyASMRUpdate #Reels"
    )
    publish_reel("asmr_reel.mp4", caption)
    seen.add(vid_id)
    save_history(seen)


if __name__ == "__main__":
    main()
