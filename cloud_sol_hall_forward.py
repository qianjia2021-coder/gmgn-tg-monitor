#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOL 大厅 → SOL推送 群 · 云端接力版（GitHub Actions）
=====================================================
本机关机时接管：拉 web3_gxfc 大厅 (topic 23) 新合约，
按固定模板推送到「SOL推送」群 (-5554906832)，并把 seen/last_id 写回仓库。
本机开机后启动时合并这些记录，保证同一合约永不重复推送。

Env:
  TG_API_ID / TG_API_HASH / SOLHALL_TG_STRING_SESSION   云端专属会话
  GMGN_API_KEY                                          gmgn-cli
  GITHUB_TOKEN                                          Actions 自动提供
"""
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

from telethon import TelegramClient
from telethon.sessions import StringSession

REPO = "qianjia2021-coder/gmgn-tg-monitor"
SEEN_PATH = "sol_hall_seen.json"
STATE_PATH = "sol_hall_state.json"
GH_API = "https://api.github.com"

CHANNEL = "web3_gxfc"
TOPIC_ID = 23
TARGET_CHAT_ID = -5554906832
TARGET_NAME = "SOL推送"
BASELINE_LIMIT = 5000
FETCH_PAGE = 200

SOL_NATIVE = "So11111111111111111111111111111111111111112"
ADDR_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg), flush=True)


def gh_headers():
    return {"Authorization": "token " + os.environ["GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": "sol-hall-forward"}


def read_json_file(path):
    req = urllib.request.Request("{}/repos/{}/contents/{}".format(GH_API, REPO, path),
                                 headers=gh_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {}, None
        raise
    return json.loads(base64.b64decode(j["content"]).decode("utf-8")), j["sha"]


def write_json_file(path, data, sha, msg):
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    body = {"message": msg, "content": base64.b64encode(payload).decode(), "branch": "main"}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request("{}/repos/{}/contents/{}".format(GH_API, REPO, path),
                                 data=json.dumps(body).encode(), method="PUT",
                                 headers=dict(gh_headers(), **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def extract_addr(text):
    if not text:
        return None
    for c in reversed(ADDR_RE.findall(text)):
        if c != SOL_NATIVE:
            return c
    return None


def parse_name(text):
    m = re.search(r"(?:🎯)?名称[:：]\s*([^\n|]+)", text or "")
    if m:
        return m.group(1).strip()
    for line in (text or "").splitlines():
        s = line.strip()
        if s and extract_addr(s) is None:
            return s[:32]
    return "UNKNOWN"


def parse_src_mcap(text):
    m = re.search(r"市值[:：]\s*([0-9.]+)\s*([KMB]?)", text or "")
    if not m:
        return 0
    try:
        v = float(m.group(1))
    except Exception:
        return 0
    return v * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[(m.group(2) or "").upper()]


def fmt_usd(v):
    try:
        v = float(v)
    except Exception:
        return "$0"
    if v >= 1_000_000:
        return "${:.1f}M".format(v / 1_000_000)
    if v >= 1_000:
        return "${:.1f}K".format(v / 1_000)
    return "${:,.0f}".format(v)


def fmt_age(sec):
    sec = max(0, int(sec))
    if sec < 3600:
        return "{}m".format(max(1, sec // 60))
    if sec < 86400:
        return "{}h".format(sec // 3600)
    return "{}d".format(sec // 86400)


def gmgn_info(addr):
    args = ["gmgn-cli", "token", "info", "--chain", "sol", "--address", addr, "--raw"]
    for attempt in (1, 2):
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=45)
            if p.returncode != 0:
                if attempt == 1:
                    time.sleep(3)
                    continue
                log("GMGN info 失败 {}: {}".format(addr, (p.stderr or "")[-200:]))
                return {}
            d = json.loads(p.stdout)
            price = d.get("price") or {}
            try:
                px = float(price.get("price") or 0)
                sup = float(d.get("circulating_supply") or d.get("total_supply") or 0)
                mcap = px * sup
            except Exception:
                mcap = 0
            return {"creation_ts": int(d.get("creation_timestamp") or 0),
                    "holders": int(d.get("holder_count") or 0),
                    "vol24": float(price.get("volume_24h") or 0),
                    "mcap": mcap}
        except Exception as e:
            if attempt == 1:
                time.sleep(3)
                continue
            log("GMGN info 异常 {}: {}".format(addr, e))
            return {}
    return {}


def build_msg(name, addr, info, msg_date, src_mcap):
    now = time.time()
    age = now - info["creation_ts"] if info.get("creation_ts") else now - (msg_date or now)
    mcap = info.get("mcap") or src_mcap or 0
    holders = info.get("holders") or 0
    lines = [
        name,
        "链：SOL",
        "合约：<code>{}</code>".format(addr),
        "上线 {} | 市值 {} | 24h 成交额 {}".format(fmt_age(age), fmt_usd(mcap),
                                              fmt_usd(info.get("vol24") or 0)),
        "持有者：{}".format("{:,}".format(holders) if holders else "—"),
    ]
    return "\n".join(lines)


async def fetch_messages(client, peer, min_id=0):
    got = []
    offset = 0
    while True:
        batch = await client.get_messages(peer, reply_to=TOPIC_ID, limit=FETCH_PAGE,
                                          offset_id=offset)
        batch = [m for m in batch if m is not None and m.id]
        if not batch:
            break
        got.extend(batch)
        oldest = min(m.id for m in batch)
        if oldest <= min_id:
            break
        offset = oldest
        await asyncio.sleep(0.3)
    got = [m for m in got if m.id > min_id]
    got.sort(key=lambda x: x.id)
    return got


async def main():
    state, ssha = read_json_file(STATE_PATH)
    seen, seen_sha = read_json_file(SEEN_PATH)
    last_id = int(state.get("last_id") or 0)
    log("start last_id={} seen={}".format(last_id, len(seen)))

    client = TelegramClient(StringSession(os.environ["SOLHALL_TG_STRING_SESSION"]),
                            int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        log("FATAL: 会话未授权")
        sys.exit(1)

    peer = await client.get_entity(CHANNEL)
    target = await client.get_entity(TARGET_CHAT_ID)

    if last_id == 0:
        # 云端首次运行：用 5000 条建基线，只记录不推送
        msgs = await fetch_messages(client, peer, 0)
        msgs = msgs[-BASELINE_LIMIT:]
        n = 0
        for m in msgs:
            a = extract_addr(m.message or "")
            if a and a not in seen:
                seen[a] = time.strftime("%Y-%m-%d %H:%M:%S")
                n += 1
            last_id = max(last_id, m.id)
        log("云端基线：{} 条，新增 {}，last_id={}".format(len(msgs), n, last_id))
    else:
        msgs = await fetch_messages(client, peer, last_id)
        log("待处理 {} 条".format(len(msgs)))
        for m in msgs:
            addr = extract_addr(m.message or "")
            if not addr or addr in seen:
                last_id = max(last_id, m.id)
                continue
            name = parse_name(m.message or "")
            info = gmgn_info(addr)
            text = build_msg(name, addr, info, m.date.timestamp() if m.date else None,
                             parse_src_mcap(m.message or ""))
            try:
                await target.send_message(text, parse_mode="html", link_preview=False)
            except Exception as e:
                log("推送失败 #{} {}: {}，中止本轮（下一轮重试）".format(m.id, addr, e))
                break
            seen[addr] = time.strftime("%Y-%m-%d %H:%M:%S")
            last_id = max(last_id, m.id)
            log("已推送 #{} {} | {}".format(m.id, name, addr))
            await asyncio.sleep(1)

    await client.disconnect()

    try:
        write_json_file(STATE_PATH, {"last_id": last_id}, ssha, "cloud sol hall state [skip ci]")
        write_json_file(SEEN_PATH, seen, seen_sha, "cloud sol hall seen [skip ci]")
        log("state written last_id={} seen={}".format(last_id, len(seen)))
    except Exception as e:
        log("写回失败: {}".format(e))


if __name__ == "__main__":
    asyncio.run(main())
