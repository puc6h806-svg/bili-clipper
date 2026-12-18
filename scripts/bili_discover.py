#!/usr/bin/env python3
"""阶段 1：B站直播回放登录校验、场次查询与分片清单准备。

对齐流程：
1. 查询 B 站回放列表（GetOtherSliceList），按北京时间（UTC+8）开播日期归类，
   正确处理跨夜场（按开播日期归属）与同日多场（YYYY-MM-DD、YYYY-MM-DD_2...）。
2. 拉取回放流（GetUserSliceStream）与 m3u8 分片列表，校验非加密且完整（#EXT-X-ENDLIST）。
3. 输出任务目录：
   - inputs.private.json（0600 权限，含分片 URL，供 job_worker.py 下载）
   - public_plan.json（去敏公开计划，不含 URL/Cookie）
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

import requests

from _paths import get_asr_model_dir, get_root

ROOT = get_root()
SECRETS_DIR = ROOT / ".secrets"
DEFAULT_COOKIE_FILE = SECRETS_DIR / "bili.cookie"
DEFAULT_MODEL_PATH = str(get_asr_model_dir(ROOT))
TZ_CN = datetime.timezone(datetime.timedelta(hours=8))


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".partial")
    tmp.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    tmp.replace(path)
    if mode is not None:
        os.chmod(path, mode)


def atomic_write_json(path: Path, data: object, mode: int | None = None) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=mode)


def load_cookie(cookie_file: Path | None) -> str:
    env_cookie = os.environ.get("BILI_COOKIE", "").strip()
    if env_cookie:
        return env_cookie
    path = cookie_file or DEFAULT_COOKIE_FILE
    if not path.is_file():
        raise FileNotFoundError(
            f"未找到 B 站 Cookie 文件：{path}。请先执行 login-qr 扫码登录，或设置 BILI_COOKIE / --cookie-file。"
        )
    cookie = path.read_text(encoding="utf-8-sig").strip()
    if not cookie:
        raise ValueError(f"Cookie 文件为空：{path}")
    return cookie


def build_api_session(cookie: str) -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({
        "Cookie": cookie,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://live.bilibili.com/web-cut/index.html",
    })
    return s


def build_media_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False
    s.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Referer": "https://live.bilibili.com/",
    })
    return s


def cmd_login_qr(args: argparse.Namespace) -> int:
    import qrcode

    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    cookie_path = Path(args.cookie_file) if args.cookie_file else DEFAULT_COOKIE_FILE
    qr_path = SECRETS_DIR / "login_qrcode.png"

    s = requests.Session()
    s.trust_env = False
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com/",
    })

    r = s.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate", timeout=20, allow_redirects=False)
    r.raise_for_status()
    j = r.json()
    if j.get("code") != 0:
        raise RuntimeError(f"生成登录二维码失败：{j}")
    data = j["data"]
    url = data["url"]
    if urllib.parse.urlparse(url).hostname not in {"passport.bilibili.com", "account.bilibili.com"}:
        raise ValueError(f"二维码域名异常：{url}")

    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.make(fit=True)
    qr.make_image().save(qr_path)
    print(f"二维码图片已保存至：{qr_path}", flush=True)
    qr.print_ascii(invert=True)
    print("请使用 B 站手机客户端扫码确认登录（超时约 180 秒）...", flush=True)

    last_code = None
    for _ in range(60):
        time.sleep(3)
        pr = s.get(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
            params={"qrcode_key": data["qrcode_key"]},
            timeout=15,
            allow_redirects=False,
        )
        pr.raise_for_status()
        pj = pr.json()
        if pj.get("code") != 0:
            continue
        code = pj["data"]["code"]
        if code != last_code:
            msg = {
                86101: "等待扫码",
                86090: "已扫码，等待手机确认",
                86038: "二维码已过期",
                0: "已确认登录，正在校验会话",
            }.get(code, f"登录状态码={code}")
            print(msg, flush=True)
            last_code = code
        if code == 86038:
            return 2
        if code != 0:
            continue

        cookies = {c.name: c.value for c in s.cookies}
        cookies.update({c.name: c.value for c in pr.cookies})
        needed = ["SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"]
        cookie_str = "; ".join(f"{k}={cookies[k]}" for k in needed if k in cookies)
        if not cookies.get("SESSDATA"):
            raise RuntimeError("登录成功回调中缺少 SESSDATA")

        s.headers["Cookie"] = cookie_str
        nav = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=20).json()
        if nav.get("code") != 0 or not nav.get("data", {}).get("isLogin"):
            raise RuntimeError(f"Cookie 会话校验失败：{nav.get('message')}")
        atomic_write_text(cookie_path, cookie_str + "\n", mode=0o600)
        uname = nav["data"].get("uname", "")
        print(f"登录成功（{uname}），Cookie 已安全保存至 {cookie_path} (0600)", flush=True)
        return 0

    print("扫码超时（二维码已过期）。", file=sys.stderr)
    return 2


def query_slice_api(session: requests.Session, endpoint: str, **params) -> dict:
    url = "https://api.live.bilibili.com/xlive/web-room/v1/videoService/" + endpoint
    r = session.get(url, params=params, timeout=25, allow_redirects=False)
    if not 200 <= r.status_code < 300:
        raise RuntimeError(f"{endpoint} HTTP {r.status_code}")
    return r.json()


def parse_m3u8(media: requests.Session, stream_url: str) -> tuple[list[str], list[float], int]:
    if urllib.parse.urlsplit(stream_url).scheme not in ("http", "https"):
        raise ValueError(f"非法流地址协议：{stream_url}")
    r = media.get(stream_url, timeout=30)
    r.raise_for_status()
    text = r.content.decode("utf-8-sig")
    if "#EXT-X-ENDLIST" not in text:
        raise ValueError("m3u8 缺少 #EXT-X-ENDLIST（可能尚未封片或为进行中直播流）")
    if "#EXT-X-KEY:" in text or "#EXT-X-MAP:" in text:
        raise ValueError("暂不支持带 #EXT-X-KEY 或 #EXT-X-MAP 的加密/fMP4 清单")

    seq = 0
    durations: list[float] = []
    urls: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            durations.append(float(line.split(":", 1)[1].split(",", 1)[0]))
        elif line and not line.startswith("#"):
            urls.append(urllib.parse.urljoin(r.url, line))

    if not urls or len(urls) != len(durations):
        raise ValueError(f"m3u8 分片数与时长数不匹配：urls={len(urls)}, durations={len(durations)}")
    if not all(urllib.parse.urlsplit(u).scheme in ("http", "https") for u in urls):
        raise ValueError("m3u8 中存在非法分片地址")
    return urls, durations, seq


def fetch_replay_rows(api: requests.Session, uid: str, earliest_ts: int | None, max_pages: int = 10) -> list[dict]:
    rows: list[dict] = []
    for page in range(1, max_pages + 1):
        j = query_slice_api(api, "GetOtherSliceList", live_uid=uid, page=page, page_size=100)
        if j.get("code") != 0:
            raise RuntimeError(f"GetOtherSliceList 失败：code={j.get('code')}, message={j.get('message')}")
        data = j.get("data") or {}
        batch = data.get("replay_info") or []
        rows.extend(batch)
        if not batch:
            break
        if earliest_ts is not None and min(int(x["start_time"]) for x in batch) < earliest_ts:
            break
        total_count = (data.get("pagination") or {}).get("total_count")
        if total_count is not None and len(rows) >= int(total_count):
            break
        if len(batch) < 100:
            break
    return rows


def cmd_discover(args: argparse.Namespace) -> int:
    cookie = load_cookie(Path(args.cookie_file) if args.cookie_file else None)
    api = build_api_session(cookie)
    media = build_media_session()

    wanted_dates = sorted(set(args.dates)) if args.dates else []
    wanted_replay_ids = {str(x) for x in (args.replay_ids or []) if str(x).strip()}
    earliest_ts = None
    if wanted_dates:
        y, m, d = (int(x) for x in wanted_dates[0].split("-"))
        earliest_ts = int(datetime.datetime(y, m, d, tzinfo=TZ_CN).timestamp())

    rows = fetch_replay_rows(api, args.uid, earliest_ts=earliest_ts, max_pages=args.max_pages)

    seen_ids: set[str] = set()
    normalized: list[dict] = []
    for row in sorted(rows, key=lambda x: int(x["start_time"])):
        rid = str(row["replay_id"])
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        st = datetime.datetime.fromtimestamp(int(row["start_time"]), TZ_CN)
        et = datetime.datetime.fromtimestamp(int(row["end_time"]), TZ_CN)
        start_date = st.date().isoformat()
        end_date = et.date().isoformat()
        cross_night = start_date != end_date
        normalized.append({
            "replay_id": rid,
            "live_key": row.get("live_key"),
            "start_time": int(row["start_time"]),
            "end_time": int(row["end_time"]),
            "date": start_date,
            "end_date": end_date,
            "cross_night": cross_night,
            "session_start_local": st.isoformat(),
            "session_end_local": et.isoformat(),
            "duration_est_sec": int(row["end_time"]) - int(row["start_time"]),
            "title": row.get("title") or row.get("live_title") or "",
        })

    counts_by_date: dict[str, int] = {}
    for item in normalized:
        occ = counts_by_date.get(item["date"], 0) + 1
        counts_by_date[item["date"]] = occ
        item["occurrence_in_date"] = occ

    if wanted_replay_ids:
        selected = [
            x for x in normalized
            if x["replay_id"] in wanted_replay_ids and (not wanted_dates or x["date"] in wanted_dates)
        ]
    elif wanted_dates:
        selected = [x for x in normalized if x["date"] in wanted_dates]
    else:
        selected = normalized[-args.limit :]

    entries: list[dict] = []
    for item in selected:
        occurrence = int(item["occurrence_in_date"])
        name = item["date"] if occurrence == 1 else f"{item['date']}_{occurrence}"
        entry = {
            "name": name,
            "date": item["date"],
            "end_date": item["end_date"],
            "cross_night": item["cross_night"],
            "occurrence_in_date": occurrence,
            "replay_id": item["replay_id"],
            "title": item["title"],
            "session_start_local": item["session_start_local"],
            "session_end_local": item["session_end_local"],
        }

        if args.list_only:
            entry["duration_est_sec"] = item["duration_est_sec"]
            entry["state"] = "listed"
            entries.append(entry)
            continue

        try:
            sj = query_slice_api(
                api,
                "GetUserSliceStream",
                live_uid=args.uid,
                live_key=item["live_key"],
                start_time=item["start_time"],
                end_time=item["end_time"],
            )
            streams = (sj.get("data") or {}).get("list") or []
            if sj.get("code") != 0 or not streams:
                entry.update(state="no_stream", api_code=sj.get("code"), api_message=sj.get("message"))
            elif len(streams) != 1:
                if not getattr(args, "pick_main_stream", False):
                    entry.update(state="unsupported_multiple_streams", stream_count=len(streams))
                else:
                    parsed = []
                    for idx, st in enumerate(streams):
                        u, d, sq = parse_m3u8(media, st["stream"])
                        parsed.append((idx, st, u, d, sq, sum(d)))
                    best_idx, best_st, best_urls, best_durs, best_seq, best_dur_sum = max(
                        parsed, key=lambda x: (x[5], len(x[2]))
                    )
                    dropped = [
                        {
                            "index": idx,
                            "segments": len(u),
                            "duration_sec": round(d_sum, 3),
                            "start_time": st.get("start_time"),
                            "end_time": st.get("end_time"),
                        }
                        for idx, st, u, _d, _sq, d_sum in parsed
                        if idx != best_idx
                    ]
                    entry.update(
                        state="queued",
                        expected_segments=len(best_urls),
                        playlist_duration_sec=round(best_dur_sum, 6),
                        sequence_start=best_seq,
                        urls=best_urls,
                        durations=best_durs,
                        stream_count=len(streams),
                        picked_stream_index=best_idx,
                        picked_stream_start_local=(
                            datetime.datetime.fromtimestamp(int(best_st["start_time"]), TZ_CN).isoformat()
                            if best_st.get("start_time") is not None else None
                        ),
                        picked_stream_end_local=(
                            datetime.datetime.fromtimestamp(int(best_st["end_time"]), TZ_CN).isoformat()
                            if best_st.get("end_time") is not None else None
                        ),
                        dropped_streams=dropped,
                    )
            else:
                urls, durations, seq = parse_m3u8(media, streams[0]["stream"])
                entry.update(
                    state="queued",
                    expected_segments=len(urls),
                    playlist_duration_sec=round(sum(durations), 6),
                    sequence_start=seq,
                    urls=urls,
                    durations=durations,
                )
        except Exception as exc:
            entry.update(state="playlist_unavailable", reason=f"{type(exc).__name__}: {exc}")
        entries.append(entry)

    if args.list_only:
        print(json.dumps({"uid": args.uid, "count": len(entries), "recordings": entries}, ensure_ascii=False, indent=2))
        return 0

    queued = [e for e in entries if e.get("state") == "queued"]
    unavailable = [{k: v for k, v in e.items() if k not in ("urls", "durations")} for e in entries if e.get("state") != "queued"]
    not_found_dates = [d for d in wanted_dates if not any(e["date"] == d for e in entries)]

    job_id = args.job_id or f"replays_{datetime.datetime.now(TZ_CN).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    job_dir = Path(args.jobs_root) / job_id
    if job_dir.exists():
        raise FileExistsError(f"任务目录已存在，为防覆盖请换新 job-id：{job_dir}")

    job_dir.mkdir(parents=True, mode=0o700)
    os.chmod(job_dir, 0o700)

    created_at = datetime.datetime.now(TZ_CN).isoformat()
    inputs_private = {
        "job_id": job_id,
        "live_uid": args.uid,
        "requested_dates": wanted_dates,
        "not_found_dates": not_found_dates,
        "unavailable_entries": unavailable,
        "created_at": created_at,
        "asr_model": args.asr_model,
        "entries": queued,
    }
    public_plan = {
        "job_id": job_id,
        "live_uid": args.uid,
        "requested_dates": wanted_dates,
        "not_found_dates": not_found_dates,
        "unavailable_entries": unavailable,
        "created_at": created_at,
        "asr_model": args.asr_model,
        "entries": [{k: v for k, v in e.items() if k not in ("urls", "durations")} for e in queued],
    }

    atomic_write_json(job_dir / "inputs.private.json", inputs_private, mode=0o600)
    atomic_write_json(job_dir / "public_plan.json", public_plan, mode=0o644)

    print(json.dumps({
        "job_id": job_id,
        "job_dir": str(job_dir),
        "queued_recordings": len(queued),
        "unavailable_recordings": len(unavailable),
        "not_found_dates": not_found_dates,
        "total_segments": sum(e["expected_segments"] for e in queued),
        "total_duration_sec": round(sum(e["playlist_duration_sec"] for e in queued), 2),
    }, ensure_ascii=False, indent=2))
    return 0 if queued else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="B站直播回放登录、场次核对与 m3u8 清单发现")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_qr = sub.add_parser("login-qr", help="通过 B 站二维码扫码登录并保存 Cookie (0600)")
    p_qr.add_argument("--cookie-file", default=str(DEFAULT_COOKIE_FILE))

    p_disc = sub.add_parser("discover", help="查询回放列表与跨夜/多场切分，生成任务计划")
    p_disc.add_argument("--uid", required=True, help="主播 live_uid")
    p_disc.add_argument("--dates", nargs="*", help="指定开播日期 YYYY-MM-DD（可多个）")
    p_disc.add_argument("--replay-ids", nargs="*", help="仅处理指定的 replay_id（可多个，避免同日多场重复拉取）")
    p_disc.add_argument("--limit", type=int, default=10, help="未指定 --dates 时最多列出最近几场")
    p_disc.add_argument("--max-pages", type=int, default=10)
    p_disc.add_argument("--list-only", action="store_true", help="仅核对场次列表、跨夜与起止时间，不拉流不建任务")
    p_disc.add_argument("--cookie-file", default=str(DEFAULT_COOKIE_FILE))
    p_disc.add_argument("--jobs-root", default=str(ROOT / "jobs"))
    p_disc.add_argument("--job-id", default=None)
    p_disc.add_argument("--asr-model", default=DEFAULT_MODEL_PATH)
    p_disc.add_argument("--pick-main-stream", action="store_true", help="当单场回放因断流包含多路流时，自动选取总时长最长的主体流并记录被跳过的副段")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "login-qr":
        return cmd_login_qr(args)
    if args.cmd == "discover":
        return cmd_discover(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
