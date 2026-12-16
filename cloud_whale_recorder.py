#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
whaleBuyBotFree 云端只记录器（GitHub Actions）
=============================================
本机心跳新鲜时由 workflow 直接跳过；若本机离线/会话失效，云端每 5 分钟读取
群新消息，把首次出现的 SOL 合约写入：
  - whale_buy_seen.json     云端总去重表
  - whale_buy_pending.json  待本机开机后去重并交给 EGO 打开的队列
  - whale_buy_state.json    last_id / baseline 状态

云端不打开浏览器、不发送群消息。本机恢复后会合并 pending 并补开。

Env:
  TG_API_ID / TG_API_HASH / WHALE_TG_STRING_SESSION
  GITHUB_TOKEN
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from telethon import TelegramClient
from telethon.sessions import StringSession

REPO = "qianjia2021-coder/gmgn-tg-monitor"
GROUP_USERNAME = "whaleBuyBotFree"
BASELINE_LIMIT = 2000
FETCH_LIMIT = 500
LOCAL_HEARTBEAT = "whale_buy_local_heartbeat.txt"
SEEN_PATH = "whale_buy_seen.json"
PENDING_PATH = "whale_buy_pending.json"
STATE_PATH = "whale_buy_state.json"
CLOUD_HEARTBEAT = "whale_buy_cloud_heartbeat.txt"
GH_API = "https://api.github.com"
HEARTBEAT_FRESH_SECONDS = 240

SOL_NATIVE = "So11111111111111111111111111111111111111112"
SOL_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_INDEX = {ch: i for i, ch in enumerate(B58_ALPHABET)}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg), flush=True)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def valid_sol_address(addr: str) -> bool:
    if not addr or not (32 <= len(addr) <= 44):
        return False
    n = 0
    try:
        for ch in addr:
            if ch not in B58_INDEX:
                return False
            n = n * 58 + B58_INDEX[ch]
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
        pad = 0
        for ch in addr:
            if ch == "1":
                pad += 1
            else:
                break
        return len(b"\x00" * pad + raw) == 32
    except Exception:
        return False


def extract_addresses(text):
    if not text:
        return []
    result = []
    for addr in SOL_RE.findall(text):
        if addr == SOL_NATIVE or not valid_sol_address(addr):
            continue
        if addr not in result:
            result.append(addr)
    return result


def message_text(message):
    parts = [getattr(message, "message", "") or ""]
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "rows", []) or []:
        for button in getattr(row, "buttons", []) or []:
            url = getattr(button, "url", None)
            if url:
                parts.append(url)
    return "\n".join(parts)


def gh_headers():
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("缺少 GITHUB_TOKEN")
    return {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "whale-buy-cloud-recorder",
    }


def gh_request(method, path, body=None):
    url = f"{GH_API}{path}"
    data = None
    headers = gh_headers()
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return 404, None
        detail = e.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"GitHub {method} {path} HTTP {e.code}: {detail}")


def read_json_file(path):
    status, data = gh_request("GET", f"/repos/{REPO}/contents/{path}")
    if status == 404 or not isinstance(data, dict):
        return {}, None
    content = base64.b64decode(data.get("content") or "").decode("utf-8")
    try:
        return json.loads(content), data.get("sha")
    except Exception:
        return {}, data.get("sha")


def write_json_file(path, data, sha, message):
    encoded = base64.b64encode(
        json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True).encode("utf-8")
    ).decode("ascii")
    body = {"message": message, "content": encoded, "branch": "main"}
    if sha:
        body["sha"] = sha
    status, resp = gh_request("PUT", f"/repos/{REPO}/contents/{path}", body)
    return (resp or {}).get("content", {}).get("sha") or sha


def write_text_file(path, text, message):
    _, data = gh_request("GET", f"/repos/{REPO}/contents/{path}")
    sha = data.get("sha") if isinstance(data, dict) else None
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    body = {"message": message, "content": encoded, "branch": "main"}
    if sha:
        body["sha"] = sha
    try:
        gh_request("PUT", f"/repos/{REPO}/contents/{path}", body)
    except RuntimeError:
        # SHA 过期时重读一次。
        _, latest = gh_request("GET", f"/repos/{REPO}/contents/{path}")
        if isinstance(latest, dict):
            body["sha"] = latest.get("sha")
        gh_request("PUT", f"/repos/{REPO}/contents/{path}", body)


def local_heartbeat_age():
    """通过 commits API 判断本机心跳文件最后提交时间；失败返回 None。"""
    try:
        url = (f"{GH_API}/repos/{REPO}/commits?path={LOCAL_HEARTBEAT}&per_page=1")
        req = urllib.request.Request(url, headers=gh_headers())
        with urllib.request.urlopen(req, timeout=20) as resp:
            commits = json.loads(resp.read().decode("utf-8"))
        if not commits:
            return None
        ts = commits[0]["commit"]["committer"]["date"]
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return time.time() - dt.timestamp()
    except Exception as e:
        log(f"本机心跳查询失败: {e}")
        return None


