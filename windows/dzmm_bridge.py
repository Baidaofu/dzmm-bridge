#!/usr/bin/env python3
"""
dzmm_bridge — dzmm.ai 本地 OpenAI 兼容代理（Windows / 命令行版，零第三方依赖）

把 dzmm.ai 的自定义聊天接口包装成一个标准 OpenAI /v1 端点，
让只能填写 Base URL 的客户端（SillyTavern / Kelivo / 各种前端）直接调用。

dzmm 原生接口的三个"不兼容"点：
  1. 没有 /v1/chat/completions，唯一路径是 /api/gamefy/completions
  2. 响应是自定义 SSE：data:  {"choices":[{"delta":{"content":"..."}}]}
     无 id / object / usage / finish_reason / [DONE]
  3. role=system 直接 400；鉴权用 Bearer access_token（由游客 cookie 换取，1h 过期）

本程序就是中间那层转换：把标准 OpenAI 请求翻译成 dzmm 请求，
再把 dzmm 的 SSE 合成标准 OpenAI chunk（含 id/object/usage/[DONE]）。

凭据来源：你自己手动注册的游客号 cookie（sb-rls-auth-token，base64- 开头），
一个 cookie 等同于一个账号。程序不注册、不绕过付费、不批量建号。

用法：
    python dzmm_bridge.py                    # 用 ./config.json 启动
    python dzmm_bridge.py -c other.json      # 指定配置
    python dzmm_bridge.py --check            # 只自检配置 + 网络 + token
"""

from __future__ import annotations

import argparse
import base64
import json
import ssl
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

__version__ = "1.0.0"

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# --------------------------------------------------------------------- 配置

class Config:
    def __init__(self, path: Path, data: dict):
        self.path = path
        self._raw = data
        self._mtime = self._stat()
        listen = data.get("listen", {})
        up = data.get("upstream", {})
        self.host = listen.get("host", "127.0.0.1")
        self.port = int(listen.get("port", 8787))
        self.base = up.get("base", "https://www.dzmm.ai").rstrip("/")
        self.accounts: list[dict] = data.get("accounts", [])
        self.active_label = data.get("active", "")
        self.request_timeout = int(data.get("request_timeout_seconds", 120))
        self.verify_tls = bool(data.get("verify_tls", True))
        self.verbose = bool(data.get("verbose", False))

    def _stat(self) -> float:
        try:
            return self.path.stat().st_mtime
        except OSError:
            return 0.0

    def refresh_if_changed(self) -> bool:
        m = self._stat()
        if m == self._mtime:
            return False
        self._mtime = m
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        self._raw = data
        listen = data.get("listen", {})
        up = data.get("upstream", {})
        self.host = listen.get("host", self.host)
        self.port = int(listen.get("port", self.port))
        self.base = up.get("base", self.base).rstrip("/")
        self.accounts = data.get("accounts", [])
        self.active_label = data.get("active", "")
        return True

    @property
    def chat_url(self) -> str:
        return self.base + "/api/gamefy/completions"

    @property
    def token_url(self) -> str:
        return self.base + "/api/auth/token"

    @property
    def balance_url(self) -> str:
        return self.base + "/api/trpc/credits.getBalance"

    @property
    def quota_url(self) -> str:
        # /settings/credits 页面接口：生图次数/编辑次数/搜索次数/每日重置
        inp = {"json": None, "meta": {"values": ["undefined"], "v": 1}}
        from urllib.parse import quote
        q = quote(json.dumps(inp, separators=(",", ":")), safe="")
        return self.base + "/api/trpc/credits.getQuotaOverview?input=" + q

    @property
    def chat_quotas_url(self) -> str:
        inp = {"json": None, "meta": {"values": ["undefined"], "v": 1}}
        from urllib.parse import quote
        q = quote(json.dumps(inp, separators=(",", ":")), safe="")
        return self.base + "/api/trpc/chat.getQuotas?input=" + q

    @property
    def draw_url(self) -> str:
        return self.base + "/api/gamefy/draw"

    def draw_status_url(self, task_id: str) -> str:
        from urllib.parse import quote
        return self.base + "/api/gamefy/draw/status?taskId=" + quote(task_id)

    @property
    def init_checkin_url(self) -> str:
        return self.base + "/api/trpc/tasks.initCheckin"

    @property
    def checkin_url(self) -> str:
        # 真正的每日签到（不是月卡 points-card/checkin）
        return self.base + "/api/trpc/credits.checkin"

    @property
    def tasks_url(self) -> str:
        inp = {"json": None, "meta": {"values": ["undefined"], "v": 1}}
        from urllib.parse import quote
        q = quote(json.dumps(inp, separators=(",", ":")), safe="")
        return self.base + "/api/trpc/tasks.list?input=" + q

    @property
    def claim_url(self) -> str:
        return self.base + "/api/trpc/tasks.claim"

    def problems(self) -> list[str]:
        errs = []
        if not self.base.startswith(("http://", "https://")):
            errs.append(f"upstream.base 非法：{self.base}")
        if not (0 < self.port <= 65535):
            errs.append(f"listen.port 非法：{self.port}")
        for i, a in enumerate(self.accounts):
            if not a.get("cookie"):
                errs.append(f"accounts[{i}] ({a.get('label', '?')}) 缺少 cookie")
        return errs

    def warnings(self) -> list[str]:
        w = []
        if not self.accounts:
            w.append("accounts 为空：服务可启动，但 /v1/* 会返回 503。请在 GUI 里添加游客 cookie。")
        return w

    def account_by_label(self, label: str) -> dict | None:
        for a in self.accounts:
            if a.get("label") == label:
                return a
        return None

    def active_account(self) -> dict | None:
        self.refresh_if_changed()
        if self.active_label:
            hit = self.account_by_label(self.active_label)
            if hit and hit.get("enabled", True):
                return hit
        for a in self.accounts:
            if a.get("enabled", True):
                return a
        return self.accounts[0] if self.accounts else None

    def save_active(self, label: str) -> None:
        self._raw["active"] = label
        self.active_label = label
        self.save()

    def save(self) -> None:
        self._raw["accounts"] = self.accounts
        self._raw["active"] = self.active_label
        self._raw.setdefault("listen", {})["port"] = self.port
        _write_json(self.path, self._raw)
        self._mtime = self._stat()

    def set_port(self, port: int) -> None:
        """修改监听端口并持久化（重启服务后生效）。"""
        port = int(port)
        if not (0 < port <= 65535):
            raise ValueError("端口必须在 1-65535 之间")
        self.port = port
        self._raw.setdefault("listen", {})["port"] = port
        _write_json(self.path, self._raw)
        self._mtime = self._stat()

    def export_json(self) -> str:
        data = {
            "format": "dzmm-bridge-accounts", "version": 1,
            "exportedAt": int(time.time() * 1000), "count": len(self.accounts),
            "accounts": [dict(a) for a in self.accounts],
        }
        return json.dumps(data, indent=2, ensure_ascii=False)

    def import_json(self, raw: str, replace: bool = False) -> tuple[int, int]:
        root = json.loads(raw)
        arr = root.get("accounts") if isinstance(root, dict) else root
        if not isinstance(arr, list):
            raise ValueError("找不到 accounts 数组")
        if replace:
            self.accounts = []
        seen = {(a.get("cookie") or "") for a in self.accounts}
        added = skipped = 0
        for item in arr:
            if not isinstance(item, dict):
                continue
            ck = (item.get("cookie") or "").strip()
            if len(ck) < 20 or ck in seen:
                skipped += 1
                continue
            seen.add(ck)
            e = dict(item)
            e.update({"label": item.get("label") or f"号 {ck[8:16]}",
                      "cookie": ck, "enabled": item.get("enabled", True)})
            self.accounts.append(e)
            added += 1
        if not self.active_label and self.accounts:
            self.active_label = self.accounts[0].get("label", "")
        self.save()
        return added, skipped


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


