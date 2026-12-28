import asyncio
import hashlib
import json
import os
import random
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import edge_tts
import requests

# --- Config & Auth (isolated for Daily ASMR Update) ---
FB_PAGE_ID = (
    os.environ.get("ASMR_FB_PAGE_ID")
    or os.environ.get("FB_PAGE_ID")
    or ""
).strip()
FB_PAGE_ACCESS_TOKEN = (
    os.environ.get("ASMR_FB_PAGE_ACCESS_TOKEN")
    or os.environ.get("FB_PAGE_ACCESS_TOKEN")
    or os.environ.get("FB_PAGE_TOKEN")
    or ""
).strip()

if not FB_PAGE_ID or not FB_PAGE_ACCESS_TOKEN:
    raise RuntimeError("Missing ASMR_FB_PAGE_ID or ASMR_FB_PAGE_ACCESS_TOKEN")

CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
R2_ENDPOINT = (
    os.environ.get("R2_ENDPOINT", "").strip()
    or (f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com" if CF_ACCOUNT_ID else "")
)
R2_ACCESS_KEY = (os.environ.get("R2_ACCESS_KEY") or CF_API_TOKEN).strip()
R2_SECRET_KEY = (os.environ.get("R2_SECRET_KEY") or CF_API_TOKEN).strip()
R2_BUCKET = os.environ.get("R2_BUCKET", "asmr-reels-queue").strip()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

DELETE_AFTER_POST = os.environ.get("DELETE_AFTER_POST", "true").lower() == "true"
AUTO_GENERATE_ASMR = os.environ.get("AUTO_GENERATE_ASMR", "true").lower() == "true"
FORCE_RUN = os.environ.get("FORCE_RUN", "false").lower() == "true"
DURATION_SEC = int(os.environ.get("ASMR_DURATION_SEC", "60"))
GRAPH_VERSION = os.environ.get("FB_GRAPH_VERSION", "v22.0").strip()

HISTORY_FILE = Path("asmr_posted_history.json")
SCHEDULE_FILE = Path("asmr_schedule_state.json")
WORK_DIR = Path("_asmr_work")
LOGO_CANDIDATES = [
    Path("assets/asmr_logo.png"),
    Path("asmr_logo.png"),
]

PKT_TZ = ZoneInfo("Asia/Karachi")
DEFAULT_PKT_SLOTS = [9, 15, 21]  # 3x daily

ASMR_MODES = [
    ("rain_drift", "anoisesrc=color=pink:amplitude=0.14", "0b1320", "162838"),
    ("brown_void", "anoisesrc=color=brown:amplitude=0.18", "0d0c12", "1d1928"),
    (
        "soft_taps",
        "aevalsrc='0.04*sin(2*PI*220*t)*exp(-4*mod(t,1.3))+0.025*sin(2*PI*440*t)*exp(-6*mod(t,0.9))':s=44100",
        "0f1a18",
        "1d332d",
    ),
]


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(default))


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_logo() -> Path | None:
    for p in LOGO_CANDIDATES:
        if p.exists() and p.is_file() and p.stat().st_size > 0:
            return p
    return None


