import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
import requests

GRAPH_VERSION = "v27.0"
HISTORY_FILE = Path("posted_history.json")
SCHEDULE_FILE = Path("schedule_state.json")
PKT = timezone(timedelta(hours=5))
DEFAULT_DAYTIME_HOURS = [10, 14, 18]  # 10:00, 14:00, 18:00 PKT


def require_env(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return val


def load_json(path: Path, default: dict) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def r2_client():
    endpoint = require_env("R2_ENDPOINT")
    access_key = require_env("R2_ACCESS_KEY")
    secret_key = (
        os.getenv("R2_SECRET_KEY", "").strip()
        or os.getenv("CF_API_TOKEN", "").strip()
    )
    if not secret_key:
        raise RuntimeError("Missing R2_SECRET_KEY (or CF_API_TOKEN fallback)")
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
    )


def fetch_best_daytime_hours(page_id: str, token: str) -> list[int]:
    """Reads recent video views/timestamps and returns top 3 daytime PKT hours."""
    try:
        r = requests.get(
            f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/videos",
            params={
                "fields": "id,created_time,views",
                "limit": 30,
                "access_token": token,
            },
            timeout=30,
        )
        if not r.ok:
            return DEFAULT_DAYTIME_HOURS

        by_hour: dict[int, list[int]] = {}
        for v in r.json().get("data", []):
            ct = v.get("created_time", "")
            views = int(v.get("views", 0) or 0)
            if not ct:
                continue
            dt_utc = datetime.fromisoformat(ct.replace("Z", "+00:00"))
            hour_pkt = dt_utc.astimezone(PKT).hour
            if 8 <= hour_pkt <= 21:
                by_hour.setdefault(hour_pkt, []).append(views)

        if len(by_hour) < 3:
            return DEFAULT_DAYTIME_HOURS

        ranked = sorted(
            by_hour.items(),
            key=lambda kv: sum(kv[1]) / max(len(kv[1]), 1),
            reverse=True,
        )
        top_hours = sorted([h for h, _ in ranked[:3]])
        return top_hours if len(top_hours) == 3 else DEFAULT_DAYTIME_HOURS
    except Exception:
        return DEFAULT_DAYTIME_HOURS


def should_post_now(page_id: str, token: str, force: bool) -> tuple[bool, int, dict]:
    now_pkt = datetime.now(PKT)
    today = now_pkt.strftime("%Y-%m-%d")
    state = load_json(SCHEDULE_FILE, {})

    if state.get("date") != today:
        best_hours = fetch_best_daytime_hours(page_id, token)
        state = {
            "date": today,
            "best_hours_pkt": best_hours,
            "posted_hours": [],
        }
        save_json(SCHEDULE_FILE, state)

    if force:
        return True, now_pkt.hour, state

    posted_hours = set(state.get("posted_hours", []))
    target_hours = state.get("best_hours_pkt", DEFAULT_DAYTIME_HOURS)

    for h in target_hours:
        if h not in posted_hours and abs(now_pkt.hour - h) == 0:
            return True, h, state

    return False, now_pkt.hour, state


def list_candidate_clips(s3, bucket: str, posted_keys: set[str]) -> list[str]:
    resp = s3.list_objects_v2(Bucket=bucket)
    contents = resp.get("Contents", [])
    keys = [
        obj["Key"]
        for obj in contents
        if obj["Key"].lower().endswith((".mp4", ".mov", ".mkv"))
        and obj["Key"] not in posted_keys
    ]
    keys.sort()
    return keys


def combo_hash(keys: list[str]) -> str:
    raw = "|".join(sorted(keys)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def generate_caption(trigger_names: list[str]) -> str:
    prompt = (
        "Write a short, calming Facebook ASMR video caption (max 2 sentences) "
        f"featuring these triggers: {', '.join(trigger_names)}. "
        "Ask one gentle question to encourage comments and include 4 ASMR hashtags."
    )

    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    if groq_key:
        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {groq_key}"},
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
                text = "".join(p.get("text", "") for p in parts).strip()
                if text:
                    return text
        except Exception:
            pass

    return (
        f"3-minute HD ASMR: {', '.join(trigger_names)}. "
        "Put on headphones — which sound relaxed you the most? "
        "#ASMR #SleepASMR #SatisfyingSounds #Relaxation"
    )


def build_vertical_asmr_video(clip_paths: list[Path], out_path: Path) -> None:
    """Builds a 180s (3-min) 1080x1920 HD ASMR video with normalized stereo audio."""
    segment_dur = 45
    target_segments = 4  # 4 * 45s = 180s (3 minutes)
    selected = [clip_paths[i % len(clip_paths)] for i in range(target_segments)]

    work_dir = out_path.parent
    normalized: list[Path] = []

    for idx, src in enumerate(selected):
        seg = work_dir / f"seg_{idx}.mp4"
        cmd = [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            str(src),
            "-t",
            str(segment_dur),
            "-vf",
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=30",
            "-af",
            "aformat=sample_rates=48000:channel_layouts=stereo,loudnorm=I=-16:TP=-1.5:LRA=11",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(seg),
        ]
        subprocess.run(cmd, check=True)
        normalized.append(seg)

    concat_list = work_dir / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in normalized) + "\n",
        encoding="utf-8",
    )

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
            str(out_path),
        ],
        check=True,
    )


