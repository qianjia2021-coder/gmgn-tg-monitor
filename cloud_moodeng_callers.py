#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MooDengPresidentCallers → SOL推送1 · 云端接力版（GitHub Actions）
================================================================
职责：**只记录去重，不推送、不调 GMGN、不开浏览器**。
本机在线时（心跳新鲜）workflow 直接跳过；本机关机/离线期间，
云端读取 MooDengPresidentCallers 新消息里出现的合约，写入
moodeng_callers_seen.json 并推进 moodeng_callers_state.json 的 last_id。
本机开机后合并这些记录，保证同一合约永不重复推送、也不补推。

Env:
  TG_API_ID / TG_API_HASH / MOODENG_CALLERS_TG_STRING_SESSION   云端专属会话
  GITHUB_TOKEN                                                  Actions 自动提供
"""
import asyncio
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from telethon import TelegramClient
from telethon.sessions import StringSession

REPO = "qianjia2021-coder/gmgn-tg-monitor"
SEEN_PATH = "moodeng_callers_seen.json"
STATE_PATH = "moodeng_callers_state.json"
GH_API = "https://api.github.com"

SOURCE = "MooDengPresidentCallers"
BASELINE_LIMIT = 2000
FETCH_PAGE = 200

# 说明：云端只记录去重（写 seen/last_id），不往群里发消息，也不调 GMGN、不开浏览器。

SOL_NATIVE = "So11111111111111111111111111111111111111112"
B58_CHARS = "1-9A-HJ-NP-Za-km-z"
CA_RE = re.compile(r"(?:CA|ca)\s*[:：]\s*[`\s]*([" + B58_CHARS + r"]{32,44})")
ADDR_RE = re.compile(r"(?<![" + B58_CHARS + r"])[" + B58_CHARS + r"]{32,44}(?![" + B58_CHARS + r"])")


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg), flush=True)


def gh_headers():
    return {"Authorization": "token " + os.environ["GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": "moodeng-callers-cloud"}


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


def extract_addrs(text):
    if not text:
        return []
    found = CA_RE.findall(text)
    if not found:
        found = ADDR_RE.findall(text)
    out, seen = [], set()
    for a in found:
        if a == SOL_NATIVE or a in seen:
            continue
        seen.add(a)
        out.append(a)
    return out


async def fetch_messages(client, peer, min_id=0, want=0):
    got = []
    offset = 0
    while True:
        batch = await client.get_messages(peer, limit=FETCH_PAGE, offset_id=offset)
        batch = [m for m in batch if m is not None and m.id]
        if not batch:
            break
        got.extend(batch)
        oldest = min(m.id for m in batch)
        if want and len(got) >= want:
            break
        if oldest <= min_id:
            break
        offset = oldest
        if len(batch) < FETCH_PAGE:
            break
        await asyncio.sleep(0.3)
    got = [m for m in got if m.id > min_id]
    got.sort(key=lambda x: x.id)
    if want:
        got = got[-want:]
    return got


async def main():
    state, ssha = read_json_file(STATE_PATH)
    seen, seen_sha = read_json_file(SEEN_PATH)
    last_id = int(state.get("last_id") or 0)
    log("start last_id={} seen={}".format(last_id, len(seen)))

    client = TelegramClient(StringSession(os.environ["MOODENG_CALLERS_TG_STRING_SESSION"]),
                            int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"])
    await client.connect()
    if not await client.is_user_authorized():
        log("FATAL: 云端会话未授权")
        sys.exit(1)

    peer = await client.get_entity(SOURCE)

    if last_id == 0:
        # want=BASELINE_LIMIT：只取最近 2000 条，避免 last_id 为 0 时把整条频道历史翻完
        msgs = await fetch_messages(client, peer, 0, want=BASELINE_LIMIT)
        n = 0
        for m in msgs:
            for a in extract_addrs(m.message or ""):
                if a not in seen:
                    seen[a] = time.strftime("%Y-%m-%d %H:%M:%S")
                    n += 1
            last_id = max(last_id, m.id)
        log("云端基线：{} 条，新增合约 {}，last_id={}".format(len(msgs), n, last_id))
    else:
        msgs = await fetch_messages(client, peer, last_id)
        n_new = 0
        for m in msgs:
            for a in extract_addrs(m.message or ""):
                if a not in seen:
                    seen[a] = time.strftime("%Y-%m-%d %H:%M:%S")
                    n_new += 1
            last_id = max(last_id, m.id)
        log("云端仅记录：消息 {} 条，新增合约 {}，last_id={}（不推送）".format(
            len(msgs), n_new, last_id))

    await client.disconnect()

    try:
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
        write_json_file(SEEN_PATH, seen, seen_sha, "cloud moodeng callers seen [skip ci]")
        write_json_file(STATE_PATH, {"last_id": last_id}, ssha, "cloud moodeng callers state [skip ci]")
        log("state written last_id={} seen={}".format(last_id, len(seen)))
    except Exception as e:
        log("写回失败: {}".format(e))


if __name__ == "__main__":
    asyncio.run(main())