async def fetch_messages(client, entity, min_id=0, limit=FETCH_LIMIT):
    messages = []
    async for m in client.iter_messages(entity, min_id=min_id, limit=limit):
        if m and m.id:
            messages.append(m)
    messages.sort(key=lambda m: m.id)
    return messages


def merge_seen(remote, local):
    merged = dict(remote or {})
    merged.update(local or {})
    return merged


def merge_pending(remote, local):
    merged = dict(remote or {})
    merged.update(local or {})
    return merged


async def main():
    age = local_heartbeat_age()
    if age is not None and age < HEARTBEAT_FRESH_SECONDS:
        log(f"本机心跳新鲜（{int(age)}s），云端跳过")
        return

    state, state_sha = read_json_file(STATE_PATH)
    seen, seen_sha = read_json_file(SEEN_PATH)
    pending, pending_sha = read_json_file(PENDING_PATH)
    if not isinstance(state, dict):
        state = {}
    if not isinstance(seen, dict):
        seen = {}
    if not isinstance(pending, dict):
        pending = {}

    last_id = int(state.get("last_id") or 0)
    baseline_done = bool(state.get("baseline_done"))
    log(f"启动：last_id={last_id}, seen={len(seen)}, pending={len(pending)}, baseline={baseline_done}")

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    string_session = os.environ["WHALE_TG_STRING_SESSION"]
    client = TelegramClient(StringSession(string_session), api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("WHALE_TG_STRING_SESSION 未授权")

    entity = await client.get_entity(GROUP_USERNAME)
    new_seen = 0
    new_pending = 0
    scanned = 0

    try:
        if not baseline_done:
            log(f"云端未发现基线状态，扫描最近 {BASELINE_LIMIT} 条建立只记录基线")
            async for m in client.iter_messages(entity, limit=BASELINE_LIMIT):
                if not m or not m.id:
                    continue
                scanned += 1
                last_id = max(last_id, m.id)
                msg_date = m.date.isoformat() if getattr(m, "date", None) else ""
                for addr in extract_addresses(message_text(m)):
                    if addr not in seen:
                        seen[addr] = {
                            "ts": now_str(),
                            "first_msg_id": m.id,
                            "msg_date": msg_date,
                            "source": "cloud_baseline_2000",
                            "baseline": True,
                        }
                        new_seen += 1
            baseline_done = True
            log(f"云端基线完成：{scanned} 条，seen={len(seen)}")
        else:
            messages = await fetch_messages(client, entity, last_id)
            log(f"待处理消息 {len(messages)} 条")
            for m in messages:
                # 长批次期间本机恢复，则立刻停止，避免双端同时推进。
                if m.id % 50 == 0:
                    cur_age = local_heartbeat_age()
                    if cur_age is not None and cur_age < HEARTBEAT_FRESH_SECONDS:
                        log(f"处理到 #{m.id} 时发现本机恢复（{int(cur_age)}s），停止云端推进")
                        break

                last_id = max(last_id, m.id)
                msg_date = m.date.isoformat() if getattr(m, "date", None) else ""
                for addr in extract_addresses(message_text(m)):
                    if addr in seen:
                        continue
                    rec = {
                        "ts": now_str(),
                        "first_msg_id": m.id,
                        "msg_date": msg_date,
                        "source": "cloud_takeover",
                    }
                    seen[addr] = rec
                    # 基线之后的云端记录进入待开机补开队列。
                    pending[addr] = dict(rec)
                    new_seen += 1
                    new_pending += 1
                    log(f"云端记录新合约 #{m.id}: {addr}")
    finally:
        await client.disconnect()

    # 写回前重读远端并集，防止本机恢复瞬间写入造成覆盖。
    remote_seen, seen_sha = read_json_file(SEEN_PATH)
    seen = merge_seen(remote_seen, seen)
    write_json_file(SEEN_PATH, seen, seen_sha,
                    "cloud whale buy seen [skip ci]")

    remote_pending, pending_sha = read_json_file(PENDING_PATH)
    pending = merge_pending(remote_pending, pending)
    write_json_file(PENDING_PATH, pending, pending_sha,
                    "cloud whale buy pending [skip ci]")

    remote_state, state_sha = read_json_file(STATE_PATH)
    if not isinstance(remote_state, dict):
        remote_state = {}
    last_id = max(last_id, int(remote_state.get("last_id") or 0))
    final_state = {
        "last_id": last_id,
        "baseline_done": baseline_done or bool(remote_state.get("baseline_done")),
        "baseline_count": max(
            int(state.get("baseline_count") or 0),
            int(remote_state.get("baseline_count") or 0),
            scanned,
        ),
        "baseline_contracts": len(seen),
        "updated_at": now_str(),
        "last_cloud_run": now_str(),
    }
    write_json_file(STATE_PATH, final_state, state_sha,
                    "cloud whale buy state [skip ci]")
    write_text_file(CLOUD_HEARTBEAT, now_str(),
                    "whale cloud recorder heartbeat [skip ci]")
    log(f"完成：新增 seen={new_seen}, pending={new_pending}, last_id={last_id}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        log(f"FATAL: {e}")
        sys.exit(1)
