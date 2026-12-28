#!/usr/bin/env python3
"""
Daily Oddly Satisfying ASMR Video Pipeline for Facebook Page
"""
import os
import random
import json
import subprocess
import datetime
from pathlib import Path

import requests

WORK = Path("/tmp/asmr_work")
WORK.mkdir(exist_ok=True)
STATE_FILE = Path("asmr_state.json")

PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
FREESOUND_API_KEY = os.environ["FREESOUND_API_KEY"]
FB_PAGE_ID = os.environ["FB_PAGE_ID"]
FB_PAGE_ACCESS_TOKEN = os.environ["FB_PAGE_ACCESS_TOKEN"]
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

# Oddly satisfying queries for Pixabay videos
VIDEO_QUERIES = [
    "sand loop", "paint mixing", "kinetic sand", "pottery wheel", "soap cutting",
    "domino falling", "hydraulic press", "3d animation loop", "slime texture",
    "factory machine", "water drop slow motion", "calligraphy writing", "laser cutting",
    "ice melting timelapse", "lathe wood turning", "ink in water", "glass blowing",
    "satisfying loop", "abstract 3d motion", "color mix", "honey pouring",
    "foam texture", "chocolate pouring", "marble run", "pendulum wave",
]

# Oddly satisfying audio queries for Freesound
AUDIO_QUERIES = [
    "crunching", "popping bubbles", "wood carving", "sand scraping", "squish",
    "typing mechanical keyboard", "page turning", "marbles rolling", "ice cracking",
    "soap slicing", "tapping wood", "paper tearing", "clay molding", "whispering soft",
    "brushing sound", "fluid motion sound", "zipper", "bubble wrap", "clicking sound",
    "foam squish", "satisfying click", "asmr tapping",
]


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"used_videos": [], "used_audio": [], "last_run": None, "run_count": 0}


def save_state(state):
    state["used_videos"] = state["used_videos"][-300:]
    state["used_audio"] = state["used_audio"][-300:]
    STATE_FILE.write_text(json.dumps(state, indent=2))