CONFIG_TEMPLATE: dict = {
    "listen": {"host": "127.0.0.1", "port": 8787},
    "upstream": {"base": "https://www.dzmm.ai"},
    "request_timeout_seconds": 120,
    "verify_tls": True,
    "verbose": False,
    "active": "",
    "accounts": [],
}


def ensure_config(path: Path) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, CONFIG_TEMPLATE)
    return True


def load_config(path: Path) -> Config:
    if not path.exists():
        ensure_config(path)
        print(f"已生成空配置：{path}")
        print("在 GUI 里添加游客 cookie，或直接编辑 config.json。\n")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        die(f"配置 JSON 解析失败：{e}")
    if not isinstance(data, dict):
        die("配置根节点必须是对象")
    if not data.get("upstream"):
        data.setdefault("upstream", CONFIG_TEMPLATE["upstream"])
        _write_json(path, data)
    return Config(path, data)


# ------------------------------------------------------------------ 日志

_VERBOSE = False
_T0 = time.time()


def log(msg: str, level: str = "INFO") -> None:
    if _VERBOSE or level != "DEBUG":
        print(f"[{time.time() - _T0:7.2f}s] {level:5} {msg}", flush=True)


def die(msg: str, code: int = 1):
    print(f"错误：{msg}", file=sys.stderr)
    sys.exit(code)


# -------------------------------------------------------------- 上游调用

