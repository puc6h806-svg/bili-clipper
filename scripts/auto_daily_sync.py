#!/usr/bin/env python3
"""每日自动检测所有已注册主播的最新录播切片，若有新增则自动下载、多进程转写与预处理。"""
from __future__ import annotations

import argparse
import collections
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from _paths import find_bili_cli, get_root

ROOT = get_root()
JOBS_ROOT = ROOT / "jobs"
STREAMERS_JSON = ROOT / "portal" / "streamers.json"
LOGS_DIR = ROOT / "logs"
SYNC_LOG = LOGS_DIR / "auto_daily_sync.log"
LAST_STATUS_JSON = LOGS_DIR / "auto_daily_last.json"
LOCK_PATH = Path("/tmp/bili_daily_sync.lock")
BILI_CLI = find_bili_cli(ROOT)
AUTO_MARKER = ".auto_daily_job"
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
PREFIX_RE = re.compile(r"^([a-zA-Z0-9-]+)_(\d{8})(?:_|$)")


def now_cn() -> datetime.datetime:
    return datetime.datetime.now(TZ_CN)


def log(msg: str) -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{now_cn().strftime('%Y-%m-%d %H:%M:%S %Z')}] {msg}"
    print(line, flush=True)
    with SYNC_LOG.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def atomic_write_json(path: Path, data: Any, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def find_external_running_workers() -> list[tuple[int, str]]:
    """检测除当前脚本自身进程树以外正在运行的 bili-clipper run / job_worker 进程。"""
    proc = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,args="],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return []

    rows: list[tuple[int, int, str]] = []
    children: dict[int, list[int]] = collections.defaultdict(list)
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        args = parts[2]
        rows.append((pid, ppid, args))
        children[ppid].append(pid)

    own_tree: set[int] = set()
    stack = [os.getpid()]
    while stack:
        cur = stack.pop()
        if cur in own_tree:
            continue
        own_tree.add(cur)
        stack.extend(children.get(cur, []))

    external: list[tuple[int, str]] = []
    for pid, _ppid, args in rows:
        if pid in own_tree:
            continue
        if "job_worker.py" in args or "bili_cli.py run" in args or "bili-clipper run" in args:
            external.append((pid, args))
    return external


def wait_for_external_workers(timeout_sec: int, poll_sec: int = 60) -> bool:
    deadline = time.monotonic() + max(0, timeout_sec)
    while True:
        ext = find_external_running_workers()
        if not ext:
            return True
        rem = int(deadline - time.monotonic())
        if rem <= 0:
            log(f"ERROR 等待外部转写进程超时（{timeout_sec}s），仍存活：{[p for p, _ in ext]}")
            return False
        pids_str = ", ".join(str(p) for p, _ in ext)
        log(f"WAIT 检测到外部运行中的录播流水线进程 PID=[{pids_str}]，等待 {min(poll_sec, rem)}s 后重试（剩余超时 {rem}s）")
        time.sleep(min(poll_sec, rem))


def is_auto_job_complete(job_dir: Path) -> bool:
    plan_file = job_dir / "public_plan.json"
    if not plan_file.is_file():
        return False
    plan = load_json(plan_file)
    entries = plan.get("entries") or []
    if not entries:
        return True
    for entry in entries:
        rec = str(entry.get("name") or "")
        if not rec:
            return False
        ana = job_dir / "analysis" / rec
        cov_file = ana / "coverage_check.json"
        if not (ana / "transcript.json").is_file():
            return False
        if not cov_file.is_file():
            return False
        try:
            cov = load_json(cov_file)
            if not (cov.get("passed") is True or cov.get("coverage_passed") is True):
                return False
        except Exception:
            return False
        if not (ana / "yamnet_scores.npz").is_file():
            return False
        if not (job_dir / "report_assets" / f"{rec}.jpg").is_file():
            return False
    return True


def scan_existing_jobs() -> tuple[dict[str, set[str]], dict[str, str], dict[str, str], list[Path]]:
    """扫描现有 jobs/ 下任务：收集 known_replay_ids、latest_known_date、推断前缀及待续跑自动任务。"""
    known_replay_ids: dict[str, set[str]] = collections.defaultdict(set)
    latest_known_date: dict[str, str] = {}
    prefix_counts: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    resume_jobs: list[Path] = []

    if not JOBS_ROOT.is_dir():
        return known_replay_ids, latest_known_date, {}, resume_jobs

    for jdir in sorted(p for p in JOBS_ROOT.iterdir() if p.is_dir()):
        pp = jdir / "public_plan.json"
        if not pp.is_file():
            continue
        try:
            plan = load_json(pp)
        except Exception:
            continue

        uid = str(plan.get("live_uid") or "").strip()
        if not uid:
            continue

        m = PREFIX_RE.match(jdir.name)
        if m:
            prefix_counts[uid][m.group(1)] += 1

        for e in plan.get("entries") or []:
            rid = str(e.get("replay_id") or "").strip()
            if rid:
                known_replay_ids[uid].add(rid)
            d = str(e.get("date") or "").strip()
            if len(d) == 10 and d > latest_known_date.get(uid, ""):
                latest_known_date[uid] = d

        if (jdir / AUTO_MARKER).is_file() and not is_auto_job_complete(jdir):
            resume_jobs.append(jdir)

    best_prefix: dict[str, str] = {}
    for uid, cnt in prefix_counts.items():
        if cnt:
            best_prefix[uid] = cnt.most_common(1)[0][0]
    return known_replay_ids, latest_known_date, best_prefix, resume_jobs


def run_cli_cmd(cmd: list[str], log_file: Path | None = None, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    if log_file is None:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with log_file.open("a", encoding="utf-8") as fh:
        fh.write(f"\n[{now_cn().isoformat()}] $ {' '.join(cmd)}\n")
        fh.flush()
        return subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False)


def parse_end_dt(iso_str: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_CN)
    return dt


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="检查注册主播最新录播切片并自动下载、多进程转写")
    p.add_argument("--dry-run", action="store_true", help="仅检查并输出检测结果，不建目录、不下载、不转写")
    p.add_argument("--min-free-gb", type=float, default=20.0, help="开始执行前 /data 最低可用空间 GiB")
    p.add_argument("--min-duration-sec", type=int, default=300, help="过滤短于该秒数的无效或测试场次")
    p.add_argument("--settle-minutes", type=int, default=15, help="下播后至少稳定多少分钟才拉取（防抓半截流）")
    p.add_argument("--limit", type=int, default=15, help="每位主播检查最近多少条回放记录")
    p.add_argument("--cpu-workers", type=int, default=4)
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--download-workers", type=int, default=24)
    p.add_argument("--wait-external-sec", type=int, default=21600, help="等待外部转写进程的最大秒数")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cur_cn = now_cn()

    lock_fh = None
    if not args.dry_run:
        lock_fh = LOCK_PATH.open("w", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("SKIP 已有另一个 auto_daily_sync 实例正在运行，本次直接退出")
            return 0

    if not STREAMERS_JSON.is_file():
        msg = f"未找到主播配置文件：{STREAMERS_JSON}"
        log(f"ERROR {msg}")
        return 2

    streamers_cfg = load_json(STREAMERS_JSON).get("streamers") or {}
    known_ids, latest_dates, best_prefix, resume_jobs = scan_existing_jobs()
    ext_workers = find_external_running_workers()
    free_gb = round(shutil.disk_usage(JOBS_ROOT if JOBS_ROOT.exists() else ROOT).free / (1024**3), 2)

    streamers_checked: list[dict[str, Any]] = []
    pending_new: list[dict[str, Any]] = []
    planned_job_ids: set[str] = set()
    discover_errors: list[str] = []

    for uid, meta in streamers_cfg.items():
        uid_str = str(uid).strip()
        name = str(meta.get("name") or uid_str)
        prefix = str(meta.get("job_prefix") or best_prefix.get(uid_str) or f"u{uid_str}").strip()
        cutoff_date = latest_dates.get(uid_str) or (cur_cn.date() - datetime.timedelta(days=2)).isoformat()

        proc = run_cli_cmd(
            [BILI_CLI, "discover", "--uid", uid_str, "--list-only", "--limit", str(args.limit)],
            timeout=90,
        )
        if proc.returncode != 0:
            err = f"主播 {name}({uid_str}) discover 失败 rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"
            discover_errors.append(err)
            log(f"WARN {err}")
            streamers_checked.append({"uid": uid_str, "name": name, "prefix": prefix, "cutoff_date": cutoff_date, "error": err})
            continue

        try:
            payload = json.loads(proc.stdout)
            recordings = payload.get("recordings") or []
        except Exception as exc:
            err = f"主播 {name}({uid_str}) 解析 discover JSON 失败: {exc}"
            discover_errors.append(err)
            log(f"WARN {err}")
            streamers_checked.append({"uid": uid_str, "name": name, "prefix": prefix, "cutoff_date": cutoff_date, "error": err})
            continue

        skipped_counts: dict[str, int] = collections.Counter()
        matched_here: list[dict[str, Any]] = []

        for rec in recordings:
            rid = str(rec.get("replay_id") or "").strip()
            rec_date = str(rec.get("date") or "").strip()
            dur = float(rec.get("duration_est_sec") or 0)
            occ = int(rec.get("occurrence_in_date") or 1)
            end_iso = str(rec.get("session_end_local") or "")

            if not rid or not rec_date or not end_iso:
                skipped_counts["invalid_metadata"] += 1
                continue
            if rid in known_ids.get(uid_str, set()):
                skipped_counts["already_archived"] += 1
                continue
            if rec_date < cutoff_date:
                skipped_counts["older_than_cutoff"] += 1
                continue
            if dur < args.min_duration_sec:
                skipped_counts["too_short"] += 1
                continue

            settled_sec = (cur_cn - parse_end_dt(end_iso)).total_seconds()
            if settled_sec < args.settle_minutes * 60:
                skipped_counts["not_settled_yet"] += 1
                continue

            base_id = f"{prefix}_{rec_date.replace('-', '')}"
            if occ > 1:
                base_id = f"{base_id}_{occ}"
            job_id = base_id
            if (JOBS_ROOT / job_id).exists() or job_id in planned_job_ids:
                job_id = f"{base_id}_{rid}"
            planned_job_ids.add(job_id)

            item = {
                "uid": uid_str,
                "streamer_name": name,
                "job_id": job_id,
                "date": rec_date,
                "cross_night": bool(rec.get("cross_night")),
                "occurrence_in_date": occ,
                "replay_id": rid,
                "session_start_local": rec.get("session_start_local"),
                "session_end_local": end_iso,
                "duration_est_sec": dur,
            }
            pending_new.append(item)
            matched_here.append(item)

        streamers_checked.append({
            "uid": uid_str,
            "name": name,
            "prefix": prefix,
            "cutoff_date": cutoff_date,
            "listed_count": len(recordings),
            "new_candidates": len(matched_here),
            "skipped": dict(skipped_counts),
        })

    if args.dry_run:
        summary = {
            "dry_run": True,
            "checked_at": cur_cn.isoformat(),
            "disk_free_gb": free_gb,
            "external_running_workers": [{"pid": p, "cmd": a} for p, a in ext_workers],
            "streamers_checked": streamers_checked,
            "pending_new": pending_new,
            "resume_auto_jobs": [str(p) for p in resume_jobs],
            "discover_errors": discover_errors,
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1 if discover_errors else 0

    log(
        f"CHECKED streamers={len(streamers_checked)} new={len(pending_new)} "
        f"resume={len(resume_jobs)} free_gb={free_gb} ext_workers={len(ext_workers)}"
    )

    if not pending_new and not resume_jobs:
        status = {
            "status": "idle_with_errors" if discover_errors else "idle",
            "checked_at": cur_cn.isoformat(),
            "disk_free_gb": free_gb,
            "streamers_checked": streamers_checked,
            "processed_jobs": [],
            "errors": discover_errors,
        }
        atomic_write_json(LAST_STATUS_JSON, status)
        log("IDLE 无需要下载或转写的新切片")
        return 1 if discover_errors else 0

    if free_gb < args.min_free_gb:
        err = f"磁盘可用空间不足：{free_gb} GiB < {args.min_free_gb} GiB，取消本次自动执行"
        log(f"ERROR {err}")
        atomic_write_json(LAST_STATUS_JSON, {
            "status": "aborted_low_disk",
            "checked_at": cur_cn.isoformat(),
            "disk_free_gb": free_gb,
            "pending_new": pending_new,
            "errors": [*discover_errors, err],
        })
        return 1

    if ext_workers and not wait_for_external_workers(args.wait_external_sec):
        atomic_write_json(LAST_STATUS_JSON, {
            "status": "aborted_external_busy",
            "checked_at": cur_cn.isoformat(),
            "disk_free_gb": free_gb,
            "pending_new": pending_new,
            "errors": [*discover_errors, "等待外部流水线超时"],
        })
        return 1

    created_jobs: list[Path] = []
    exec_errors: list[str] = [*discover_errors]

    for item in pending_new:
        job_id = item["job_id"]
        job_dir = JOBS_ROOT / job_id
        cmd = [
            BILI_CLI,
            "discover",
            "--uid",
            item["uid"],
            "--dates",
            item["date"],
            "--replay-ids",
            item["replay_id"],
            "--job-id",
            job_id,
        ]
        log(f"CREATE {job_id} (uid={item['uid']}, replay_id={item['replay_id']}, est={item['duration_est_sec']}s)")
        proc = run_cli_cmd(cmd, timeout=180)
        if proc.returncode != 0 or not (job_dir / "public_plan.json").is_file():
            err = f"创建任务 {job_id} 失败 rc={proc.returncode}: {(proc.stderr or proc.stdout).strip()[:300]}"
            exec_errors.append(err)
            log(f"ERROR {err}")
            continue
        atomic_write_json(job_dir / AUTO_MARKER, {
            "created_by": "auto_daily_sync",
            "created_at": now_cn().isoformat(),
            "uid": item["uid"],
            "streamer_name": item["streamer_name"],
            "replay_id": item["replay_id"],
            "date": item["date"],
            "state": "queued",
        })
        created_jobs.append(job_dir)

    work_jobs: list[Path] = []
    seen_dirs: set[Path] = set()
    for p in [*resume_jobs, *created_jobs]:
        if p not in seen_dirs:
            seen_dirs.add(p)
            work_jobs.append(p)

    # Phase 1: 顺序下载与 WAV 提取
    audio_ready_jobs: list[tuple[Path, str]] = []
    for job_dir in work_jobs:
        plan = load_json(job_dir / "public_plan.json")
        entries = plan.get("entries") or []
        if not entries:
            continue
        rec = str(entries[0]["name"])
        wav_path = job_dir / "analysis" / rec / "audio.wav"
        job_log = job_dir / "job.log"
        if wav_path.is_file():
            log(f"PHASE1 SKIP (audio.wav 已就绪): {job_dir.name}")
            audio_ready_jobs.append((job_dir, rec))
            continue

        log(f"PHASE1 START download/wav: {job_dir.name}")
        proc = run_cli_cmd(
            [
                BILI_CLI,
                "run",
                str(job_dir),
                "--skip-transcribe",
                "--min-free-gb",
                "15",
                "--download-workers",
                str(args.download_workers),
            ],
            log_file=job_log,
        )
        if proc.returncode == 0 and wav_path.is_file():
            log(f"PHASE1 DONE: {job_dir.name}")
            audio_ready_jobs.append((job_dir, rec))
        else:
            err = f"{job_dir.name} Phase1 下载/提音频失败 rc={proc.returncode}"
            exec_errors.append(err)
            log(f"ERROR {err}")
            marker = job_dir / AUTO_MARKER
            if marker.is_file():
                mdata = load_json(marker)
                mdata["state"] = "failed_phase1"
                mdata["updated_at"] = now_cn().isoformat()
                atomic_write_json(marker, mdata)

    # Phase 2: 顺序多进程 CPU 转写 + check + contact-sheet + acoustic
    processed_results: list[dict[str, Any]] = []
    for job_dir, rec in audio_ready_jobs:
        job_log = job_dir / "job.log"
        marker = job_dir / AUTO_MARKER
        log(f"PHASE2 START mp-transcribe (workers={args.cpu_workers}, threads={args.threads}): {job_dir.name}")
        proc_asr = run_cli_cmd(
            [
                BILI_CLI,
                "run",
                str(job_dir),
                "--device",
                "cpu",
                "--cpu-workers",
                str(args.cpu_workers),
                "--threads",
                str(args.threads),
                "--cpu-batch",
                "1",
                "--max-new-tokens",
                "256",
                "--min-free-gb",
                "12",
                "--download-workers",
                str(args.download_workers),
            ],
            log_file=job_log,
        )
        if proc_asr.returncode != 0:
            err = f"{job_dir.name} Phase2 ASR 失败 rc={proc_asr.returncode}"
            exec_errors.append(err)
            log(f"ERROR {err}")
            if marker.is_file():
                mdata = load_json(marker)
                mdata["state"] = "failed_asr"
                mdata["updated_at"] = now_cn().isoformat()
                atomic_write_json(marker, mdata)
            processed_results.append({"job_id": job_dir.name, "recording": rec, "ok": False, "error": err})
            continue

        aux_ok = True
        for subcmd in ("check", "contact-sheet", "acoustic"):
            p_aux = run_cli_cmd([BILI_CLI, subcmd, str(job_dir), rec], log_file=job_log)
            if p_aux.returncode != 0:
                aux_ok = False
                err = f"{job_dir.name} {subcmd} 失败 rc={p_aux.returncode}"
                exec_errors.append(err)
                log(f"WARN {err}")

        ready = is_auto_job_complete(job_dir) and aux_ok
        if marker.is_file():
            mdata = load_json(marker)
            mdata["state"] = "ready_for_review" if ready else "partial_aux"
            mdata["updated_at"] = now_cn().isoformat()
            atomic_write_json(marker, mdata)

        log(f"PHASE2 DONE: {job_dir.name} (ready_for_review={ready})")
        processed_results.append({"job_id": job_dir.name, "recording": rec, "ready_for_review": ready})

    final_free_gb = round(shutil.disk_usage(JOBS_ROOT).free / (1024**3), 2)
    atomic_write_json(LAST_STATUS_JSON, {
        "status": "completed_with_errors" if exec_errors else "completed",
        "checked_at": cur_cn.isoformat(),
        "finished_at": now_cn().isoformat(),
        "disk_free_gb": final_free_gb,
        "streamers_checked": streamers_checked,
        "processed_jobs": processed_results,
        "errors": exec_errors,
    })
    log(f"FINISHED processed={len(processed_results)} errors={len(exec_errors)} disk_free_gb={final_free_gb}")
    return 1 if exec_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