def fetch_pixabay_video(used_ids):
    for q in random.sample(VIDEO_QUERIES, min(8, len(VIDEO_QUERIES))):
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                params={
                    "key": PIXABAY_API_KEY,
                    "q": q,
                    "per_page": 30,
                    "video_type": "film",
                    "orientation": "horizontal",
                },
                timeout=30,
            )
            r.raise_for_status()
            hits = r.json().get("hits", [])
            candidates = [v for v in hits if v["id"] not in used_ids] or hits
            if not candidates:
                continue
            v = random.choice(candidates)
            vid = v["videos"]
            chosen = (
                vid.get("large") or vid.get("medium") or vid.get("small")
                or vid.get("tiny")
            )
            if not chosen or not chosen.get("url"):
                continue
            out = WORK / f"video_{v['id']}.mp4"
            with requests.get(chosen["url"], stream=True, timeout=180) as resp:
                resp.raise_for_status()
                with open(out, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        f.write(chunk)
            print(f"[video] Pixabay id={v['id']} query='{q}' -> {out.name}")
            return v["id"], out, q
        except Exception as e:
            print(f"[video] query '{q}' failed: {e}")
    raise RuntimeError("Could not fetch any video from Pixabay")


def fetch_freesound_audio(used_ids):
    for q in random.sample(AUDIO_QUERIES, min(8, len(AUDIO_QUERIES))):
        try:
            r = requests.get(
                "https://freesound.org/apiv2/search/text/",
                params={
                    "query": q,
                    "filter": "duration:[5 TO 300]",
                    "fields": "id,name,previews,license,username",
                    "page_size": 20,
                    "token": FREESOUND_API_KEY,
                },
                timeout=30,
            )
            r.raise_for_status()
            results = r.json().get("results", [])
            candidates = [x for x in results if x["id"] not in used_ids] or results
            if not candidates:
                continue
            pick = random.choice(candidates)
            preview = pick["previews"].get("preview-hq-mp3") or pick["previews"].get("preview-lq-mp3")
            if not preview:
                continue
            out = WORK / f"audio_{pick['id']}.mp3"
            with requests.get(preview, stream=True, timeout=180) as resp:
                resp.raise_for_status()
                with open(out, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        f.write(chunk)
            print(f"[audio] Freesound id={pick['id']} '{pick.get('name')}' query='{q}'")
            return pick["id"], out, q, pick.get("name", ""), pick.get("license", ""), pick.get("username", "")
        except Exception as e:
            print(f"[audio] query '{q}' failed: {e}")
    raise RuntimeError("Could not fetch any audio from Freesound")


def build_video(video_path, audio_path, out_path, duration):
    fade_out = max(0, duration - 2)
    vf = (
        "scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-ih)/2:(oh-ih)/2,"
        f"fade=t=in:st=0:d=2,fade=t=out:st={fade_out}:d=2"
    )
    af = f"afade=t=in:st=0:d=2,afade=t=out:st={fade_out}:d=2"
    cmd = [
        "ffmpeg", "-y",
        "-stream_loop", "-1", "-i", str(video_path),
        "-stream_loop", "-1", "-i", str(audio_path),
        "-t", str(duration),
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", vf, "-af", af,
        "-c:v", "libx264", "-preset", "medium", "-crf", "24",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-movflags", "+faststart",
        str(out_path),
    ]
    print("[ffmpeg] assembling video...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(res.stderr[-2000:])
        raise RuntimeError("FFmpeg failed")
    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[ffmpeg] done: {out_path.name} ({size_mb:.1f} MB, {duration}s)")


def upload_to_facebook(video_path, title, description):
    if DRY_RUN:
        print("[upload] DRY_RUN=1 -> skipping Facebook upload")
        return {"id": "dry-run"}
    url = f"https://graph.facebook.com/v19.0/{FB_PAGE_ID}/videos"
    with open(video_path, "rb") as f:
        files = {"source": (video_path.name, f, "video/mp4")}
        data = {
            "title": title,
            "description": description,
            "access_token": FB_PAGE_ACCESS_TOKEN,
        }
        r = requests.post(url, files=files, data=data, timeout=600)
    if not r.ok:
        print("FB error:", r.status_code, r.text[:1000])
    r.raise_for_status()
    return r.json()


def main():
    state = load_state()
    used_videos = set(state["used_videos"])
    used_audio = set(state["used_audio"])

    vid_id, video_path, v_query = fetch_pixabay_video(used_videos)
    aud_id, audio_path, a_query, aud_name, aud_license, aud_user = fetch_freesound_audio(used_audio)

    duration = random.randint(90, 180)
    today = datetime.date.today()
    out_path = WORK / f"asmr_{today.isoformat()}.mp4"

    build_video(video_path, audio_path, out_path, duration)

    title = f"Oddly Satisfying ASMR - {today.strftime('%d %b %Y')}"
    description = (
        f"Oddly Satisfying visuals + ASMR sounds for ultimate relaxation ✨\n"
        f"Visual: {v_query} | Sound: {a_query}\n"
        f"Duration: {duration // 60}m {duration % 60}s\n\n"
        f"Watch & unwind.\n\n"
        f"#OddlySatisfying #ASMR #Satisfying #Relaxing #TriggerSounds #SatisfyingVideo #DailyASMR #Calm\n\n"
        f"Audio: '{aud_name}' by {aud_user} ({aud_license}) via Freesound.org"
    )

    result = upload_to_facebook(out_path, title, description)
    print("[upload] Facebook response:", result)

    state["used_videos"].append(vid_id)
    state["used_audio"].append(aud_id)
    state["last_run"] = datetime.datetime.utcnow().isoformat()
    state["run_count"] = state.get("run_count", 0) + 1
    save_state(state)
    print("[done] pipeline finished successfully.")


if __name__ == "__main__":
    main()