class TokenCache:
    """cookie -> (access_token, exp) 缓存；过期前 60s 自动刷新。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._cache: dict[str, tuple[str, float]] = {}

    def _ssl_ctx(self):
        if self.cfg.verify_tls:
            return ssl.create_default_context()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def get(self, cookie: str, force: bool = False) -> str:
        now = time.time()
        hit = self._cache.get(cookie)
        if hit and not force and hit[1] - 60 > now:
            return hit[0]
        req = urllib.request.Request(self.cfg.token_url, method="GET")
        req.add_header("User-Agent", UA)
        req.add_header("Cookie", "sb-rls-auth-token=" + cookie)
        ctx = self._ssl_ctx() if self.cfg.token_url.startswith("https") else None
        with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as resp:
            d = json.loads(resp.read().decode("utf-8", "replace"))
        tok = d["access_token"]
        exp = float(d.get("expires_at", now + 3600))
        # expires_at 可能是毫秒
        if exp > 1e12:
            exp /= 1000.0
        self._cache[cookie] = (tok, exp)
        log(f"token 刷新 ok，exp={int(exp)}", "DEBUG")
        return tok


class Upstream:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.tokens = TokenCache(cfg)

    def _ssl_ctx(self):
        return self.tokens._ssl_ctx()

    def open_chat(self, account: dict, messages: list[dict], model: str):
        """返回 (status, resp) —— resp 未读，调用方逐行读 SSE 后 close。"""
        tok = self.tokens.get(account["cookie"])
        obj = {"model": model or "default", "messages": messages}
        req = urllib.request.Request(
            self.cfg.chat_url, data=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
            method="POST")
        req.add_header("Authorization", "Bearer " + tok)
        req.add_header("User-Agent", UA)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "text/event-stream")
        ctx = self._ssl_ctx() if self.cfg.chat_url.startswith("https") else None
        resp = urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx)
        return resp.status, resp

    def _trpc_get(self, url: str, account: dict) -> dict | None:
        """Bearer token 调一个 tRPC GET 查询，返回 result.data.json。"""
        try:
            tok = self.tokens.get(account["cookie"])
            req = urllib.request.Request(url, method="GET")
            req.add_header("Authorization", "Bearer " + tok)
            req.add_header("User-Agent", UA)
            ctx = self._ssl_ctx() if url.startswith("https") else None
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
            return d.get("result", {}).get("data", {}).get("json")
        except Exception as e:
            log(f"tRPC 查询失败 {url.split('?')[0]}: {e}", "WARN")
            return None

    def balance(self, account: dict) -> dict | None:
        return self._trpc_get(self.cfg.balance_url, account)

    def quota(self, account: dict) -> list[dict]:
        """返回 credits.getQuotaOverview 数组（生图/编辑/搜索/每日重置）。"""
        return self._trpc_get(self.cfg.quota_url, account) or []

    def chat_quotas(self, account: dict) -> dict | None:
        return self._trpc_get(self.cfg.chat_quotas_url, account)

    def draw(self, account: dict, prompt: str, dimension: str = "1:1",
             model: str = "anime", wait: bool = True,
             poll_interval: float = 2.0, max_wait: float = 120.0) -> dict:
        """提交生图任务并轮询到完成，返回 {success, taskId, images:[{url,...}]}。"""
        tok = self.tokens.get(account["cookie"])
        obj = {"prompt": prompt, "dimension": dimension, "model": model}
        try:
            req = urllib.request.Request(
                self.cfg.draw_url, data=json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                method="POST")
            req.add_header("Authorization", "Bearer " + tok)
            req.add_header("User-Agent", UA)
            req.add_header("Content-Type", "application/json")
            ctx = self._ssl_ctx() if self.cfg.draw_url.startswith("https") else None
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as r:
                sub = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            return {"success": False, "error": f"HTTP {e.code}: "
                    + e.read().decode("utf-8", "replace")[:300]}
        except Exception as e:
            return {"success": False, "error": str(e)}
        if not sub.get("success"):
            return {"success": False, "error": sub}
        task_id = sub.get("taskId") or sub.get("task_id")
        result = {"success": True, "taskId": task_id, "images": []}
        if not wait or not task_id:
            result["status"] = "submitted"
            return result
        deadline = time.time() + max_wait
        while time.time() < deadline:
            time.sleep(poll_interval)
            try:
                status_url = self.cfg.draw_status_url(task_id)
                req = urllib.request.Request(status_url, method="GET")
                req.add_header("Authorization", "Bearer " + tok)
                req.add_header("User-Agent", UA)
                ctx = self._ssl_ctx() if status_url.startswith("https") else None
                with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as r:
                    st = json.loads(r.read().decode("utf-8", "replace"))
            except Exception as e:
                result["error"] = str(e)
                break
            # 真实结构：{"task":{"status":"...","outputImages":[...]}, ...}
            data = st.get("task") or st.get("result", {}).get("data", {}).get("json") or st
            if isinstance(data, dict):
                state = data.get("status") or data.get("state")
                result["status"] = state
                outs = data.get("outputImages") or data.get("images") or []
                if outs:
                    result["images"] = outs
                    result["status"] = "completed"
                    break
                if str(state).lower() in ("failed", "error", "rejected"):
                    result["error"] = data
                    break
            time.sleep(0.2)
        return result

    def checkin(self, account: dict) -> dict:
        """每日签到（浏览器实测的正确流程，两步）：
        1) POST tasks.initCheckin {} -> {token, captchaRequired}
        2) POST credits.checkin {taskKey:'daily_checkin', checkinToken:token}
        注意：不是 /api/with-auth/points-card/checkin（那是月卡签到）。
        """
        tok = self.tokens.get(account["cookie"])
        ctx = self._ssl_ctx()

        def trpc(url, obj):
            req = urllib.request.Request(
                url, data=json.dumps(obj, separators=(",", ":")).encode("utf-8"),
                method="POST")
            req.add_header("Authorization", "Bearer " + tok)
            req.add_header("User-Agent", UA)
            req.add_header("Content-Type", "application/json")
            req.add_header("Origin", "https://www.dzmm.ai")
            req.add_header("Referer", "https://www.dzmm.ai/tasks")
            with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as r:
                return json.loads(r.read().decode("utf-8", "replace"))

        try:
            init = trpc(self.cfg.init_checkin_url, {})
            data = init.get("result", {}).get("data", {}).get("json", {})
            if data.get("captchaRequired"):
                return {"success": False,
                        "error": "需要验证码（本次签到需在网页完成）", "init": data}
            token = data.get("token", "")
            if not token:
                return {"success": False, "error": "initCheckin 未返回 token", "init": data}
            res = trpc(self.cfg.checkin_url,
                       {"taskKey": "daily_checkin", "checkinToken": token})
            out = res.get("result", {}).get("data", {}).get("json", res)
            return {"success": bool(out.get("success")),
                    "message": out.get("message", ""),
                    "alreadyCheckedIn": out.get("alreadyCheckedIn", False),
                    "reward": out.get("reward"), "data": out}
        except urllib.error.HTTPError as e:
            return {"success": False, "error": f"HTTP {e.code}: "
                    + e.read().decode("utf-8", "replace")[:300]}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def _trpc_post(self, url: str, obj: dict, account: dict) -> dict:
        """带同源头的 tRPC POST（避免 fact#182 的 403 来源守卫）。"""
        tok = self.tokens.get(account["cookie"])
        req = urllib.request.Request(
            url, data=json.dumps(obj, separators=(",", ":")).encode("utf-8"),
            method="POST")
        req.add_header("Authorization", "Bearer " + tok)
        req.add_header("User-Agent", UA)
        req.add_header("Content-Type", "application/json")
        req.add_header("Origin", "https://www.dzmm.ai")
        req.add_header("Referer", "https://www.dzmm.ai/tasks")
        req.add_header("Sec-Fetch-Site", "same-origin")
        ctx = self._ssl_ctx()
        with urllib.request.urlopen(req, timeout=self.cfg.request_timeout, context=ctx) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def tasks(self, account: dict) -> list[dict]:
        """任务列表（含 canClaim/claimed/reward/creditType/status）。"""
        try:
            d = self._trpc_get(self.cfg.tasks_url, account)
            if isinstance(d, dict):
                return d.get("tasks", []) or []
            if isinstance(d, list):
                return d
            return []
        except Exception as e:
            log(f"tasks 查询失败: {e}", "WARN")
            return []

    def claim(self, account: dict, task_key: str) -> dict:
        """领取单个任务奖励（tasks.claim {taskKey}）。"""
        try:
            d = self._trpc_post(self.cfg.claim_url, {"taskKey": task_key}, account)
            out = d.get("result", {}).get("data", {}).get("json", d)
            if "error" in d.get("result", {}).get("data", {}).get("json", {}):
                ej = d["result"]["data"]["json"]["error"]
                msg = (ej.get("json", {}) or {}).get("message", str(ej)) if isinstance(ej, dict) else str(ej)
                return {"success": False, "taskKey": task_key, "message": msg}
            if d.get("result", {}).get("data", {}).get("json", {}).get("errors"):
                er = d["result"]["data"]["json"]["errors"][0]
                return {"success": False, "taskKey": task_key,
                        "message": er.get("message", str(er))}
            return {"success": bool(out.get("success", True)),
                    "taskKey": task_key, "reward": out.get("reward"),
                    "message": out.get("message", ""), "data": out}
        except urllib.error.HTTPError as e:
            return {"success": False, "taskKey": task_key,
                    "message": f"HTTP {e.code}: " + e.read().decode("utf-8", "replace")[:150]}
        except Exception as e:
            return {"success": False, "taskKey": task_key, "message": str(e)}

    def claim_available(self, account: dict) -> list[dict]:
        """领取所有 canClaim=true 的积分任务（签到时的附赠领取）。"""
        results = []
        try:
            for t in self.tasks(account):
                key = t.get("key", "")
                # daily_checkin 必须走签到两步流程，不能通用 claim
                if key == "daily_checkin":
                    continue
                if t.get("canClaim") and not t.get("claimed"):
                    r = self.claim(account, key)
                    r["title"] = t.get("title", "")
                    r["reward"] = r.get("reward") or t.get("reward")
                    results.append(r)
                    time.sleep(0.4)  # 低速串行，避免 429
        except Exception as e:
            results.append({"success": False, "message": str(e)})
        return results

