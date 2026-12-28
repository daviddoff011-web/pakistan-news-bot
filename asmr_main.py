#!/usr/bin/env python3
"""
Daily Oddly Satisfying ASMR Video Pipeline for Facebook Page
--------------------------------------------------------------
Fetches matched pairs of visuals and audio so the sound effect EXACTLY matches
the visual clip. Ensures 100% unique visuals/audio every single day without repeats.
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

# Matched categories: Visual query + matching Audio query
MATCHED_CATEGORIES = [
    {
        "name": "Rain on Window",
        "video_queries": ["rain window", "rain glass", "rain outside window"],
        "audio_queries": ["rain on window", "rain hitting glass", "soft rain window"]
    },
    {
        "name": "Cozy Fireplace",
        "video_queries": ["fireplace", "fire crackling", "burning logs"],
        "audio_queries": ["fireplace crackling", "wood burning fire", "campfire crackle"]
    },
    {
        "name": "Ocean Waves",
        "video_queries": ["ocean waves", "sea shore waves", "beach waves"],
        "audio_queries": ["ocean waves crashing", "sea waves ambience", "beach shore sound"]
    },
    {
        "name": "Soap Cutting",
        "video_queries": ["soap cutting", "soap carving", "slicing soap"],
        "audio_queries": ["soap slicing sound", "cutting soap asmr", "soap crunch"]
    },
    {
        "name": "Kinetic Sand",
        "video_queries": ["kinetic sand", "sand cutting", "sand squeezing"],
        "audio_queries": ["sand crunching", "cutting sand asmr", "sand sound"]
    },
    {
        "name": "Mechanical Keyboard",
        "video_queries": ["typing keyboard", "mechanical keyboard", "computer typing"],
        "audio_queries": ["mechanical keyboard typing", "typing ASMR", "key clicks"]
    },
    {
        "name": "Forest Stream",
        "video_queries": ["stream water", "creek forest", "waterfall mist"],
        "audio_queries": ["stream water flowing", "creek sound", "waterfall ambience"]
    },
    {
        "name": "Wood Carving",
        "video_queries": ["wood carving", "lathe wood turning", "wood whittling"],
        "audio_queries": ["wood carving sound", "wood shaving asmr", "lathe turning sound"]
    },
    {
        "name": "Bubble Wrap",
        "video_queries": ["popping bubbles", "bubble wrap", "bubbles popping"],
        "audio_queries": ["bubble wrap popping", "popping sound asmr", "bubble pop"]
    },
    {
        "name": "Book Pages",
        "video_queries": ["reading book", "turning book pages", "writing paper"],
        "audio_queries": ["page turning book", "paper rustling asmr", "writing on paper sound"]
    },
    {
        "name": "Slime Squish",
        "video_queries": ["slime texture", "stretching slime", "poking slime"],
        "audio_queries": ["slime squishing", "slime poking sound", "squishy slime asmr"]
    },
    {
        "name": "Paint Mixing",
        "video_queries": ["paint mixing", "color mix palette", "fluid art mixing"],
        "audio_queries": ["paint squishing sound", "fluid mixing sound", "paint palette scraping"]
    },
    {
        "name": "Ice Cracking",
        "video_queries": ["ice melting", "ice cube water", "ice crack"],
        "audio_queries": ["ice cracking sound", "ice clinking glass", "ice melting sound"]
    },
    {
        "name": "Dominoes Chain",
        "video_queries": ["domino falling", "domino effect", "domino chain"],
        "audio_queries": ["dominoes falling sound", "domino chain reaction", "domino clicking"]
    },
    {
        "name": "Pottery Wheel",
        "video_queries": ["pottery wheel", "clay sculpting", "pottery molding"],
        "audio_queries": ["pottery wheel sound", "clay molding sound", "wet clay sound"]
    }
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
    state["used_videos"] = state["used_videos"][-500:]
    state["used_audio"] = state["used_audio"][-500:]
    state["used_categories"] = state["used_categories"][-50:]
    STATE_FILE.write_text(json.dumps(state, indent=2))


def fetch_pixabay_video_for_query(q, used_ids):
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
    candidates = [v for v in hits if v["id"] not in used_ids]
    if not candidates:
        return None
    v = random.choice(candidates)
    vid = v["videos"]
    chosen = (
        vid.get("large") or vid.get("medium") or vid.get("small") or vid.get("tiny")
    )
    if not chosen or not chosen.get("url"):
        return None
    out = WORK / f"video_{v['id']}.mp4"
    with requests.get(chosen["url"], stream=True, timeout=180) as resp:
        resp.raise_for_status()
        with open(out, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
    return v["id"], out


def fetch_freesound_audio_for_query(q, used_ids):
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
    candidates = [x for x in results if x["id"] not in used_ids]
    if not candidates:
        return None
    pick = random.choice(candidates)
    preview = pick["previews"].get("preview-hq-mp3") or pick["previews"].get("preview-lq-mp3")
    if not preview:
        return None
    out = WORK / f"audio_{pick['id']}.mp3"
    with requests.get(preview, stream=True, timeout=180) as resp:
        resp.raise_for_status()
        with open(out, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
    return (
        pick["id"], out, pick.get("name", ""),
        pick.get("license", ""), pick.get("username", "")
    )


def fetch_matched_assets(used_videos, used_audio, used_categories=None):
    used_categories = used_categories or set()
    fresh = [c for c in MATCHED_CATEGORIES if c["name"] not in used_categories]
    categories = fresh or list(MATCHED_CATEGORIES)
    random.shuffle(categories)

    for cat in categories:
        cat_name = cat["name"]
        v_queries = list(cat["video_queries"])
        a_queries = list(cat["audio_queries"])
        random.shuffle(v_queries)
        random.shuffle(a_queries)

        for v_q in v_queries:
            try:
                vid_res = fetch_pixabay_video_for_query(v_q, used_videos)
                if not vid_res:
                    continue
                vid_id, video_path = vid_res
                print(f"[video] Matched Category '{cat_name}': Pixabay id={vid_id} query='{v_q}'")

                for a_q in a_queries:
                    try:
                        aud_res = fetch_freesound_audio_for_query(a_q, used_audio)
                        if not aud_res:
                            continue
                        aud_id, audio_path, aud_name, aud_license, aud_user = aud_res
                        print(f"[audio] Matched Category '{cat_name}': Freesound id={aud_id} query='{a_q}'")
                        return (
                            vid_id, video_path, v_q,
                            aud_id, audio_path, a_q,
                            aud_name, aud_license, aud_user, cat_name
                        )
                    except Exception as e:
                        print(f"[audio] error on '{a_q}': {e}")
            except Exception as e:
                print(f"[video] error on '{v_q}': {e}")

    raise RuntimeError("Could not find any matching video + audio pair")


def build_video(video_path, audio_path, out_path, duration):
    fade_out = max(0, duration - 2)
    vf = (
        "scale=1280:720:force_original_aspect_ratio=decrease,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2,"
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
    print("[ffmpeg] assembling matched video...")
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
    used_categories = set(state.get("used_categories", []))

    (
        vid_id, video_path, v_query,
        aud_id, audio_path, a_query,
        aud_name, aud_license, aud_user, cat_name
    ) = fetch_matched_assets(used_videos, used_audio, used_categories)

    duration = random.randint(90, 180)
    today = datetime.date.today()
    out_path = WORK / f"asmr_{today.isoformat()}.mp4"

    build_video(video_path, audio_path, out_path, duration)

    title = f"Oddly Satisfying {cat_name} - {today.strftime('%d %b %Y')}"
    description = (
        f"Oddly Satisfying {cat_name} visual with real matching ASMR sound ✨\n"
        f"Category: {cat_name}\n"
        f"Visual: {v_query} | Sound: {a_query}\n"
        f"Duration: {duration // 60}m {duration % 60}s\n\n"
        f"Close your eyes or watch & unwind.\n\n"
        f"#OddlySatisfying #{cat_name.replace(' ', '')} #ASMR #Satisfying #Relaxing #TriggerSounds #SatisfyingVideo #DailyASMR #Calm\n\n"
        f"Audio: '{aud_name}' by {aud_user} ({aud_license}) via Freesound.org"
    )

    result = upload_to_facebook(out_path, title, description)
    print("[upload] Facebook response:", result)

    state["used_videos"].append(vid_id)
    state["used_audio"].append(aud_id)
    state["used_categories"].append(cat_name)
    if len(set(state["used_categories"])) >= len(MATCHED_CATEGORIES):
        state["used_categories"] = [cat_name]
    state["last_run"] = datetime.datetime.utcnow().isoformat()
    state["run_count"] = state.get("run_count", 0) + 1
    save_state(state)
    print("[done] pipeline finished successfully.")


if __name__ == "__main__":
    main()
