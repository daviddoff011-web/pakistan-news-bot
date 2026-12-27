import asyncio
import hashlib
import json
import os
import random
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import boto3
import edge_tts
import requests

# --- Config & Auth (with safe fallbacks) ---
FB_PAGE_ID = os.environ.get("FB_PAGE_ID") or os.environ["ASMR_FB_PAGE_ID"]
FB_PAGE_ACCESS_TOKEN = (
    os.environ.get("FB_PAGE_ACCESS_TOKEN")
    or os.environ.get("FB_PAGE_TOKEN")
    or os.environ["ASMR_FB_PAGE_ACCESS_TOKEN"]
)

CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
R2_ENDPOINT = os.environ.get("R2_ENDPOINT") or (
    f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com" if CF_ACCOUNT_ID else ""
)
R2_ACCESS_KEY = os.environ.get("R2_ACCESS_KEY") or CF_API_TOKEN
R2_SECRET_KEY = os.environ.get("R2_SECRET_KEY") or CF_API_TOKEN
R2_BUCKET = os.environ.get("R2_BUCKET", "asmr-reels-queue")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

DELETE_AFTER_POST = os.environ.get("DELETE_AFTER_POST", "true").lower() == "true"
AUTO_GENERATE_ASMR = os.environ.get("AUTO_GENERATE_ASMR", "true").lower() == "true"
DURATION_SEC = int(os.environ.get("ASMR_DURATION_SEC", "185"))
GRAPH_VERSION = os.environ.get("FB_GRAPH_VERSION", "v27.0")

HISTORY_FILE = Path("posted_history.json")
SCHEDULE_FILE = Path("schedule_state.json")
WORK_DIR = Path("_asmr_work")

ASMR_MODES = [
    ("rain_drift", "anoisesrc=color=pink:amplitude=0.18", "180814", "081826"),
    ("brown_void", "anoisesrc=color=brown:amplitude=0.22", "101420", "050812"),
    (
        "soft_taps",
        "aevalsrc='0.06*sin(2*PI*220*t)*exp(-4*mod(t,1.3))+0.04*sin(2*PI*440*t)*exp(-6*mod(t,0.9))':s=44100",
        "141824",
        "071016",
    ),
]


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return dict(default)


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def get_r2_client():
    if not (R2_ENDPOINT and R2_ACCESS_KEY and R2_SECRET_KEY and R2_BUCKET):
        return None
    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT,
        aws_access_key_id=R2_ACCESS_KEY,
        aws_secret_access_key=R2_SECRET_KEY,
        region_name="auto",
    )


def pick_r2_clip(history_hashes: set[str], dest_path: Path) -> tuple[str | None, str | None]:
    s3 = get_r2_client()
    if s3 is None:
        return None, None
    try:
        resp = s3.list_objects_v2(Bucket=R2_BUCKET)
    except Exception as e:
        print(f"R2 list warning: {e}")
        return None, None

    contents = resp.get("Contents", [])
    video_exts = (".mp4", ".mov", ".mkv", ".webm")
    candidates = [
        obj["Key"]
        for obj in contents
        if obj.get("Key", "").lower().endswith(video_exts)
    ]
    random.shuffle(candidates)

    for key in candidates:
        key_hash = hashlib.sha256(f"r2:{R2_BUCKET}:{key}".encode()).hexdigest()
        if key_hash in history_hashes:
            continue
        try:
            s3.download_file(R2_BUCKET, key, str(dest_path))
            content_hash = file_sha256(dest_path)
            combo_hash = hashlib.sha256(f"{key_hash}:{content_hash}".encode()).hexdigest()
            if combo_hash in history_hashes:
                dest_path.unlink(missing_ok=True)
                continue
            return key, combo_hash
        except Exception as e:
            print(f"R2 download warning ({key}): {e}")
            dest_path.unlink(missing_ok=True)
    return None, None


def delete_r2_object(key: str) -> None:
    if not DELETE_AFTER_POST or not key:
        return
    s3 = get_r2_client()
    if s3 is None:
        return
    try:
        s3.delete_object(Bucket=R2_BUCKET, Key=key)
        print(f"Deleted from R2 queue: {key}")
    except Exception as e:
        print(f"R2 delete warning ({key}): {e}")


async def _synth_tts(
    text: str,
    out_mp3: Path,
    voice: str = "en-US-AriaNeural",
    rate: str = "-18%",
    pitch: str = "-10Hz",
) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
    await communicate.save(str(out_mp3))


