#!/usr/bin/env python3
"""
dzmm-bridge GUI — 管理 dzmm 游客号 cookie + 启动本地 OpenAI 兼容代理。

零第三方依赖（标准库 tkinter）。所有网络操作丢后台线程，主线程只更新界面。
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import dzmm_bridge as core  # noqa: E402

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError as e:
    print(f"tkinter 不可用：{e}", file=sys.stderr)
    sys.exit(2)

FONT = ("Microsoft YaHei UI", 9)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
MONO = ("Consolas", 9)


def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


class App:
    def __init__(self, root: tk.Tk, cfg: core.Config):
        self.root = root
        self.cfg = cfg
        self.q: queue.Queue = queue.Queue()
        self.server: ThreadingHTTPServer | None = None
        self.server_thread: threading.Thread | None = None
        self.root.title(f"dzmm-bridge v{core.__version__}")
        self.root.geometry("860x600")
        self.root.minsize(760, 520)
        self._build()
        self._poll_q()
        self._reload_table()

    # ---------- UI ----------
    def _build(self):
        top = ttk.Frame(self.root, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="dzmm-bridge", font=FONT_B).pack(side="left")
        ttk.Label(top, text="  本地 OpenAI 兼容代理 · 游客号池",
                  font=FONT).pack(side="left")
        ttk.Button(top, text="使用说明", command=self._help).pack(side="right")

        # 服务控制条
        ctl = ttk.LabelFrame(self.root, text="服务", padding=8)
        ctl.pack(fill="x", padx=10, pady=(4, 6))
        self.status_var = tk.StringVar(value="已停止")
        ttk.Label(ctl, textvariable=self.status_var, font=FONT_B, width=14).pack(side="left")
        self.addr_var = tk.StringVar(
            value=f"http://{self.cfg.host}:{self.cfg.port}/v1")
        ttk.Entry(ctl, textvariable=self.addr_var, width=34,
                  font=MONO, state="readonly").pack(side="left", padx=6)
        ttk.Button(ctl, text="启动", command=self._start).pack(side="left", padx=2)
        ttk.Button(ctl, text="停止", command=self._stop).pack(side="left", padx=2)
        ttk.Button(ctl, text="复制地址", command=self._copy_addr).pack(side="left", padx=2)
        ttk.Label(ctl, text="  端口：").pack(side="left")
        self.port_var = tk.StringVar(value=str(self.cfg.port))
        ttk.Entry(ctl, textvariable=self.port_var, width=7,
                  font=MONO).pack(side="left", padx=2)
        ttk.Button(ctl, text="改端口", command=self._set_port).pack(side="left", padx=2)

        # 账号表
        mid = ttk.LabelFrame(self.root, text="游客号池（cookie = 一个账号；token 自动刷新）",
                             padding=6)
        mid.pack(fill="both", expand=True, padx=10, pady=4)
        cols = ("active", "label", "permanent", "temporary", "image",
                "cookie", "enabled")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=10)
        for c, t, w in [("active", "启用中", 52), ("label", "备注名", 110),
                        ("permanent", "永久积分", 72), ("temporary", "临时积分", 72),
                        ("image", "生图次数", 68),
                        ("cookie", "cookie (sb-rls-auth-token)", 360),
                        ("enabled", "可用", 44)]:
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w")
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda e: self._set_active())

        btns = ttk.Frame(self.root, padding=(10, 2))
        btns.pack(fill="x")
        ttk.Button(btns, text="添加 cookie", command=self._add).pack(side="left", padx=2)
        ttk.Button(btns, text="设为启用", command=self._set_active).pack(side="left", padx=2)
        ttk.Button(btns, text="编辑", command=self._edit).pack(side="left", padx=2)
        ttk.Button(btns, text="删除", command=self._delete).pack(side="left", padx=2)
        ttk.Button(btns, text="删除全部", command=self._clear).pack(side="left", padx=2)
        ttk.Button(btns, text="批量查额度", command=self._batch_quota).pack(side="left", padx=2)
        ttk.Button(btns, text="测试选中号", command=self._test_one).pack(side="left", padx=2)
        ttk.Button(btns, text="导入", command=self._import).pack(side="left", padx=2)
        ttk.Button(btns, text="导出", command=self._export).pack(side="left", padx=2)

        # 额度 / 生图 / 签到 面板
        quota = ttk.LabelFrame(self.root, text="额度 · 生图 · 签到（当前启用号）", padding=8)
        quota.pack(fill="x", padx=10, pady=4)
        self.quota_var = tk.StringVar(value="未查询 —— 点“刷新额度”")
        self.quota_lbl = ttk.Label(quota, textvariable=self.quota_var,
                                   font=("Consolas", 10), justify="left")
        self.quota_lbl.grid(row=0, column=0, columnspan=5, sticky="w")
        ttk.Button(quota, text="刷新额度", command=self._refresh_quota).grid(row=1, column=0, padx=2, pady=6)
        ttk.Button(quota, text="生图…", command=self._draw_gui).grid(row=1, column=1, padx=2, pady=6)
        ttk.Button(quota, text="签到+领奖", command=self._checkin_gui).grid(row=1, column=2, padx=2, pady=6)
        ttk.Button(quota, text="测对话(402诊断)", command=self._probe_gui).grid(row=1, column=3, padx=2, pady=6)
        ttk.Button(quota, text="复制生图地址", command=self._copy_img_addr).grid(row=1, column=4, padx=2, pady=6)

        logf = ttk.LabelFrame(self.root, text="日志", padding=6)
        logf.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self.logtext = tk.Text(logf, height=8, font=MONO, wrap="word")
        self.logtext.pack(fill="both", expand=True)
        self._log("就绪。先添加游客 cookie，再启动服务。")

    def _log(self, msg: str):
        self.logtext.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
        self.logtext.see("end")

    def _poll_q(self):
        try:
            while True:
                msg = self.q.get_nowait()
                self._log(msg)
        except queue.Empty:
            pass
        self.root.after(250, self._poll_q)

    def _bg(self, fn, *a):
        def run():
            try:
                fn(*a)
            except Exception as e:
                self.q.put(f"[错误] {type(e).__name__}: {e}")
        threading.Thread(target=run, daemon=True).start()

    def _selected(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        label = self.tree.item(sel[0], "values")[1]
        return self.cfg.account_by_label(label)

    def _reload_table(self):
        for r in self.tree.get_children():
            self.tree.delete(r)
        active = self.cfg.active_label
        for a in self.cfg.accounts:
            q = a.get("_quota") or {}
            self.tree.insert("", "end", values=(
                "★" if a.get("label") == active else "",
                a.get("label", ""),
                q.get("permanent", "…") if a.get("_checked") else "—",
                q.get("temporary", "…") if a.get("_checked") else "—",
                (f"{q.get('image_remaining')}/{q.get('image_limit')}"
                 if q.get("image_remaining") is not None else "—") if a.get("_checked") else "—",
                (a.get("cookie") or "")[:46] + "…",
                "是" if a.get("enabled", True) else "否",
            ))

    # ---------- 账号操作 ----------
    def _add(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("添加游客 cookie")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)
        f = ttk.Frame(dlg, padding=14)
        f.grid(row=0, column=0)
        ttk.Label(f, text="备注名").grid(row=0, column=0, sticky="w", pady=4)
        lv = tk.StringVar(value=f"号{len(self.cfg.accounts)+1}")
        ttk.Entry(f, textvariable=lv, width=34).grid(row=0, column=1, pady=4)
        ttk.Label(f, text="sb-rls-auth-token").grid(row=1, column=0, sticky="nw", pady=4)
        cv = tk.StringVar()
        ttk.Entry(f, textvariable=cv, width=60).grid(row=1, column=1, pady=4)
        ttk.Label(f, text="从浏览器 Cookie 复制完整值（base64- 开头）",
                  font=("Microsoft YaHei UI", 8)).grid(row=2, column=1, sticky="w")
        def ok():
            ck = cv.get().strip()
            if len(ck) < 20:
                messagebox.showwarning("提示", "cookie 太短，请粘贴完整值", parent=dlg)
                return
            if any(a.get("cookie") == ck for a in self.cfg.accounts):
                messagebox.showwarning("提示", "该 cookie 已存在", parent=dlg)
                return
            self.cfg.accounts.append({"label": lv.get() or f"号{len(self.cfg.accounts)+1}",
                                      "cookie": ck, "enabled": True})
            if not self.cfg.active_label:
                self.cfg.active_label = lv.get()
            self.cfg.save()
            self._reload_table()
            self._log(f"已添加账号：{lv.get()}")
            dlg.destroy()
        ttk.Button(f, text="确定", command=ok).grid(row=3, column=1, sticky="e", pady=8)

    def _edit(self):
        a = self._selected()
        if not a:
            messagebox.showinfo("提示", "请先选中一行")
            return
        new_label = tk.simpledialog.askstring("编辑备注名", "备注名：",
                                              initialvalue=a.get("label", ""), parent=self.root)
        if new_label is None:
            return
        old = a.get("label")
        a["label"] = new_label
        if self.cfg.active_label == old:
            self.cfg.active_label = new_label
        self.cfg.save()
        self._reload_table()

    def _delete(self):
        a = self._selected()
        if not a:
            messagebox.showinfo("提示", "请先选中一行")
            return
        if not messagebox.askyesno("确认", f"删除账号 {a.get('label')}？"):
            return
        self.cfg.accounts.remove(a)
        if self.cfg.active_label == a.get("label"):
            self.cfg.active_label = self.cfg.accounts[0]["label"] if self.cfg.accounts else ""
        self.cfg.save()
        self._reload_table()

    def _clear(self):
        if not messagebox.askyesno("确认", "删除全部账号？"):
            return
        self.cfg.accounts = []
        self.cfg.active_label = ""
        self.cfg.save()
        self._reload_table()

    def _set_active(self):
        a = self._selected()
        if not a:
            messagebox.showinfo("提示", "请先选中一行")
            return
        self.cfg.save_active(a["label"])
        self._reload_table()
        self._log(f"启用账号：{a['label']}")

    def _balance(self):
        a = self._account_for_query()
        if not a:
            return
        self._log(f"查询 {a['label']} 额度…")
        def work():
            bal = self.cfg and core.Upstream(self.cfg).balance(a)
            self.q.put(f"额度 {a['label']}: {bal}")
        self._bg(work)

    def _account_for_query(self):
        a = self._selected() or self.cfg.active_account()
        if not a:
            messagebox.showinfo("提示", "没有可用账号")
            return None
        return a

    def _fmt_quota(self, qmap: dict, bal: dict) -> str:
        def g(k, f):
            v = qmap.get(k, {}).get(f)
            return "?" if v is None else str(v)
        ig = g("image_generation", "remaining") + "/" + g("image_generation", "limit")
        se = g("search", "remaining") + "/" + g("search", "limit")
        ed = g("image_editing", "remaining") + "/" + g("image_editing", "limit")
        hrs = g("image_generation", "hoursUntilReset")
        credit = (bal or {}).get("total", "?")
        bonus = (bal or {}).get("bonusCredit", "?")
        return (f"生图次数 {ig}  ·  图片编辑 {ed}  ·  搜索次数 {se}  "
                f"·  积分 {credit}（赠 {bonus}）  ·  生图重置约 {hrs}h 后")

    def _refresh_quota(self):
        a = self.cfg.active_account()
        if not a:
            messagebox.showinfo("提示", "没有启用账号")
            return
        self.quota_var.set("查询中…")
        def work():
            try:
                up = core.Upstream(self.cfg)
                q = up.quota(a)
                qmap = {x.get("id"): x for x in q if isinstance(x, dict)}
                bal = up.balance(a)
                self.q.put(f"额度已刷新：{a['label']}")
                self.root.after(0, lambda: self.quota_var.set(self._fmt_quota(qmap, bal)))
            except Exception as e:
                self.root.after(0, lambda: self.quota_var.set(f"查询失败：{e}"))
        self._bg(work)

    def _batch_quota(self):
        """批量检测所有账号：永久/临时积分 + 生图次数。"""
        if not self.cfg.accounts:
            messagebox.showinfo("提示", "没有账号")
            return
        self._log(f"批量查询 {len(self.cfg.accounts)} 个账号额度中（低速串行）…")
        def work():
            up = core.Upstream(self.cfg)
            ok = 0
            for a in self.cfg.accounts:
                try:
                    bal = up.balance(a) or {}
                    q = up.quota(a) or []
                    image = next((x for x in q if isinstance(x, dict)
                                  and x.get("id") == "image_generation"), {})
                    a["_quota"] = {
                        "permanent": bal.get("credit"),
                        "temporary": bal.get("bonusCredit"),
                        "total": bal.get("total"),
                        "image_remaining": image.get("remaining"),
                        "image_limit": image.get("limit"),
                    }
                    a["_checked"] = True
                    ok += 1
                    self.q.put(f"{a['label']}: 永久{bal.get('credit')} "
                               f"临时{bal.get('bonusCredit')} "
                               f"生图{image.get('remaining')}/{image.get('limit')}")
                except Exception as e:
                    a["_quota"] = {"permanent": "ERR", "temporary": "ERR"}
                    a["_checked"] = True
                    self.q.put(f"{a['label']}: 查询失败 {str(e)[:60]}")
                time.sleep(0.15)
            self.q.put(f"批量查询完成，成功 {ok}/{len(self.cfg.accounts)}")
            self.root.after(0, self._reload_table)
        self._bg(work)

    def _test_one(self):
        """只测试表格里选中的那一个账号：token 有效性 + 额度，不碰其他号。"""
        a = self._selected()
        if not a:
            messagebox.showinfo("提示", "请先在账号表里点选一个账号（单击选中行）")
            return
        label = a.get("label", "")
        self._log(f"单独测试 {label} …")
        self.quota_var.set(f"测试 {label} 中…")

        def work():
            up = core.Upstream(self.cfg)
            lines = [f"账号 {label}:"]
            try:
                up.tokens.get(a["cookie"], force=True)
                lines.append("  token: OK")
            except urllib.error.HTTPError as e:
                lines.append(f"  token: 失效 HTTP {e.code}（cookie 需更换）")
                self.q.put(" | ".join(lines))
                self.root.after(0, lambda: self.quota_var.set(" / ".join(lines)))
                return
            except Exception as e:
                lines.append(f"  token: 失败 {str(e)[:60]}")
            try:
                bal = up.balance(a) or {}
                lines.append(f"  永久积分 {bal.get('credit')} / 临时 {bal.get('bonusCredit')}"
                             f" / 共 {bal.get('total')}")
                nx = bal.get("nextExpiring")
                if isinstance(nx, dict):
                    lines.append(f"  即将过期 {nx.get('amount')}（{nx.get('expireAt')}）")
                q = up.quota(a) or []
                image = next((x for x in q if isinstance(x, dict)
                              and x.get("id") == "image_generation"), {})
                lines.append(f"  生图 {image.get('remaining')}/{image.get('limit')}")
                cq = up.chat_quotas(a) or {}
                tq = (cq.get("quotas") or {}).get("turbo", {}) if isinstance(cq, dict) else {}
                lines.append(f"  对话turbo {tq.get('remaining')}/{tq.get('total')}")
                a["_quota"] = {"permanent": bal.get("credit"),
                               "temporary": bal.get("bonusCredit"),
                               "total": bal.get("total"),
                               "image_remaining": image.get("remaining"),
                               "image_limit": image.get("limit")}
                a["_checked"] = True
                self.root.after(0, self._reload_table)
            except Exception as e:
                lines.append(f"  额度查询失败: {str(e)[:60]}")
            text = "  ·  ".join(lines)
            self.q.put(text)
            self.root.after(0, lambda: self.quota_var.set(text))

        self._bg(work)

    def _probe_gui(self):
        """对选中账号（无选中则当前号）发一次极短 chat，诊断 402 是余额真不足还是输入过长预扣。"""
        a = self._selected() or self.cfg.active_account()
        if not a:
            messagebox.showinfo("提示", "没有可用账号")
            return
        label = a.get("label", "")
        self.quota_var.set(f"测对话 {label} 中…")
        self._log(f"对话探测 {label}（短输入 hi）…")

        def work():
            up = core.Upstream(self.cfg)
            try:
                before = up.balance(a) or {}
                obj = {"model": "default", "messages": [{"role": "user", "content": "hi"}]}
                status, resp = up.open_chat(a, obj["messages"], "default")
                raw = resp.read()
                resp.close()
                content = ""
                for line in raw.splitlines():
                    if line.startswith(b"data:"):
                        try:
                            o = json.loads(line[5:].strip())
                            for ch in o.get("choices", []):
                                content += ch.get("delta", {}).get("content", "")
                        except Exception:
                            pass
                after = up.balance(a) or {}
                used = (before.get("bonusCredit") or 0) - (after.get("bonusCredit") or 0)
                text = (f"{label}: 对话 OK (HTTP {status})，回复“{content[:30]}…” "
                        f"临时分 {before.get('bonusCredit')}→{after.get('bonusCredit')}（扣{used:.2f}）")
            except urllib.error.HTTPError as e:
                eb = e.read().decode("utf-8", "replace")
                text = f"{label}: 对话失败 HTTP {e.code} {eb[:120]}"
            except Exception as e:
                text = f"{label}: 对话异常 {type(e).__name__}: {str(e)[:100]}"
            self.q.put(text)
            self.root.after(0, lambda: self.quota_var.set(text))

        self._bg(work)

    def _set_port(self):
        raw = self.port_var.get().strip()
        try:
            port = int(raw)
            self.cfg.set_port(port)
            self.port_var.set(str(port))
            messagebox.showinfo("完成", f"端口已设为 {port}，重启服务后生效")
            self._log(f"端口已设为 {port}（重启生效）")
        except Exception as e:
            messagebox.showerror("失败", str(e))

    def _draw_gui(self):
        a = self.cfg.active_account()
        if not a:
            messagebox.showinfo("提示", "没有启用账号")
            return
        prompt = tk.simpledialog.askstring("生图", "输入画面描述（英文效果较好）：",
                                           parent=self.root)
        if not prompt:
            return
        dim = tk.simpledialog.askstring("生图", "尺寸（1:1 / 16:9 / 9:16），回车默认 1:1：",
                                        initialvalue="1:1", parent=self.root)
        if dim is None:
            return
        dim = dim.strip() or "1:1"
        self._log(f"生图中：{prompt[:40]}…（约 10-30 秒）")
        def work():
            try:
                r = core.Upstream(self.cfg).draw(a, prompt, dimension=dim, model="anime",
                                                  wait=True)
                if r.get("images"):
                    # 下载到本地工作目录
                    from urllib.request import Request, urlopen
                    out = base_dir() / "draw_latest.webp"
                    tok = core.Upstream(self.cfg).tokens.get(a["cookie"])
                    for im in r["images"]:
                        p = im.get("url") if isinstance(im, dict) else str(im)
                        full = self.cfg.base + p if p.startswith("/") else p
                        req = Request(full, headers={"User-Agent": core.UA,
                                                     "Authorization": "Bearer " + tok})
                        ctx = None
                        with urlopen(req, timeout=60, context=ctx) as resp:
                            data = resp.read()
                        out.write_bytes(data)
                        self.q.put(f"生图完成：{r.get('status')} taskId={r.get('taskId')}")
                        self.q.put(f"图片已保存：{out}")
                        break
                else:
                    self.q.put(f"生图失败：{r.get('error')}")
                self.root.after(0, self._refresh_quota)
            except Exception as e:
                self.q.put(f"[错误] 生图：{type(e).__name__}: {e}")
        self._bg(work)

    def _checkin_gui(self):
        a = self.cfg.active_account()
        if not a:
            messagebox.showinfo("提示", "没有启用账号")
            return
        self._log("签到+领奖中…")
        def work():
            up = core.Upstream(self.cfg)
            r = up.checkin(a)
            if r.get("success"):
                self.q.put(f"签到成功：{r.get('message', '')}")
            elif r.get("alreadyCheckedIn"):
                self.q.put("今天已签到过")
            else:
                self.q.put(f"签到失败：{r.get('error', r)}")
            # 领取可领积分任务
            claimed = r.get("claimed")
            if claimed is None:
                claimed = up.claim_available(a)
            got = [c for c in claimed if c.get("success")]
            if got:
                total = sum((c.get("reward") or 0) for c in got if isinstance(c.get("reward"), (int, float)))
                names = [c.get("title") or c.get("taskKey") for c in got]
                self.q.put(f"额外领取 {len(got)} 项奖励(+{total}积分)：{'、'.join(map(str,names))}")
            else:
                self.q.put("没有可额外领取的积分任务")
            bal = up.balance(a) or {}
            self.q.put(f"当前：永久 {bal.get('credit')} / 临时 {bal.get('bonusCredit')} / 共 {bal.get('total')}")
            self.root.after(0, self._refresh_quota)
        self._bg(work)

    def _copy_img_addr(self):
        host = f"http://{self.cfg.host}:{self.cfg.port}/v1/images/generations"
        self.root.clipboard_clear()
        self.root.clipboard_append(host)
        self._log(f"生图 API 地址已复制：{host}")

    def _import(self):
        p = filedialog.askopenfilename(filetypes=[("JSON", "*.json"), ("所有", "*.*")])
        if not p:
            return
        try:
            raw = Path(p).read_text(encoding="utf-8")
            added, skipped = self.cfg.import_json(raw)
            self._reload_table()
            messagebox.showinfo("完成", f"导入 {added} 个，跳过 {skipped} 个")
        except Exception as e:
            messagebox.showerror("失败", str(e))

    def _export(self):
        p = filedialog.asksaveasfilename(defaultextension=".json",
                                         initialfile="dzmm_accounts.json",
                                         filetypes=[("JSON", "*.json")])
        if not p:
            return
        Path(p).write_text(self.cfg.export_json(), encoding="utf-8")
        messagebox.showinfo("完成", f"已导出到 {p}")

    # ---------- 服务控制 ----------
    def _start(self):
        if self.server:
            messagebox.showinfo("提示", "服务已启动")
            return
        probs = self.cfg.problems()
        if probs:
            messagebox.showerror("配置错误", "\n".join(probs))
            return
        core.STATE.reset(self.cfg)
        core._VERBOSE = False
        try:
            self.server = ThreadingHTTPServer((self.cfg.host, self.cfg.port), core.Handler)
        except Exception as e:
            messagebox.showerror("启动失败", str(e))
            return
        def serve():
            self.server.serve_forever()
        self.server_thread = threading.Thread(target=serve, daemon=True)
        self.server_thread.start()
        self.status_var.set("运行中")
        self._log(f"服务已启动：http://{self.cfg.host}:{self.cfg.port}/v1")

    def _stop(self):
        if not self.server:
            return
        self.server.shutdown()
        self.server.server_close()
        self.server = None
        self.status_var.set("已停止")
        self._log("服务已停止")

    def _copy_addr(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.addr_var.get())
        self._log("地址已复制")

    def _help(self):
        messagebox.showinfo("使用说明",
            "1. 浏览器登录 www.dzmm.ai，从 Cookie 里复制 sb-rls-auth-token（base64- 开头）。\n"
            "   每个游客号就是一条 cookie，可添加多个组成号池。\n"
            "2. 点“启动”。\n"
            "3. 到第三方工具里填：\n"
            "     Base URL / API 地址：http://127.0.0.1:8787/v1\n"
            "     API Key：任意非空字符串（本机代理不校验）\n"
            "     模型名：default\n"
            "4. token 由 cookie 自动刷新（1h），无需手动管。\n"
            "5. 双击账号行或选中后点“设为启用”来切换当前使用的号。\n\n"
            "【额度/生图/签到面板】\n"
            "   刷新额度：显示生图次数/图片编辑/搜索次数/积分（对应网页 /settings/credits）。\n"
            "   生图…：输入描述直接生成，图片保存到本目录 draw_latest.webp。\n"
            "   签到：领取每日签到奖励（+5 限时积分）。\n\n"
            "【额外 API（本机）】\n"
            "   GET  /v1/quota                 查生图/搜索次数与积分\n"
            "   POST /v1/images/generations    生图，body={\"prompt\":\"...\",\"n\":1}\n"
            "        （OpenAI 标准形状，data[].url 可直接在浏览器打开/下载）\n"
            "   POST /v1/checkin               每日签到\n"
            "   GET  /v1/images/get?url=...    图片下载代理\n\n"
            "注意：低速串行使用，别并发，会被 429。端口以界面显示为准（默认 8787）。")


def main():
    cfg_path = base_dir() / "config.json"
    created = core.ensure_config(cfg_path)
    cfg = core.load_config(cfg_path)
    root = tk.Tk()
    App(root, cfg)
    root.mainloop()


if __name__ == "__main__":
    main()
