#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BNBKOLSignalX → GMGN热搜 · 云端「只记录去重」接力脚本（GitHub Actions，独立任务）
=================================================================================
职责：**只记录去重，不推送、不调 GMGN、不开浏览器**。
  * 本机在线（bnbk_signalx_heartbeat.txt 新鲜，workflow 已判定并传入）时整个 job 跳过；
  * 本机关机/离线期间，云端读取 BNBKOLSignalX 新消息里的 BSC 合约，
    写入 bnbk_signalx_seen.json 并推进 bnbk_signalx_state.json 的 last_id；
  * 本机开机后合并这些记录，保证同一合约永不重复推送、也不补推。

Env:
  TG_API_ID / TG_API_HASH / BNBK_SIGNALX_TG_STRING_SESSION   云端专属独立会话
  GITHUB_TOKEN                                               Actions 自动提供
  TG_PROXY                                                   可选，本地联调时走代理
"""
import asyncio
import base64
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from telethon import TelegramClient
from telethon.sessions import StringSession

REPO = "qianjia2021-coder/gmgn-tg-monitor"
SEEN_PATH = "bnbk_signalx_seen.json"
STATE_PATH = "bnbk_signalx_state.json"
GH_API = "https://api.github.com"

SOURCE = "BNBKOLSignalX"
BASELINE_CONTRACTS = 1000     # 与本地一致：基线取 1000 个不同合约
BASELINE_MAX_MSGS = 8000
MAX_SCAN = 3000               # 单轮增量拉取上限（防超时）
FETCH_PAGE = 200

EVM_RE = re.compile(r"0x[a-fA-F0-9]{40}")
UA = "bnbk-signalx-cloud/1.0"


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + str(msg), flush=True)


def slice_utf16(text, off, ln):
    start = None
    cur = 0
    for idx, ch in enumerate(text):
        if start is None and cur == off:
            start = idx
        cur += 2 if ord(ch) > 0xFFFF else 1
        if start is not None and cur >= off + ln:
            return text[start:idx + 1]
    return text[start:] if start is not None else ""


def extract_addrs(msg):
    text = msg.message or ""
    parts = [text]
    for e in (msg.entities or []):
        name = type(e).__name__
        u = None
        if name == "MessageEntityTextUrl":
            u = getattr(e, "url", None)
        elif name == "MessageEntityUrl":
            off = getattr(e, "offset", None)
            ln = getattr(e, "length", None)
            if off is not None and ln is not None:
                u = slice_utf16(text, int(off), int(ln))
        if u:
            parts.append(u)
    blob = "\n".join(parts)
    out, seen = [], set()
    for a in EVM_RE.findall(blob):
        k = a.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(a)
    return out


# ---------------------------------------------------------------- GitHub
def gh_headers():
    return {"Authorization": "token " + os.environ["GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
            "User-Agent": UA}


def read_json_file(path):
    req = urllib.request.Request("{}/repos/{}/contents/{}".format(GH_API, REPO, path),
                                 headers=gh_headers())
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                j = json.loads(r.read().decode())
            raw = base64.b64decode(j["content"])
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8")), j["sha"]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}, None
            if attempt < 3 and e.code in (429, 500, 502, 503, 504):
                time.sleep(2 * attempt)
                continue
            raise
        except Exception:
            if attempt < 3:
                time.sleep(2 * attempt)
                continue
            raise
    return {}, None


def write_json_file(path, data, sha, msg):
    for attempt in (1, 2, 3):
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
            return True
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt < 3:
                try:
                    _remote, sha = read_json_file(path)
                except Exception:
                    pass
                time.sleep(1.5 * attempt)
                continue
            log("写入 {} 失败 HTTP {} {}".format(path, e.code, e.read().decode("utf-8", "ignore")[:200]))
            return False
        except Exception as e:
            if attempt < 3:
                time.sleep(1.5 * attempt)
                continue
            log("写入 {} 异常 {}".format(path, e))
            return False
    return False


# ---------------------------------------------------------------- Telegram
def parse_proxy(url):
    if not url:
        return None
    try:
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("socks5", "socks4", "http"):
            return None
        if p.username:
            return (p.scheme, p.hostname, p.port, True, p.username, p.password or "")
        return (p.scheme, p.hostname, p.port)
    except Exception:
        return None


async def get_page(client, peer, offset_id, tries=3):
    for attempt in (1, 2, 3)[:tries]:
        try:
            return await client.get_messages(peer, limit=FETCH_PAGE, offset_id=offset_id)
        except Exception as e:
            if attempt == tries:
                raise
            log("拉取失败({})：{}，重试".format(attempt, str(e)[:100]))
            await asyncio.sleep(1.5 * attempt)
    return []


async def run_collect(client, peer, seen, last_id):
    """返回 (新 last_id, 新增合约数, 扫描消息数)。"""
    n_new = 0
    scanned = 0
    if last_id == 0:
        # 首次云端基线：从新到旧收集 1000 个合约（与本地口径一致）
        offset = 0
        newest_id = 0
        while scanned < BASELINE_MAX_MSGS and len(seen) < BASELINE_CONTRACTS:
            batch = await get_page(client, peer, offset)
            batch = [m for m in (batch or []) if m is not None and m.id]
            if not batch:
                break
            if scanned == 0:
                newest_id = max(m.id for m in batch)
            oldest = min(m.id for m in batch)
            for m in batch:
                scanned += 1
                for a in extract_addrs(m):
                    if a.lower() not in seen:
                        seen[a.lower()] = time.strftime("%Y-%m-%d %H:%M:%S")
                        n_new += 1
                if len(seen) >= BASELINE_CONTRACTS:
                    break
            if len(batch) < FETCH_PAGE:
                break
            offset = oldest
            await asyncio.sleep(0.25)
        log("云端基线：扫 {} 条消息，新增合约 {}，seen 共 {}，last_id={}".format(
            scanned, n_new, len(seen), newest_id))
        return newest_id, n_new, scanned

    # 增量：拉取 id > last_id 的全部消息（升序处理）
    got = []
    offset = 0
    while scanned < MAX_SCAN:
        batch = await get_page(client, peer, offset)
        batch = [m for m in (batch or []) if m is not None and m.id]
        if not batch:
            break
        got.extend(batch)
        scanned += len(batch)
        oldest = min(m.id for m in batch)
        if oldest <= last_id or len(batch) < FETCH_PAGE:
            break
        offset = oldest
        await asyncio.sleep(0.25)
    got = sorted([m for m in got if m.id > last_id], key=lambda x: x.id)
    for m in got:
        for a in extract_addrs(m):
            if a.lower() not in seen:
                seen[a.lower()] = time.strftime("%Y-%m-%d %H:%M:%S")
                n_new += 1
        last_id = max(last_id, m.id)
    log("云端仅记录：消息 {} 条，新增合约 {}，last_id={}（不推送）".format(
        len(got), n_new, last_id))
    return last_id, n_new, scanned


def sync_back(seen, new_last):
    """写回前重新读取远端，合并期间其它端写入的记录（去重不可丢）。

    与远端一致的文件不重复写，避免无变化的空提交。
    """
    remote_seen, seen_sha = read_json_file(SEEN_PATH)
    remote_norm = {}
    if isinstance(remote_seen, dict):
        for addr, ts in remote_seen.items():
            remote_norm[str(addr).lower()] = ts
            seen.setdefault(str(addr).lower(), ts)
    remote_state, state_sha = read_json_file(STATE_PATH)
    try:
        remote_last = int((remote_state or {}).get("last_id") or 0)
    except Exception:
        remote_last = 0
    final_last = max(new_last, remote_last)
    written = []
    if seen != remote_norm:
        write_json_file(SEEN_PATH, seen, seen_sha, "cloud bnbk signalx seen [skip ci]")
        written.append("seen")
    if final_last != remote_last:
        write_json_file(STATE_PATH, {"last_id": final_last}, state_sha,
                        "cloud bnbk signalx state [skip ci]")
        written.append("state")
    log("state written last_id={} seen={} changed={}".format(
        final_last, len(seen), ",".join(written) or "none"))


async def main():
    state, _ssha = read_json_file(STATE_PATH)
    last_id = int((state or {}).get("last_id") or 0)
    seen, _seen_sha = read_json_file(SEEN_PATH)
    if not isinstance(seen, dict):
        seen = {}
    else:
        # 地址键统一小写，避免大小写混杂导致每轮都被判为“有变化”而重复写回
        seen = {str(k).lower(): v for k, v in seen.items()}
    log("start last_id={} seen={}".format(last_id, len(seen)))

    client = TelegramClient(StringSession(os.environ["BNBK_SIGNALX_TG_STRING_SESSION"]),
                            int(os.environ["TG_API_ID"]),
                            os.environ["TG_API_HASH"],
                            proxy=parse_proxy(os.environ.get("TG_PROXY", "").strip()))
    await client.connect()
    try:
        if not await client.is_user_authorized():
            log("FATAL: 云端会话未授权")
            sys.exit(1)
        peer = await client.get_entity(SOURCE)
        new_last, n_new, scanned = await run_collect(client, peer, seen, last_id)
    finally:
        await client.disconnect()

    try:
        sync_back(seen, new_last)
    except Exception as e:
        log("写回失败: {}".format(e))


if __name__ == "__main__":
    asyncio.run(main())