def generate_asmr_clip(
    output_path: Path,
    duration_sec: int = 185,
    history_hashes: set[str] | None = None,
    tts_intro: str | None = "Take a slow breath and relax.",
) -> tuple[str, str]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    history_hashes = history_hashes or set()

    mode_name, audio_filter, c1, c2 = ASMR_MODES[0]
    seed = random.randint(100000, 99999999)
    combo_hash = hashlib.sha256(f"{mode_name}:{duration_sec}:{seed}".encode()).hexdigest()

    for _ in range(30):
        mode_name, audio_filter, c1, c2 = random.choice(ASMR_MODES)
        seed = random.randint(100000, 99999999)
        combo_hash = hashlib.sha256(f"{mode_name}:{duration_sec}:{seed}".encode()).hexdigest()
        if combo_hash not in history_hashes:
            break

    tmp_dir = output_path.parent / "_asmr_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tts_mp3 = tmp_dir / f"intro_{seed}.mp3"

    use_tts = False
    if tts_intro:
        try:
            asyncio.run(_synth_tts(tts_intro, tts_mp3))
            use_tts = tts_mp3.exists() and tts_mp3.stat().st_size > 0
        except Exception as e:
            print(f"TTS skipped: {e}")
            use_tts = False

    video_filter = (
        f"color=c=#{c1}:s=1080x1920:r=30:d={duration_sec},"
        f"geq=r='clip(r(X,Y)+18*sin(2*PI*T/12+X/400),0,255)':"
        f"g='clip(g(X,Y)+14*cos(2*PI*T/15+Y/500),0,255)':"
        f"b='clip(b(X,Y)+20*sin(2*PI*T/18+(X+Y)/600),0,255)',"
        f"format=yuv420p"
    )

    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", video_filter]

    if use_tts:
        cmd += ["-i", str(tts_mp3)]
        audio_complex = (
            f"{audio_filter},atrim=0:{duration_sec},asetpts=PTS-STARTPTS[bed];"
            f"[1:a]volume=0.35,adelay=1500|1500,apad=whole_dur={duration_sec}[voice];"
            f"[bed][voice]amix=inputs=2:duration=first:dropout_transition=3,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )
        cmd += ["-filter_complex", audio_complex, "-map", "0:v:0", "-map", "[aout]"]
    else:
        audio_complex = (
            f"{audio_filter},atrim=0:{duration_sec},asetpts=PTS-STARTPTS,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )
        cmd += ["-filter_complex", audio_complex, "-map", "0:v:0", "-map", "[aout]"]

    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "192k",
        "-shortest", "-movflags", "+faststart",
        str(output_path),
    ]

    subprocess.run(cmd, check=True)
    return mode_name, combo_hash


def generate_caption(mode_name: str) -> str:
    prompt = (
        f"Write a short, calming Facebook Reel caption (max 2 sentences + 4 hashtags) "
        f"for a 3-minute vertical HD ASMR video ({mode_name}). No quotes."
    )

    if GROQ_API_KEY:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "llama-3.1-8b-instant",
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.7,
                },
                timeout=30,
            )
            if r.ok:
                text = r.json()["choices"][0]["message"]["content"].strip()
                if text:
                    return text
        except Exception as e:
            print(f"Groq caption warning: {e}")

    if GEMINI_API_KEY:
        try:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.0-flash:generateContent?key={GEMINI_API_KEY}"
            )
            r = requests.post(
                url,
                json={"contents": [{"parts": [{"text": prompt}]}]},
                timeout=30,
            )
            if r.ok:
                parts = r.json()["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    return text
        except Exception as e:
            print(f"Gemini caption warning: {e}")

    return f"Deep {mode_name.replace('_', ' ')} ASMR for sleep & focus. #ASMR #SleepSounds #Relaxation #Reels"


def upload_to_facebook_reel(video_path: Path, description: str) -> str:
    base_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"

    # 1. Initialize upload session
    init_res = requests.post(
        base_url,
        params={
            "upload_phase": "start",
            "access_token": FB_PAGE_ACCESS_TOKEN,
        },
        timeout=30,
    )
    init_res.raise_for_status()
    init_data = init_res.json()
    video_id = init_data["video_id"]
    upload_url = init_data.get("upload_url") or (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

    # 2. Upload binary video
    file_size = video_path.stat().st_size
    with video_path.open("rb") as f:
        up_res = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {FB_PAGE_ACCESS_TOKEN}",
                "offset": "0",
                "file_size": str(file_size),
                "Content-Type": "application/octet-stream",
            },
            data=f,
            timeout=300,
        )
    up_res.raise_for_status()

    # 3. Finish & publish
    fin_res = requests.post(
        base_url,
        params={
            "upload_phase": "finish",
            "video_id": video_id,
            "video_state": "PUBLISHED",
            "description": description,
            "access_token": FB_PAGE_ACCESS_TOKEN,
        },
        timeout=60,
    )
    fin_res.raise_for_status()
    return str(video_id)


def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    history = load_json(HISTORY_FILE, {"hashes": [], "posts": []})
    history_hashes = set(history.get("hashes", []))

    clip_path = WORK_DIR / "asmr_reel.mp4"
    r2_key, combo_hash = pick_r2_clip(history_hashes, clip_path)

    if r2_key:
        mode_name = Path(r2_key).stem
        print(f"Using queued R2 clip: {r2_key}")
    elif AUTO_GENERATE_ASMR:
        print("R2 queue empty or all hashes used; generating fresh ASMR clip...")
        mode_name, combo_hash = generate_asmr_clip(
            output_path=clip_path,
            duration_sec=DURATION_SEC,
            history_hashes=history_hashes,
            tts_intro="Take a slow breath and relax.",
        )
    else:
        print("No new ASMR clip found.")
        return

    caption = generate_caption(mode_name)
    video_id = upload_to_facebook_reel(clip_path, caption)
    print(f"Published Facebook Reel ID: {video_id}")

    if r2_key:
        delete_r2_object(r2_key)

    now_iso = datetime.now(timezone.utc).isoformat()
    history_hashes.add(combo_hash)
    history["hashes"] = list(history_hashes)[-2000:]
    history.setdefault("posts", []).append(
        {
            "video_id": video_id,
            "mode": mode_name,
            "hash": combo_hash,
            "source": "r2" if r2_key else "generated",
            "posted_at": now_iso,
        }
    )
    history["posts"] = history["posts"][-200:]
    save_json(HISTORY_FILE, history)

    schedule_state = load_json(SCHEDULE_FILE, {"total_posts": 0, "slots_per_day": 3})
    schedule_state["total_posts"] = int(schedule_state.get("total_posts", 0)) + 1
    schedule_state["last_posted_at"] = now_iso
    schedule_state["last_mode"] = mode_name
    save_json(SCHEDULE_FILE, schedule_state)

    time.sleep(1)


if __name__ == "__main__":
    main()
