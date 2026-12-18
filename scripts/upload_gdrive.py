#!/usr/bin/env python3
"""服务器端 Google Drive 上传脚本：安全收集录播分析与交付产物并上传至 Google Drive。

特性：
1. 默认白名单收集流水线生成的所有文件（reports/、report_assets/、clips/、
   analysis/ 下的 transcript.json / chunks / coverage_check.json / yamnet 结果等，
   以及去敏任务状态与回执 records/）。
2. 强制排除敏感文件（.secrets/、inputs.private.json）及分段缓存（segments/、*.partial）。
3. 默认跳过大体积原始视频与音频（--scope all 或 --include-media 可一并全量备份）。
4. 依托 rclone 实现断点续传、分块大文件传输与幂等增量跳过；上传完成后写出
   reports/delivery/upload_manifest.json 并同步上传清单。
"""
from __future__ import annotations

import argparse
import configparser
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from _paths import find_rclone as _find_rclone, get_root

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
ROOT = get_root()
JOBS_ROOT = ROOT / "jobs"
DEFAULT_CONFIG = ROOT / ".secrets" / "rclone.conf"

FORBIDDEN_PARTS = {".secrets", "segments", "__pycache__"}
FORBIDDEN_NAMES = {"inputs.private.json", "bili.cookie", "rclone.conf"}
FORBIDDEN_SUFFIXES = {".partial", ".tmp"}
MEDIA_SUFFIXES = {".mp4", ".mkv", ".flv", ".mov", ".ts", ".m4s", ".wav", ".aac", ".flac"}


def find_rclone() -> str:
    """定位可用的 rclone 二进制。"""
    return _find_rclone(ROOT)


def human_size(num: int) -> str:
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num} B"


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name == ".secrets":
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)
    if mode is not None:
        os.chmod(path, mode)


def resolve_job_dir(spec: str) -> Path:
    """解析 latest / job_id / 任务目录路径。"""
    if spec == "latest":
        if not JOBS_ROOT.is_dir():
            raise FileNotFoundError(f"任务根目录不存在：{JOBS_ROOT}")
        candidates = [
            p
            for p in JOBS_ROOT.iterdir()
            if p.is_dir() and ((p / "status.json").is_file() or (p / "public_plan.json").is_file())
        ]
        if not candidates:
            raise FileNotFoundError(f"{JOBS_ROOT} 下尚无任何可用任务目录")
        return max(candidates, key=lambda p: p.stat().st_mtime).resolve()

    direct = Path(spec).expanduser()
    if direct.is_dir():
        return direct.resolve()
    under_jobs = JOBS_ROOT / spec
    if under_jobs.is_dir():
        return under_jobs.resolve()
    raise FileNotFoundError(f"未找到任务目录：{spec}")


def is_forbidden_rel(rel: Path) -> bool:
    """拦截任何含密钥、私有流 URL、分段碎片或临时文件的路径。"""
    if any(part in FORBIDDEN_PARTS for part in rel.parts):
        return True
    if rel.name in FORBIDDEN_NAMES:
        return True
    if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
        return True
    return False


def is_media_file(rel: Path) -> bool:
    if rel.parts and rel.parts[0] == "videos":
        return True
    if rel.name == "audio.wav" or rel.suffix.lower() in MEDIA_SUFFIXES:
        return True
    return False