# ------------------------------------------------------ 请求/响应 转换

def sanitize(messages: list[dict]) -> list[dict]:
    """dzmm 拒绝 role=system（400）。把 system 合并进第一条 user。"""
    out: list[dict] = []
    pending: list[str] = []
    for m in messages or []:
        role = m.get("role", "user")
        content = str(m.get("content", ""))
        if role == "system":
            pending.append(content)
        else:
            if pending and role == "user":
                content = "\n".join(pending) + "\n" + content
                pending = []
            out.append({"role": role if role in ("user", "assistant") else "user",
                        "content": content})
    if pending:
        if out:
            out[0]["content"] = "\n".join(pending) + "\n" + out[0]["content"]
        else:
            out = [{"role": "user", "content": "\n".join(pending)}]
    if not out:
        out = [{"role": "user", "content": "hi"}]
    return out


def parse_dzmm_sse(raw: bytes) -> str:
    """从 dzmm 的 SSE 文本里抽出全部 delta.content 拼成整段。"""
    text = raw.decode("utf-8", "replace")
    full = ""
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue
        for ch in obj.get("choices", []):
            full += ch.get("delta", {}).get("content", "")
    return full


# ------------------------------------------------------------------ 服务

class State:
    def __init__(self):
        self.cfg: Config | None = None
        self.up: Upstream | None = None

    def reset(self, cfg: Config):
        self.cfg = cfg
        self.up = Upstream(cfg)


