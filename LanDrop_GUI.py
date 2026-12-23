#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LanDrop 桌面版 — 双击即用，无需命令行和浏览器"""

import json
import os
import queue
import secrets
import traceback
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import lan_drop

PORT = 8765
FONT = ("Microsoft YaHei UI", 10)
FONT_B = ("Microsoft YaHei UI", 10, "bold")
FONT_T = ("Microsoft YaHei UI", 15, "bold")
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "LanDrop")
CONFIG_FILE = os.path.join(CONFIG_DIR, "receive_dir.txt")
LOG_FILE = os.path.join(CONFIG_DIR, "landrop.log")
DEFAULT_RECEIVE_DIR = os.path.join(os.path.expanduser("~"), "Downloads", "LanDrop接收")


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def is_image(path):
    return os.path.splitext(path)[1].lower() in IMAGE_EXTS


def file_icon(path):
    ext = os.path.splitext(path)[1].lower()
    if is_image(path):
        return "🖼"
    if ext in (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"):
        return "🎬"
    if ext in (".mp3", ".wav", ".flac", ".m4a"):
        return "🎵"
    if os.path.isdir(path):
        return "📂"
    return "📄"


def log(msg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%m-%d %H:%M:%S") + " " + str(msg) + "\n")
    except OSError:
        pass


def load_receive_dir():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            p = f.read().strip()
        if p and os.path.isdir(p):
            return p
    except OSError:
        pass
    return DEFAULT_RECEIVE_DIR


def save_receive_dir(path):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write(path)
    except OSError:
        pass


def pick_port(start):
    for p in range(start, start + 20):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("0.0.0.0", p))
            s.close()
            return p
        except OSError:
            continue
    raise RuntimeError("找不到可用端口")


class LanDropApp:
    def __init__(self, root):
        self.root = root
        self.root.title("LanDrop · 局域网直传")
        self.root.geometry("880x700")
        self.root.minsize(780, 580)
        self.code = ""
        self.busy = False
        self.cancel_flag = False
        self.peers = {}
        self.manual_peers = {}
        self.server = None
        self.app = None
        self._known_files = None
        self.msg_last_seq = 0
        self.ui_queue = queue.Queue()
        self._link_paths = {}
        self._thumbs = []

        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure("TButton", font=FONT, padding=6)
        style.configure("Title.TLabel", font=FONT_T)
        style.configure("Head.TLabel", font=FONT_B)
        style.configure("Hint.TLabel", font=("Microsoft YaHei UI", 9), foreground="#666666")

        self.build_ui()
        self.start_backend()
        self.refresh_peers()
        self.refresh_files()
        self.refresh_messages()
        self.pump_ui()

    def build_ui(self):
        r = self.root
        top = ttk.Frame(r, padding=(16, 12, 16, 8))
        top.pack(fill="x")
        ttk.Label(top, text="LanDrop 局域网直传", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="  两台电脑连同一个 Wi-Fi，免安装、不过云端、不限文件大小",
                  style="Hint.TLabel").pack(side="left", pady=(6, 0))

        self.lbl_banner = tk.Label(r, text="⚪ 就绪 · 等待传输",
                                   font=("Microsoft YaHei UI", 11, "bold"),
                                   bg="#eef3fb", fg="#1a5fb4", anchor="w", padx=14, pady=8)
        self.lbl_banner.pack(fill="x", padx=16, pady=(0, 8))

        info = ttk.LabelFrame(r, text=" 本机信息 ", padding=(12, 8))
        info.pack(fill="x", padx=16, pady=(0, 8))
        row1 = ttk.Frame(info)
        row1.pack(fill="x")
        ttk.Label(row1, text="设备名：", font=FONT_B).pack(side="left")
        self.lbl_name = ttk.Label(row1, text="", font=FONT)
        self.lbl_name.pack(side="left")
        ttk.Label(row1, text="      访问地址：", font=FONT_B).pack(side="left")
        self.lbl_addr = ttk.Label(row1, text="", font=FONT, foreground="#1a5fb4")
        self.lbl_addr.pack(side="left")
        ttk.Button(row1, text="复制地址", command=self.copy_addr, width=10).pack(side="left", padx=8)
        ttk.Button(row1, text="打开网页版", command=self.open_web, width=12).pack(side="left")

        row2 = ttk.Frame(info)
        row2.pack(fill="x", pady=(6, 0))
        ttk.Label(row2, text="口令（可选，两台填同样的才需填）：", style="Hint.TLabel").pack(side="left")
        self.entry_code = ttk.Entry(row2, width=14, font=FONT, show="*")
        self.entry_code.pack(side="left", padx=4)
        ttk.Button(row2, text="应用口令", command=self.apply_code, width=10).pack(side="left", padx=4)
        self.lbl_code_state = ttk.Label(row2, text="当前：未启用（同网直接互传）", style="Hint.TLabel")
        self.lbl_code_state.pack(side="left", padx=10)

        row3 = ttk.Frame(info)
        row3.pack(fill="x", pady=(6, 0))
        ttk.Label(row3, text="接收文件夹：", font=FONT_B).pack(side="left")
        self.lbl_dir = ttk.Label(row3, text="", style="Hint.TLabel")
        self.lbl_dir.pack(side="left", fill="x", expand=True, padx=(2, 8))
        ttk.Button(row3, text="更改位置…", command=self.choose_receive_dir, width=12).pack(side="right", padx=(4, 0))
        ttk.Button(row3, text="打开文件夹", command=self.open_dir, width=12).pack(side="right")

        body = ttk.Frame(r, padding=(16, 4))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        # 左：同网设备 + 发送
        left = ttk.LabelFrame(body, text=" ① 同网设备 · 选一台发送 ", padding=(10, 8))
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        left.rowconfigure(1, weight=1)
        ttk.Label(left, text="下面列出同一 Wi-Fi 下也运行了 LanDrop 的电脑：",
                  style="Hint.TLabel").pack(anchor="w")
        self.peer_list = tk.Listbox(left, font=FONT, selectmode="single", activestyle="none",
                                    highlightthickness=1, bd=0)
        self.peer_list.pack(fill="both", expand=True, pady=8)
        self.peer_list.bind("<<ListboxSelect>>", self.on_peer_select)
        btns = ttk.Frame(left)
        btns.pack(fill="x")
        ttk.Button(btns, text="📁 选择文件", command=self.choose_files).pack(
            side="left", fill="x", expand=True, padx=(0, 4))
        ttk.Button(btns, text="📂 选择文件夹", command=self.choose_dir).pack(
            side="left", fill="x", expand=True, padx=(4, 4))
        ttk.Button(btns, text="➕ 手动添加", command=self.add_manual_peer, width=12).pack(side="left")
        self.btn_cancel = ttk.Button(left, text="✖ 取消当前传输", command=self.cancel_transfer)
        self.btn_cancel.pack(fill="x", pady=(6, 0))
        self.btn_cancel.state(["disabled"])
        self.lbl_target = ttk.Label(left, text="先在上方选中一台设备", style="Hint.TLabel")
        self.lbl_target.pack(anchor="w", pady=(6, 0))

        # 右：接收文件
        right = ttk.LabelFrame(body, text=" ② 已接收的文件 · 双击打开 ", padding=(10, 8))
        right.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        right.rowconfigure(1, weight=1)
        ttk.Label(right, text="收到的文件与文件夹（保留目录结构）保存在上方指定的接收文件夹",
                  style="Hint.TLabel").pack(anchor="w")
        self.file_list = tk.Listbox(right, font=FONT, selectmode="single", activestyle="none",
                                    highlightthickness=1, bd=0)
        self.file_list.pack(fill="both", expand=True, pady=8)
        self.file_list.bind("<Double-Button-1>", self.open_selected_file)

        # 文字消息
        msg = ttk.LabelFrame(r, text=" ③ 聊天 · 文字 / 图片 / 视频 / 文件 / 文件夹都在这里显示（双击蓝色文件名打开） ", padding=(10, 6))
        msg.pack(fill="x", padx=16, pady=(0, 8))
        self.msg_text = tk.Text(msg, height=5, font=("Microsoft YaHei UI", 9),
                                state="disabled", bg="#fbfcfe", relief="flat", bd=0)
        self.msg_text.pack(fill="x")
        self.msg_text.tag_configure("link", foreground="#1a5fb4", underline=True)
        self.msg_text.bind("<Double-Button-1>", self.open_msg_link)
        msrow = ttk.Frame(msg)
        msrow.pack(fill="x", pady=(6, 0))
        self.entry_msg = ttk.Entry(msrow, font=FONT)
        self.entry_msg.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.entry_msg.bind("<Return>", lambda _e: self.send_message())
        ttk.Button(msrow, text="📷 粘贴截图", command=self.paste_screenshot, width=12).pack(side="left", padx=(0, 6))
        ttk.Button(msrow, text="发送消息", command=self.send_message, width=10).pack(side="left")

        # 底部进度
        bottom = ttk.Frame(r, padding=(16, 0, 16, 12))
        bottom.pack(fill="x")
        self.lbl_status = ttk.Label(bottom, text="就绪 · 首次运行若弹出 Windows 防火墙提示，请点「允许访问」",
                                    style="Hint.TLabel")
        self.lbl_status.pack(anchor="w", pady=(0, 4))
        self.prog = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.prog.pack(fill="x")

    def start_backend(self):
        port = pick_port(PORT)
        received = load_receive_dir()
        args = lan_drop.argparse.Namespace(
            name=socket.gethostname(), port=port, dir=received,
            code=None, no_code=True)
        self.app = lan_drop.AppState(args)
        self.server = lan_drop.ThreadingHTTPServer(("0.0.0.0", port), lan_drop.Handler)
        self.server.app = self.app
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        threading.Thread(target=self.app.broadcast_loop, daemon=True).start()
        threading.Thread(target=self.app.listen_loop, daemon=True).start()

        self.lbl_name.config(text=self.app.name)
        self.lbl_addr.config(text=f"http://{self.app.ips[0]}:{port}")
        self.lbl_dir.config(text=self.app.dir)
        self.url = f"http://{self.app.ips[0]}:{port}"
        log(f"启动: {self.app.name}, HTTP {port}, UDP {lan_drop.DISCOVERY_PORT}, 接收目录 {self.app.dir}, IP {self.app.ips}")

    def choose_receive_dir(self):
        if self.busy:
            messagebox.showinfo("提示", "正在传输中，请等传完再更换接收文件夹")
            return
        cur = self.app.dir
        chosen = filedialog.askdirectory(title="选择接收文件夹（别人发来的文件会存到这里）", initialdir=cur)
        if not chosen:
            return
        chosen = os.path.abspath(chosen)
        try:
            os.makedirs(chosen, exist_ok=True)
        except OSError as e:
            messagebox.showerror("无法使用此文件夹", str(e))
            return
        self.app.dir = chosen
        save_receive_dir(chosen)
        self.lbl_dir.config(text=chosen)
        self.set_status("接收文件夹已改为：" + chosen)
        self.refresh_files_once()

    def apply_code(self):
        c = self.entry_code.get().strip()
        self.code = c
        self.app.code = c or None
        self.lbl_code_state.config(text="当前：已启用口令" if c else "当前：未启用（同网直接互传）")
        self.set_status("口令已更新，两台电脑填一样的口令才能互传" if c else "已关闭口令")

    def copy_addr(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.url)
        self.set_status("已复制访问地址：" + self.url)

    def open_web(self):
        import webbrowser
        webbrowser.open(self.url)

    def open_dir(self):
        os.startfile(self.app.dir)

    def ui_call(self, fn, *args):
        """线程安全地安排界面更新（供后台线程调用）"""
        self.ui_queue.put((fn, args))

    def pump_ui(self):
        try:
            while True:
                fn, args = self.ui_queue.get_nowait()
                try:
                    fn(*args)
                except Exception as e:
                    log(f"界面回调异常: {e}")
        except queue.Empty:
            pass
        self.root.after(80, self.pump_ui)

    def set_status(self, text, kind=None):
        text = text.lstrip("⚪🔵✅❌💬📥📁📂✗✓ ").strip()
        self.lbl_status.config(text=text)
        if kind is None:
            if "失败" in text or "连不上" in text or "取消" in text:
                kind = "err"
            elif "已送达" in text or "收到" in text or "接收文件夹已" in text or "消息已发" in text:
                kind = "ok"
            elif "正在" in text or "准备" in text or "发送给" in text:
                kind = "busy"
            else:
                kind = "info"
        colors = {
            "info": ("#eef3fb", "#1a5fb4"),
            "busy": ("#fff6e0", "#9a5b00"),
            "ok":   ("#e6f7ec", "#177245"),
            "err":  ("#fdeaea", "#b3261e"),
        }
        bg, fg = colors[kind]
        icon = {"info": "⚪", "busy": "🔵", "ok": "✅", "err": "❌"}[kind]
        self.lbl_banner.config(text=f"{icon} {text}", bg=bg, fg=fg)

    def notify(self, title, body, kind="ok"):
        """响一声 + 右下角浮窗提醒，不阻塞操作"""
        try:
            import winsound
            if kind == "err":
                winsound.MessageBeep(winsound.MB_ICONHAND)
            else:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass
        try:
            self.root.lift()
        except Exception:
            pass
        colors = {"ok": ("#177245", "#e6f7ec"), "err": ("#b3261e", "#fdeaea"),
                  "busy": ("#9a5b00", "#fff6e0")}
        fg, bg = colors.get(kind, colors["ok"])
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        frame = tk.Frame(win, bg=bg, highlightbackground=fg, highlightthickness=2)
        frame.pack(fill="both", expand=True)
        tk.Label(frame, text=title, font=("Microsoft YaHei UI", 10, "bold"),
                 bg=bg, fg=fg, anchor="w").pack(fill="x", padx=(12, 24), pady=(8, 0))
        tk.Label(frame, text=body[:80], font=FONT, bg=bg, fg="#222222",
                 anchor="w", justify="left", wraplength=300).pack(fill="x", padx=12, pady=(2, 10))
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        win.geometry(f"330x76+{sw-350}+{sh-110}")
        win.after(5000, win.destroy)
        frame.bind("<Button-1>", lambda _e: win.destroy())

    def append_message(self, line, path=None, thumb=None):
        self.msg_text.config(state="normal")
        start = self.msg_text.index("end-1c")
        self.msg_text.insert("end", line + "\n")
        if path:
            tag = "link" + str(len(self._link_paths))
            self._link_paths[tag] = path
            self.msg_text.tag_add(tag, start, self.msg_text.index("end-1c"))
            self.msg_text.tag_add("link", start, self.msg_text.index("end-1c"))
        if thumb:
            try:
                from PIL import Image, ImageTk
                im = Image.open(thumb)
                im.thumbnail((140, 100))
                photo = ImageTk.PhotoImage(im)
                self._thumbs.append(photo)
                self.msg_text.image_create("end", image=photo)
                self.msg_text.insert("end", "\n")
            except Exception:
                pass
        self.msg_text.see("end")
        self.msg_text.config(state="disabled")

    def open_msg_link(self, _evt=None):
        try:
            tags = self.msg_text.tag_names(f"@{_evt.x},{_evt.y}")
        except Exception:
            return
        for tag in tags or ():
            if tag in self._link_paths:
                p = self._link_paths[tag]
                if os.path.isfile(p):
                    os.startfile(p)
                return

    def paste_screenshot(self):
        peer = self.check_target()
        if not peer:
            return
        try:
            from PIL import ImageGrab
            im = ImageGrab.grabclipboard()
        except Exception:
            im = None
        if im is None or not hasattr(im, "save"):
            messagebox.showinfo("提示", "剪贴板里没有图片。\n先用 Win+Shift+S 截图或复制一张图片，再点「粘贴截图」。")
            return
        name = "截图_" + time.strftime("%Y%m%d_%H%M%S") + ".png"
        folder = os.path.join(tempfile.gettempdir(), "LanDropPaste")
        os.makedirs(folder, exist_ok=True)
        p = os.path.join(folder, name)
        im.save(p, "PNG")
        rel = "图片/" + name
        self.append_message(f"[{time.strftime('%H:%M:%S')}] 我 → {peer[2]}：🖼 {name}", path=p, thumb=p)
        self.set_status(f"正在发送截图给 {peer[2]}…", "busy")
        threading.Thread(target=self.upload_worker, args=(peer, [(p, rel)]), daemon=True).start()

    def send_message(self):
        text = self.entry_msg.get().strip()
        if not text:
            return
        peer = self.selected_peer()
        if not peer:
            messagebox.showinfo("提示", "请先在左侧「同网设备」选中对方电脑，再发消息。")
            return
        ip, port, name = peer
        self.entry_msg.delete(0, "end")
        payload = json.dumps({"from": self.app.name, "text": text}).encode("utf-8")

        def work():
            try:
                req = urllib.request.Request(f"http://{ip}:{port}/api/message", data=payload,
                                             headers={"Content-Type": "application/json", "X-Code": self.code},
                                             method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                self.ui_call(lambda: (
                    self.append_message(f"[{time.strftime('%H:%M:%S')}] 我 → {name}：{text}"),
                    self.set_status(f"💬 消息已发给 {name}", "ok")))
            except Exception as e:
                self.ui_call(lambda err=str(e): (
                    self.entry_msg.insert(0, text),
                    self.set_status(f"✗ 消息发送失败：{err}", "err"),
                    self.notify("消息发送失败", err, "err")))

        threading.Thread(target=work, daemon=True).start()

    def refresh_messages(self):
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{self.app.port}/api/messages",
                                         headers={"X-Code": self.code})
            with urllib.request.urlopen(req, timeout=2) as r:
                msgs = json.loads(r.read())
            for m in msgs:
                if m.get("seq", 0) <= self.msg_last_seq:
                    continue
                self.msg_last_seq = m.get("seq", self.msg_last_seq)
                self.append_message(f"[{m['time']}] {m['from']}：{m['text']}")
                if m["from"] != self.app.name:
                    self.set_status(f"💬 收到 {m['from']} 的消息：{m['text'][:50]}", "info")
                    self.notify("收到消息", f"{m['from']}：{m['text']}", "busy")
        except Exception:
            pass
        self.root.after(2000, self.refresh_messages)

    def refresh_peers_once(self):
        now = time.time()
        with self.app.lock:
            peers = [(v["name"], v["ip"], v["port"]) for v in self.app.peers.values()]
        found = {f"{n}  ({ip}:{p})": (ip, p, n) for n, ip, p in peers}
        self.peers = {**found, **self.manual_peers}
        sel = self.peer_list.curselection()
        cur = self.peer_list.get(sel[0]) if sel else ""
        keys = sorted(self.peers.keys())
        self.peer_list.delete(0, "end")
        for k in keys:
            self.peer_list.insert("end", k)
        if cur in keys:
            self.peer_list.selection_set(keys.index(cur))
        if not keys:
            self.lbl_target.config(text="还没发现对方 · 在另一台电脑也运行本软件，或点「手动添加」输入对方地址")

    def refresh_peers(self):
        self.refresh_peers_once()
        self.root.after(1500, self.refresh_peers)

    def add_manual_peer(self):
        win = tk.Toplevel(self.root)
        win.title("手动添加对方电脑")
        win.geometry("420x150")
        win.transient(self.root)
        ttk.Label(win, text="输入对方电脑「访问地址」，例如 192.168.0.45:8765：",
                  font=FONT).pack(anchor="w", padx=14, pady=(14, 6))
        ent = ttk.Entry(win, font=FONT)
        ent.pack(fill="x", padx=14)
        ent.focus()
        tip = ttk.Label(win, text="", style="Hint.TLabel")
        tip.pack(anchor="w", padx=14, pady=(4, 0))

        def ok(_e=None):
            raw = ent.get().strip()
            if not raw:
                return
            raw = raw.replace("http://", "").replace("https://", "").rstrip("/")
            if ":" in raw:
                ip, _, p = raw.rpartition(":")
                try:
                    port = int(p)
                except ValueError:
                    tip.config(text="端口格式不对，应类似 192.168.0.45:8765")
                    return
            else:
                ip, port = raw, lan_drop.DEFAULT_PORT
            tip.config(text="正在连接…")
            btn.config(state="disabled")

            def probe():
                try:
                    req = urllib.request.Request(f"http://{ip}:{port}/api/info", headers={"X-Code": self.code})
                    with urllib.request.urlopen(req, timeout=3) as r:
                        info = json.loads(r.read())
                    name = info.get("name", "手动设备")
                    key = f"{name}  ({ip}:{port})"
                    self.manual_peers[key] = (ip, port, name)
                    self.ui_call(lambda: (win.destroy(),
                                                self.set_status("已手动添加：" + key),
                                                self.refresh_peers_once() if hasattr(self, "refresh_peers_once") else None))
                except Exception as e:
                    self.ui_call(lambda: (tip.config(text=f"连不上 {ip}:{port}（{e}），请确认对方已运行本软件"),
                                                btn.config(state="normal")))

            threading.Thread(target=probe, daemon=True).start()

        btn = ttk.Button(win, text="添加", command=ok, width=10)
        btn.pack(pady=8)
        win.bind("<Return>", ok)

    def refresh_files_once(self):
        items = []
        try:
            for root, dirs, fns in os.walk(self.app.dir):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for fn in fns:
                    if fn.startswith(".") or fn.endswith(".part"):
                        continue
                    p = os.path.join(root, fn)
                    rel = os.path.relpath(p, self.app.dir).replace("\\", "/")
                    st = os.stat(p)
                    items.append((st.st_mtime, rel, f"{rel}   ({lan_drop.human_size(st.st_size)})   "
                                               f"{time.strftime('%m-%d %H:%M', time.localtime(st.st_mtime))}", p))
        except OSError:
            pass
        items.sort(key=lambda x: x[0], reverse=True)
        cur = {x[1] for x in items}
        if self._known_files is None:
            self._known_files = cur
        else:
            new = sorted(cur - self._known_files)
            self._known_files = cur
            if new:
                paths = {x[1]: x[3] for x in items}
                for rel in sorted(new):
                    p = paths.get(rel, "")
                    log(f"收到新文件: {rel}")
                    self.append_message(f"[{time.strftime('%H:%M:%S')}] 📥 收到：{file_icon(p)} {rel}",
                                        path=p, thumb=p if is_image(p) else None)
                last = new[-1]
                self.set_status(f"收到新文件：{last}", "ok")
                self.notify("收到文件", last, "ok")
        self._file_paths = [x[3] for x in items]
        self.file_list.delete(0, "end")
        for _, _, label, _ in items:
            self.file_list.insert("end", label)

    def refresh_files(self):
        self.refresh_files_once()
        self.root.after(2500, self.refresh_files)

    def on_peer_select(self, _evt=None):
        sel = self.peer_list.curselection()
        if sel:
            key = self.peer_list.get(sel[0])
            ip, port, name = self.peers.get(key, ("", 0, ""))
            self.lbl_target.config(text=f"目标：{name} ({ip}:{port})")
        else:
            self.lbl_target.config(text="先在上方选中一台设备")

    def selected_peer(self):
        sel = self.peer_list.curselection()
        if not sel:
            return None
        return self.peers.get(self.peer_list.get(sel[0]))

    def check_target(self):
        peer = self.selected_peer()
        if not peer:
            messagebox.showinfo("提示", "请先在左侧列表选中一台电脑。\n如果列表为空，请在另一台电脑也运行本软件，并确认两台连着同一个 Wi-Fi。")
            return None
        if self.busy:
            messagebox.showinfo("提示", "正在传输中，请稍候。\n如果一直没动，点「✖ 取消当前传输」后重试。")
            return None
        return peer

    def cancel_transfer(self):
        self.cancel_flag = True
        self.set_status("正在取消传输…")
        log("用户点击取消传输")

    def choose_files(self):
        peer = self.check_target()
        if not peer:
            return
        files = filedialog.askopenfilenames(title="选择要发送的文件（可多选，支持大视频）")
        if files:
            items = [(f, os.path.basename(f)) for f in files]
            threading.Thread(target=self.upload_worker, args=(peer, items), daemon=True).start()

    def choose_dir(self):
        peer = self.check_target()
        if not peer:
            return
        folder = filedialog.askdirectory(title="选择要发送的文件夹（会保留原有子目录结构）")
        if not folder:
            return
        root_name = os.path.basename(folder.rstrip("\\/")) or "folder"
        items = []
        for root, _dirs, fns in os.walk(folder):
            for fn in fns:
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, os.path.dirname(folder)).replace("\\", "/")
                items.append((p, rel))
        if not items:
            messagebox.showinfo("提示", "这个文件夹是空的，没有可发送的文件")
            return
        self.set_status(f"准备发送文件夹「{root_name}」，共 {len(items)} 个文件…")
        threading.Thread(target=self.upload_worker, args=(peer, items), daemon=True).start()

    def upload_worker(self, peer, items):
        self.busy = True
        self.cancel_flag = False
        self.ui_call(lambda: self.btn_cancel.state(["!disabled"]))
        ip, port, name = peer
        code = self.code
        base = f"http://{ip}:{port}"
        log(f"开始发送 -> {name} ({ip}:{port}), 共 {len(items)} 个文件")
        try:
            for idx, (path, rel) in enumerate(items):
                if self.cancel_flag:
                    break
                fname = rel
                try:
                    size = os.path.getsize(path)
                except OSError as e:
                    self.ui_call(lambda fn=fname, err=str(e):
                                    (self.set_status(f"✗ 读取文件失败：{fn} - {err}"),
                                     messagebox.showerror("发送失败", f"{fn}\n{err}")))
                    continue
                uid = secrets.token_hex(12)
                req = None
                try:
                    def req(method, url, data=None, hdr=None, timeout=30):
                        h = {"X-Code": code}
                        if hdr:
                            h.update(hdr)
                        rq = urllib.request.Request(base + url, data=data, headers=h, method=method)
                        with urllib.request.urlopen(rq, timeout=timeout) as resp:
                            return resp.read()

                    self.ui_call(lambda fn=fname, n=name, ip_=ip, port_=port:
                                    self.set_status(f"正在连接 {n} ({ip_}:{port_})… 准备发送 {fn}"))
                    try:
                        info = json.loads(req("GET", "/api/info", timeout=5))
                        if info.get("needCode") and not code:
                            code = self.ask_peer_code(name)
                            if not code:
                                raise RuntimeError("需要对方口令")
                            info = json.loads(req("GET", "/api/info", timeout=5))
                    except urllib.error.HTTPError as e:
                        if e.code == 403:
                            code = self.ask_peer_code(name)
                            if not code:
                                raise RuntimeError("口令错误")
                            info = json.loads(req("GET", "/api/info", timeout=5))
                        else:
                            raise
                    except urllib.error.URLError as e:
                        raise RuntimeError(
                            f"连不上对方 {ip}:{port}（{e.reason}）。\n"
                            f"请确认：① 对方也运行了本软件 ② 对方防火墙已放行 ③ 地址端口正确（可用「手动添加」重填）")

                    if self.cancel_flag:
                        break
                    req("POST", "/api/upload/start",
                        json.dumps({"id": uid, "name": os.path.basename(path), "relPath": rel, "size": size}).encode("utf-8"),
                        {"Content-Type": "application/json"})
                    chunk = info.get("chunkSize", lan_drop.CHUNK_SIZE)
                    t0 = time.time()
                    with open(path, "rb") as f:
                        i = 0
                        while True:
                            if self.cancel_flag:
                                raise RuntimeError("已取消传输")
                            buf = f.read(chunk)
                            if not buf:
                                break
                            req("POST", f"/api/upload/chunk?id={uid}&index={i}", buf,
                                {"Content-Type": "application/octet-stream"})
                            done = min((i + 1) * chunk, size)
                            pct = done / size * 100 if size else 100
                            spd = done / max(time.time() - t0, 0.01)
                            self.ui_call(lambda p=pct, s=spd, fn=fname, n=name, k=idx, t=len(items):
                                            (self.prog.config(value=p),
                                             self.set_status(f"发送给 {n}：{fn} ({k+1}/{t})  {p:.0f}%  "
                                                             f"{lan_drop.human_size(s)}/s")))
                            i += 1
                    req("POST", f"/api/upload/finish?id={uid}")
                    log(f"已送达 {name}: {fname} ({size} bytes)")
                    self.ui_call(lambda fn=fname, n=name, p=path, sz=size: (
                        self.append_message(f"[{time.strftime('%H:%M:%S')}] 我 → {n}：{file_icon(p)} {fn}",
                                            path=p, thumb=p if is_image(p) else None),
                        self.set_status(f"已送达 {n}：{fn} ({lan_drop.human_size(sz)})"),
                        self.notify("发送完成", f"已送达 {n}：{fn}", "ok")))
                except Exception as e:
                    log(f"发送失败 {name}: {fname} -> {e}\n{traceback.format_exc()}")
                    if req is not None and uid:
                        try:
                            req("POST", f"/api/upload/cancel?id={uid}", timeout=3)
                        except Exception:
                            pass
                    self.ui_call(lambda fn=fname, err=str(e):
                                    (self.set_status(f"✗ 发送失败：{fn} - {err}"),
                                     self.notify("发送失败", err, "err"),
                                     messagebox.showerror("发送失败", f"{fn}\n{err}")))
        finally:
            self.busy = False
            self.cancel_flag = False
            self.ui_call(lambda: (self.btn_cancel.state(["disabled"]),
                                        self.prog.config(value=0)))

    def ask_peer_code(self, name):
        result = []
        done = threading.Event()

        def dialog():
            win = tk.Toplevel(self.root)
            win.title("输入对方电脑的口令")
            win.geometry("300x130")
            win.transient(self.root)
            ttk.Label(win, text=f"{name} 设置了访问口令：", font=FONT).pack(pady=(14, 6))
            ent = ttk.Entry(win, font=FONT, justify="center", show="*")
            ent.pack()
            ent.focus()

            def ok(_e=None):
                result.append(ent.get().strip())
                done.set()
                win.destroy()

            ttk.Button(win, text="确定", command=ok).pack(pady=8)
            win.bind("<Return>", ok)

        self.ui_call(dialog)
        done.wait()
        return result[0] if result else ""

    def open_selected_file(self, _evt=None):
        sel = self.file_list.curselection()
        if sel and hasattr(self, "_file_paths"):
            p = self._file_paths[sel[0]]
            if os.path.isfile(p):
                os.startfile(p)


def main():
    root = tk.Tk()
    LanDropApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
