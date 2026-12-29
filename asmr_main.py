#!/usr/bin/env python3
"""
Daily Oddly Satisfying Video Pipeline for Facebook Page
-------------------------------------------------------------
- 3 unique HD clips concatenated into 90-120 second video
- Beautiful, calming & soothing background/ambient sounds
- Hook text at start + outro at end
- Runs 3x per day via GitHub Actions, never repeats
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

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
if not Path(FONT_PATH).exists():
    FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"

MAX_CLIPS = 8

# Visual categories + Beautiful / Soothing / Calming ambient audio queries
MATCHED_CATEGORIES = [
    {
        "name": "Rain on Window",
        "video_queries": ["rain window", "rain glass", "rain outside window"],
        "audio_queries": ["soft piano rain", "calming rain ambient", "lofi rain music", "peaceful rain melody"]
    },
    {
        "name": "Cozy Fireplace",
        "video_queries": ["fireplace", "fire crackling", "burning logs"],
        "audio_queries": ["cozy acoustic guitar", "warm ambient fireplace music", "relaxing guitar chord"]
    },
    {
        "name": "Ocean Waves",
        "video_queries": ["ocean waves", "sea shore waves", "beach waves"],
        "audio_queries": ["peaceful ocean ambient", "relaxing beach music", "meditation harp sea"]
    },
    {
        "name": "Soap Cutting",
        "video_queries": ["soap cutting", "soap carving", "slicing soap"],
        "audio_queries": ["chill ambient synth", "soft relaxing pad", "dreamy background music"]
    },
    {
        "name": "Kinetic Sand",
        "video_queries": ["kinetic sand", "sand cutting", "sand squeezing"],
        "audio_queries": ["calming meditation music", "soft chime ambient", "relaxing bells"]
    },
    {
        "name": "Mechanical Keyboard",
        "video_queries": ["typing keyboard", "mechanical keyboard", "computer typing"],
        "audio_queries": ["lofi chill beat", "study lofi ambient", "relaxing aesthetic music"]
    },
    {
        "name": "Forest Stream",
        "video_queries": ["stream water", "creek forest", "waterfall mist"],
        "audio_queries": ["peaceful forest flute", "nature meditation music", "ambient harp stream"]
    },
    {
        "name": "Wood Carving",
        "video_queries": ["wood carving", "lathe wood turning", "wood whittling"],
        "audio_queries": ["warm acoustic ambient", "gentle guitar melody", "peaceful folk background"]
    },
    {
        "name": "Bubble Wrap",
        "video_queries": ["popping bubbles", "bubble wrap", "bubbles popping"],
        "audio_queries": ["uplifting soft ambient", "dreamy synth pad", "light bell chime"]
    },
    {
        "name": "Book Pages",
        "video_queries": ["reading book", "turning book pages", "writing paper"],
        "audio_queries": ["cozy coffee shop music", "soft piano melody", "study ambient music"]
    },
    {
        "name": "Slime Squish",
        "video_queries": ["slime texture", "stretching slime", "poking slime"],
        "audio_queries": ["fun quirky ambient", "light upbeat relaxing", "dreamy electronic pad"]
    },
    {
        "name": "Paint Mixing",
        "video_queries": ["paint mixing", "color mix palette", "fluid art mixing"],
        "audio_queries": ["artistic ambient soundscape", "creative soft piano", "inspiring chill music"]
    },
    {
        "name": "Ice Cracking",
        "video_queries": ["ice melting", "ice cube water", "ice crack"],
        "audio_queries": ["crystal bell ambient", "frozen ethereal pad", "glacier ambient sound"]
    },
    {
        "name": "Dominoes Chain",
        "video_queries": ["domino falling", "domino effect", "domino chain"],
        "audio_queries": ["rhythmic ambient music", "pizzicato strings soft", "light marimba relaxing"]
    },
    {
        "name": "Pottery Wheel",
        "video_queries": ["pottery wheel", "clay sculpting", "pottery molding"],
        "audio_queries": ["meditation singing bowl", "zen garden ambient", "relaxing oriental flute"]
    }
]

FALLBACK_AUDIO_QUERIES = [
    "beautiful relaxing ambient", "soft calming piano", "peaceful meditation music", "dreamy background sound"
]


def load_state():
    if STATE_FILE.exists():
        try:
            s = json.loads(STATE_FILE.read_text())
            s.setdefault("used_categories", [])
            return s
        except Exception:
            pass
    return {"used_videos": [], "used_audio": [], "used_categories": [],
            "last_run": None, "run_count": 0}


def save_state(state):
    state["used_videos"] = state["used_videos"][-1000:]
    state["used_audio"] = state["used_audio"][-500:]
    state["used_categories"] = state["used_categories"][-50:]
    STATE_FILE.write_text(json.dumps(state, indent=2))


def search_pixabay(query):
    r = requests.get(
        "https://pixabay.com/api/videos/",
        params={
            "key": PIXABAY_API_KEY,
            "q": query,
            "per_page": 30,
            "video_type": "all",
            "orientation": "horizontal",
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json().get("hits", [])


def get_best_file(v):
    vid = v.get("videos", {})
    return vid.get("large") or vid.get("medium") or vid.get("small") or vid.get("tiny")


def download(url, out):
    with requests.get(url, stream=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(out, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
    return out


def probe_duration(path):
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(res.stdout.strip())
    except Exception:
        return 0.0


def fetch_clips_for_category(cat, used_ids, target_total):
    queries = list(cat["video_queries"])
    random.shuffle(queries)

    candidates = []
    seen = set()
    for q in queries:
        try:
            hits = search_pixabay(q)
        except Exception as e:
            print(f"[video] search '{q}' failed: {e}")
            continue
        for v in hits:
            if v["id"] in used_ids or v["id"] in seen:
                continue
            seen.add(v["id"])
            candidates.append((q, v))

    if not candidates:
        raise RuntimeError(f"No unused videos found for category '{cat['name']}'")

    random.shuffle(candidates)

    clips = []
    total = 0.0
    for q, v in candidates:
        if total >= target_total or len(clips) >= MAX_CLIPS:
            break
        chosen = get_best_file(v)
        if not chosen or not chosen.get("url"):
            continue
        out = WORK / f"video_{v['id']}.mp4"
        try:
            download(chosen["url"], out)
        except Exception as e:
            print(f"[video] download failed for {v['id']}: {e}")
            continue
        d = probe_duration(out)
        if d < 6:
            continue
        need = target_total - total
        use = min(d, need) if need > 0 else d
        clips.append({"id": v["id"], "path": out, "query": q, "dur": round(use, 2)})
        total += use
        print(f"[video] clip {len(clips)}: Pixabay id={v['id']} q='{q}' dur={use:.1f}s")

    if not clips:
        raise RuntimeError(f"Could not build clips for '{cat['name']}'")
    return clips


def fetch_audio_for_queries(queries, used_ids):
    for q in queries:
        try:
            r = requests.get(
                "https://freesound.org/apiv2/search/text/",
                params={
                    "query": q,
                    "filter": "duration:[20 TO 300]",
                    "fields": "id,name,previews,license,username,tags,duration",
                    "page_size": 20,
                    "token": FREESOUND_API_KEY,
                },
                timeout=30,
            )
            r.raise_for_status()
            results = r.json().get("results", [])
        except Exception as e:
            print(f"[audio] search '{q}' failed: {e}")
            continue

        candidates = [x for x in results if x["id"] not in used_ids] or results
        if not candidates:
            continue

        pick = random.choice(candidates)
        preview = pick["previews"].get("preview-hq-mp3") or pick["previews"].get("preview-lq-mp3")
        if not preview:
            continue

        out = WORK / f"audio_{pick['id']}.mp3"
        try:
            download(preview, out)
        except Exception as e:
            print(f"[audio] download failed: {e}")
            continue

        print(f"[audio] Freesound id={pick['id']} '{pick.get('name')}' q='{q}'")
        return {
            "id": pick["id"], "path": out, "query": q,
            "name": pick.get("name", ""), "license": pick.get("license", ""),
            "username": pick.get("username", ""),
        }
    return None


def fetch_audio_for_category(cat, used_ids):
    queries = list(cat["audio_queries"]) + FALLBACK_AUDIO_QUERIES
    audio = fetch_audio_for_queries(queries, used_ids)
    if not audio:
        audio = fetch_audio_for_queries(FALLBACK_AUDIO_QUERIES, [])
    if not audio:
        raise RuntimeError(f"Could not find any audio for category '{cat['name']}'")
    return audio


def build_video(clips, audio_path, out_path, total_duration):
    fade = 1.5
    n = len(clips)
    inputs = []
    parts = []

    for i, c in enumerate(clips):
        inputs += ["-i", str(c["path"])]
        parts.append(
            f"[{i}:v]trim=duration={c['dur']:.2f},setpts=PTS-STARTPTS,"
            f"scale=1920:1080:force_original_aspect_ratio=decrease,"
            f"pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30[v{i}]"
        )

    inputs += ["-stream_loop", "-1", "-i", str(audio_path)]

    concat_in = "".join(f"[v{i}]" for i in range(n))
    hook_end = 3.5
    outro_start = max(0.0, total_duration - 3.5)

    parts.append(
        f"{concat_in}concat=n={n}:v=1:a=0,"
        f"fade=t=in:st=0:d={fade},fade=t=out:st={total_duration - fade:.2f}:d={fade},"
        f"drawtext=fontfile={FONT_PATH}:text='WAIT FOR THE END...':fontsize=72:"
        f"fontcolor=white:borderw=4:bordercolor=black@0.85:"
        f"x=(w-text_w)/2:y=h*0.40:enable='between(t,0,{hook_end})',"
        f"drawtext=fontfile={FONT_PATH}:text='FOLLOW US FOR MORE':fontsize=72:"
        f"fontcolor=white:borderw=4:bordercolor=black@0.85:"
        f"x=(w-text_w)/2:y=h*0.45:"
        f"enable='between(t,{outro_start:.2f},{total_duration:.2f})'[outv]"
    )
    parts.append(
        f"[{n}:a]atrim=duration={total_duration:.2f},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d={fade},afade=t=out:st={total_duration - fade:.2f}:d={fade}[outa]"
    )

    filter_complex = ";".join(parts)

    cmd = ["ffmpeg", "-y"] + inputs + [
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-t", f"{total_duration:.2f}",
        "-c:v", "libx264", "-preset", "medium", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-movflags", "+faststart",
        str(out_path),
    ]

    print("[ffmpeg] assembling final video...")
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        print(res.stderr[-3000:])
        raise RuntimeError("FFmpeg failed")

    size_mb = out_path.stat().st_size / (1024 * 1024)
    print(f"[ffmpeg] done: {out_path.name} ({size_mb:.1f} MB, {total_duration:.0f}s, {n} clips)")


def upload_to_facebook(video_path, title, description):
    if DRY_RUN:
        print("[upload] DRY_RUN=1 -> skipping Facebook upload")
        return {"id": "dry-run"}

    token = FB_PAGE_ACCESS_TOKEN
    base = f"https://graph.facebook.com/v19.0/{FB_PAGE_ID}/videos"
    size = video_path.stat().st_size

    # 1) Start upload session
    r = requests.post(base, data={
        "upload_phase": "start",
        "file_size": size,
        "access_token": token,
    }, timeout=60)
    if not r.ok:
        print("FB start error:", r.status_code, r.text[:500])
    r.raise_for_status()
    j = r.json()
    session = j["upload_session_id"]
    video_id = j.get("video_id")
    start = int(j.get("start_offset", 0))
    end = int(j.get("end_offset", size))
    print(f"[upload] session={session} size={size/1024/1024:.1f}MB")

    # 2) Transfer chunks
    with open(video_path, "rb") as f:
        while start < end and start < size:
            f.seek(start)
            chunk = f.read(end - start)
            rr = requests.post(base, data={
                "upload_phase": "transfer",
                "upload_session_id": session,
                "start_offset": start,
                "access_token": token,
            }, files={
                "video_file_chunk": ("chunk", chunk, "application/octet-stream")
            }, timeout=600)
            if not rr.ok:
                print("FB chunk error:", rr.status_code, rr.text[:500])
            rr.raise_for_status()
            jj = rr.json()
            start = int(jj.get("start_offset", size))
            end = int(jj.get("end_offset", size))
            print(f"[upload] sent up to {start/1024/1024:.1f}MB")

    # 3) Finish
    rf = requests.post(base, data={
        "upload_phase": "finish",
        "upload_session_id": session,
        "title": title,
        "description": description,
        "access_token": token,
    }, timeout=600)
    if not rf.ok:
        print("FB finish error:", rf.status_code, rf.text[:700])
    rf.raise_for_status()
    return rf.json()


def main():
    state = load_state()
    used_videos = set(state["used_videos"])
    used_audio = set(state["used_audio"])
    used_categories = set(state.get("used_categories", []))

    fresh = [c for c in MATCHED_CATEGORIES if c["name"] not in used_categories]
    cat = random.choice(fresh or list(MATCHED_CATEGORIES))
    cat_name = cat["name"]

    audio = fetch_audio_for_category(cat, used_audio)

    target_total = random.randint(95, 120)
    clips = fetch_clips_for_category(cat, used_videos, target_total)
    total_duration = sum(c["dur"] for c in clips)

    now = datetime.datetime.utcnow()
    today = datetime.date.today()
    out_path = WORK / f"asmr_{today.isoformat()}_{now.strftime('%H%M')}.mp4"

    build_video(clips, audio["path"], out_path, total_duration)

    title = f"Oddly Satisfying {cat_name} - {today.strftime('%d %b %Y')}"
    description = (
        f"Oddly Satisfying {cat_name} with relaxing ambient music ✨\n"
        f"Category: {cat_name}\n"
        f"Clips: {len(clips)} | Duration: {int(total_duration // 60)}m {int(total_duration % 60)}s\n\n"
        f"Watch till the end & follow for daily satisfying videos!\n\n"
        f"#OddlySatisfying #{cat_name.replace(' ', '')} #Satisfying #Relaxing #AmbientMusic "
        f"#Calm #SatisfyingVideo #DailyUpdate\n\n"
        f"Music: '{audio['name']}' by {audio['username']} ({audio['license']}) via Freesound.org"
    )

    result = upload_to_facebook(out_path, title, description)
    print("[upload] Facebook response:", result)

    for c in clips:
        state["used_videos"].append(c["id"])
    state["used_audio"].append(audio["id"])
    state["used_categories"].append(cat_name)
    if len(set(state["used_categories"])) >= len(MATCHED_CATEGORIES):
        state["used_categories"] = [cat_name]
    state["last_run"] = now.isoformat()
    state["run_count"] = state.get("run_count", 0) + 1
    save_state(state)
    print("[done] pipeline finished successfully.")


if __name__ == "__main__":
    main()