STATE = State()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"dzmm-bridge/{__version__}"

    def log_message(self, fmt, *args):
        log(fmt % args, "DEBUG")

    def _send(self, code: int, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: Any):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _err(self, code: int, msg: str):
        self._json(code, {"error": {"message": msg}})

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        raw = self.path
        path = raw.split("?")[0].rstrip("/")
        if path.endswith("/models"):
            self._models()
        elif path.endswith("/status") or path == "/":
            self._status()
        elif path.endswith("/accounts"):
            self._accounts()
        elif path.endswith("/accounts/detail"):
            self._accounts_detail(raw)
        elif path.endswith("/quota"):
            self._quota()
        elif path.endswith("/images/get"):
            self._image_get(raw)
        else:
            self._err(404, "可用: GET /v1/models /v1/status /v1/accounts "
                           "/v1/accounts/detail /v1/quota, "
                           "POST /v1/chat/completions /v1/images/generations "
                           "/v1/checkin /v1/checkin/all /v1/config/port")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/chat/completions"):
            self._chat()
        elif path.endswith("/images/generations"):
            self._images()
        elif path.endswith("/checkin/all"):
            self._checkin_all()
        elif path.endswith("/checkin"):
            self._checkin()
        elif path.endswith("/config/port"):
            self._set_port()
        elif path.endswith("/accounts/probe"):
            self._probe_account()
        else:
            self._err(404, "仅支持 POST /v1/chat/completions /v1/images/generations "
                           "/v1/checkin /v1/checkin/all /v1/config/port /v1/accounts/probe")

    def _account(self):
        assert STATE.cfg is not None
        return STATE.cfg.active_account()

    def _models(self):
        # dzmm 忽略 model 字段，只有 default 有意义；给个稳定列表让客户端不报错
        data = [{"id": "default", "object": "model", "created": 0,
                 "owned_by": "dzmm", "name": "dzmm (default)"}]
        self._json(200, {"object": "list", "data": data})

    def _status(self):
        acc = self._account()
        bal = None
        quota = []
        chat_q = None
        if acc and STATE.up:
            bal = STATE.up.balance(acc)
            quota = STATE.up.quota(acc)
            chat_q = STATE.up.chat_quotas(acc)
        # 把配额整理成易读的 key->值，同时保留原始数组
        quota_map = {}
        for q in quota or []:
            qid = q.get("id") if isinstance(q, dict) else None
            if qid:
                quota_map[qid] = {"remaining": q.get("remaining"),
                                  "limit": q.get("limit"),
                                  "used": q.get("used"),
                                  "period": q.get("period"),
                                  "hoursUntilReset": q.get("hoursUntilReset")}
        self._json(200, {
            "status": "ok", "active": (acc or {}).get("label", ""),
            "accounts": len(STATE.cfg.accounts) if STATE.cfg else 0,
            "balance": bal,
            "quota": quota_map,
            "quota_raw": quota,
            "chat_quotas": chat_q,
        })

    def _quota(self):
        acc = self._account()
        if acc is None:
            self._err(503, "配置中没有可用账号")
            return
        quota = STATE.up.quota(acc) or []
        bal = STATE.up.balance(acc)
        chat_q = STATE.up.chat_quotas(acc)
        out = {}
        for q in quota:
            if isinstance(q, dict) and q.get("id"):
                out[q["id"]] = {"remaining": q.get("remaining"), "limit": q.get("limit"),
                                "used": q.get("used"), "period": q.get("period"),
                                "hoursUntilReset": q.get("hoursUntilReset")}
        # OpenAI 风格别名：生图次数 = image_generation.remaining
        ig = out.get("image_generation", {})
        self._json(200, {
            "active": acc.get("label", ""),
            "image_generation_remaining": ig.get("remaining"),
            "image_generation_limit": ig.get("limit"),
            "quotas": out,
            "quota_raw": quota,
            "balance": bal,
            "chat_quotas": chat_q,
        })

    def _images(self):
        acc = self._account()
        if acc is None:
            self._err(503, "配置中没有可用账号")
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            self._err(400, f"请求体解析失败: {e}")
            return
        prompt = body.get("prompt", "")
        if isinstance(prompt, list):
            # OpenAI images 允许 prompt 为数组？规范是字符串，这里兼容取第一个 text
            parts = [p.get("text", "") for p in prompt if isinstance(p, dict)]
            prompt = "\n".join(parts)
        if not prompt:
            self._err(400, "缺少 prompt")
            return
        n_images = int(body.get("n", 1))
        dimension = body.get("dimension", "1:1")
        model = body.get("model", "anime")
        wait = bool(body.get("wait", True))
        images = []
        last_err = None
        r = {}
        host = f"http://{self.headers.get('Host', f'{STATE.cfg.host}:{STATE.cfg.port}')}"
        for _ in range(max(1, n_images)):
            r = STATE.up.draw(acc, str(prompt), dimension, model, wait=wait)
            if r.get("images"):
                for im in r["images"]:
                    url = im.get("url") if isinstance(im, dict) else str(im)
                    # 相对路径 -> 经本桥代理的可下载绝对 URL（带 access token）
                    if url.startswith("/"):
                        from urllib.parse import quote
                        abs_url = host + "/v1/images/get?url=" + quote(url, safe="")
                    else:
                        abs_url = url
                    images.append({"url": abs_url, "revised_prompt": str(prompt)})
            elif r.get("error"):
                last_err = r["error"]
        # OpenAI images/generations 标准响应形状
        self._json(200, {"created": int(time.time()), "data": images,
                         "task": r, "error": last_err})

    def _image_get(self, raw_path: str):
        """代理下载 dzmm 生成的图片：?url=/api/draw/image/...&access=..."""
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(raw_path).query)
        target = qs.get("url", [""])[0]
        if not target:
            self._err(400, "缺少 url 参数")
            return
        if target.startswith("/"):
            full = STATE.cfg.base + target
        elif target.startswith("http://") or target.startswith("https://"):
            full = target
        else:
            self._err(400, "url 参数非法")
            return
        try:
            req = urllib.request.Request(full, method="GET")
            req.add_header("User-Agent", UA)
            ctx = STATE.up.tokens._ssl_ctx() if full.startswith("https") else None
            with urllib.request.urlopen(req, timeout=STATE.cfg.request_timeout, context=ctx) as resp:
                data = resp.read()
                ctype = resp.headers.get("Content-Type", "image/webp")
            self._send(200, data, ctype=ctype)
        except urllib.error.HTTPError as e:
            self._err(e.code, "图片下载失败: " + e.read().decode("utf-8", "replace")[:200])
        except Exception as e:
            self._err(502, str(e))

    def _checkin(self):
        acc = self._account()
        if acc is None:
            self._err(503, "配置中没有可用账号")
            return
        r = STATE.up.checkin(acc)
        # 签到成功后，顺带把可领取的积分任务一起领了
        if r.get("success") or r.get("alreadyCheckedIn"):
            try:
                r["claimed"] = STATE.up.claim_available(acc)
            except Exception as e:
                r["claimed"] = [{"success": False, "message": str(e)}]
        self._json(200, r)

    def _checkin_all(self):
        """签到 + 领取全部可领积分任务（可对指定 label 或当前号）。"""
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            body = {}
        label = body.get("label", "")
        if label:
            acc = STATE.cfg.account_by_label(label) if STATE.cfg else None
        else:
            acc = self._account()
        if acc is None:
            self._err(503, "没有可用账号")
            return
        signin = STATE.up.checkin(acc)
        claimed = STATE.up.claim_available(acc)
        bal = STATE.up.balance(acc)
        self._json(200, {"label": acc.get("label", ""), "signin": signin,
                         "claimed": claimed, "balance": {
                             "permanent": (bal or {}).get("credit"),
                             "temporary": (bal or {}).get("bonusCredit"),
                             "total": (bal or {}).get("total")}})

    def _set_port(self):
        """设置监听端口（写入 config，重启生效）。"""
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            port = int(body.get("port"))
            STATE.cfg.set_port(port)
            self._json(200, {"success": True, "port": port,
                             "note": "已保存，重启代理后生效"})
        except Exception as e:
            self._err(400, f"端口设置失败: {e}")

    def _detail_one(self, a: dict) -> dict:
        """查单个账号的额度明细；token 失效会在 error 里标注。"""
        item = {"label": a.get("label", ""), "enabled": a.get("enabled", True),
                "permanent": None, "temporary": None, "total": None,
                "image_remaining": None, "image_limit": None,
                "expiring_soon": None, "token": "unknown", "error": None}
        try:
            # 先强制刷新 token：失效 cookie（如账户5）会在这里抛 401
            STATE.up.tokens.get(a["cookie"], force=True)
            item["token"] = "ok"
        except urllib.error.HTTPError as e:
            item["token"] = f"HTTP {e.code}"
            item["error"] = f"token 刷新失败 HTTP {e.code}（cookie 可能已失效）"
            return item
        except Exception as e:
            item["token"] = "error"
            item["error"] = f"token 刷新失败: {str(e)[:80]}"
            return item
        try:
            bal = STATE.up.balance(a)
            if bal:
                item["permanent"] = bal.get("credit")
                item["temporary"] = bal.get("bonusCredit")
                item["total"] = bal.get("total")
                nx = bal.get("nextExpiring")
                if isinstance(nx, dict):
                    item["expiring_soon"] = {"amount": nx.get("amount"),
                                             "expireAt": nx.get("expireAt")}
            q = STATE.up.quota(a)
            for x in q or []:
                if isinstance(x, dict) and x.get("id") == "image_generation":
                    item["image_remaining"] = x.get("remaining")
                    item["image_limit"] = x.get("limit")
                    break
            cq = STATE.up.chat_quotas(a) or {}
            item["chat_quotas"] = cq.get("quotas") if isinstance(cq, dict) else None
        except Exception as e:
            item["error"] = (item.get("error") or "") + f" 额度查询失败: {str(e)[:80]}"
        return item

    def _accounts_detail(self, raw: str = ""):
        """检测账号额度（区分永久/临时）+ 生图次数 + token 有效性。
        ?label=xxx 只查单个账号；不带 label 则低速串行查全部。
        """
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        only = (qs.get("label") or [None])[0]
        if only:
            acc = STATE.cfg.account_by_label(only) if STATE.cfg else None
            if acc is None:
                self._err(404, f"找不到账号 label={only}")
                return
            self._json(200, {"accounts": [self._detail_one(acc)],
                             "active": (self._account() or {}).get("label", "")})
            return
        out = []
        for a in (STATE.cfg.accounts if STATE.cfg else []):
            out.append(self._detail_one(a))
            time.sleep(0.15)  # 低速串行
        self._json(200, {"accounts": out,
                         "active": (self._account() or {}).get("label", "")})

    def _probe_account(self):
        """对单个账号做一次极短 chat 探测，返回能否对话及扣费前后余额。
        用于定位"有积分却 402"——长输入预扣不足时，短输入仍可取 200。
        body: {label?, text?}  不传 label 用当前 active。
        """
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            body = {}
        label = body.get("label", "")
        acc = (STATE.cfg.account_by_label(label) if STATE.cfg else None) if label else self._account()
        if acc is None:
            self._err(503, "没有可用账号")
            return
        text = str(body.get("text") or "hi")[:200]
        before = STATE.up.balance(acc) or {}
        obj = {"model": "default", "messages": [{"role": "user", "content": text}]}
        r = {"label": acc.get("label", ""), "input_chars": len(text),
             "before": {"credit": before.get("credit"),
                        "bonusCredit": before.get("bonusCredit"),
                        "total": before.get("total")}}
        try:
            status, resp = STATE.up.open_chat(acc, obj["messages"], "default")
            raw = resp.read()
            resp.close()
            # 取一小段输出内容
            content = ""
            for line in raw.splitlines():
                if line.startswith(b"data:"):
                    try:
                        o = json.loads(line[5:].strip())
                        for ch in o.get("choices", []):
                            content += ch.get("delta", {}).get("content", "")
                    except Exception:
                        pass
            r.update({"ok": True, "http_status": status,
                      "reply_preview": content[:80]})
        except urllib.error.HTTPError as e:
            eb = e.read().decode("utf-8", "replace")
            r.update({"ok": False, "http_status": e.code, "error": eb[:300]})
        except Exception as e:
            r.update({"ok": False, "error": f"{type(e).__name__}: {e}"})
        after = STATE.up.balance(acc) or {}
        r["after"] = {"credit": after.get("credit"),
                      "bonusCredit": after.get("bonusCredit"),
                      "total": after.get("total")}
        self._json(200, r)

    def _accounts(self):
        arr = []
        for a in (STATE.cfg.accounts if STATE.cfg else []):
            arr.append({"label": a.get("label", ""), "enabled": a.get("enabled", True)})
        self._json(200, {"accounts": arr,
                         "active": (self._account() or {}).get("label", "")})

    def _chat(self):
        acc = self._account()
        if acc is None:
            self._err(503, "配置中没有可用账号（请先添加游客 cookie）")
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception as e:
            self._err(400, f"请求体解析失败: {e}")
            return

        stream = bool(body.get("stream"))
        model = body.get("model", "default")
        msgs = sanitize(body.get("messages", []))
        try:
            status, resp = STATE.up.open_chat(acc, msgs, model)
        except urllib.error.HTTPError as e:
            b = e.read().decode("utf-8", "replace")
            self._err(e.code, b[:400])
            return
        except Exception as e:
            self._err(502, f"上游请求失败: {type(e).__name__}: {e}")
            return

        cid = "chatcmpl-" + uuid.uuid4().hex
        created = int(time.time())

        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for line in resp:
                    if not line.startswith(b"data:"):
                        continue
                    payload = line[5:].strip()
                    if not payload or payload == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        continue
                    content = ""
                    for ch in obj.get("choices", []):
                        content += ch.get("delta", {}).get("content", "")
                    if not content:
                        continue
                    chunk = {
                        "id": cid, "object": "chat.completion.chunk",
                        "created": created, "model": model,
                        "choices": [{"index": 0,
                                     "delta": {"role": "assistant", "content": content},
                                     "finish_reason": None}],
                    }
                    self.wfile.write(
                        b"data: " + json.dumps(chunk, ensure_ascii=False,
                                               separators=(",", ":")).encode() + b"\n\n")
                    self.wfile.flush()
                tail = {
                    "id": cid, "object": "chat.completion.chunk",
                    "created": created, "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0,
                              "total_tokens": 0},
                }
                self.wfile.write(b"data: " + json.dumps(tail, ensure_ascii=False,
                                                         separators=(",", ":")).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except Exception as e:
                log(f"stream 中断: {e}", "WARN")
            finally:
                resp.close()
            return

        # 非流式：聚合后返回标准 chat.completion
        try:
            raw = resp.read()
        finally:
            resp.close()
        full = parse_dzmm_sse(raw)
        self._json(200, {
            "id": cid, "object": "chat.completion", "created": created, "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": full},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        })


