#!/usr/bin/env python3
"""
Generate composite images and video clips for each shot — fully parallelized.

Both phases use the same kie.ai Jobs API (taskId-based polling), so ALL shots
run concurrently in both phases:

  Phase 1 — ALL composite images IN PARALLEL (flux-2/pro-image-to-image)
    • Submits all shots simultaneously → each gets a unique taskId
    • Polls all tasks concurrently → total time ≈ slowest single composite
    • Downloads composites to ./composites/{shot_id}.png

  Phase 2 — ALL video clips IN PARALLEL (grok-imagine/image-to-video)
    • Submits all shots simultaneously → each gets a unique taskId
    • Polls all tasks concurrently → total time ≈ slowest single video
    • Downloads clips to ./clips/{shot_id}.mp4

Config — create a .env file in your project directory:
  KIE_API_TOKEN=your_kie_api_key_here
  IMGBB_API_KEY=your_imgbb_api_key_here

  On first run the script auto-creates a .env template if one is not found.

Usage:
  cd /path/to/your/project
  python ~/.claude/skills/generating-composite-and-video/scripts/generate_videos.py

Requirements:
  pip install requests
  characters.json and backgrounds.json must have image_url fields
  (populated by generate_images.py from Step 3 of the pipeline).
"""

import os
import sys
import json
import time
import threading
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import requests

# Force UTF-8 stdout on Windows (cp1252 console can't render →, ✓, etc.)
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


# ── Config loading (.env) ─────────────────────────────────────────────────────

_ENV_TEMPLATE = """\
# Story-to-Animation — API Keys
# Get your kie.ai key from: https://kie.ai -> Dashboard -> API Keys
# Get your imgbb key from:  https://api.imgbb.com (free account)

KIE_API_TOKEN=your_kie_api_key_here
IMGBB_API_KEY=your_imgbb_api_key_here
"""

def load_env() -> None:
    """Load .env from the project directory into os.environ.
    Auto-creates a template .env and exits cleanly if none is found.
    Real environment variables always take precedence.
    """
    env_path = Path(".env")
    if not env_path.exists():
        env_path.write_text(_ENV_TEMPLATE, encoding="utf-8")
        print("\n  .env file created in your project directory.")
        print("  -> Open .env, fill in your API keys, then re-run this script.\n")
        raise SystemExit(0)

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key and key not in os.environ:
            os.environ[key] = val

    print("  Loaded API keys from .env")

def get_key(name: str) -> str:
    """Return a required key from os.environ (populated by load_env)."""
    val = os.environ.get(name, "").strip()
    placeholder = f"your_{name.lower()}_here"
    if not val or val == placeholder:
        print(f"\nERROR: '{name}' is not set in .env")
        print(f"  Open .env in your project directory and set:  {name}=your_actual_key")
        raise SystemExit(1)
    return val

load_env()
KIE_API_TOKEN = get_key("KIE_API_TOKEN")
_imgbb_val    = os.environ.get("IMGBB_API_KEY", "").strip()
IMGBB_API_KEY = "" if _imgbb_val == "your_imgbb_api_key_here" else _imgbb_val


# ── API endpoints (both phases use the same kie.ai Jobs API) ──────────────────

JOBS_CREATE_URL  = "https://api.kie.ai/api/v1/jobs/createTask"
JOBS_STATUS_URL  = "https://api.kie.ai/api/v1/jobs/recordInfo"
IMGBB_UPLOAD_URL = "https://api.imgbb.com/1/upload"

POST_HEADERS = {
    "Content-Type": "application/json",
    "Authorization": f"Bearer {KIE_API_TOKEN}",
}
GET_HEADERS = {"Authorization": f"Bearer {KIE_API_TOKEN}"}


# ── Tunable settings ──────────────────────────────────────────────────────────

COMPOSITE_MAX_WORKERS = 5    # parallel composite jobs (Phase 1)
VIDEO_MAX_WORKERS     = 5    # parallel video jobs (Phase 2)