def probe_media(path: Path) -> tuple[bool, float, bool]:
    """Returns (ok, duration_sec, has_audio)."""
    if not path.exists() or path.stat().st_size < 50_000:
        return False, 0.0, False
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type",
        "-of",
        "json",
        str(path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        data = json.loads(res.stdout or "{}")
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        streams = data.get("streams") or []
        has_video = any(s.get("codec_type") == "video" for s in streams)
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        return (has_video and dur >= 5.0), dur, has_audio
    except Exception as e:
        print(f"ffprobe failed for {path}: {e}")
        return False, 0.0, False


def should_run_slot(schedule_state: dict) -> bool:
    if FORCE_RUN:
        return True
    now_pkt = datetime.now(PKT_TZ)
    slot_key = now_pkt.strftime("%Y-%m-%d")
    posted_slots = schedule_state.setdefault("slots_posted", {}).get(slot_key, [])
    if now_pkt.hour not in DEFAULT_PKT_SLOTS:
        return False
    if now_pkt.hour in posted_slots:
        return False
    return True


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

    video_exts = (".mp4", ".mov", ".mkv", ".webm")
    candidates = [
        obj["Key"]
        for obj in resp.get("Contents", [])
        if obj.get("Key", "").lower().endswith(video_exts)
    ]
    random.shuffle(candidates)

    for key in candidates:
        key_hash = hashlib.sha256(f"r2:{R2_BUCKET}:{key}".encode()).hexdigest()
        if key_hash in history_hashes:
            continue
        try:
            s3.download_file(R2_BUCKET, key, str(dest_path))
            ok, dur, _ = probe_media(dest_path)
            if not ok:
                print(f"R2 clip invalid/empty ({key}, dur={dur}s); skipping")
                dest_path.unlink(missing_ok=True)
                continue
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
    duration_sec: int = 60,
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
            use_tts = tts_mp3.exists() and tts_mp3.stat().st_size > 1024
        except Exception as e:
            print(f"TTS skipped: {e}")
            use_tts = False

    logo_path = resolve_logo()

    # Smooth ambient vertical visuals (no fragile geq expressions)
    video_graph = (
        f"color=c=#{c1}:s=1080x1920:r=30:d={duration_sec}[bg1];"
        f"color=c=#{c2}:s=1080x1920:r=30:d={duration_sec},format=rgba,"
        f"geq=a='128+90*sin(2*PI*T/10)'[bg2];"
        f"[bg1][bg2]overlay=0:0:shortest=1,vignette=PI/4,format=rgba[vbase]"
    )
    # Note: keep overlay simple & rock-solid across ffmpeg versions
    video_graph = (
        f"color=c=#{c1}:s=1080x1920:r=30:d={duration_sec},"
        f"fade=t=in:st=0:d=2,fade=t=out:st={max(0, duration_sec - 2)}:d=2,"
        f"vignette=PI/5,format=rgba[vbase]"
    )

    cmd = ["ffmpeg", "-y", "-filter_complex", video_graph]
    inputs_count = 0
    v_label = "[vbase]"

    if logo_path:
        cmd += ["-i", str(logo_path)]
        logo_idx = inputs_count
        inputs_count += 1
        cmd.pop(cmd.index("-filter_complex") + 1)
        complex_parts = [
            video_graph,
            f"[{logo_idx}:v]scale=180:-1,format=rgba[logo]",
            f"{v_label}[logo]overlay=32:32:shortest=1,format=yuv420p[vout]",
        ]
    else:
        cmd.pop(cmd.index("-filter_complex") + 1)
        complex_parts = [
            video_graph,
            f"{v_label}format=yuv420p[vout]",
        ]

    if use_tts:
        cmd += ["-i", str(tts_mp3)]
        tts_idx = inputs_count
        complex_parts.append(
            f"{audio_filter},atrim=0:{duration_sec},asetpts=PTS-STARTPTS[bed];"
            f"[{tts_idx}:a]volume=0.35,adelay=1500|1500,apad=whole_dur={duration_sec}[voice];"
            f"[bed][voice]amix=inputs=2:duration=first:dropout_transition=3,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )
    else:
        complex_parts.append(
            f"{audio_filter},atrim=0:{duration_sec},asetpts=PTS-STARTPTS,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )

    # Insert final filter_complex right after ffmpeg -y
    filter_str = ";".join(complex_parts)
    cmd = ["ffmpeg", "-y"]
    if logo_path:
        cmd += ["-i", str(logo_path)]
    if use_tts:
        cmd += ["-i", str(tts_mp3)]
    cmd += [
        "-filter_complex",
        filter_str,
        "-map",
        "[vout]",
        "-map",
        "[aout]",
        "-t",
        str(duration_sec),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "23",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]

    subprocess.run(cmd, check=True)
    ok, dur, has_audio = probe_media(output_path)
    if not ok or not has_audio:
        raise RuntimeError(f"Generated ASMR clip failed probe: ok={ok}, dur={dur}, audio={has_audio}")
    print(f"Generated verified ASMR clip: mode={mode_name}, dur={dur:.1f}s, logo={logo_path}")
    return mode_name, combo_hash


def generate_caption(mode_name: str) -> str:
    prompt = (
        f"Write a short, calming Facebook Reel caption (max 2 sentences + 4 hashtags) "
        f"for a vertical HD ASMR video ({mode_name}) by Daily ASMR Update. No quotes."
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

    return f"Daily ASMR Update — {mode_name.replace('_', ' ')} for sleep & focus. #ASMR #SleepSounds #Relaxation #Reels"


def upload_to_facebook_reel(video_path: Path, description: str) -> str:
    base_url = f"https://graph.facebook.com/{GRAPH_VERSION}/{FB_PAGE_ID}/video_reels"

    init_res = requests.post(
        base_url,
        params={"upload_phase": "start", "access_token": FB_PAGE_ACCESS_TOKEN},
        timeout=30,
    )
    init_res.raise_for_status()
    init_data = init_res.json()
    video_id = init_data["video_id"]
    upload_url = init_data.get("upload_url") or (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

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
    schedule_state = load_json(
        SCHEDULE_FILE,
        {"total_posts": 0, "slots_per_day": 3, "slots_posted": {}},
    )

    if not should_run_slot(schedule_state):
        print("Outside PKT ASMR slot or already posted for this slot; skipping.")
        return

    clip_path = WORK_DIR / "asmr_reel.mp4"
    r2_key, combo_hash = pick_r2_clip(history_hashes, clip_path)

    if r2_key:
        mode_name = Path(r2_key).stem
        print(f"Using queued R2 clip: {r2_key}")
    elif AUTO_GENERATE_ASMR:
        print("R2 queue empty or no unused clip; generating fresh ASMR clip...")
        mode_name, combo_hash = generate_asmr_clip(
            output_path=clip_path,
            duration_sec=DURATION_SEC,
            history_hashes=history_hashes,
            tts_intro="Take a slow breath and relax.",
        )
    else:
        print("No new ASMR clip found.")
        return

    ok, dur, has_audio = probe_media(clip_path)
    if not ok or not has_audio:
        raise RuntimeError(f"Refusing to upload invalid reel: ok={ok}, dur={dur}, audio={has_audio}")

    caption = generate_caption(mode_name)
    video_id = upload_to_facebook_reel(clip_path, caption)
    print(f"Published Facebook Reel ID: {video_id}")

    if r2_key:
        delete_r2_object(r2_key)

    now_iso = datetime.now(timezone.utc).isoformat()
    now_pkt = datetime.now(PKT_TZ)
    slot_day = now_pkt.strftime("%Y-%m-%d")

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

    slots_posted = schedule_state.setdefault("slots_posted", {})
    day_slots = slots_posted.setdefault(slot_day, [])
    if now_pkt.hour not in day_slots:
        day_slots.append(now_pkt.hour)
    schedule_state["total_posts"] = int(schedule_state.get("total_posts", 0)) + 1
    schedule_state["last_posted_at"] = now_iso
    schedule_state["last_mode"] = mode_name
    save_json(SCHEDULE_FILE, schedule_state)

    time.sleep(1)


if __name__ == "__main__":
    main()
