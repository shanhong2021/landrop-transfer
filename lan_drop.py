#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lan_drop.py — 局域网点对点文件直传工具（零第三方依赖，仅用 Python 标准库）

两台电脑连同一个 Wi-Fi / 路由器 / 交换机即可直接互传，不经过任何服务器。

用法：
    python lan_drop.py                         # 启动接收端 + 网页界面
    python lan_drop.py --dir D:/Downloads/收件  # 指定接收目录
    python lan_drop.py --name 我的电脑          # 指定设备名
    python lan_drop.py --code 123456           # 自定义口令
    python lan_drop.py --no-code               # 关闭口令
    python lan_drop.py --port 8765             # 指定端口
    python lan_drop.py send "D:/视频/大片.mp4" # 命令行直接发给同网设备
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urlparse, parse_qs

CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB 分片
BROADCAST_INTERVAL = 2.0
PEER_TIMEOUT = 7.0
DEFAULT_PORT = 8765
DISCOVERY_PORT = 48765  # 固定 UDP 发现端口，与网页端口解耦
VERSION = "1.4"


def local_ips():
    """获取本机局域网 IPv4 地址列表"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("255.255.255.255", 9))
        ip = s.getsockname()[0]
        s.close()
        if not ip.startswith("127.") and ip not in ips:
            ips.append(ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def safe_rel_path(path, unquote_first=False):
    """清理相对路径，保留子目录结构并防止路径穿越；返回 (子目录相对路径, 文件名)"""
    if unquote_first:
        path = unquote(path)
    path = path.replace("\\", "/")
    if path.startswith("/") or ".." in path.split("/") or re.match(r"^[A-Za-z]:", path):
        return None
    parts = []
    for seg in path.split("/"):
        seg = re.sub(r'[<>:"|?*\x00-\x1f]', "_", seg).strip()
        if seg in ("", "."):
            continue
        parts.append(seg)
    if not parts:
        return None
    return (os.path.join(*parts[:-1]) if len(parts) > 1 else ""), parts[-1]


def safe_name(name):
    """清理文件名，防止路径穿越"""
    name = unquote(name).replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip()
    return name or "unnamed"


def unique_path(directory, filename):
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(filename)
    i = 1
    while True:
        candidate = os.path.join(directory, f"{stem} ({i}){ext}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


def human_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


class AppState:
    def __init__(self, args):
        self.name = args.name or socket.gethostname()
        self.port = args.port
        self.dir = os.path.abspath(args.dir)
        self.code = None if args.no_code else (args.code or "".join(secrets.choice("0123456789") for _ in range(6)))
        self.device_id = secrets.token_hex(8)
        self.ips = local_ips()
        self.peers = {}          # id -> {name, ip, port, seen}
        self.messages = []       # 最近收到的文字消息
        self.msg_seq = 0
        self.uploads = {}        # id -> dict
        self.lock = threading.Lock()
        os.makedirs(self.dir, exist_ok=True)
        self.broadcast_sock = None

    def info(self):
        return {
            "name": self.name,
            "id": self.device_id,
            "port": self.port,
            "ips": self.ips,
            "dir": self.dir,
            "needCode": bool(self.code),
            "chunkSize": CHUNK_SIZE,
            "version": VERSION,
        }

    def broadcast_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.broadcast_sock = sock
        payload = json.dumps({
            "type": "hello",
            "id": self.device_id,
            "name": self.name,
            "port": self.port,
        }).encode("utf-8")
        targets = {"255.255.255.255"}
        for ip in self.ips:
            parts = ip.split(".")
            if len(parts) == 4:
                targets.add(".".join(parts[:3]) + ".255")
        while True:
            for target in targets:
                try:
                    sock.sendto(payload, (target, DISCOVERY_PORT))
                except OSError:
                    pass
            now = time.time()
            with self.lock:
                for pid in list(self.peers):
                    if now - self.peers[pid]["seen"] > PEER_TIMEOUT:
                        del self.peers[pid]
            time.sleep(BROADCAST_INTERVAL)

    def listen_loop(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", DISCOVERY_PORT))
        except OSError as e:
            print(f"[警告] UDP 发现端口绑定失败: {e}")
            return
        while True:
            try:
                data, addr = sock.recvfrom(4096)
                msg = json.loads(data.decode("utf-8"))
                if msg.get("type") != "hello" or msg.get("id") == self.device_id:
                    continue
                if addr[0] in self.ips:
                    continue  # 忽略本机其他实例
                if not isinstance(msg.get("port"), int):
                    continue
                pid = str(msg["id"])
                with self.lock:
                    self.peers[pid] = {
                        "id": pid,
                        "name": str(msg.get("name", "未知设备"))[:60],
                        "ip": addr[0],
                        "port": msg["port"],
                        "seen": time.time(),
                    }
            except (OSError, ValueError, UnicodeDecodeError):
                continue


def build_html():
    return r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LanDrop · 局域网直传</title>
<style>
:root{--bg:#0f1117;--card:#181b24;--card2:#202432;--line:#2c3142;--text:#e8ebf3;--muted:#94a0b8;--accent:#5b8cff;--accent2:#3d6ee0;--ok:#38c793;--danger:#f26d6d}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;padding:24px}
.wrap{max-width:1080px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;margin-bottom:22px}
h1{margin:0;font-size:22px;letter-spacing:.5px}
h1 span{color:var(--accent)}
.sub{color:var(--muted);font-size:12px}
.chip{background:var(--card2);border:1px solid var(--line);border-radius:8px;padding:6px 12px;font-size:12px;color:var(--muted)}
.chip b{color:var(--text);font-weight:600}
.grid{display:grid;grid-template-columns:1.35fr 1fr;gap:18px}
@media(max-width:820px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px;margin-bottom:18px}
.card h2{margin:0 0 14px;font-size:15px;display:flex;align-items:center;gap:8px}
.dot{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 8px var(--ok)}
#drop{border:2px dashed var(--line);border-radius:12px;padding:34px 20px;text-align:center;cursor:pointer;transition:.18s;background:#141722}
#drop:hover,#drop.over{border-color:var(--accent);background:#1a2136}
#drop .big{font-size:34px;margin-bottom:8px}
#drop .t1{font-size:15px;font-weight:600}
#drop .t2{color:var(--muted);font-size:12px;margin-top:4px}
button{font:inherit;cursor:pointer;border:1px solid var(--line);background:var(--card2);color:var(--text);border-radius:8px;padding:7px 13px;transition:.15s}
button:hover{border-color:var(--accent);color:#fff}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
button.primary:hover{background:var(--accent2)}
button.sm{padding:4px 9px;font-size:12px}
button.del:hover{border-color:var(--danger);color:var(--danger)}
.row{display:flex;align-items:center;gap:10px;justify-content:space-between;padding:9px 0;border-bottom:1px solid var(--line)}
.row:last-child{border-bottom:none}
.name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:360px}
.meta{color:var(--muted);font-size:12px}
.task{margin-top:12px;background:var(--card2);border-radius:9px;padding:10px 12px}
.task .top{display:flex;justify-content:space-between;gap:10px;font-size:12px}
.bar{height:6px;background:#30364a;border-radius:4px;overflow:hidden;margin-top:8px}
.bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--accent),var(--ok));transition:width .2s}
.peer{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:11px 12px;background:var(--card2);border-radius:10px;margin-bottom:9px}
.peer .dev{display:flex;align-items:center;gap:10px;min-width:0}
.peer .ico{width:32px;height:32px;border-radius:8px;background:#2a3a63;display:grid;place-items:center;font-size:16px;flex:none}
.peer .nm{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#gate{position:fixed;inset:0;background:rgba(8,10,16,.88);display:none;place-items:center;z-index:99}
#gate .box{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px;text-align:center;width:320px}
#gate input{width:100%;text-align:center;letter-spacing:8px;font-size:20px;padding:10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--text);margin:14px 0}
.empty{color:var(--muted);text-align:center;padding:18px 0;font-size:13px}
a{color:var(--accent);text-decoration:none}
.acts{display:flex;gap:6px;flex:none}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1><span>LanDrop</span> · 局域网直传</h1>
      <div class="sub">同一 Wi-Fi / 网线直连，文件不经过任何服务器 · 支持大视频</div>
    </div>
    <div class="chip" id="me"></div>
  </header>

  <div class="grid">
    <div>
      <div class="card">
        <h2><span class="dot"></span>发送文件 / 文件夹</h2>
        <div id="drop">
          <div class="big">📥</div>
          <div class="t1">把文件或文件夹拖到这里，或点下面按钮选择</div>
          <div class="t2">单文件不限大小，文件夹会完整保留原有子目录结构</div>
        </div>
        <div style="display:flex;gap:10px;margin-top:10px">
          <button id="btnFiles" style="flex:1">选择文件</button>
          <button id="btnDir" style="flex:1">选择文件夹</button>
        </div>
        <input type="file" id="picker" multiple hidden>
        <input type="file" id="dirpicker" webkitdirectory directory multiple hidden>
        <div id="tasks"></div>
      </div>

      <div class="card">
        <h2>📂 已接收的文件 <span class="sub" id="dirHint"></span></h2>
        <div id="files"><div class="empty">还没有收到文件</div></div>
      </div>
    </div>

    <div>
      <div class="card">
        <h2>💻 同网设备 <span class="sub" id="peerCount"></span></h2>
        <div id="peers"><div class="empty">正在搜索同一局域网的设备…</div></div>
        <div class="sub" style="margin-top:10px">点「打开」进入对方网页，把文件拖过去即可。两台电脑都运行本程序就能互相发现。</div>
      </div>
      <div class="card">
        <h2>⚙️ 使用说明</h2>
        <div class="sub" style="line-height:1.9">
          1. 两台电脑连同一个路由器 / Wi-Fi。<br>
          2. 各自运行 <code>python lan_drop.py</code>。<br>
          3. 在右侧点对方设备「打开」，或直接浏览器访问<br>
          &nbsp;&nbsp;<b id="url"></b><br>
          4. 拖入文件开始直传，接收文件默认保存在 <b id="saveDir"></b>。<br>
          5. 视频 / 图片可在「已接收」里直接点开播放。
        </div>
      </div>
    </div>
  </div>
</div>

<div id="gate"><div class="box">
  <div style="font-size:28px">🔒</div>
  <div style="font-weight:600;margin-top:6px">输入访问口令</div>
  <div class="sub">对方电脑上显示的 6 位数字</div>
  <input id="codeInput" maxlength="12" placeholder="000000" autocomplete="off">
  <div class="sub" id="codeErr" style="color:var(--danger);min-height:18px"></div>
  <button class="primary" id="codeOk" style="width:100%">进入</button>
</div></div>

<script>
const $ = s => document.querySelector(s);
let INFO = null, CODE = sessionStorage.getItem('landrop_code') || '';
let uploading = false;

async function api(path, opts={}){
  opts.headers = Object.assign({'X-Code': CODE}, opts.headers||{});
  const r = await fetch(path, opts);
  if(r.status === 403) throw Object.assign(new Error('口令错误'), {code:403});
  return r;
}

async function init(){
  const r = await fetch('/api/info');
  INFO = await r.json();
  $('#me').innerHTML = `本机 <b>${esc(INFO.name)}</b> · ${esc(INFO.ips[0])}:${INFO.port}`;
  $('#url').textContent = `http://${INFO.ips[0]}:${INFO.port}`;
  $('#saveDir').textContent = INFO.dir;
  $('#dirHint').textContent = `(${INFO.dir})`;
  if(INFO.needCode){
    if(!CODE){ $('#gate').style.display='grid'; $('#codeInput').focus(); return; }
    const chk = await fetch('/api/info', {headers:{'X-Code':CODE}});
    if(chk.status === 403){ CODE=''; sessionStorage.removeItem('landrop_code'); $('#gate').style.display='grid'; return; }
  }
  bind();
  refresh();
  setInterval(refresh, 2000);
}

$('#codeOk').onclick = async () => {
  CODE = $('#codeInput').value.trim();
  const chk = await fetch('/api/info', {headers:{'X-Code':CODE}});
  if(chk.status !== 200){ $('#codeErr').textContent='口令不对，再试一次'; return; }
  sessionStorage.setItem('landrop_code', CODE);
  $('#gate').style.display='none';
  bind(); refresh(); setInterval(refresh, 2000);
};
$('#codeInput').onkeydown = e => { if(e.key==='Enter') $('#codeOk').click(); };

function esc(s){ return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function fmt(n){ for(const u of ['B','KB','MB','GB','TB']){ if(n<1024||u==='TB') return (u==='B'?n:n.toFixed(1))+' '+u; n/=1024; } }

function bind(){
  const drop = $('#drop'), picker = $('#picker'), dirpicker = $('#dirpicker');
  drop.onclick = () => picker.click();
  $('#btnFiles').onclick = () => picker.click();
  $('#btnDir').onclick = () => dirpicker.click();
  picker.onchange = () => { if(picker.files.length) sendFiles([...picker.files]); picker.value=''; };
  dirpicker.onchange = () => {
    const fs = [...dirpicker.files];
    if(fs.length) sendFiles(fs.map(f => ({file:f, rel:f.webkitRelativePath || f.name})));
    dirpicker.value='';
  };
  ['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
  ['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
  drop.addEventListener('drop', async e => {
    const entries = [...(e.dataTransfer.items || [])].map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
    if(entries.length){
      const out = [];
      for(const ent of entries) await walkEntry(ent, '', out);
      if(out.length) sendFiles(out);
    } else {
      const fs = [...e.dataTransfer.files];
      if(fs.length) sendFiles(fs.map(f => ({file:f, rel:f.name})));
    }
  });
}

async function walkEntry(entry, prefix, out){
  const rel = prefix ? prefix + '/' + entry.name : entry.name;
  if(entry.isFile){
    await new Promise(res => entry.file(f => { out.push({file:f, rel}); res(); }, res));
  } else if(entry.isDirectory){
    const reader = entry.createReader();
    while(true){
      const batch = await new Promise(res => reader.readEntries(res, () => res([])));
      if(!batch.length) break;
      for(const child of batch) await walkEntry(child, rel, out);
    }
  }
}

async function sendFiles(list){
  if(uploading){ alert('上一批还在上传，请稍候'); return; }
  uploading = true;
  for(const item of list){
    await sendOne(item.file || item, item.rel || item.name);
  }
  uploading = false;
  refresh();
}

async function sendOne(file, rel){
  const id = crypto.randomUUID();
  const box = document.createElement('div');
  box.className = 'task';
  box.innerHTML = `<div class="top"><span class="name" title="${esc(rel)}">${esc(rel)}</span><span class="st">准备中…</span></div><div class="bar"><i></i></div>`;
  $('#tasks').prepend(box);
  const bar = box.querySelector('i'), st = box.querySelector('.st');
  try{
    const start = await api('/api/upload/start', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({id, name:file.name, relPath:rel, size:file.size})
    });
    if(!start.ok){ throw new Error(await start.text()); }
    const chunk = INFO.chunkSize;
    const total = Math.ceil(file.size / chunk) || 1;
    const t0 = performance.now();
    for(let i=0;i<total;i++){
      const blob = file.slice(i*chunk, Math.min((i+1)*chunk, file.size));
      const r = await api(`/api/upload/chunk?id=${id}&index=${i}`, {
        method:'POST', headers:{'Content-Type':'application/octet-stream'}, body:blob
      });
      if(!r.ok) throw new Error('分片 '+i+' 失败: '+await r.text());
      const pct = Math.min(100, ((i+1)/total*100));
      bar.style.width = pct + '%';
      const spd = (file.size*(i+1)/total) / ((performance.now()-t0)/1000);
      st.textContent = `${pct.toFixed(0)}% · ${fmt(spd)}/s`;
    }
    const fin = await api(`/api/upload/finish?id=${id}`, {method:'POST'});
    const data = await fin.json();
    if(!fin.ok) throw new Error(data.error || '完成校验失败');
    st.textContent = `✓ 已送达 (${fmt(file.size)})`;
    st.style.color = 'var(--ok)';
  }catch(e){
    st.textContent = '✗ ' + e.message;
    st.style.color = 'var(--danger)';
    api(`/api/upload/cancel?id=${id}`, {method:'POST'}).catch(()=>{});
  }
}

async function refresh(){
  try{
    const [p, f] = await Promise.all([api('/api/peers'), api('/api/files')]);
    const peers = await p.json();
    $('#peerCount').textContent = peers.length ? `(${peers.length} 台)` : '';
    $('#peers').innerHTML = peers.length ? peers.map(x =>
      `<div class="peer"><div class="dev"><div class="ico">🖥️</div><div style="min-width:0">
        <div class="nm">${esc(x.name)}</div><div class="meta">${esc(x.ip)}:${x.port}</div>
      </div></div><button class="sm primary" onclick="window.open('http://${esc(x.ip)}:${x.port}','_blank')">打开 →</button></div>`
    ).join('') : '<div class="empty">暂时没发现其他设备，确认对方也运行了本程序</div>';

    const files = await f.json();
    $('#files').innerHTML = files.length ? files.map(x => {
      const dl = '/api/download/' + encodeURIComponent(x.name) + (CODE ? '?code=' + encodeURIComponent(CODE) : '');
      return `<div class="row"><div style="min-width:0">
        <div class="name" title="${esc(x.name)}">${esc(x.name)}</div>
        <div class="meta">${fmt(x.size)} · ${esc(x.time)}</div>
      </div><div class="acts">
        ${x.preview ? `<button class="sm" onclick="window.open('${dl}','_blank')">预览</button>` : ''}
        <a href="${dl}" download="${esc(x.name)}"><button class="sm primary">下载</button></a>
        <button class="sm del" onclick="delFile(${JSON.stringify(x.name)})">删除</button>
      </div></div>`;
    }).join('') : '<div class="empty">还没有收到文件</div>';
  }catch(e){ if(e.code===403){ CODE=''; sessionStorage.removeItem('landrop_code'); $('#gate').style.display='grid'; } }
}

async function delFile(name){
  if(!confirm('删除已接收的文件「'+name+'」？')) return;
  await api('/api/files/'+encodeURIComponent(name), {method:'DELETE'});
  refresh();
}
init();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "LanDrop/" + VERSION

    def log_message(self, fmt, *args):
        if os.environ.get("LANDROP_VERBOSE"):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    @property
    def app(self):
        return self.server.app

    def code_ok(self):
        if not self.app.code:
            return True
        q = parse_qs(urlparse(self.path).query).get("code", [""])[0]
        return self.headers.get("X-Code") == self.app.code or q == self.app.code

    def check_auth(self):
        if self.code_ok():
            return True
        self.send_json(403, {"error": "口令错误"})
        return False

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_text(self, code, text):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            html = build_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(html)
            return
        if path == "/api/info":
            need = bool(self.app.code)
            ok = self.code_ok()
            info = self.app.info()
            info["authRequired"] = need
            if ok:
                info["needCode"] = False
            else:
                info = {"needCode": True, "authRequired": True,
                        "name": self.app.name, "version": VERSION}
            self.send_json(200, info)
            return
        if not self.check_auth():
            return
        if path == "/api/peers":
            with self.app.lock:
                peers = [dict(v, seen=None) for v in self.app.peers.values()]
            self.send_json(200, peers)
            return
        if path == "/api/messages":
            with self.app.lock:
                msgs = list(self.app.messages)
            self.send_json(200, msgs)
            return
        if path == "/api/files":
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
                        ext = os.path.splitext(fn)[1].lower()
                        items.append({
                            "name": rel,
                            "size": st.st_size,
                            "time": time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime)),
                            "preview": ext in (".mp4", ".webm", ".ogg", ".mov", ".m4v", ".mp3", ".wav", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".txt"),
                        })
            except OSError:
                pass
            items.sort(key=lambda x: x["time"], reverse=True)
            self.send_json(200, items)
            return
        if path.startswith("/api/download/"):
            parsed = safe_rel_path(path[len("/api/download/"):], unquote_first=True)
            if not parsed:
                self.send_text(404, "文件不存在")
                return
            sub, fn = parsed
            p = os.path.join(self.app.dir, sub, fn)
            if not os.path.isfile(p):
                self.send_text(404, "文件不存在")
                return
            size = os.path.getsize(p)
            ext = os.path.splitext(fn)[1].lower()
            ctype = {
                ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
                ".mkv": "video/x-matroska", ".mp3": "audio/mpeg", ".png": "image/png",
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                ".webp": "image/webp", ".pdf": "application/pdf", ".txt": "text/plain; charset=utf-8",
            }.get(ext, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", "inline; filename*=UTF-8''" + quote(fn))
            self.end_headers()
            with open(p, "rb") as f:
                while True:
                    buf = f.read(1024 * 1024)
                    if not buf:
                        break
                    try:
                        self.wfile.write(buf)
                    except (BrokenPipeError, ConnectionResetError):
                        return
            return
        self.send_text(404, "Not Found")

    def do_POST(self):
        p = urlparse(self.path)
        path, qs = p.path, p.query
        if not self.check_auth():
            return
        if path == "/api/message":
            try:
                data = json.loads(self.read_body().decode("utf-8"))
                sender = str(data.get("from", "对方"))[:60]
                text = str(data.get("text", "")).strip()
                if not text or len(text) > 2000:
                    raise ValueError("消息不能为空且不超过 2000 字")
                with self.app.lock:
                    self.app.msg_seq += 1
                    msg = {"seq": self.app.msg_seq, "from": sender, "text": text,
                           "time": time.strftime("%H:%M:%S")}
                    self.app.messages.append(msg)
                    self.app.messages = self.app.messages[-100:]
                print(f"[消息] {sender}: {text}", flush=True)
                self.send_json(200, {"ok": True})
            except Exception as e:
                self.send_json(400, {"error": str(e)})
            return
        if path == "/api/upload/start":
            try:
                data = json.loads(self.read_body().decode("utf-8"))
                uid = str(data["id"])
                parsed = safe_rel_path(str(data.get("relPath") or data.get("name", "")))
                if not parsed:
                    raise ValueError("无效的文件名或路径")
                sub, name = parsed
                size = int(data["size"])
                if size < 0 or size > 100 * 1024 ** 4:
                    raise ValueError("文件大小超出范围")
                dest_dir = os.path.join(self.app.dir, sub)
                os.makedirs(dest_dir, exist_ok=True)
                tmp = os.path.join(self.app.dir, "." + uid + ".part")
                f = open(tmp, "wb")
                if size > 0:
                    f.truncate(size)
                f.close()
                with self.app.lock:
                    self.app.uploads[uid] = {
                        "name": name, "sub": sub, "size": size, "tmp": tmp,
                        "chunks": set(), "created": time.time(), "lock": threading.Lock(),
                    }
                self.send_json(200, {"ok": True, "chunkSize": CHUNK_SIZE})
            except Exception as e:
                self.send_json(400, {"error": str(e)})
            return
        if path == "/api/upload/chunk":
            params = dict(x.split("=", 1) for x in qs.split("&") if "=" in x)
            uid = params.get("id", "")
            try:
                idx = int(params.get("index", "-1"))
            except ValueError:
                idx = -1
            with self.app.lock:
                up = self.app.uploads.get(uid)
            if not up or idx < 0:
                self.send_text(404, "上传任务不存在")
                return
            body = self.read_body()
            with up["lock"]:
                if idx in up["chunks"]:
                    self.send_json(200, {"ok": True, "dup": True})
                    return
                off = idx * CHUNK_SIZE
                if off + len(body) > up["size"]:
                    self.send_text(400, "数据超出声明大小")
                    return
                with open(up["tmp"], "r+b") as f:
                    f.seek(off)
                    f.write(body)
                up["chunks"].add(idx)
            self.send_json(200, {"ok": True})
            return
        if path == "/api/upload/finish":
            params = dict(x.split("=", 1) for x in qs.split("&") if "=" in x)
            uid = params.get("id", "")
            with self.app.lock:
                up = self.app.uploads.pop(uid, None)
            if not up:
                self.send_json(404, {"error": "上传任务不存在"})
                return
            with up["lock"]:
                actual = os.path.getsize(up["tmp"])
                expected_chunks = (up["size"] + CHUNK_SIZE - 1) // CHUNK_SIZE
                if actual != up["size"] or len(up["chunks"]) != expected_chunks:
                    try:
                        os.remove(up["tmp"])
                    except OSError:
                        pass
                    self.send_json(400, {"error": "文件不完整，请重传"})
                    return
                dest_dir = os.path.join(self.app.dir, up.get("sub", ""))
                os.makedirs(dest_dir, exist_ok=True)
                dest = unique_path(dest_dir, up["name"])
                shutil.move(up["tmp"], dest)
            rel = os.path.relpath(dest, self.app.dir).replace("\\", "/")
            print(f"[收到] {rel} ({human_size(up['size'])}) -> {dest}", flush=True)
            self.send_json(200, {"ok": True, "name": rel, "size": up["size"]})
            return
        if path == "/api/upload/cancel":
            params = dict(x.split("=", 1) for x in qs.split("&") if "=" in x)
            uid = params.get("id", "")
            with self.app.lock:
                up = self.app.uploads.pop(uid, None)
            if up:
                with up["lock"]:
                    try:
                        os.remove(up["tmp"])
                    except OSError:
                        pass
            self.send_json(200, {"ok": True})
            return
        self.send_text(404, "Not Found")

    def do_DELETE(self):
        if not self.check_auth():
            return
        path = urlparse(self.path).path
        if path.startswith("/api/files/"):
            parsed = safe_rel_path(path[len("/api/files/"):], unquote_first=True)
            if parsed:
                sub, fn = parsed
                p = os.path.join(self.app.dir, sub, fn)
                if os.path.isfile(p):
                    os.remove(p)
                    self.send_json(200, {"ok": True})
                    return
            self.send_text(404, "文件不存在")
            return
        self.send_text(404, "Not Found")


def cli_send(filepath, to=None, code=None, port=DEFAULT_PORT, timeout=6):
    """命令行模式：自动发现同网设备并直传文件"""
    if not os.path.isfile(filepath):
        print(f"文件不存在: {filepath}")
        return 1
    # 发现 peers
    peers = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.settimeout(0.4)
    try:
        sock.bind(("0.0.0.0", DISCOVERY_PORT))
    except OSError as e:
        print(f"无法绑定 UDP 端口: {e}")
        return 1
    if to:
        host, _, p = to.partition(":")
        target = (host, int(p or port))
    else:
        print("正在搜索同一局域网的设备…")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
                msg = json.loads(data.decode("utf-8"))
                if msg.get("type") == "hello":
                    peers[str(msg["id"])] = (addr[0], int(msg["port"]), str(msg.get("name", "设备")))
            except (socket.timeout, ValueError, UnicodeDecodeError):
                pass
        if not peers:
            print("没发现其他设备。请确认对方也运行了 python lan_drop.py，或用 --to IP:端口 指定地址。")
            return 1
        items = list(peers.values())
        if len(items) == 1:
            host, p, nm = items[0]
            print(f"发现设备: {nm} ({host}:{p})")
        else:
            print("发现多台设备：")
            for i, (h, p, nm) in enumerate(items, 1):
                print(f"  {i}. {nm} ({h}:{p})")
            sel = input("选择编号 (默认 1): ").strip() or "1"
            host, p, nm = items[int(sel) - 1]
        target = (host, p)
    sock.close()

    base = f"http://{target[0]}:{target[1]}"
    code = code or input("对方口令 (若未设口令直接回车): ").strip()
    headers = {"X-Code": code}

    def req(method, path, data=None, hdr=None):
        h = dict(headers)
        if hdr:
            h.update(hdr)
        r = urllib.request.Request(base + path, data=data, headers=h, method=method)
        with urllib.request.urlopen(r, timeout=60) as resp:
            return resp.read()

    try:
        info = json.loads(req("GET", "/api/info"))
        if info.get("needCode") and not code:
            print("对方设置了口令，需要 --code 参数")
            return 1
        name = os.path.basename(filepath)
        size = os.path.getsize(filepath)
        uid = secrets.token_hex(12)
        req("POST", "/api/upload/start",
            json.dumps({"id": uid, "name": name, "size": size}).encode("utf-8"),
            {"Content-Type": "application/json"})
        chunk = info.get("chunkSize", CHUNK_SIZE)
        t0 = time.time()
        with open(filepath, "rb") as f:
            idx = 0
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                req("POST", f"/api/upload/chunk?id={uid}&index={idx}", buf,
                    {"Content-Type": "application/octet-stream"})
                done = min((idx + 1) * chunk, size)
                pct = done / size * 100 if size else 100
                spd = done / max(time.time() - t0, 0.001)
                print(f"\r上传 {pct:5.1f}%  {human_size(done)}/{human_size(size)}  {human_size(spd)}/s", end="", flush=True)
                idx += 1
        res = json.loads(req("POST", f"/api/upload/finish?id={uid}"))
        print(f"\n✓ 已送达: {res.get('name', name)}")
        return 0
    except urllib.error.HTTPError as e:
        print(f"\n失败: HTTP {e.code} {e.read().decode('utf-8', 'ignore')}")
    except Exception as e:
        print(f"\n失败: {e}")
    return 1


def main():
    ap = argparse.ArgumentParser(description="局域网点对点文件直传工具")
    ap.add_argument("cmd", nargs="?", help="send <文件路径> 用命令行发送")
    ap.add_argument("file", nargs="?", help="要发送的文件路径")
    ap.add_argument("--dir", default="received", help="接收目录 (默认 ./received)")
    ap.add_argument("--name", default="", help="设备名称 (默认计算机名)")
    ap.add_argument("--code", default="", help="访问口令 (默认随机 6 位数字)")
    ap.add_argument("--no-code", action="store_true", help="关闭口令")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口 (默认 {DEFAULT_PORT})")
    ap.add_argument("--to", default="", help="send 模式指定目标 IP:端口")
    args = ap.parse_args()

    if args.cmd == "send":
        sys.exit(cli_send(args.file or "", args.to or None, args.code or None, args.port))

    app = AppState(args)
    try:
        server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
        server.app = app
        server.daemon_threads = True
    except OSError as e:
        print(f"[错误] 端口 {args.port} 被占用: {e}（可用 --port 换端口）")
        sys.exit(1)

    threading.Thread(target=app.broadcast_loop, daemon=True).start()
    threading.Thread(target=app.listen_loop, daemon=True).start()

    print("=" * 58, flush=True)
    print("  LanDrop 局域网直传已启动", flush=True)
    print(f"  设备名   : {app.name}", flush=True)
    for ip in app.ips:
        print(f"  访问地址 : http://{ip}:{args.port}", flush=True)
    print(f"  接收目录 : {app.dir}", flush=True)
    print(f"  访问口令 : {app.code if app.code else '未启用'}", flush=True)
    print("  同一 Wi-Fi 下另一台电脑打开上面的地址即可传文件", flush=True)
    print("  按 Ctrl+C 停止", flush=True)
    print("=" * 58, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        server.shutdown()


if __name__ == "__main__":
    main()
