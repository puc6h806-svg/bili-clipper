#!/usr/bin/env python3
"""公网门户 HTTP 200 终验工具：校验健康探针、首页、注册表、指定场次 JSON 与 16 帧缩略图。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _paths import get_root  # noqa: E402

USER_AGENT = "Mozilla/5.0 (compatible; bili-clipper-verifier/1.0)"


def fetch_url(url: str, timeout: float = 20.0, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            headers = {k.lower(): v for k, v in resp.headers.items()}
            body = resp.read() if method != "HEAD" else b""
            return resp.status, headers, body
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}, b""


def verify_session(base_url: str, session_key: str, check_direct_links: bool, timeout: float) -> list[str]:
    failures: list[str] = []
    json_url = f"{base_url}/data/sessions/{session_key}.json"
    st, _, body = fetch_url(json_url, timeout=timeout)
    if st != 200:
        return [f"{json_url} HTTP={st}"]
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        return [f"{json_url} JSON 解析失败: {exc}"]

    meta = payload.get("meta") or {}
    if not meta.get("folder_url"):
        failures.append(f"{session_key}: meta.folder_url 为空")
    cloud_files = payload.get("all_cloud_files") or []
    if not cloud_files:
        failures.append(f"{session_key}: all_cloud_files 为空")

    sheet_url = f"{base_url}/data/sessions/{session_key}_sheet.jpg"
    st_img, hdr_img, img_body = fetch_url(sheet_url, timeout=timeout)
    ctype = hdr_img.get("content-type", "")
    if st_img != 200 or "image/jpeg" not in ctype.lower() or len(img_body) == 0:
        failures.append(f"{sheet_url} 异常: HTTP={st_img}, content-type={ctype!r}, bytes={len(img_body)}")

    if check_direct_links and cloud_files:
        for cf in cloud_files:
            dl = cf.get("download_url") or ""
            if not dl:
                failures.append(f"{session_key}: 文件 {cf.get('name')} 缺少 download_url")
                continue
            code, _, _ = fetch_url(dl, timeout=timeout, method="HEAD")
            if code not in (200, 302, 303):
                failures.append(f"{session_key} 直链 HEAD 异常 ({cf.get('name')}): HTTP={code}")
    return failures


def verify_portal(
    base_url: str,
    job_ids: list[str],
    verify_all: bool = False,
    check_direct_links: bool = False,
    timeout: float = 20.0,
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    failures: list[str] = []

    st_h, _, body_h = fetch_url(f"{base}/_health", timeout=timeout)
    health_data: dict[str, Any] = {}
    if st_h != 200:
        failures.append(f"/_health HTTP={st_h}")
    else:
        try:
            health_data = json.loads(body_h.decode("utf-8"))
            if not health_data.get("ok"):
                failures.append(f"/_health ok 不为 true: {health_data}")
        except Exception as exc:
            failures.append(f"/_health JSON 解析失败: {exc}")

    st_idx, _, body_idx = fetch_url(f"{base}/", timeout=timeout)
    if st_idx != 200 or b"<html" not in body_idx.lower():
        failures.append(f"/ 首页异常: HTTP={st_idx}, bytes={len(body_idx)}")

    st_reg, _, body_reg = fetch_url(f"{base}/data/registry.json", timeout=timeout)
    session_keys_in_reg: list[str] = []
    if st_reg != 200:
        failures.append(f"/data/registry.json HTTP={st_reg}")
    else:
        try:
            reg = json.loads(body_reg.decode("utf-8"))
            for streamer in reg.get("streamers", []):
                for sess in streamer.get("sessions", []):
                    if sess.get("session_key"):
                        session_keys_in_reg.append(str(sess["session_key"]))
        except Exception as exc:
            failures.append(f"/data/registry.json JSON 解析失败: {exc}")

    targets = list(session_keys_in_reg) if verify_all else list(job_ids)
    if not verify_all:
        for jid in job_ids:
            if jid not in session_keys_in_reg and not any(k.startswith(f"{jid}__") for k in session_keys_in_reg):
                failures.append(f"/data/registry.json 未包含目标场次 {jid}")

    verified_sessions: list[str] = []
    for target in targets:
        matched = [k for k in session_keys_in_reg if k == target or k.startswith(f"{target}__")]
        for key in (matched or [target]):
            verified_sessions.append(key)
            failures.extend(verify_session(base, key, check_direct_links=check_direct_links, timeout=timeout))

    return {
        "ok": len(failures) == 0,
        "base_url": base,
        "health": health_data,
        "registry_sessions": len(session_keys_in_reg),
        "verified_sessions": verified_sessions,
        "failure_count": len(failures),
        "failures": failures,
    }


def main(argv: list[str] | None = None) -> int:
    get_root()
    ap = argparse.ArgumentParser(description="对公网门户执行带 User-Agent 的 HTTP 200 及场次完整性验收")
    ap.add_argument(
        "--base-url",
        default=os.environ.get("PORTAL_BASE_URL", "").strip() or None,
        help="公网门户根 URL（默认读取环境变量 PORTAL_BASE_URL）",
    )
    ap.add_argument("--job-id", action="append", default=[], help="待验收的 job_id 或 session_key（可多次指定）")
    ap.add_argument("--all", action="store_true", help="验收 registry.json 中全部场次")
    ap.add_argument("--check-direct-links", action="store_true", help="额外对每条云盘直链执行 HEAD 检查")
    ap.add_argument("--timeout", type=float, default=20.0, help="单请求超时秒数（默认 20）")
    args = ap.parse_args(argv)

    if not args.base_url:
        ap.error("请通过 --base-url 或环境变量 PORTAL_BASE_URL 指定门户根 URL")

    result = verify_portal(
        base_url=args.base_url,
        job_ids=args.job_id,
        verify_all=args.all,
        check_direct_links=args.check_direct_links,
        timeout=args.timeout,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