def collect_upload_files(
    job_dir: Path,
    scope: str,
    include_media: bool = False,
    include_chunks: bool = True,
    extra_paths: list[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """按作用域白名单收集待上传文件，同时返回被有意排除的大媒体文件清单。"""
    if scope == "all":
        include_media = True

    seen: set[str] = set()
    selected: list[dict] = []
    skipped_media: list[dict] = []

    if scope == "timeline":
        timeline_candidates = [
            job_dir / "reports" / "delivery" / "话题时间轴.csv",
            job_dir / "reports" / "delivery" / "直播内容详尽总结.md",
            job_dir / "reports" / "delivery" / "直播内容详尽总结.html",
            job_dir / "reports" / "delivery" / "录播分析.md",
            job_dir / "reports" / "delivery" / "录播分析.html",
        ]
        for p in timeline_candidates:
            if p.is_file():
                rel_posix = p.resolve().relative_to(job_dir).as_posix()
                seen.add(rel_posix)
                selected.append({"rel_path": rel_posix, "abs_path": str(p.resolve()), "size_bytes": p.stat().st_size})

        clips_root = job_dir / "reports" / "timeline_clips"
        if clips_root.is_dir():
            for p in sorted(clips_root.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.resolve().relative_to(job_dir)
                if is_forbidden_rel(rel):
                    continue
                if p.suffix.lower() != ".mp4" and p.name != "timeline_clips_manifest.json":
                    continue
                rel_posix = rel.as_posix()
                if rel_posix not in seen:
                    seen.add(rel_posix)
                    selected.append({"rel_path": rel_posix, "abs_path": str(p.resolve()), "size_bytes": p.stat().st_size})

        for folder in ("videos", "analysis"):
            sub = job_dir / folder
            if sub.is_dir():
                for p in sorted(sub.rglob("*")):
                    if not p.is_file():
                        continue
                    try:
                        rel = p.resolve().relative_to(job_dir)
                    except ValueError:
                        continue
                    if not is_forbidden_rel(rel) and is_media_file(rel):
                        rel_posix = rel.as_posix()
                        if not any(x["rel_path"] == rel_posix for x in skipped_media):
                            skipped_media.append({"rel_path": rel_posix, "size_bytes": p.stat().st_size})

        for raw in extra_paths or []:
            cand = Path(raw).expanduser()
            if not cand.is_absolute():
                cand = job_dir / cand
            targets = [cand] if cand.is_file() else (sorted(cand.rglob("*")) if cand.is_dir() else [])
            for p in targets:
                if not p.is_file():
                    continue
                try:
                    rel = p.resolve().relative_to(job_dir)
                except ValueError:
                    continue
                if is_forbidden_rel(rel):
                    continue
                rel_posix = rel.as_posix()
                if rel_posix not in seen:
                    seen.add(rel_posix)
                    selected.append({"rel_path": rel_posix, "abs_path": str(p.resolve()), "size_bytes": p.stat().st_size})

        selected.sort(key=lambda x: x["rel_path"])
        skipped_media.sort(key=lambda x: x["rel_path"])
        return selected, skipped_media

    allowed_roots_by_scope = {
        "delivery": {"reports", "report_assets", "clips"},
        "generated": {"reports", "report_assets", "clips", "analysis", "records"},
        "all": {"reports", "report_assets", "clips", "analysis", "records", "videos"},
    }
    allowed_top_files = {
        "delivery": {"public_plan.json", "status.json", "manifest.json"},
        "generated": {"public_plan.json", "status.json", "launch.json", "manifest.json", "job.log"},
        "all": {"public_plan.json", "status.json", "launch.json", "manifest.json", "job.log"},
    }

    roots = allowed_roots_by_scope[scope]
    top_files = allowed_top_files[scope]
    if include_media:
        roots = roots | {"videos", "analysis"}

    def try_add(path: Path) -> None:
        if not path.is_file():
            return
        try:
            rel = path.resolve().relative_to(job_dir)
        except ValueError:
            return
        if is_forbidden_rel(rel):
            return
        rel_posix = rel.as_posix()
        if rel_posix in seen:
            return

        if scope == "delivery" and rel.parts[0] == "reports":
            # delivery 档仅纳 reports/delivery 和 reports/reviews
            if len(rel.parts) < 2 or rel.parts[1] not in ("delivery", "reviews"):
                return

        if not include_chunks and "chunks" in rel.parts:
            return

        size = path.stat().st_size
        if is_media_file(rel) and not include_media:
            skipped_media.append({"rel_path": rel_posix, "size_bytes": size})
            return

        seen.add(rel_posix)
        selected.append({"rel_path": rel_posix, "abs_path": str(path.resolve()), "size_bytes": size})

    for fname in sorted(top_files):
        try_add(job_dir / fname)

    for folder in sorted(roots):
        sub = job_dir / folder
        if sub.is_dir():
            for p in sorted(sub.rglob("*")):
                try_add(p)

    # 即便在 delivery 模式下，若想附带看看原始视频占用空间，也顺便扫描 videos/audio 作为提示
    if not include_media:
        for folder in ("videos", "analysis"):
            sub = job_dir / folder
            if sub.is_dir():
                for p in sorted(sub.rglob("*")):
                    if not p.is_file():
                        continue
                    try:
                        rel = p.resolve().relative_to(job_dir)
                    except ValueError:
                        continue
                    if not is_forbidden_rel(rel) and is_media_file(rel):
                        rel_posix = rel.as_posix()
                        if not any(x["rel_path"] == rel_posix for x in skipped_media):
                            skipped_media.append({"rel_path": rel_posix, "size_bytes": p.stat().st_size})

    for raw in extra_paths or []:
        cand = Path(raw).expanduser()
        if not cand.is_absolute():
            cand = job_dir / cand
        if cand.is_file():
            try_add(cand)
        elif cand.is_dir():
            for p in sorted(cand.rglob("*")):
                try_add(p)

    selected.sort(key=lambda x: x["rel_path"])
    skipped_media.sort(key=lambda x: x["rel_path"])
    return selected, skipped_media


def parse_rclone_token(raw: str) -> str:
    """从粘贴文本或 rclone authorize 输出中提取规范 JSON token。"""
    cleaned = raw.strip()
    m = re.search(r"\{[\s\S]*\"access_token\"[\s\S]*\}", cleaned)
    payload = m.group(0) if m else cleaned
    parsed = json.loads(payload)
    if not isinstance(parsed, dict) or "access_token" not in parsed:
        raise ValueError("token JSON 格式无效：缺少 access_token 字段")
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def write_rclone_remote_config(
    config_path: Path,
    remote: str,
    *,
    token_json: str | None = None,
    service_account_file: str | None = None,
    team_drive: str | None = None,
    root_folder_id: str | None = None,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> None:
    """安全写入/更新 rclone.conf 指定 remote 节（0600 权限）。"""
    cp = configparser.ConfigParser(interpolation=None)
    if config_path.is_file():
        cp.read(config_path, encoding="utf-8")

    if not cp.has_section(remote):
        cp.add_section(remote)
    sec = cp[remote]
    sec["type"] = "drive"
    sec["scope"] = "drive"
    if token_json:
        sec["token"] = token_json
        sec.pop("service_account_file", None)
    if service_account_file:
        sa_path = str(Path(service_account_file).expanduser().resolve())
        if not Path(sa_path).is_file():
            raise FileNotFoundError(f"Service Account 文件不存在：{sa_path}")
        sec["service_account_file"] = sa_path
        sec.pop("token", None)
    if team_drive:
        sec["team_drive"] = team_drive.strip()
    if root_folder_id:
        sec["root_folder_id"] = root_folder_id.strip()
    if client_id:
        sec["client_id"] = client_id.strip()
    if client_secret:
        sec["client_secret"] = client_secret.strip()

    lines: list[str] = []
    for name in cp.sections():
        lines.append(f"[{name}]")
        for k, v in cp[name].items():
            lines.append(f"{k} = {v}")
        lines.append("")
    atomic_write_text(config_path, "\n".join(lines), mode=0o600)


def check_remote_ready(rclone_bin: str, config_path: Path, remote: str) -> dict:
    """只读检查 remote 鉴权与云盘空间状态（不输出密钥）。"""
    if not config_path.is_file():
        raise FileNotFoundError(
            f"尚未配置 Google Drive 授权文件：{config_path}\n"
            "请先执行 `bili-clipper upload setup --web-auth` 或 `--token-stdin` 完成一次性 OAuth 授权。"
        )
    os.chmod(config_path, 0o600)
    cmd = [rclone_bin, "--config", str(config_path), "about", f"{remote}:", "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"rclone 校验 {remote}: 失败（exit={proc.returncode}）：{err}")
    info = json.loads(proc.stdout)
    return {
        "remote": remote,
        "config_path": str(config_path),
        "total": info.get("total"),
        "used": info.get("used"),
        "free": info.get("free"),
        "trashed": info.get("trashed"),
    }


def cmd_setup(args: argparse.Namespace) -> int:
    rclone_bin = find_rclone()
    cfg = Path(args.config).expanduser().resolve()

    if args.token or args.token_stdin:
        raw = sys.stdin.read() if args.token_stdin else args.token
        token_json = parse_rclone_token(raw)
        write_rclone_remote_config(
            cfg,
            args.remote,
            token_json=token_json,
            root_folder_id=args.root_folder_id,
            client_id=args.client_id,
            client_secret=args.client_secret,
        )
    elif args.service_account:
        write_rclone_remote_config(
            cfg,
            args.remote,
            service_account_file=args.service_account,
            team_drive=args.team_drive,
            root_folder_id=args.root_folder_id,
        )
    elif args.web_auth:
        cmd = [rclone_bin, "authorize", "drive"]
        if args.client_id and args.client_secret:
            cmd.extend([args.client_id.strip(), args.client_secret.strip()])
        cmd.append("--auth-no-open-browser")
        print(
            "正在启动 rclone 无头 OAuth 授权监听 (127.0.0.1:53682)...\n"
            "如果从本机 SSH 连上服务器，请先在本机新开终端建立端口转发：\n"
            "  ssh -L 53682:127.0.0.1:53682 bili-gcp\n"
            "然后点击下方出现 http://127.0.0.1:53682/... 链接在浏览器登录授权。\n",
            flush=True,
        )
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        captured: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            captured.append(line)
            if "access_token" not in line and "refresh_token" not in line:
                print(line, end="", flush=True)
        rc = proc.wait()
        if rc != 0:
            print(f"rclone authorize 失败（exit={rc}）", file=sys.stderr)
            return rc or 1
        token_json = parse_rclone_token("".join(captured))
        write_rclone_remote_config(
            cfg,
            args.remote,
            token_json=token_json,
            root_folder_id=args.root_folder_id,
            client_id=args.client_id,
            client_secret=args.client_secret,
        )
    else:
        print(
            "请指定一种合规授权方式：\n"
            "  1) SSH 端口转发浏览器登录：bili-clipper upload setup --web-auth\n"
            "  2) 粘贴本机 rclone authorize \"drive\" 生成的 token：\n"
            "     bili-clipper upload setup --token-stdin\n"
            "  3) Workspace Shared Drive 服务账号：\n"
            "     bili-clipper upload setup --service-account /path/to/sa.json --team-drive <DRIVE_ID>",
            file=sys.stderr,
        )
        return 2

    info = check_remote_ready(rclone_bin, cfg, args.remote)
    free_str = human_size(info["free"]) if isinstance(info.get("free"), int) else "未知（Workspace/无限或未返回）"
    print(json.dumps({"ok": True, "remote": args.remote, "config_path": str(cfg), "free_human": free_str}, ensure_ascii=False, indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    rclone_bin = find_rclone()
    cfg = Path(args.config).expanduser().resolve()
    info = check_remote_ready(rclone_bin, cfg, args.remote)
    out = dict(info)
    for k in ("total", "used", "free", "trashed"):
        if isinstance(out.get(k), int):
            out[f"{k}_human"] = human_size(out[k])
    print(json.dumps({"ok": True, **out}, ensure_ascii=False, indent=2))
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    job_dir = resolve_job_dir(args.target)
    files, skipped_media = collect_upload_files(
        job_dir,
        scope=args.scope,
        include_media=args.include_media,
        include_chunks=not args.no_chunks,
        extra_paths=args.extra,
    )
    if not files:
        print(f"任务目录 {job_dir} 在 scope={args.scope} 下未找到任何可上传文件。", file=sys.stderr)
        return 1

    if args.scope == "timeline" and not args.dry_run:
        has_csv = any(f["rel_path"].endswith("话题时间轴.csv") for f in files)
        has_mp4 = any(f["rel_path"].startswith("reports/timeline_clips/") and f["rel_path"].endswith(".mp4") for f in files)
        if not has_csv or not has_mp4:
            raise RuntimeError(
                "scope=timeline 要求同时具备最终时间轴 (话题时间轴.csv) 与至少 1 个时间轴切片 (.mp4)；"
                f"当前 has_csv={has_csv}, has_mp4={has_mp4}。请先运行 `bili-clipper report` 和 `bili-clipper split-timeline`。"
            )

    total_bytes = sum(item["size_bytes"] for item in files)
    remote_path = f"{args.remote}:{args.dest_root.strip('/')}/{job_dir.name}" if args.dest_root.strip("/") else f"{args.remote}:{job_dir.name}"

    if args.dry_run and not args.remote_dry_run:
        by_dir: dict[str, dict] = {}
        for f in files:
            top = f["rel_path"].split("/", 1)[0] if "/" in f["rel_path"] else "."
            bucket = by_dir.setdefault(top, {"file_count": 0, "total_bytes": 0})
            bucket["file_count"] += 1
            bucket["total_bytes"] += f["size_bytes"]
        for bucket in by_dir.values():
            bucket["total_human"] = human_size(bucket["total_bytes"])
        preview = {
            "dry_run": True,
            "job_dir": str(job_dir),
            "scope": args.scope,
            "remote_target": remote_path,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "total_human": human_size(total_bytes),
            "summary_by_dir": by_dir,
            "files": [{"rel_path": f["rel_path"], "size_bytes": f["size_bytes"]} for f in files]
            if (args.verbose or len(files) <= 40)
            else f"<已略去 {len(files)} 条明细，加 -v 查看完整列表>",
            "excluded_media_files": [
                {**m, "size_human": human_size(m["size_bytes"])} for m in skipped_media
            ],
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    rclone_bin = find_rclone()
    cfg = Path(args.config).expanduser().resolve()
    about = check_remote_ready(rclone_bin, cfg, args.remote)
    free_bytes = about.get("free")
    if isinstance(free_bytes, int) and total_bytes > free_bytes:
        raise RuntimeError(
            f"Google Drive 剩余空间不足：待传 {human_size(total_bytes)} > 剩余 {human_size(free_bytes)}。"
            "可改用 --scope delivery 或 --no-chunks 缩减体积，或清理云盘空间。"
        )

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".txt", delete=False) as tf:
        tf.write("\n".join(item["rel_path"] for item in files) + "\n")
        filelist_path = Path(tf.name)

    try:
        root_id_flags = ["--drive-root-folder-id", args.root_folder_id.strip()] if args.root_folder_id else []
        if not args.remote_dry_run:
            subprocess.run(
                [rclone_bin, "--config", str(cfg), *root_id_flags, "mkdir", remote_path],
                check=True,
            )

        base_flags = [
            rclone_bin,
            "--config",
            str(cfg),
            *root_id_flags,
            "--transfers",
            str(args.transfers),
            "--checkers",
            "2",
            "--tpslimit",
            "2",
            "--tpslimit-burst",
            "4",
            "--drive-pacer-min-sleep",
            "100ms",
            "--retries",
            "10",
            "--low-level-retries",
            "25",
            "--drive-chunk-size",
            "32M",
            "--stats",
            "30s",
            "--stats-log-level",
            "NOTICE",
        ]
        if args.verbose:
            base_flags.append("-v")
        else:
            base_flags.append("--stats-one-line")

        cmd = [
            *base_flags,
            "copy",
            str(job_dir),
            remote_path,
            "--files-from",
            str(filelist_path),
        ]
        if args.remote_dry_run:
            cmd.append("--dry-run")

        print(
            f"开始{'预检(remote dry-run)' if args.remote_dry_run else '上传'}：{len(files)} 个文件（共 {human_size(total_bytes)}）-> {remote_path}",
            flush=True,
        )
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            return proc.returncode

        if args.remote_dry_run:
            return 0

        manifest_path = job_dir / "reports" / "delivery" / "upload_manifest.json"
        manifest = {
            "uploaded_at": datetime.datetime.now(TZ_CN).isoformat(),
            "job_id": job_dir.name,
            "job_dir": str(job_dir),
            "scope": args.scope,
            "include_media": bool(args.include_media or args.scope == "all"),
            "remote_target": remote_path,
            "root_folder_id": args.root_folder_id or None,
            "file_count": len(files),
            "total_bytes": total_bytes,
            "total_human": human_size(total_bytes),
            "files": [{"rel_path": f["rel_path"], "size_bytes": f["size_bytes"]} for f in files],
            "excluded_media_files": skipped_media,
        }
        atomic_write_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        # 仅非 timeline 模式下将回执同步写入云端对应目录，保持 timeline 云端仅含时间轴与分段视频
        if args.scope != "timeline":
            sync_manifest_cmd = [
                rclone_bin,
                "--config",
                str(cfg),
                *(["--drive-root-folder-id", args.root_folder_id.strip()] if args.root_folder_id else []),
                "copyto",
                str(manifest_path),
                f"{remote_path}/reports/delivery/upload_manifest.json",
            ]
            subprocess.run(sync_manifest_cmd, check=True)

        print(
            json.dumps(
                {
                    "ok": True,
                    "remote_target": remote_path,
                    "uploaded_files": len(files) + 1,
                    "total_human": human_size(total_bytes),
                    "manifest": str(manifest_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        filelist_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bili-clipper upload",
        description="上传服务器生成的录播分析、总结、抽帧与转写产物至 Google Drive",
    )
    ap.add_argument(
        "target",
        nargs="?",
        default="latest",
        help="任务目录/任务名/latest，或特殊动作 setup / check（默认：latest）",
    )
    ap.add_argument(
        "--scope",
        choices=["timeline", "generated", "delivery", "all"],
        default="timeline",
        help="上传作用域（默认 timeline：仅上传最终时间轴报告与按时间轴切分出的片段；另支持 generated/delivery/all）",
    )
    ap.add_argument("--include-media", action="store_true", help="连同 videos/*.mp4 和 audio.wav 一并上传")
    ap.add_argument("--no-chunks", action="store_true", help="跳过 analysis/*/chunks 细粒度分片文件，仅保留汇总 transcript.json")
    ap.add_argument("--extra", nargs="+", default=None, help="追加上传指定文件或目录")
    ap.add_argument("--remote", default=os.environ.get("RCLONE_REMOTE", "gdrive"), help="rclone remote 名称（默认 gdrive）")
    ap.add_argument("--dest-root", default=os.environ.get("GDRIVE_DEST_ROOT", "bili-clipper"), help="Google Drive 目标根目录名称（默认 bili-clipper）")
    ap.add_argument("--root-folder-id", default=(os.environ.get("GDRIVE_ROOT_FOLDER_ID", "").strip() or None), help="可选：直接指定 Google Drive 目标父文件夹 ID")
    ap.add_argument("--config", default=os.environ.get("RCLONE_CONFIG", str(DEFAULT_CONFIG)), help=f"rclone 配置文件路径（默认 {DEFAULT_CONFIG}）")
    ap.add_argument("--transfers", type=int, default=2, help="并发上传连接数（默认 2，避免触发 Drive API 限流）")
    ap.add_argument("--dry-run", action="store_true", help="仅本地清点待上传文件清单与总大小（不要求先完成授权）")
    ap.add_argument("--remote-dry-run", action="store_true", help="连接 rclone 执行真实 --dry-run 预检")
    ap.add_argument("-v", "--verbose", action="store_true", help="输出详细传输日志")

    # setup / check 兼容开关
    ap.add_argument("--setup", action="store_true", help="同 target=setup，配置 Google Drive 授权")
    ap.add_argument("--check", action="store_true", help="同 target=check，校验授权与云盘余量")
    ap.add_argument("--web-auth", action="store_true", help="setup：启动无头 OAuth 监听（配合 ssh -L 53682:127.0.0.1:53682）")
    ap.add_argument("--token", default=None, help="setup：直接传入 rclone authorize \"drive\" 生成的 JSON token")
    ap.add_argument("--token-stdin", action="store_true", help="setup：从标准输入读取 token JSON")
    ap.add_argument("--service-account", default=None, help="setup：使用 Service Account JSON 文件")
    ap.add_argument("--team-drive", default=None, help="setup：可选 Shared Drive ID")
    ap.add_argument("--client-id", default=None, help="setup：自定义 OAuth Client ID")
    ap.add_argument("--client-secret", default=None, help="setup：自定义 OAuth Client Secret")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        if args.setup or args.target == "setup":
            return cmd_setup(args)
        if args.check or args.target == "check":
            return cmd_check(args)
        return cmd_upload(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