def upload_to_facebook_page(page_id: str, token: str, video_path: Path, description: str) -> str:
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{page_id}/videos"
    file_size = video_path.stat().st_size

    init_resp = requests.post(
        url,
        data={
            "upload_phase": "start",
            "file_size": str(file_size),
            "access_token": token,
        },
        timeout=30,
    )
    init_resp.raise_for_status()
    init_data = init_resp.json()
    session_id = init_data["upload_session_id"]
    start_offset = int(init_data["start_offset"])
    end_offset = int(init_data["end_offset"])

    with video_path.open("rb") as fh:
        while start_offset < end_offset:
            fh.seek(start_offset)
            chunk = fh.read(end_offset - start_offset)
            chunk_resp = requests.post(
                url,
                data={
                    "upload_phase": "transfer",
                    "upload_session_id": session_id,
                    "start_offset": str(start_offset),
                    "access_token": token,
                },
                files={"video_file_chunk": ("chunk.mp4", chunk, "video/mp4")},
                timeout=180,
            )
            chunk_resp.raise_for_status()
            chunk_data = chunk_resp.json()
            start_offset = int(chunk_data["start_offset"])
            end_offset = int(chunk_data["end_offset"])

    finish_resp = requests.post(
        url,
        data={
            "upload_phase": "finish",
            "upload_session_id": session_id,
            "description": description,
            "access_token": token,
        },
        timeout=60,
    )
    finish_resp.raise_for_status()
    return str(finish_resp.json().get("id", ""))


def main() -> None:
    page_id = require_env("FB_PAGE_ID")
    page_token = require_env("FB_PAGE_TOKEN")
    bucket = require_env("R2_BUCKET")
    delete_after_post = os.getenv("DELETE_AFTER_POST", "true").lower() == "true"
    force_run = os.getenv("FORCE_RUN", "false").lower() == "true"

    post_now, current_hour, state = should_post_now(page_id, page_token, force_run)
    if not post_now:
        print(
            f"Not a scheduled best slot ({current_hour}:00 PKT). "
            f"Today's slots: {state.get('best_hours_pkt')}. Skipping."
        )
        return

    history = load_json(HISTORY_FILE, {"posted_keys": [], "posted_combos": [], "runs": []})
    posted_set = set(history.get("posted_keys", []))
    posted_combos = set(history.get("posted_combos", []))

    s3 = r2_client()
    candidates = list_candidate_clips(s3, bucket, posted_set)
    if not candidates:
        print("No new unposted ASMR clips in R2 bucket. Skipping to avoid repeats.")
        return

    random.shuffle(candidates)
    chosen_keys = candidates[:4]
    h = combo_hash(chosen_keys)
    if h in posted_combos:
        print("This clip combination was already posted. Skipping to avoid repeats.")
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        local_clips: list[Path] = []
        for idx, key in enumerate(chosen_keys):
            dst = tmp_dir / f"in_{idx}_{Path(key).name}"
            s3.download_file(bucket, key, str(dst))
            local_clips.append(dst)

        out_video = tmp_dir / "asmr_3min_9x16_hd.mp4"
        build_vertical_asmr_video(local_clips, out_video)

        triggers = [Path(k).stem.replace("_", " ") for k in chosen_keys]
        caption = generate_caption(triggers)

        video_id = upload_to_facebook_page(page_id, page_token, out_video, caption)
        print(f"Published 3-min HD ASMR video ID: {video_id}")

        if delete_after_post:
            for key in chosen_keys:
                s3.delete_object(Bucket=bucket, Key=key)
                print(f"Deleted from R2: {key}")

    history["posted_keys"] = list(dict.fromkeys(history.get("posted_keys", []) + chosen_keys))
    history["posted_combos"] = list(dict.fromkeys(history.get("posted_combos", []) + [h]))
    history.setdefault("runs", []).append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pkt_hour": current_hour,
            "video_id": video_id,
            "sources": chosen_keys,
        }
    )
    save_json(HISTORY_FILE, history)

    if current_hour not in state.get("posted_hours", []):
        state.setdefault("posted_hours", []).append(current_hour)
        save_json(SCHEDULE_FILE, state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
