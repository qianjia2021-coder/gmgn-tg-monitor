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
import html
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

# 云端推送总开关。
# False（当前口径）：本机关机期间云端只把合约写入 seen、推进 last_id，不往群里推送；
#                    本机开机合并云端状态后，关机期间的合约全部已去重，不补推。
# True（旧口径）：本机心跳过期后云端接管，按 NO_BACKFILL_AGE_MIN 规则实际推送。
CLOUD_PUSH_ENABLED = False

# 仅在 CLOUD_PUSH_ENABLED=True 时生效：合约消息距现在超过该分钟数就只记录去重，不推送。
NO_BACKFILL_AGE_MIN = 15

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
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read().decode())
            return json.loads(base64.b64decode(j["content"]).decode("utf-8")), j["sha"]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}, None
            if attempt == 1 and e.code in (429, 500, 502, 503, 504):
                time.sleep(2)
                continue
            raise
        except Exception:
            if attempt == 1:
                time.sleep(2)
                continue
            raise
    return {}, None


def write_json_file(path, data, sha, msg):
    """写入 JSON 文件；SHA 过期时重读远端并合并后再写，避免覆盖他人记录。"""
    for attempt in (1, 2):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        body = {"message": msg, "content": base64.b64encode(payload).decode(), "branch": "main"}
        if sha:
            body["sha"] = sha
        req = urllib.request.Request("{}/repos/{}/contents/{}".format(GH_API, REPO, path),
                                     data=json.dumps(body).encode(), method="PUT",
                                     headers=dict(gh_headers(), **{"Content-Type": "application/json"}))
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
            return
        except urllib.error.HTTPError as e:
            if e.code == 422 and attempt == 1:
                remote, sha = read_json_file(path)
                if isinstance(data, dict) and isinstance(remote, dict):
                    merged = dict(remote)
                    merged.update(data)
                    data = merged
                continue
            raise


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
        if s and "http" not in s.lower() and extract_addr(s) is None:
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
            fd = (d.get("fee_distribution") or {}).get("platform_data") or {}
            recips = fd.get("list") or []
            fee_claimed = (sum(1 for x in recips if x.get("has_claimed_fee")), len(recips)) if recips else None
            return {"creation_ts": int(d.get("creation_timestamp") or 0),
                    "holders": int(d.get("holder_count") or 0),
                    "vol24": float(price.get("volume_24h") or 0),
                    "mcap": mcap,
                    "fee_claimed": fee_claimed,
                    "fee_total": float(d.get("total_fee") or 0)}
        except Exception as e:
            if attempt == 1:
                time.sleep(3)
                continue
            log("GMGN info 异常 {}: {}".format(addr, e))
            return {}
    return {}


def gmgn_kol(addr):
    """(KOL 人数, KOL 买卖笔数)；取数失败返回 (None, None)，文案显示“—”"""
    args = ["gmgn-cli", "token", "traders", "--chain", "sol", "--address", addr,
            "--tag", "renowned", "--limit", "100", "--raw"]
    for attempt in (1, 2, 3):
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=45)
            if p.returncode != 0:
                if attempt < 3:
                    time.sleep(4)
                    continue
                log("GMGN KOL 失败 {}: {}".format(addr, (p.stderr or "")[-160:]))
                return None, None
            d = json.loads(p.stdout)
            if isinstance(d, dict) and "data" in d:
                d = d["data"] or {}
            lst = d.get("list") if isinstance(d, dict) else None
            if lst is None and isinstance(d, list):
                lst = d
            lst = lst or []
            tx = 0
            for x in lst:
                try:
                    tx += int(x.get("buy_tx_count_cur") or 0) + int(x.get("sell_tx_count_cur") or 0)
                except Exception:
                    pass
            return len(lst), tx
        except Exception as e:
            if attempt < 3:
                time.sleep(4)
                continue
            log("GMGN KOL 异常 {}: {}".format(addr, e))
            return None, None
    return None, None


def _fee_txt(info):
    fc = info.get("fee_claimed")
    if fc is None:
        return "—"
    if fc[0] == 0:
        return "未领取"
    return "已领取 {}/{}".format(fc[0], fc[1])


