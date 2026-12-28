import asyncio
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

GRAPH_VERSION = os.getenv("FB_GRAPH_VERSION", "v27.0").strip()
HISTORY_FILE = Path(os.getenv("REEL_HISTORY_FILE", "posted_reels_history.json"))
SCHEDULE_FILE = Path(os.getenv("REEL_SCHEDULE_FILE", "reel_schedule_state.json"))
PKT = timezone(timedelta(hours=5))
DEFAULT_DAYTIME_HOURS = [10, 14, 18]  # 10:00, 14:00, 18:00 PKT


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

    if not isinstance(state.get("posted_hours"), list):
        state["posted_hours"] = []
    if not isinstance(state.get("best_hours_pkt"), list):
        state["best_hours_pkt"] = DEFAULT_DAYTIME_HOURS

    if force:
        return True, now_pkt.hour, state

    posted_hours = set(state.get("posted_hours", []))
    target_hours = state.get("best_hours_pkt", DEFAULT_DAYTIME_HOURS)

    for h in target_hours:
        if h not in posted_hours and now_pkt.hour == h:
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


async def _synth_urdu_tts(text: str, out_mp3: Path, voice: str = "ur-PK-AsadNeural") -> None:
    import edge_tts

    communicate = edge_tts.Communicate(text=text, voice=voice)
    await communicate.save(str(out_mp3))


def generate_urdu_voiceover(headline_text: str, out_mp3: Path) -> bool:
    try:
        asyncio.run(_synth_urdu_tts(headline_text, out_mp3))
        return out_mp3.exists() and out_mp3.stat().st_size > 0
    except Exception as exc:
        print(f"edge-tts warning: {exc}")
        return False


def generate_news_reel_caption(sources: list[str]) -> str:
    topic_hint = ", ".join(Path(s).stem.replace("_", " ") for s in sources)
    prompt = (
        "Write a concise Facebook Reel caption for Daily Pakistan Update "
        f"about Pakistan news ({topic_hint}). Include 1 short line + 5 relevant hashtags."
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
                    "temperature": 0.6,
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
        "تازہ ترین خبروں اور لمحہ بہ لمحہ اپڈیٹس کے لیے ڈیلی پاکستان کے ساتھ جڑے رہیے۔ "
        "#DailyPakistanUpdate #PakistanNews #BreakingNews #UrduNews #Reels"
    )


def build_vertical_news_reel(clip_paths: list[Path], out_path: Path, voice_mp3: Path | None) -> None:
    segment_dur = 30
    target_segments = 3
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
    )

    if voice_mp3 and voice_mp3.exists():
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(merged_video),
                "-i",
                str(voice_mp3),
                "-filter_complex",
                "[0:a]volume=0.22[bg];[1:a]volume=1.15[vo];[bg][vo]amix=inputs=2:duration=first,loudnorm=I=-16:TP=-1.5:LRA=11[aout]",
                "-map",
                "0:v:0",
                "-map",
                "[aout]",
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

    # 1. Start
    start_resp = requests.post(
        reels_url,
        params={
            "upload_phase": "start",
            "access_token": token,
        },
        timeout=30,
    )
    _raise_with_body(start_resp, "start")
    start_data = start_resp.json()
    video_id = start_data["video_id"]
    upload_url = start_data.get("upload_url") or (
        f"https://rupload.facebook.com/video-upload/{GRAPH_VERSION}/{video_id}"
    )

    # 2. Transfer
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

    # 3. Finish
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
    bucket = require_env("R2_BUCKET")
    delete_after_post = os.getenv("DELETE_AFTER_POST", "false").lower() == "true"
    force_run = os.getenv("FORCE_RUN", "false").lower() == "true"

    post_now, current_hour, state = should_post_now(page_id, page_token, force_run)
    if not post_now:
        print(
            f"Not a scheduled best slot ({current_hour}:00 PKT). "
            f"Today's slots: {state.get('best_hours_pkt')}. Skipping."
        )
        return

    history = load_json(HISTORY_FILE, {"posted_keys": [], "posted_combos": [], "runs": []})
    if not isinstance(history.get("posted_keys"), list):
        history["posted_keys"] = []
    if not isinstance(history.get("posted_combos"), list):
        history["posted_combos"] = []
    if not isinstance(history.get("runs"), list):
        history["runs"] = []

    posted_set = set(history["posted_keys"])
    posted_combos = set(history["posted_combos"])

    s3 = r2_client()
    candidates = list_candidate_clips(s3, bucket, posted_set)
    if not candidates:
        print("No new unposted news clips in R2 bucket. Skipping.")
        return

    random.shuffle(candidates)
    chosen_keys = candidates[:3]
    h = combo_hash(chosen_keys)
    if h in posted_combos:
        print("This clip combination was already posted. Skipping.")
        return

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        local_clips: list[Path] = []
        for idx, key in enumerate(chosen_keys):
            dst = tmp_dir / f"in_{idx}_{Path(key).name}"
            s3.download_file(bucket, key, str(dst))
            local_clips.append(dst)

        voice_mp3 = tmp_dir / "urdu_voice.mp3"
        has_voice = generate_urdu_voiceover(
            "ڈیلی پاکستان اپڈیٹ: تازہ ترین خبروں کے ساتھ۔",
            voice_mp3,
        )

        out_reel = tmp_dir / "daily_pakistan_reel.mp4"
        build_vertical_news_reel(local_clips, out_reel, voice_mp3 if has_voice else None)

        caption = generate_news_reel_caption(chosen_keys)
        video_id = upload_and_publish_reel(page_id, page_token, out_reel, caption)
        print(f"Published Daily Pakistan Update Reel ID: {video_id}")

        if delete_after_post:
            for key in chosen_keys:
                s3.delete_object(Bucket=bucket, Key=key)
                print(f"Deleted from R2: {key}")

    history["posted_keys"] = list(dict.fromkeys(history["posted_keys"] + chosen_keys))
    history["posted_combos"] = list(dict.fromkeys(history["posted_combos"] + [h]))
    history["runs"].append(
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
