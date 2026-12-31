#!/usr/bin/env python3
"""AutoDub Step 5C — Single-Pass 1080p CPU Segment Renderer (Part 11 v2, Fixed Inside-Frame Logo)."""
import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path


def scale_delogo_3x(expr: str) -> str:
    def _mul(m):
        return f"{m.group(1)}={int(m.group(2)) * 3}"
    return re.sub(r"\b([xywh])=(\d+)", _mul, expr)


def detect_remote(conf: str, test_fid: str) -> str:
    remotes = subprocess.check_output(["rclone", "listremotes", "--config", conf]).decode().strip().splitlines()
    for cand in ["gdrive:", "gdrive2:", "gdrive3:"] + remotes:
        if cand in remotes:
            pr = subprocess.run(
                ["rclone", "lsd", cand, "--config", conf, f"--drive-root-folder-id={test_fid}", "--max-depth", "1"],
                capture_output=True
            )
            if pr.returncode == 0:
                return cand
    return remotes[0]


def render_one_shot(args_tuple):
    idx, s, src_vid, logo_png, cards_dir, clips_dir, overlapping_cards, is_last_of_slot = args_tuple
    out_clip = clips_dir / f"{idx:03d}_{s['shot_id']}.mp4"
    t_start = float(s["timeline_start"])
    t_end = float(s["timeline_end"])
    dur_out = round(t_end - t_start, 3)
    src_s = float(s["src_start"])
    src_e = float(s["src_end"])
    src_dur = max(0.25, src_e - src_s)
    pts_factor = dur_out / src_dur

    tr_delogo_360 = s.get("delogo_top_right_override", "delogo=x=462:y=2:w=172:h=36:show=0")
    tr_delogo_1080 = scale_delogo_3x(tr_delogo_360)

    vf = [
        f"setpts={pts_factor:.6f}*PTS",
        "scale=1920:1080:flags=lanczos",
        tr_delogo_1080,
    ]
    if s.get("delogo_top_left"):
        vf.append("delogo=x=18:y=24:w=660:h=114:show=0")
    if s.get("delogo_bottom_left"):
        vf.append("delogo=x=120:y=774:w=390:h=105:show=0")
    vf.extend([
        "crop=1920:810:0:72",
        "pad=1920:1080:0:135:color=black",
        "setsar=1",
        "fps=30",
    ])
    pad_extra = 0.45 if is_last_of_slot else 0.0
    vf.append(f"tpad=stop_mode=clone:stop_duration={0.50 if not is_last_of_slot else 0.90}")

    target_dur = round(dur_out + pad_extra, 3)
    target_frames = max(1, int(round(target_dur * 30.0)))

    inputs = ["-ss", f"{src_s:.3f}", "-t", f"{src_dur + 0.25:.3f}", "-i", str(src_vid), "-i", str(logo_png)]
    fc = [f"[0:v]{','.join(vf)}[base]", "[base][1:v]overlay=0:0:repeatlast=1[v0]"]
    cur = "v0"
    for ci, c in enumerate(overlapping_cards):
        card_path = cards_dir / c["card_file"]
        inputs.extend(["-i", str(card_path)])
        ov_s = max(0.0, float(c["start_s"]) - t_start)
        ov_e = min(target_dur, float(c["end_s"]) - t_start)
        nxt = f"v{ci+1}"
        fc.append(f"[{cur}][{2+ci}:v]overlay=0:0:enable='between(t,{ov_s:.3f},{ov_e:.3f})'[{nxt}]")
        cur = nxt

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-v", "error",
        *inputs,
        "-filter_complex", ";".join(fc),
        "-map", f"[{cur}]",
        "-frames:v", str(target_frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-profile:v", "high", "-level:v", "4.1", "-pix_fmt", "yuv420p",
        "-r", "30", "-video_track_timescale", "30000", "-g", "60",
        "-an", str(out_clip),
    ]
    subprocess.run(cmd, check=True)
    return idx, out_clip


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slot", type=int, required=True)
    ap.add_argument("--half", choices=["A", "B"], required=True)
    ap.add_argument("--src-fid", required=True)
    ap.add_argument("--src-name", default="BV1MXkHzvEJw_P4_1080p.mp4")
    ap.add_argument("--pack-fid", required=True)
    ap.add_argument("--out-fid", required=True)
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    conf = "/tmp/rclone.conf"
    remote = detect_remote(conf, args.pack_fid)
    print(f"[SLOT_{args.slot} HALF_{args.half}] Using rclone remote: {remote}", flush=True)

    work = Path("/tmp/work")
    pack_dir = work / "pack"
    clips_dir = work / "clips"
    work.mkdir(parents=True, exist_ok=True)
    clips_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print("[1/4] Downloading render pack (timeline, fixed logo, 1080p cards)...", flush=True)
    subprocess.run([
        "rclone", "copy", "--config", conf,
        f"{remote}timelines/Part11_SLOT_{args.slot}_EDIT_TIMELINE.json", str(pack_dir / "timelines"),
        f"--drive-root-folder-id={args.pack_fid}"
    ], check=True)
    subprocess.run([
        "rclone", "copy", "--config", conf,
        f"{remote}assets", str(pack_dir / "assets"),
        f"--drive-root-folder-id={args.pack_fid}"
    ], check=True)
    subprocess.run([
        "rclone", "copy", "--config", conf,
        f"{remote}cards", str(pack_dir / "cards"),
        f"--drive-root-folder-id={args.pack_fid}", "--transfers=8"
    ], check=True)

    print(f"[2/4] Downloading 1080p master source {args.src_name}...", flush=True)
    src_vid = work / args.src_name
    subprocess.run([
        "rclone", "copyto", "--config", conf,
        f"{remote}{args.src_name}", str(src_vid),
        f"--drive-root-folder-id={args.src_fid}",
        "--drive-chunk-size=64M", "--retries=6", "--low-level-retries=20"
    ], check=True)
    print(f"Downloaded {src_vid.stat().st_size/1e9:.2f} GB in {time.time()-t0:.1f}s", flush=True)

    tl = json.loads((pack_dir / "timelines" / f"Part11_SLOT_{args.slot}_EDIT_TIMELINE.json").read_text(encoding="utf-8"))
    shots = tl["shots"]
    cards = tl.get("cinema_cards", [])
    logo_png = pack_dir / "assets" / "DONGHUA_EXPLAINER_MASTER_1080p_FIXED_INSIDE.png"
    assert logo_png.exists(), f"Missing fixed logo {logo_png}"

    mid = len(shots) // 2
    sub_shots = shots[:mid] if args.half == "A" else shots[mid:]
    print(f"[3/4] Rendering {len(sub_shots)} shots @ 1080p CRF 18 (workers={args.workers})...", flush=True)

    tasks = []
    for i, s in enumerate(sub_shots):
        t_s, t_e = float(s["timeline_start"]), float(s["timeline_end"])
        ov_cards = [c for c in cards if float(c["end_s"]) > t_s and float(c["start_s"]) < t_e]
        is_last = (args.half == "B") and (i == len(sub_shots) - 1)
        tasks.append((i, s, src_vid, logo_png, pack_dir / "cards", clips_dir, ov_cards, is_last))

    t1 = time.time()
    rendered = [None] * len(sub_shots)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        for idx, p in ex.map(render_one_shot, tasks):
            rendered[idx] = p
    print(f"Rendered {len(rendered)} shots in {time.time()-t1:.1f}s", flush=True)

    concat_txt = work / "concat.txt"
    concat_txt.write_text("\n".join(f"file '{p.resolve()}'" for p in rendered), encoding="utf-8")
    seg_mp4 = work / f"seg_S{args.slot}_{args.half}.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-hide_banner", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_txt),
        "-c", "copy", "-movflags", "+faststart", str(seg_mp4)
    ], check=True)
    shutil.rmtree(clips_dir, ignore_errors=True)
    src_vid.unlink(missing_ok=True)

    pr = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration,size", "-of", "json", str(seg_mp4)
    ]).decode())
    print(f"[4/4] Uploading {seg_mp4.name} ({int(pr['format']['size'])/1e6:.2f} MB, {float(pr['format']['duration']):.2f}s)...", flush=True)
    subprocess.run([
        "rclone", "copyto", "--config", conf,
        str(seg_mp4), f"{remote}segments/{seg_mp4.name}",
        f"--drive-root-folder-id={args.out_fid}",
        "--drive-chunk-size=64M", "--retries=6", "--low-level-retries=20"
    ], check=True)
    print(f"DONE SLOT_{args.slot} HALF_{args.half} in {time.time()-t0:.1f}s!", flush=True)


if __name__ == "__main__":
    main()
