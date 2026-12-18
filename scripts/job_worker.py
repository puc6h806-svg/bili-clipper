#!/usr/bin/env python3
"""阶段 2-5：录播下载校验、16kHz 单声道 WAV 提取、Qwen3-ASR-0.6B 分窗转写与覆盖核对。

设计严格对齐流程规范：
- 阶段 2（下载与校验）：
  分片并发下载并做 MP4 atoms（moov/moof/mdat）与样本数原子校验；
  样本异常触发独立重抓对比 SHA-256 与全分片解码；
  FFmpeg concat 无损合并为 videos/<recording>.mp4，写入 download_receipt.json
  （含 size、mtime、duration、SHA-256 与 5 点音画抽样解码，明确区分分片完整/抽样解码/全片逐帧解码）。
  同时支持通过 --local-video 导入本地已有 MP4（跳过分片下载直接进入校验与后续流程）。
- 阶段 3（提取音频）：
  FFmpeg 提取 16kHz、单声道、PCM16 WAV（analysis/<recording>/audio.wav），核对音频与原片时长一致。
- 阶段 4（Qwen3-ASR-0.6B 转写）：
  固定 25.0s 窗口、1.5s 重叠（23.5s 步长）；
  优先 GPU + BF16 + batch=8（遇到 OOM 自动减半降批）；
  无可用 GPU 时安全切换至 CPU + float32（可调 --device cpu/cuda/auto 与 --cpu-batch），
  如实记录运行设备、精度、批大小，每窗独立保存 chunks/0000.json 支持断点续传。
- 阶段 5（覆盖核对与汇总）：
  核对预期窗口数、索引连续性、起点 0.0、末窗覆盖原片结尾，生成 coverage_check.json、
  transcript.json 与 transcript.txt。
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime
import gc
import hashlib
import json
import multiprocessing
import os
import pathlib
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
import traceback

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

import av
import numpy as np
import requests
import soundfile as sf

from _paths import get_asr_model_dir, get_root

ROOT = get_root()
DEFAULT_MODEL_PATH = str(get_asr_model_dir(ROOT))
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

WINDOW_SEC = 25.0
OVERLAP_SEC = 1.5
STEP_SEC = 23.5


def atomic_save_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def atomic_save_json(path: pathlib.Path, data: object) -> None:
    atomic_save_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_mp4_atoms(data: memoryview):
    pos = 0
    while pos < len(data):
        if pos + 8 > len(data):
            raise ValueError("atom_header")
        n, t = struct.unpack_from(">I4s", data, pos)
        h = 8
        if n == 1:
            if pos + 16 > len(data):
                raise ValueError("atom_ext_header")
            n = struct.unpack_from(">Q", data, pos + 8)[0]
            h = 16
        if n < h or pos + n > len(data):
            raise ValueError("atom_boundary")
        yield t, data[pos + h : pos + n]
        pos += n


def verify_mp4_segment(path: pathlib.Path, expected_dur: float | None = None) -> dict:
    data = memoryview(path.read_bytes())
    types: set[bytes] = set()
    tracks: dict[int | None, bytes | None] = {}
    counts: collections.Counter[int | None] = collections.Counter()
    for t, b in parse_mp4_atoms(data):
        types.add(t)
        if t == b"moov":
            for k, tr in parse_mp4_atoms(b):
                if k != b"trak":
                    continue
                tid = kind = None
                for z, v in parse_mp4_atoms(tr):
                    if z == b"tkhd":
                        tid = struct.unpack_from(">I", v, 20 if v[0] == 1 else 12)[0]
                    if z == b"mdia":
                        for zz, vv in parse_mp4_atoms(v):
                            if zz == b"hdlr":
                                kind = bytes(vv[8:12])
                tracks[tid] = kind
        if t == b"moof":
            for k, tr in parse_mp4_atoms(b):
                if k != b"traf":
                    continue
                tid = None
                n = 0
                for z, v in parse_mp4_atoms(tr):
                    if z == b"tfhd":
                        tid = struct.unpack_from(">I", v, 4)[0]
                    if z == b"trun":
                        n += struct.unpack_from(">I", v, 4)[0]
                counts[tid] += n

    if not ({b"mdat", b"moof", b"moov"} <= types):
        raise AssertionError("missing_media_atoms")
    v = sum(n for tid, n in counts.items() if tracks.get(tid) == b"vide")
    a = sum(n for tid, n in counts.items() if tracks.get(tid) == b"soun")
    is_tiny_boundary = expected_dur is not None and float(expected_dur) <= 0.1
    if is_tiny_boundary:
        if (v + a) <= 0:
            raise AssertionError("missing_samples")
    elif not (v > 0 and a > 0):
        raise AssertionError("missing_samples")
    return {
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "video_samples": v,
        "audio_samples": a,
    }


def probe_media_av(path: pathlib.Path) -> dict:
    with av.open(str(path)) as c:
        v = c.streams.video[0]
        a = c.streams.audio[0]
        st = path.stat()
        dur = float(c.duration / av.time_base) if c.duration else float(v.duration * v.time_base)
        return {
            "path": str(path),
            "size_bytes": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "duration_sec": dur,
            "width": v.width,
            "height": v.height,
            "fps": float(v.average_rate) if v.average_rate else 0.0,
            "video_codec": v.codec_context.name,
            "audio_codec": a.codec_context.name,
            "audio_rate": a.rate,
        }


def sample_decode_av(video: pathlib.Path, duration_sec: float) -> list[dict]:
    samples = []
    with av.open(str(video)) as c:
        for t in [0.0, duration_sec * 0.25, duration_sec * 0.5, duration_sec * 0.75, max(0.0, duration_sec - 2.0)]:
            c.seek(int(t * av.time_base), backward=True)
            fr = next(c.decode(video=0))
            samples.append({"seek_sec": round(float(t), 3), "frame_sec": fr.time})
    with av.open(str(video)) as c:
        fr_a = next(c.decode(audio=0))
        if fr_a.samples <= 0:
            raise AssertionError("sampled_audio_empty")
    return samples


def run_cmd(args: list[str], log_path: pathlib.Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as f:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=f, stderr=f)
    if r.returncode != 0:
        raise RuntimeError(f"media_command_failed:{log_path.name} (exit={r.returncode})")


def _asr_cpu_worker_proc(
    worker_id: int,
    wav_path: str,
    sr: int,
    ranges: list[tuple[int, int]],
    model_path: str,
    dtype_name: str,
    batch_size: int,
    max_new_tokens: int,
    threads_per_worker: int,
    recording_name: str,
    entry_date: str,
    chunks_dir_str: str,
    task_q,
    result_q,
    stop_event,
) -> None:
    """CPU 多进程转写工作进程，按窗 seek 读取音频并原子保存分片结果。"""
    model = None
    try:
        t_str = str(max(1, int(threads_per_worker)))
        for env_key in (
            "OMP_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "MKL_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
            "NUMEXPR_NUM_THREADS",
        ):
            os.environ[env_key] = t_str
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

        import torch
        from qwen_asr import Qwen3ASRModel

        torch.set_num_threads(max(1, int(threads_per_worker)))
        try:
            torch.set_num_interop_threads(1)
        except RuntimeError:
            pass

        dtype = torch.bfloat16 if dtype_name == "bfloat16" else torch.float32
        model = Qwen3ASRModel.from_pretrained(
            model_path,
            dtype=dtype,
            device_map="cpu",
            attn_implementation="sdpa",
            max_inference_batch_size=batch_size,
            max_new_tokens=max_new_tokens,
        )

        chunks_dir = pathlib.Path(chunks_dir_str)
        with sf.SoundFile(wav_path) as audio_file:
            while not stop_event.is_set():
                try:
                    ids = task_q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if ids is None or stop_event.is_set():
                    break

                batch_audios = []
                for i in ids:
                    a, b = ranges[i]
                    audio_file.seek(a)
                    chunk_audio = audio_file.read(b - a, dtype="float32")
                    if chunk_audio.ndim > 1:
                        chunk_audio = chunk_audio[:, 0]
                    batch_audios.append((chunk_audio, sr))

                res_list = model.transcribe(
                    audio=batch_audios,
                    language="Chinese",
                    return_time_stamps=False,
                )
                if len(res_list) != len(ids):
                    raise AssertionError("batch_result_count_mismatch")

                done_recs: list[dict] = []
                for i, res in zip(ids, res_list):
                    a, b = ranges[i]
                    rec = {
                        "id": f"{recording_name}_{i:04d}",
                        "recording": recording_name,
                        "date": entry_date,
                        "chunk_index": i,
                        "source_start_sec": round(a / sr, 6),
                        "source_end_sec": round(b / sr, 6),
                        "text": res.text,
                        "language": res.language,
                        "timestamp_precision": "25s_audio_window_1.5s_overlap",
                        "human_verified": False,
                    }
                    atomic_save_json(chunks_dir / f"{i:04d}.json", rec)
                    done_recs.append(rec)

                result_q.put(("ok", worker_id, done_recs))
    except Exception as exc:
        stop_event.set()
        result_q.put(("err", worker_id, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"))
    finally:
        if model is not None:
            del model
        gc.collect()
        result_q.put(("done", worker_id, None))


class JobWorker:
    def __init__(
        self,
        job_dir: pathlib.Path,
        device_pref: str = "auto",
        gpu_batch: int = 8,
        cpu_batch: int = 1,
        cpu_threads: int = 0,
        cpu_workers: int = 1,
        download_workers: int = 24,
        min_free_gb: float = 80.0,
        skip_transcribe: bool = False,
        verify_only: bool = False,
        max_new_tokens: int = 512,
    ):
        self.job_dir = job_dir.resolve()
        self.device_pref = device_pref
        self.gpu_batch = gpu_batch
        self.cpu_batch = cpu_batch
        self._explicit_threads = bool(cpu_threads)
        self.cpu_threads = cpu_threads or max(1, os.cpu_count() or 4)
        self.cpu_workers = max(1, int(cpu_workers))
        self.download_workers = download_workers
        self.min_free_gb = min_free_gb
        self.skip_transcribe = skip_transcribe
        self.verify_only = verify_only
        self.max_new_tokens = max(32, int(max_new_tokens))

        self.plan = json.loads((self.job_dir / "inputs.private.json").read_text(encoding="utf-8"))
        self.entries: list[dict] = self.plan["entries"]
        self.lock = threading.RLock()
        self.merge_lock = threading.Lock()
        self.tls = threading.local()
        self.done_event = threading.Event()
        self.started_mono = time.monotonic()
        self.state = {
            "job_id": self.plan.get("job_id", self.job_dir.name),
            "pid": os.getpid(),
            "state": "running",
            "recordings": {},
            "analysis": {},
            "gpt_continuously_watched_video": False,
            "manual_audio_verified": False,
        }

    def update_state(self, name: str, section: str = "recordings", **kwargs) -> None:
        with self.lock:
            self.state[section].setdefault(name, {}).update(kwargs)
            self.state["updated_at"] = datetime.datetime.now(TZ_CN).isoformat()
            self.state["elapsed_sec"] = round(time.monotonic() - self.started_mono, 1)
            atomic_save_json(self.job_dir / "status.json", self.state)

    def _session(self) -> requests.Session:
        if not hasattr(self.tls, "s"):
            s = requests.Session()
            s.trust_env = False
            s.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://live.bilibili.com/"})
            self.tls.s = s
        return self.tls.s

    def _transfer(self, url: str, dest: pathlib.Path, expected_dur: float | None = None) -> dict:
        with self._session().get(url, timeout=(8, 30), stream=True) as r:
            r.raise_for_status()
            expected = int(r.headers.get("Content-Length", "0"))
            beg = time.monotonic()
            n = 0
            with dest.open("wb") as f:
                for chunk in r.iter_content(131072):
                    if chunk:
                        f.write(chunk)
                        n += len(chunk)
                    if time.monotonic() - beg > 150:
                        raise TimeoutError("segment_transfer_deadline")
            if expected and n != expected:
                raise AssertionError(f"http_content_length:{n}!={expected}")
        return verify_mp4_segment(dest, expected_dur=expected_dur)

    def _fetch_segment(self, entry: dict, idx: int) -> dict:
        folder = self.job_dir / "segments" / entry["name"]
        seg_name = f"{entry['sequence_start'] + idx}.mp4"
        p = folder / seg_name
        meta = p.with_suffix(".verified.json")
        partial = p.with_suffix(".partial")
        url = entry["urls"][idx]
        dur = entry["durations"][idx]

        if p.exists() and meta.exists():
            z = json.loads(meta.read_text(encoding="utf-8"))
            if p.stat().st_size == z["bytes"]:
                return z

        errors: list[str] = []
        for attempt in range(6):
            try:
                z = self._transfer(url, partial, expected_dur=dur)
                z.update(index=idx, sequence=entry["sequence_start"] + idx, playlist_duration_sec=dur)
                if z["video_samples"] < max(1, round(dur * 30) - 2) or z["audio_samples"] < max(1, int(dur * 40) - 3):
                    canonical = partial.with_suffix(".refetch")
                    z2 = self._transfer(url, canonical, expected_dur=dur)
                    if z2["sha256"] != z["sha256"]:
                        raise AssertionError("canonical_bytes_changed")
                    with av.open(str(partial)) as c:
                        v = sum(1 for _ in c.decode(video=0)) if z["video_samples"] > 0 else 0
                    with av.open(str(partial)) as c:
                        a = sum(f.samples for f in c.decode(audio=0)) if z["audio_samples"] > 0 else 0
                    is_tiny_boundary = float(dur) <= 0.1
                    if not ((v > 0 or a > 0) if is_tiny_boundary else (v > 0 and a > 0)):
                        raise AssertionError("decoded_empty_after_refetch")
                    z.update(
                        source_timing_exception=True,
                        independent_refetch_match=True,
                        full_segment_decode_passed=True,
                        decoded_video_frames=v,
                        decoded_audio_samples=a,
                    )
                    canonical.unlink(missing_ok=True)
                partial.replace(p)
                atomic_save_json(meta, z)
                return z
            except Exception as ex:
                errors.append(type(ex).__name__)
                if attempt < 5:
                    time.sleep(min(2 * (attempt + 1), 10))
        raise RuntimeError(f"segment_failed:{idx}:{','.join(errors)}")

    def download_recording(self, entry: dict) -> dict:
        name = entry["name"]
        wd = self.job_dir / "records" / name
        wd.mkdir(parents=True, exist_ok=True)
        video = self.job_dir / "videos" / f"{name}.mp4"
        receipt_path = wd / "download_receipt.json"

        # 已有成片与校验回执：验证大小与修改时间一致后直接复用
        if receipt_path.exists() and video.exists():
            rec = json.loads(receipt_path.read_text(encoding="utf-8"))
            st = video.stat()
            if st.st_size == rec["source"]["size_bytes"] and st.st_mtime_ns == rec["source"]["mtime_ns"]:
                self.update_state(name, state="downloaded_verified", source=rec["source"])
                return rec
            raise RuntimeError(f"已有成片与回执不匹配：{video}")

        # 支持本地直接导入 MP4（无分片下载流程）
        if entry.get("local_video_path"):
            src_local = pathlib.Path(entry["local_video_path"]).resolve()
            if not src_local.is_file():
                raise FileNotFoundError(f"本地导入视频不存在：{src_local}")
            self.update_state(name, state="validating_local_video")
            if src_local != video:
                partial = video.with_name(video.stem + ".partial.mp4")
                shutil.copy2(src_local, partial)
                partial.replace(video)
            info = probe_media_av(video)
            samples = sample_decode_av(video, info["duration_sec"])
            rec = {
                "state": "downloaded_verified",
                "source_type": "local_import",
                "source": info,
                "sha256": sha256_file(video),
                "expected_segments": 0,
                "playlist_duration_sec": info["duration_sec"],
                "fragment_media_complete": True,
                "sampled_audio_video_decode_passed": True,
                "full_recording_video_decode_performed": False,
                "video_samples": samples,
            }
            atomic_save_json(receipt_path, rec)
            self.update_state(name, state="downloaded_verified", source=info, sha256=rec["sha256"])
            print("VIDEO_READY", name, round(info["duration_sec"], 3), info["size_bytes"], flush=True)
            return rec

        # 标准 B 站分片下载
        folder = self.job_dir / "segments" / name
        folder.mkdir(parents=True, exist_ok=True)
        total = len(entry["urls"])
        self.update_state(name, state="downloading", completed_segments=0, total_segments=total)
        results: dict[int, dict] = {}
        last_log = 0.0
        total_bytes = 0

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.download_workers) as pool:
            fs = {pool.submit(self._fetch_segment, entry, i): i for i in range(total)}
            for fut in concurrent.futures.as_completed(fs):
                i = fs[fut]
                z = fut.result()
                results[i] = z
                total_bytes += z["bytes"]
                if time.monotonic() - last_log > 15 or len(results) == total:
                    self.update_state(
                        name,
                        state="downloading",
                        completed_segments=len(results),
                        total_segments=total,
                        bytes=total_bytes,
                        percent=round(100 * len(results) / max(1, total), 2),
                    )
                    print("DOWNLOAD", name, len(results), total, round(total_bytes / 1e9, 3), "GB", flush=True)
                    last_log = time.monotonic()

        if len(results) != entry["expected_segments"]:
            raise AssertionError("segments_count_mismatch")

        atomic_save_json(
            wd / "segment_integrity.json",
            {
                "expected": total,
                "verified": len(results),
                "segments": [results[i] for i in range(total)],
                "all_media_atoms_and_samples_verified": True,
                "source_timing_exceptions": sum(bool(x.get("source_timing_exception")) for x in results.values()),
            },
        )
        self.update_state(name, state="waiting_to_merge")

        with self.merge_lock:
            self.update_state(name, state="merging")
            listing = wd / "input.ffconcat"
            lines = ["ffconcat version 1.0"]
            for i, dur in enumerate(entry["durations"]):
                lines.append(f"file '{folder / (str(entry['sequence_start'] + i) + '.mp4')}'")
                lines.append(f"duration {dur}")
            listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

            partial = video.with_name(video.stem + ".partial.mp4")
            if partial.exists() or video.exists():
                raise FileExistsError(f"合并目标已存在：{partial} 或 {video}")

            run_cmd(
                [
                    "ffmpeg", "-hide_banner", "-nostdin", "-n", "-loglevel", "warning", "-stats",
                    "-f", "concat", "-safe", "0", "-i", str(listing),
                    "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1",
                    str(partial),
                ],
                wd / "merge.log",
            )
            info = probe_media_av(partial)
            if abs(info["duration_sec"] - entry["playlist_duration_sec"]) >= 1.0:
                raise AssertionError(f"{name}: duration_mismatch {info['duration_sec']} vs {entry['playlist_duration_sec']}")
            partial.rename(video)
            info = probe_media_av(video)
            self.update_state(name, state="validating")
            samples = sample_decode_av(video, info["duration_sec"])
            rec = {
                "state": "downloaded_verified",
                "source_type": "bili_segments",
                "source": info,
                "sha256": sha256_file(video),
                "expected_segments": total,
                "playlist_duration_sec": entry["playlist_duration_sec"],
                "fragment_media_complete": True,
                "sampled_audio_video_decode_passed": True,
                "full_recording_video_decode_performed": False,
                "video_samples": samples,
            }
            atomic_save_json(receipt_path, rec)
            self.update_state(name, state="downloaded_verified", source=info, sha256=rec["sha256"])
            print("VIDEO_READY", name, round(info["duration_sec"], 3), info["size_bytes"], flush=True)
            return rec

    def _select_device(self) -> tuple[str, str, int, str]:
        """返回 (device_arg, dtype_name, batch_size, mode_label)。"""
        import torch

        if self.device_pref in ("auto", "cuda") and torch.cuda.is_available():
            try:
                used = set(
                    subprocess.check_output(
                        ["nvidia-smi", "--query-compute-apps=gpu_uuid", "--format=csv,noheader"],
                        text=True,
                    ).strip().splitlines()
                )
                rows = subprocess.check_output(
                    ["nvidia-smi", "--query-gpu=uuid,memory.free", "--format=csv,noheader,nounits"],
                    text=True,
                ).splitlines()
                idle = [u.strip() for row in rows for u, free in [row.split(",")] if u.strip() not in used and int(free.strip()) >= 12288]
                if idle:
                    preferred = self.plan.get("preferred_gpu_uuid")
                    chosen = preferred if preferred in idle else idle[0]
                    os.environ["CUDA_VISIBLE_DEVICES"] = chosen
                    return "cuda:0", "bfloat16", self.gpu_batch, f"gpu_bf16({chosen[:16]})"
            except (OSError, subprocess.SubprocessError):
                pass
            if self.device_pref == "cuda":
                raise RuntimeError("已指定 --device cuda，但当前无可用 GPU 或显存不足 12288 MiB")

        if self.device_pref == "cuda":
            raise RuntimeError("已指定 --device cuda，但 torch.cuda.is_available() 为 False")
        return "cpu", "float32", self.cpu_batch, "cpu_float32_fallback"

    @staticmethod
    def verify_transcript_coverage(out_dir: pathlib.Path, total_samples: int, sr: int = 16000) -> dict:
        ranges = [(a, min(total_samples, a + int(round(WINDOW_SEC * sr)))) for a in range(0, total_samples, round(STEP_SEC * sr))]
        chunks_dir = out_dir / "chunks"
        missing: list[int] = []
        records: list[dict] = []
        for idx, (a, b) in enumerate(ranges):
            p = chunks_dir / f"{idx:04d}.json"
            if not p.is_file():
                missing.append(idx)
                continue
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                missing.append(idx)
                continue
            if rec.get("chunk_index") != idx:
                missing.append(idx)
                continue
            records.append(rec)

        duration_sec = total_samples / sr
        starts_at_zero = bool(records) and records[0]["source_start_sec"] == 0.0
        covers_end = bool(records) and abs(records[-1]["source_end_sec"] - duration_sec) < 0.05
        contiguous = len(missing) == 0 and len(records) == len(ranges)
        result = {
            "expected_chunks": len(ranges),
            "completed_chunks": len(records),
            "missing_chunks": missing,
            "contiguous": contiguous,
            "starts_at_zero": starts_at_zero,
            "covers_recording_end": covers_end,
            "window_sec": WINDOW_SEC,
            "overlap_sec": OVERLAP_SEC,
            "step_sec": STEP_SEC,
            "audio_duration_sec": round(duration_sec, 6),
            "passed": bool(contiguous and starts_at_zero and covers_end),
        }
        atomic_save_json(out_dir / "coverage_check.json", result)
        return result

    def _transcribe_cpu_multiprocess(
        self,
        wav: pathlib.Path,
        sr: int,
        ranges: list[tuple[int, int]],
        todo: list[int],
        records: dict[int, dict],
        name: str,
        entry_date: str,
        chunks_dir: pathlib.Path,
        model_path: str,
        dtype_name: str,
        batch_size: int,
    ) -> None:
        actual_workers = min(self.cpu_workers, len(todo))
        threads_per_worker = (
            self.cpu_threads if self._explicit_threads else max(1, (os.cpu_count() or 4) // actual_workers)
        )
        runtime_mode = f"cpu_{dtype_name}_mp(w={actual_workers},t={threads_per_worker})"
        self.update_state(
            "_model",
            section="analysis",
            state="loaded",
            runtime_mode=runtime_mode,
            device="cpu",
            dtype=dtype_name,
            batch_size=batch_size,
            workers=actual_workers,
            threads_per_worker=threads_per_worker,
            model_path=model_path,
        )
        print(
            f"启动多进程 CPU ASR：{model_path} | 模式={runtime_mode} | batch={batch_size} | todo={len(todo)}/{len(ranges)}",
            flush=True,
        )

        ctx = multiprocessing.get_context("spawn")
        task_q = ctx.Queue(maxsize=max(8, actual_workers * 4))
        result_q = ctx.Queue()
        stop_event = ctx.Event()

        batches = [todo[k : k + batch_size] for k in range(0, len(todo), batch_size)]

        def feeder() -> None:
            for item in [*batches, *([None] * actual_workers)]:
                while not stop_event.is_set():
                    try:
                        task_q.put(item, timeout=1.0)
                        break
                    except queue.Full:
                        continue
                if stop_event.is_set():
                    break

        feeder_thread = threading.Thread(target=feeder, daemon=True)
        feeder_thread.start()

        procs = [
            ctx.Process(
                target=_asr_cpu_worker_proc,
                args=(
                    wid,
                    str(wav),
                    sr,
                    ranges,
                    model_path,
                    dtype_name,
                    batch_size,
                    self.max_new_tokens,
                    threads_per_worker,
                    name,
                    entry_date,
                    str(chunks_dir),
                    task_q,
                    result_q,
                    stop_event,
                ),
            )
            for wid in range(actual_workers)
        ]
        for p in procs:
            p.start()

        asr_beg = time.monotonic()
        done_since_start = 0
        finished_workers = 0
        err_msgs: list[str] = []

        try:
            while finished_workers < actual_workers:
                try:
                    kind, wid, payload = result_q.get(timeout=5.0)
                except queue.Empty:
                    if all(not p.is_alive() for p in procs) and result_q.empty():
                        break
                    continue

                if kind == "ok":
                    for rec in payload:
                        records[rec["chunk_index"]] = rec
                        done_since_start += 1
                    elapsed_asr = time.monotonic() - asr_beg
                    sec_per_chunk = elapsed_asr / max(1, done_since_start)
                    self.update_state(
                        name,
                        section="analysis",
                        state="transcribing",
                        completed_chunks=len(records),
                        expected_chunks=len(ranges),
                        source_coverage_sec=max(z["source_end_sec"] for z in records.values()),
                        asr_elapsed_sec=round(elapsed_asr, 2),
                    )
                    print(
                        f"ASR {name} {len(records)}/{len(ranges)} ({elapsed_asr:.1f}s elapsed, {sec_per_chunk:.2f}s/chunk, workers={actual_workers})",
                        flush=True,
                    )
                elif kind == "err":
                    err_msgs.append(f"[worker {wid}] {payload}")
                    stop_event.set()
                    break
                elif kind == "done":
                    finished_workers += 1
        finally:
            stop_event.set()
            for p in procs:
                p.join(timeout=15)
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=5)
            feeder_thread.join(timeout=2)

        if err_msgs:
            raise RuntimeError(f"多进程 ASR 失败：{err_msgs[0]}")
        if len(records) < len(ranges):
            raise RuntimeError(f"多进程 ASR 未完成全部窗口：{len(records)}/{len(ranges)}（疑似子进程异常退出）")

    def analyze_all(self) -> list[str]:
        model = None
        torch_mod = None
        completed: list[str] = []
        device = "cpu"

        try:
            for entry in self.entries:
                name = entry["name"]
                wd = self.job_dir / "records" / name
                rp = wd / "download_receipt.json"

                while not rp.exists():
                    if self.done_event.is_set():
                        self.update_state(name, section="analysis", state="unavailable_download_failed")
                        break
                    time.sleep(2)
                if not rp.exists():
                    continue

                receipt = json.loads(rp.read_text(encoding="utf-8"))
                src = pathlib.Path(receipt["source"]["path"])
                st = src.stat()
                if st.st_size != receipt["source"]["size_bytes"] or st.st_mtime_ns != receipt["source"]["mtime_ns"]:
                    raise AssertionError(f"原片在下载后发生变化：{src}")

                out = self.job_dir / "analysis" / name
                out.mkdir(parents=True, exist_ok=True)
                wav = out / "audio.wav"

                # 阶段 3：提取 16kHz 单声道 PCM16 WAV
                if not wav.exists():
                    self.update_state(name, section="analysis", state="extracting_audio")
                    part = out / "audio.partial.wav"
                    if part.exists():
                        part.unlink()
                    run_cmd(
                        [
                            "ffmpeg", "-hide_banner", "-nostdin", "-n", "-loglevel", "error",
                            "-i", str(src), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000",
                            "-af", "aresample=async=1:first_pts=0", "-c:a", "pcm_s16le", str(part),
                        ],
                        out / "extract.log",
                    )
                    wav_info = sf.info(str(part))
                    if abs(wav_info.duration - receipt["source"]["duration_sec"]) >= 0.3:
                        raise AssertionError(
                            f"提取音频时长偏差过大：{wav_info.duration} vs {receipt['source']['duration_sec']}"
                        )
                    part.rename(wav)
                    print("AUDIO_EXTRACTED", name, round(wav_info.duration, 3), "s", flush=True)

                if self.skip_transcribe:
                    self.update_state(name, section="analysis", state="audio_extracted_only")
                    continue

                wav_info = sf.info(str(wav))
                if wav_info.samplerate != 16000 or wav_info.channels != 1:
                    raise AssertionError(f"audio.wav 格式不合要求：sr={wav_info.samplerate}, ch={wav_info.channels}")
                sr = wav_info.samplerate
                N = wav_info.frames
                ranges = [(a, min(N, a + int(round(WINDOW_SEC * sr)))) for a in range(0, N, round(STEP_SEC * sr))]
                chunks_dir = out / "chunks"
                chunks_dir.mkdir(exist_ok=True)

                if (out / "transcript.json").is_file() and (out / "transcript.txt").is_file():
                    cov = self.verify_transcript_coverage(out, N, sr)
                    if cov["passed"]:
                        completed.append(name)
                        self.update_state(
                            name, section="analysis", state="transcribed",
                            completed_chunks=cov["completed_chunks"], expected_chunks=cov["expected_chunks"],
                        )
                        continue

                if self.verify_only:
                    cov = self.verify_transcript_coverage(out, N, sr)
                    self.update_state(name, section="analysis", state="verified_incomplete" if not cov["passed"] else "transcribed", **cov)
                    continue

                records: dict[int, dict] = {}
                todo: list[int] = []
                for i in range(len(ranges)):
                    p = chunks_dir / f"{i:04d}.json"
                    if p.is_file():
                        try:
                            rec = json.loads(p.read_text(encoding="utf-8"))
                            if rec.get("chunk_index") == i:
                                records[i] = rec
                                continue
                        except Exception:
                            pass
                    todo.append(i)

                use_mp_cpu = False
                if todo and model is None and self.cpu_workers > 1 and len(todo) > 1:
                    if self.device_pref == "cpu":
                        use_mp_cpu = True
                    elif self.device_pref == "auto":
                        use_mp_cpu = self._select_device()[0] == "cpu"

                data = None
                if use_mp_cpu:
                    model_path = self.plan.get("asr_model") or DEFAULT_MODEL_PATH
                    self._transcribe_cpu_multiprocess(
                        wav=wav,
                        sr=sr,
                        ranges=ranges,
                        todo=todo,
                        records=records,
                        name=name,
                        entry_date=entry["date"],
                        chunks_dir=chunks_dir,
                        model_path=model_path,
                        dtype_name="float32",
                        batch_size=self.cpu_batch,
                    )
                else:
                    if todo:
                        data, _ = sf.read(str(wav), dtype="float32")
                        if data.ndim != 1:
                            raise AssertionError(f"audio.wav 格式不合要求：ndim={data.ndim}")
                        if model is None:
                            os.environ["OMP_NUM_THREADS"] = str(self.cpu_threads)
                            os.environ["OPENBLAS_NUM_THREADS"] = str(self.cpu_threads)
                            os.environ["MKL_NUM_THREADS"] = str(self.cpu_threads)
                            import torch
                            from qwen_asr import Qwen3ASRModel

                            torch_mod = torch
                            torch.set_num_threads(self.cpu_threads)
                            device, dtype_name, batch_size, mode_label = self._select_device()
                            dtype = torch.bfloat16 if dtype_name == "bfloat16" else torch.float32
                            model_path = self.plan.get("asr_model") or DEFAULT_MODEL_PATH
                            if device.startswith("cuda"):
                                torch.cuda.reset_peak_memory_stats()
                            print(f"加载 ASR 模型：{model_path} | 模式={mode_label} | batch={batch_size} | threads={self.cpu_threads}", flush=True)
                            model = Qwen3ASRModel.from_pretrained(
                                model_path,
                                dtype=dtype,
                                device_map=device,
                                attn_implementation="sdpa",
                                max_inference_batch_size=batch_size,
                                max_new_tokens=self.max_new_tokens,
                            )
                            self.update_state(
                                "_model",
                                section="analysis",
                                state="loaded",
                                runtime_mode=mode_label,
                                device=device,
                                dtype=dtype_name,
                                batch_size=batch_size,
                                model_path=model_path,
                            )

                    batch = model.max_inference_batch_size if model is not None else 1
                    cursor = 0
                    asr_beg = time.monotonic()
                    while cursor < len(todo):
                        ids = todo[cursor : cursor + batch]
                        try:
                            res_list = model.transcribe(
                                audio=[(data[ranges[i][0] : ranges[i][1]], sr) for i in ids],
                                language="Chinese",
                                return_time_stamps=False,
                            )
                        except Exception as exc:
                            if torch_mod is not None and isinstance(exc, getattr(torch_mod.cuda, "OutOfMemoryError", ())):
                                if batch <= 1:
                                    raise
                                batch //= 2
                                model.max_inference_batch_size = batch
                                torch_mod.cuda.empty_cache()
                                continue
                            raise

                        if len(res_list) != len(ids):
                            raise AssertionError("batch_result_count_mismatch")

                        for i, res in zip(ids, res_list):
                            a, b = ranges[i]
                            rec = {
                                "id": f"{name}_{i:04d}",
                                "recording": name,
                                "date": entry["date"],
                                "chunk_index": i,
                                "source_start_sec": round(a / sr, 6),
                                "source_end_sec": round(b / sr, 6),
                                "text": res.text,
                                "language": res.language,
                                "timestamp_precision": "25s_audio_window_1.5s_overlap",
                                "human_verified": False,
                            }
                            atomic_save_json(chunks_dir / f"{i:04d}.json", rec)
                            records[i] = rec

                        cursor += len(ids)
                        elapsed_asr = time.monotonic() - asr_beg
                        extra = {}
                        if device.startswith("cuda") and torch_mod is not None:
                            extra["gpu_peak_reserved_bytes"] = torch_mod.cuda.max_memory_reserved()
                        self.update_state(
                            name,
                            section="analysis",
                            state="transcribing",
                            completed_chunks=len(records),
                            expected_chunks=len(ranges),
                            source_coverage_sec=max(z["source_end_sec"] for z in records.values()),
                            asr_elapsed_sec=round(elapsed_asr, 2),
                            **extra,
                        )
                        print(
                            f"ASR {name} {len(records)}/{len(ranges)} ({round(elapsed_asr, 1)}s elapsed)",
                            flush=True,
                        )

                cov = self.verify_transcript_coverage(out, N, sr)
                if not cov["passed"]:
                    raise RuntimeError(f"{name} 覆盖核对失败：{cov}")

                ordered_chunks = [records[i] for i in range(len(ranges))]
                transcript = {
                    "recording": name,
                    "date": entry["date"],
                    "title": entry.get("title", ""),
                    "session_start_local": entry.get("session_start_local", ""),
                    "model": self.plan.get("asr_model") or DEFAULT_MODEL_PATH,
                    "runtime": self.state.get("analysis", {}).get("_model", {}),
                    "source": receipt,
                    "chunks": ordered_chunks,
                    "window_sec": WINDOW_SEC,
                    "overlap_sec": OVERLAP_SEC,
                    "step_sec": STEP_SEC,
                    "vocal_separation_performed": False,
                    "audio_listened_to_by_gpt": False,
                    "continuous_video_input_to_gpt": False,
                    "human_verified": False,
                    "source_duration_sec": N / sr,
                }
                atomic_save_json(out / "transcript.json", transcript)
                txt_lines = [
                    f"[{x['id']} {x['source_start_sec']}-{x['source_end_sec']}] {x['text']}"
                    for x in ordered_chunks
                ]
                atomic_save_text(out / "transcript.txt", "\n".join(txt_lines) + "\n")
                atomic_save_json(out / "source.json", receipt)
                completed.append(name)
                self.update_state(
                    name,
                    section="analysis",
                    state="transcribed",
                    completed_chunks=len(ordered_chunks),
                    expected_chunks=len(ranges),
                    transcript=str(out / "transcript.json"),
                )
                if data is not None:
                    del data
                gc.collect()
                print("TRANSCRIBED", name, len(ordered_chunks), "chunks", flush=True)
            return completed
        finally:
            if model is not None:
                del model
            gc.collect()
            if torch_mod is not None and device.startswith("cuda"):
                torch_mod.cuda.empty_cache()

    def run(self) -> int:
        for folder in ("videos", "records", "segments", "analysis", "reports"):
            (self.job_dir / folder).mkdir(exist_ok=True)
        free_gb = shutil.disk_usage(self.job_dir).free / (1024 ** 3)
        if not self.verify_only and free_gb <= self.min_free_gb:
            raise RuntimeError(
                f"可用磁盘空间不足：{free_gb:.1f} GiB <= 门禁 {self.min_free_gb:.1f} GiB（可挂大盘或通过 --min-free-gb 调整）"
            )

        atomic_save_json(
            self.job_dir / "public_plan.json",
            {k: v for k, v in self.plan.items() if k != "entries"}
            | {"entries": [{k: v for k, v in e.items() if k not in ("urls", "durations")} for e in self.entries]},
        )

        failures: list[dict] = []
        results: list[dict] = []
        if not self.entries:
            raise ValueError("inputs.private.json 中没有任何待处理场次")

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as a_pool, \
             concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(self.entries))) as d_pool:
            a_fut = a_pool.submit(self.analyze_all)
            d_futs = {d_pool.submit(self.download_recording, e): e for e in self.entries}
            for f in concurrent.futures.as_completed(d_futs):
                e = d_futs[f]
                try:
                    results.append(f.result())
                except Exception as ex:
                    failures.append({"recording": e["name"], "error": f"{type(ex).__name__}: {ex}"})
                    self.update_state(e["name"], state="failed", error=f"{type(ex).__name__}: {ex}")
                    print("DOWNLOAD_FAILED", e["name"], type(ex).__name__, ex, flush=True)
            self.done_event.set()

            try:
                transcribed = a_fut.result()
            except Exception as ex:
                transcribed = []
                failures.append({"phase": "transcription", "error": f"{type(ex).__name__}: {ex}"})
                self.update_state("_model", section="analysis", state="failed", error=f"{type(ex).__name__}: {ex}")
                print("ASR_FAILED", type(ex).__name__, ex, flush=True)

        with self.lock:
            if self.skip_transcribe:
                final_state = "audio_ready" if len(results) == len(self.entries) and not failures else "partial"
            elif len(results) == len(self.entries) and len(transcribed) == len(self.entries) and not failures:
                final_state = "transcription_ready_for_gpt_review"
            else:
                final_state = "partial"
            self.state["state"] = final_state
            self.state["failures"] = failures
            self.state["completed_recordings"] = len(results)
            self.state["transcribed_recordings"] = len(transcribed)
            self.state["elapsed_sec"] = round(time.monotonic() - self.started_mono, 2)
            atomic_save_json(self.job_dir / "status.json", self.state)
            atomic_save_json(
                self.job_dir / "download_manifest.json",
                {
                    "state": "complete" if len(results) == len(self.entries) else "partial",
                    "requested_dates": self.plan.get("requested_dates", []),
                    "downloaded": results,
                    "failures": failures,
                },
            )
            atomic_save_json(self.job_dir / "stage_complete.json", self.state)

        print("PIPELINE_STAGE_COMPLETE", self.state["state"], flush=True)
        return 0 if not failures else 1


def create_local_import_job(
    video_paths: list[str],
    job_dir: pathlib.Path,
    asr_model: str,
) -> pathlib.Path:
    if job_dir.exists():
        raise FileExistsError(f"任务目录已存在：{job_dir}")
    job_dir.mkdir(parents=True, mode=0o700)
    entries = []
    today = datetime.datetime.now(TZ_CN).date().isoformat()
    for idx, vp in enumerate(video_paths):
        p = pathlib.Path(vp).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"本地视频文件不存在：{p}")
        name = p.stem if len(video_paths) == 1 else f"{p.stem}_{idx+1}"
        entries.append({
            "name": name,
            "date": today,
            "title": p.name,
            "session_start_local": datetime.datetime.now(TZ_CN).isoformat(),
            "local_video_path": str(p),
        })
    plan = {
        "job_id": job_dir.name,
        "requested_dates": [today],
        "not_found_dates": [],
        "created_at": datetime.datetime.now(TZ_CN).isoformat(),
        "asr_model": asr_model,
        "entries": entries,
    }
    atomic_save_json(job_dir / "inputs.private.json", plan)
    return job_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="执行录播下载校验、WAV 提取与 Qwen3-ASR-0.6B 分窗转写")
    ap.add_argument("job_dir", nargs="?", help="任务目录（含 inputs.private.json）")
    ap.add_argument("--local-video", nargs="+", help="直接从本地 MP4 导入新建任务并跑完整流程")
    ap.add_argument("--job-id", default=None, help="配合 --local-video 使用的任务 ID")
    ap.add_argument("--jobs-root", default=str(ROOT / "jobs"))
    ap.add_argument("--asr-model", default=DEFAULT_MODEL_PATH)
    ap.add_argument("--device", choices=["auto", "cuda", "cpu"], default="auto")
    ap.add_argument("--gpu-batch", type=int, default=8)
    ap.add_argument("--cpu-batch", type=int, default=1)
    ap.add_argument("--cpu-workers", type=int, default=1, help="CPU 多进程并行 worker 数（默认 1，多核推荐 2~4）")
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--download-workers", type=int, default=24)
    ap.add_argument("--min-free-gb", type=float, default=80.0)
    ap.add_argument("--skip-transcribe", action="store_true", help="仅下载校验并提取 audio.wav，暂不运行 ASR")
    ap.add_argument("--verify-only", action="store_true", help="仅核对已有转写窗口覆盖完整性")
    ap.add_argument("--max-new-tokens", type=int, default=512, help="单窗 ASR 最大生成 token 数")
    args = ap.parse_args(argv)

    if args.local_video:
        jid = args.job_id or f"local_{datetime.datetime.now(TZ_CN).strftime('%Y%m%d_%H%M%S')}"
        job_dir = create_local_import_job(args.local_video, pathlib.Path(args.jobs_root) / jid, args.asr_model)
    elif args.job_dir:
        job_dir = pathlib.Path(args.job_dir)
    else:
        ap.error("请提供 job_dir 或 --local-video")

    worker = JobWorker(
        job_dir=job_dir,
        device_pref=args.device,
        gpu_batch=args.gpu_batch,
        cpu_batch=args.cpu_batch,
        cpu_threads=args.threads,
        cpu_workers=args.cpu_workers,
        download_workers=args.download_workers,
        min_free_gb=args.min_free_gb,
        skip_transcribe=args.skip_transcribe,
        verify_only=args.verify_only,
        max_new_tokens=args.max_new_tokens,
    )
    return worker.run()


if __name__ == "__main__":
    raise SystemExit(main())