MAX_RETRIES           = 3    # retry attempts on transient API/download errors
POLL_INTERVAL         = 5    # seconds between polls
MAX_POLLS             = 120  # max wait: 120 × 5s = 10 minutes per task

# grok-imagine/image-to-video settings (per docs.kie.ai v1.0+)
VIDEO_ASPECT_RATIO  = "16:9"     # "16:9", "9:16", "1:1"
VIDEO_DURATION      = 8          # seconds (6-30)
VIDEO_RESOLUTION    = "720p"     # "480p" or "720p"
VIDEO_MODE          = "normal"   # "fun" | "normal" | "spicy"


# ── Thread-safe print ─────────────────────────────────────────────────────────

_print_lock = threading.Lock()
_cache_lock = threading.Lock()
COMPOSITE_CACHE_PATH = Path("composites") / ".composite_urls.json"


def load_composite_cache() -> dict:
    """Load cached shot_id -> composite_url mapping if present."""
    if not COMPOSITE_CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(COMPOSITE_CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_composite_url(sid: str, url: str) -> None:
    """Persist shot_id -> composite_url in composites/.composite_urls.json (thread-safe)."""
    with _cache_lock:
        cache = load_composite_cache()
        cache[sid] = url
        COMPOSITE_CACHE_PATH.parent.mkdir(exist_ok=True)
        COMPOSITE_CACHE_PATH.write_text(
            json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8"
        )


def upload_to_imgbb(local_path: Path) -> tuple:
    """Upload a local PNG to imgbb when re-using an uncached composite. Returns (url, err)."""
    if not IMGBB_API_KEY:
        return None, "IMGBB_API_KEY not configured"
    try:
        import base64
        with open(local_path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("utf-8")
        resp = requests.post(
            IMGBB_UPLOAD_URL,
            params={"key": IMGBB_API_KEY},
            data={"image": b64},
            timeout=60,
        )
        resp.raise_for_status()
        result = resp.json()
        if result.get("success"):
            return result["data"]["url"], None
        return None, result.get("error", {}).get("message", "Upload failed")
    except Exception as e:
        return None, str(e)

def tprint(*args, **kwargs):
    with _print_lock:
        print(*args, **kwargs)

def fmt_elapsed(start: float) -> str:
    s = int(time.time() - start)
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


# ── Shared Jobs API helpers ───────────────────────────────────────────────────

def submit_job(model: str, input_payload: dict) -> tuple:
    """Submit any kie.ai job. Returns (task_id, None) or (None, error_str)."""
    payload = {"model": model, "input": input_payload}
    try:
        resp   = requests.post(JOBS_CREATE_URL, headers=POST_HEADERS, json=payload, timeout=30)
        resp.raise_for_status()
        result = resp.json()
        if result.get("code") != 200:
            return None, result.get("msg", "Unknown API error")
        return result["data"]["taskId"], None
    except Exception as e:
        return None, str(e)


def poll_job(task_id: str, label: str) -> tuple:
    """Poll a Jobs API task by taskId until done. Returns (result_url, None) or (None, error_str)."""
    params = {"taskId": task_id}
    for attempt in range(1, MAX_POLLS + 1):
        time.sleep(POLL_INTERVAL)
        try:
            resp  = requests.get(JOBS_STATUS_URL, headers=GET_HEADERS, params=params, timeout=30)
            if resp.status_code in (401, 402, 403, 404):
                return None, f"HTTP {resp.status_code}: {resp.text[:200]}"
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("code") in (401, 402, 403, 404):
                return None, payload.get("msg", f"API error code {payload.get('code')}")
            data  = payload.get("data", {})
            state = data.get("state", "").lower()

            if state == "success":
                result = data.get("resultJson", {})
                if isinstance(result, str):
                    result = json.loads(result)
                urls = result.get("resultUrls", [])
                if urls:
                    return urls[0], None
                return None, "state=success but no resultUrls in response"

            elif state == "fail":
                return None, data.get("failMsg", "Job failed (no reason given)")

            else:
                # Log progress every 30 seconds
                elapsed_s = attempt * POLL_INTERVAL
                if elapsed_s % 30 == 0:
                    tprint(f"    [{label}] {state or 'waiting'} — {elapsed_s}s elapsed...")

        except Exception as e:
            tprint(f"    [{label}] poll error: {e}")

    timeout_s = MAX_POLLS * POLL_INTERVAL
    return None, f"Timed out after {timeout_s // 60}m{timeout_s % 60:02d}s"


def download_file(url: str, output_path: Path) -> bool:
    try:
        resp = requests.get(url, timeout=120)
        resp.raise_for_status()
        if not resp.content:
            tprint("    Download failed: empty response body")
            return False
        output_path.write_bytes(resp.content)
        return output_path.stat().st_size > 0
    except Exception as e:
        tprint(f"    Download failed: {e}")
        return False


# ── Phase 1 worker: composite image ──────────────────────────────────────────

def run_composite(shot: dict, bg_map: dict, char_map: dict,
                  composite_path: Path, composite_cache: dict) -> tuple:
    """Generate or reuse one composite image. Returns (shot_id, url, None) or (shot_id, None, error)."""
    sid = shot["shot_id"]
    t0  = time.time()

    # Reuse existing composite on disk if we have (or can host) its URL
    if composite_path.exists():
        cached_url = composite_cache.get(sid)
        if cached_url:
            tprint(f"  [{sid}] composite exists — reusing cached URL")
            return sid, cached_url, None
        imgbb_url, _ = upload_to_imgbb(composite_path)
        if imgbb_url:
            save_composite_url(sid, imgbb_url)
            tprint(f"  [{sid}] composite exists — uploaded to imgbb and cached")
            return sid, imgbb_url, None

    # Build input_urls: background first, then characters
    bg         = bg_map.get(shot.get("background", ""), {})
    input_urls = []
    if bg.get("image_url"):
        input_urls.append(bg["image_url"])
    for cid in shot.get("characters", []):
        c = char_map.get(cid, {})
        if c.get("image_url"):
            input_urls.append(c["image_url"])

    if not input_urls:
        return sid, None, "No image_urls found for this shot"

    prompt = (
        f"Composited animation scene: {shot.get('action', 'characters in location')}. "
        f"Pixar-style 3D animation, cinematic 16:9 composition, "
        f"high quality render, no text, no UI elements."
    )

    last_err = "Unknown error"
    for attempt in range(1, MAX_RETRIES + 1):
        if attempt > 1:
            tprint(f"  [{sid}] composite retrying ({attempt}/{MAX_RETRIES})...")
            time.sleep(3)

        task_id, err = submit_job("flux-2/pro-image-to-image", {
            "input_urls":   input_urls,
            "prompt":       prompt,
            "aspect_ratio": "16:9",
            "resolution":   "1K",
        })
        if not task_id:
            last_err = f"Submit failed: {err}"
            continue

        tprint(f"  [{sid}] composite submitted → taskId: {task_id[:16]}...")

        url, err = poll_job(task_id, f"{sid}/composite")
        if not url:
            last_err = err
            continue

        if not download_file(url, composite_path):
            last_err = "Composite download failed"
            continue

        save_composite_url(sid, url)
        tprint(f"  [{sid}] composite done ({fmt_elapsed(t0)}) → composites/{sid}.png")
        return sid, url, None

    return sid, None, last_err


# ── Phase 2 worker: grok-imagine/image-to-video (parallel — taskId-based) ────────

def run_video(shot: dict, composite_url: str, clip_path: Path) -> tuple:
    """Generate one video clip with retries. Returns (shot_id, True, None) or (shot_id, False, error)."""
    sid = shot["shot_id"]
    t0  = time.time()

    last_err = "Unknown error"
    for attempt in range(1, MAX_RETRIES + 1):
        if attempt > 1:
            tprint(f"  [{sid}] video retrying ({attempt}/{MAX_RETRIES})...")
            time.sleep(3)

        task_id, err = submit_job("grok-imagine/image-to-video", {
            "prompt":       shot.get("veo_prompt", shot.get("action", "")),
            "image_urls":   [composite_url],
            "aspect_ratio": VIDEO_ASPECT_RATIO,
            "duration":     VIDEO_DURATION,
            "resolution":   VIDEO_RESOLUTION,
            "mode":         VIDEO_MODE,
        })
        if not task_id:
            last_err = f"Submit failed: {err}"
            continue

        tprint(f"  [{sid}] video submitted   → taskId: {task_id[:16]}...")

        url, err = poll_job(task_id, f"{sid}/video")
        if not url:
            last_err = err
            continue

        if download_file(url, clip_path):
            tprint(f"  [{sid}] video done ({fmt_elapsed(t0)}) → clips/{sid}.mp4")
            return sid, True, None

        last_err = "Download failed"

    return sid, False, last_err


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Generate composite images and video clips.")
    parser.add_argument(
        "--shot", metavar="SHOT_ID",
        help="Process a single shot only (e.g. --shot shot_001). "
             "Claude uses this for per-shot approval workflow. "
             "Omit to process all pending shots at once.",
    )
    args = parser.parse_args()

    run_start = time.time()
    print("\n=== Story-to-Animation: Step 5 — Composite + Video Generation ===\n")

    # ── Load data ─────────────────────────────────────────────────────────────
    for fname in ["shots.json", "characters.json", "backgrounds.json"]:
        if not Path(fname).exists():
            print(f"ERROR: {fname} not found in current directory")
            raise SystemExit(1)

    shots_data = json.loads(Path("shots.json").read_text(encoding="utf-8"))
    chars_data = json.loads(Path("characters.json").read_text(encoding="utf-8"))
    bgs_data   = json.loads(Path("backgrounds.json").read_text(encoding="utf-8"))

    char_map = {c["character_id"]: c for c in chars_data["characters"]}
    bg_map   = {b["bg_id"]:        b for b in bgs_data["backgrounds"]}

    # Verify image_url fields (set by generate_images.py, Step 3)
    missing = []
    for c in chars_data["characters"]:
        if not c.get("image_url"):
            missing.append(f"  characters/{c['character_id']} — missing image_url")
    for b in bgs_data["backgrounds"]:
        if not b.get("image_url"):
            missing.append(f"  backgrounds/{b['bg_id']} — missing image_url")
    if missing:
        print("ERROR: image_url fields missing. Run generate_images.py (Step 3) first.")
        for m in missing:
            print(m)
        raise SystemExit(1)

    all_shots = shots_data.get("shots", [])

    # ── Build pending list ─────────────────────────────────────────────────────
    if args.shot:
        # Single-shot mode — Claude calls this once per shot for approval workflow
        target = next((s for s in all_shots if s["shot_id"] == args.shot), None)
        if not target:
            print(f"ERROR: shot_id '{args.shot}' not found in shots.json")
            raise SystemExit(1)
        clip_path = Path("clips") / f"{args.shot}.mp4"
        if clip_path.exists():
            print(f"[{args.shot}] clip already exists — nothing to do.")
            return
        pending = [target]
        skipped = []
        print(f"  Mode    : single-shot  ({args.shot})")
    else:
        # Bulk mode — process all pending shots without pausing
        pending = []
        skipped = []
        for s in all_shots:
            if (Path("clips") / f"{s['shot_id']}.mp4").exists():
                skipped.append(s["shot_id"])
            else:
                pending.append(s)
        print(f"  Mode    : bulk  ({len(pending)} pending, {len(skipped)} already done)")

    print(f"  Video   : grok-imagine/image-to-video  (duration: {VIDEO_DURATION}s, {VIDEO_RESOLUTION}, {VIDEO_ASPECT_RATIO}, mode: {VIDEO_MODE})\n")

    if skipped:
        print(f"Skipping {len(skipped)} shot(s) with existing clips: {', '.join(skipped)}")
    if not pending:
        print("All clips already exist. Nothing to do.")
        return

    Path("composites").mkdir(exist_ok=True)
    Path("clips").mkdir(exist_ok=True)

    results         = {"success": [], "failed": [], "skipped": skipped}
    composite_urls  = {}   # shot_id → composite_url (filled in Phase 1)
    composite_cache = load_composite_cache()

    # ── Phase 1: Composites ────────────────────────────────────────────────────
    p1_start = time.time()

    if args.shot:
        # Single shot — run directly, no thread pool needed
        print(f"Phase 1 — Composite: generating {args.shot}...\n")
        sid, url, err = run_composite(
            pending[0], bg_map, char_map,
            Path("composites") / f"{args.shot}.png",
            composite_cache,
        )
        if url:
            composite_urls[sid] = url
        else:
            print(f"  [{sid}] composite FAILED: {err}")
            results["failed"].append(sid)
    else:
        # Bulk — all composites in parallel
        print(f"Phase 1 — Composites: submitting {len(pending)} jobs in parallel...\n")
        with ThreadPoolExecutor(max_workers=COMPOSITE_MAX_WORKERS) as ex:
            futures = {
                ex.submit(
                    run_composite,
                    shot, bg_map, char_map,
                    Path("composites") / f"{shot['shot_id']}.png",
                    composite_cache,
                ): shot["shot_id"]
                for shot in pending
            }
            for future in as_completed(futures):
                sid, url, err = future.result()
                if url:
                    composite_urls[sid] = url
                else:
                    tprint(f"  [{sid}] composite FAILED: {err}")
                    results["failed"].append(sid)

    print(f"\nPhase 1 done in {fmt_elapsed(p1_start)}: "
          f"{len(composite_urls)}/{len(pending)} composites ready.\n")

    # ── Phase 2: All videos in parallel ───────────────────────────────────────
    # Only shots whose composite succeeded
    video_shots = [s for s in pending if s["shot_id"] in composite_urls]

    if not video_shots:
        print("No composites succeeded — cannot generate any videos.")
    else:
        p2_start = time.time()

        if args.shot:
            # Single shot — run directly
            print(f"Phase 2 — Video: generating {args.shot}...\n")
            sid, ok, err = run_video(
                video_shots[0],
                composite_urls[video_shots[0]["shot_id"]],
                Path("clips") / f"{video_shots[0]['shot_id']}.mp4",
            )
            if ok:
                results["success"].append(sid)
            else:
                print(f"  [{sid}] video FAILED: {err}")
                results["failed"].append(sid)
        else:
            # Bulk — all videos in parallel
            print(f"Phase 2 — Videos: submitting {len(video_shots)} jobs in parallel "
                  f"(grok-imagine/image-to-video)...\n")
            with ThreadPoolExecutor(max_workers=VIDEO_MAX_WORKERS) as ex:
                futures = {
                    ex.submit(
                        run_video,
                        shot,
                        composite_urls[shot["shot_id"]],
                        Path("clips") / f"{shot['shot_id']}.mp4"
                    ): shot["shot_id"]
                    for shot in video_shots
                }
                for future in as_completed(futures):
                    sid, ok, err = future.result()
                    if ok:
                        results["success"].append(sid)
                    else:
                        tprint(f"  [{sid}] video FAILED: {err}")
                        results["failed"].append(sid)

        print(f"\nPhase 2 done in {fmt_elapsed(p2_start)}: "
              f"{len(results['success'])}/{len(video_shots)} videos ready.")

    # ── Summary ───────────────────────────────────────────────────────────────
    total_run_time = fmt_elapsed(run_start)

    print(f"\n{'='*55}")
    print(f"  Total run time : {total_run_time}")
    print(f"  Generated      : {len(results['success'])} clips")
    print(f"  Skipped        : {len(results['skipped'])} (clips already existed)")
    print(f"  Failed         : {len(results['failed'])}")
    print(f"{'='*55}")
    print(f"  Composites → ./composites/")
    print(f"  Clips      → ./clips/")

    if results["failed"]:
        print("\nFailed shots (delete composite + clip file then re-run):")
        for sid in results["failed"]:
            print(f"  - {sid}")
        raise SystemExit(1)
    else:
        print("\nAll done! The Story-to-Animation pipeline is complete.")


if __name__ == "__main__":
    main()