def run(cfg: Config):
    global _VERBOSE
    _VERBOSE = cfg.verbose
    probs = cfg.problems()
    if probs:
        for p in probs:
            print("  - " + p, file=sys.stderr)
        die("配置有问题，请修正后再启动")
    for w in cfg.warnings():
        log(w, "WARN")
    STATE.reset(cfg)
    srv = ThreadingHTTPServer((cfg.host, cfg.port), Handler)
    log(f"dzmm-bridge {__version__} 启动: http://{cfg.host}:{cfg.port}/v1")
    log(f"上游: {cfg.base}  活动账号: {(cfg.active_account() or {}).get('label', '无')}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def check(cfg: Config):
    print("=== 配置自检 ===")
    for p in cfg.problems():
        print("  [错误] " + p)
    for w in cfg.warnings():
        print("  [警告] " + w)
    print(f"  监听   {cfg.host}:{cfg.port}")
    print(f"  上游   {cfg.base}")
    print(f"  账号数 {len(cfg.accounts)}，活动 {(cfg.active_account() or {}).get('label', '无')}")
    acc = cfg.active_account()
    if not acc:
        print("  没有可用账号，跳过 token/额度探测")
        return
    print("=== token 刷新 ===")
    try:
        up = Upstream(cfg)
        tok = up.tokens.get(acc["cookie"], force=True)
        print("  token ok:", tok[:40], "...")
    except Exception as e:
        print("  token 失败:", type(e).__name__, e)
        return
    print("=== 额度查询 ===")
    print("   balance:", up.balance(acc))
    print("=== 免费次数/生图次数 (credits.getQuotaOverview) ===")
    for q in up.quota(acc):
        print("  ", q)


def main():
    ap = argparse.ArgumentParser(description="dzmm.ai 本地 OpenAI 兼容代理")
    ap.add_argument("-c", "--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--check", action="store_true", help="只自检，不启动服务")
    args = ap.parse_args()
    cfg = load_config(Path(args.config))
    if args.check:
        check(cfg)
    else:
        run(cfg)


if __name__ == "__main__":
    main()