def build_msg(name, addr, info, msg_date, src_mcap):
    now = time.time()
    age = now - info["creation_ts"] if info.get("creation_ts") else now - (msg_date or now)
    mcap = info.get("mcap") or src_mcap or 0
    holders = info.get("holders") or 0
    lines = [
        html.escape(str(name)),
        "链：SOL",
        "合约：<code>{}</code>".format(addr),
        "上线 {} | 市值 {} | 24h 成交额 {}".format(fmt_age(age), fmt_usd(mcap),
                                              fmt_usd(info.get("vol24") or 0)),
        "持有者：{}".format("{:,}".format(holders) if holders else "—"),
        "KOL：{}".format("—" if info.get("kol_people") is None
                        else "{} 人 · {} 笔".format(int(info["kol_people"]), int(info.get("kol_tx") or 0))),
        "奖励领取：{}".format(_fee_txt(info)),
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
        if len(batch) < FETCH_PAGE:
            break
        await asyncio.sleep(0.3)
    got = [m for m in got if m.id > min_id]
    got.sort(key=lambda x: x.id)
    return got


def heartbeat_age():
    """本机心跳距今秒数；取不到返回很大值（视为离线）。"""
    try:
        req = urllib.request.Request(
            "{}/repos/{}/commits?path=sol_hall_heartbeat.txt&per_page=1".format(GH_API, REPO),
            headers=gh_headers())
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode())
        ts = d[0]["commit"]["committer"]["date"]
        from datetime import datetime, timezone
        dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return time.time() - dt.timestamp()
    except Exception as e:
        log("心跳查询失败: {}".format(e))
        return 999999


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
        if not CLOUD_PUSH_ENABLED:
            # 本机关机期间：云端只提取合约写入 seen 并推进游标，不推送、不调 GMGN、不开浏览器。
            # 本机开机合并后这些地址天然去重，不会补推。
            n_new = 0
            for m in msgs:
                a = extract_addr(m.message or "")
                if a and a not in seen:
                    seen[a] = time.strftime("%Y-%m-%d %H:%M:%S")
                    n_new += 1
                last_id = max(last_id, m.id)
            log("云端仅记录：消息 {} 条，新增合约 {}，last_id={}（不推送）".format(
                len(msgs), n_new, last_id))
        else:
            for m in msgs:
                age = heartbeat_age()
                if age < 240:
                    log("本机心跳已恢复（{}s），本轮中止，避免双端重复推送".format(int(age)))
                    break
                addr = extract_addr(m.message or "")
                if not addr or addr in seen:
                    last_id = max(last_id, m.id)
                    continue
                age_min = (time.time() - m.date.timestamp()) / 60 if m.date else 0
                if age_min > NO_BACKFILL_AGE_MIN:
                    seen[addr] = time.strftime("%Y-%m-%d %H:%M:%S")
                    last_id = max(last_id, m.id)
                    log("跳过补推 #{} {} | 已 {} 分钟 | 仅记录去重".format(m.id, addr, int(age_min)))
                    continue
                name = parse_name(m.message or "")
                info = gmgn_info(addr)
                try:
                    people, ktx = gmgn_kol(addr)
                    info["kol_people"] = people
                    info["kol_tx"] = ktx
                except Exception as e:
                    log("KOL 取数异常 {}: {}".format(addr, e))
                    info["kol_people"] = None
                    info["kol_tx"] = None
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
        # 写回前再合并一次远端状态，避免覆盖本机在本轮内新增的合约
        remote_seen, seen_sha = read_json_file(SEEN_PATH)
        if isinstance(remote_seen, dict):
            for addr, ts in remote_seen.items():
                seen.setdefault(addr, ts)
        remote_state, ssha = read_json_file(STATE_PATH)
        if isinstance(remote_state, dict):
            try:
                last_id = max(last_id, int(remote_state.get("last_id") or 0))
            except Exception:
                pass
        # 先写 seen 后写 state：即使 state 写入失败，也不会让已推送合约丢失去重记录
        write_json_file(SEEN_PATH, seen, seen_sha, "cloud sol hall seen [skip ci]")
        write_json_file(STATE_PATH, {"last_id": last_id}, ssha, "cloud sol hall state [skip ci]")
        log("state written last_id={} seen={}".format(last_id, len(seen)))
    except Exception as e:
        log("写回失败: {}".format(e))


if __name__ == "__main__":
    asyncio.run(main())
