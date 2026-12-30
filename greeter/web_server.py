"""DeskGreeter 零依赖 Web 管理台与 O5 HTTP 工具服务端（端口默认 8088）。

职责：
1. 提供移动端自适应的老板配店后台 HTML（纯内联 CSS/JS，无外部 CDN，无 Emoji）。
2. 提供管理台 REST API：状态查询、店铺设置与 4 套预设应用、商品库 CRUD、
   拍照 OCR 导入、老板二维码上传与预览、通知测试、UTF-8 BOM CSV 导出。
3. 提供 6 个 O5 Harness 自定义 HTTP 工具端点（仅接受 JSON POST）：
   - POST /api/tools/lookup_catalog
   - POST /api/tools/get_shop_info
   - POST /api/tools/save_lead
   - POST /api/tools/notify_owner
   - POST /api/tools/end_session
   - POST /api/tools/run_shop_scene（Aqara 开店/闭店白名单场景 + 晚间留资盘点）
4. 严格执行请求体大小限制、PNG 魔数校验、路径安全检查与畸形 JSON 返回 400。
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from greeter import aqara_mcp, ocr_importer, owner_reply, quotes, storage as storage_mod

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8088

MAX_JSON_BODY_BYTES = 2 * 1024 * 1024       # 普通 JSON 请求上限 2 MB
MAX_UPLOAD_BODY_BYTES = 12 * 1024 * 1024    # 图片上传 JSON 上限 12 MB
MAX_QR_BYTES = 2 * 1024 * 1024              # 二维码 PNG 原始文件上限 2 MB
MAX_CATALOG_IMAGE_BYTES = ocr_importer.MAX_IMAGE_BYTES  # 与 OCR 识别上限对齐（8 MB）
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

_IMAGE_EXT_BY_MIME = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# ---------------------------------------------------------------------------
# 老板配店后台 HTML（纯内联 CSS/JS，无外部 CDN，严禁 Emoji）
# ---------------------------------------------------------------------------

ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>DeskGreeter 门店接待管理台</title>
<style>
  :root {
    --bg: #f6f5f2;
    --card: #ffffff;
    --obsidian: #0f1012;
    --obsidian-card: #141518;
    --gold: #d4af6e;
    --gold-light: #ebd3a3;
    --gold-deep: #9c7634;
    --text: #1c1d21;
    --muted: #6f7077;
    --line: #e7e3da;
    --primary: #141518;
    --primary-hover: #24262b;
    --ok: #15803d;
    --ok-bg: #e7f6ec;
    --warn: #a16207;
    --warn-bg: #fcf3db;
    --err: #b42318;
    --err-bg: #fdeceb;
    --radius: 14px;
    --shadow: 0 4px 18px rgba(15, 16, 18, 0.045);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 0;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", "Source Han Sans CN", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  header {
    background: var(--obsidian);
    color: #f5f3ee;
    padding: 13px 18px;
    position: sticky;
    top: 0;
    z-index: 20;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    border-bottom: 1px solid rgba(212, 175, 110, 0.3);
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.16);
  }
  .brand-wrap {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }
  .brand-mark {
    width: 28px;
    height: 28px;
    border-radius: 8px;
    background: linear-gradient(135deg, rgba(212,175,110,0.22), rgba(212,175,110,0.06));
    border: 1px solid rgba(212, 175, 110, 0.45);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
    color: var(--gold-light);
  }
  header h1 {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 0.2px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .brand-sub {
    font-size: 10px;
    letter-spacing: 1.4px;
    color: var(--gold);
    text-transform: uppercase;
    line-height: 1.1;
  }
  @keyframes pulseDot {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.45; transform: scale(0.86); }
  }
  .status-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    padding: 4px 11px;
    border-radius: 999px;
    background: rgba(212, 175, 110, 0.12);
    border: 1px solid rgba(212, 175, 110, 0.35);
    color: var(--gold-light);
    white-space: nowrap;
  }
  .status-pill::before {
    content: "";
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--gold);
    animation: pulseDot 2.2s ease-in-out infinite;
  }
  .status-pill.active {
    background: rgba(78, 197, 162, 0.14);
    border-color: rgba(78, 197, 162, 0.45);
    color: #9be5ce;
  }
  .status-pill.active::before {
    background: #4ec5a2;
  }
  .container {
    max-width: 960px;
    margin: 0 auto;
    padding: 16px 14px 40px;
  }
  .tabs {
    display: flex;
    gap: 6px;
    overflow-x: auto;
    padding: 5px;
    margin-bottom: 14px;
    background: #ece9e1;
    border: 1px solid var(--line);
    border-radius: 999px;
  }
  .tab-btn {
    flex: 1;
    border: 1px solid transparent;
    background: transparent;
    color: #4f5057;
    padding: 8px 14px;
    border-radius: 999px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: all 0.18s ease;
  }
  .tab-btn.active {
    background: var(--obsidian-card);
    color: var(--gold-light);
    box-shadow: 0 2px 10px rgba(15, 16, 18, 0.18);
  }
  .panel { display: none; }
  .panel.active { display: block; }
  .card {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    padding: 18px;
    margin-bottom: 14px;
    box-shadow: var(--shadow);
  }
  .card h2 {
    margin: 0 0 14px 0;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 0.2px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .card h2::before {
    content: "";
    width: 3px;
    height: 14px;
    border-radius: 2px;
    background: var(--gold);
    display: inline-block;
  }
  .card-flagship {
    background: var(--obsidian-card);
    border: 1px solid rgba(212, 175, 110, 0.34);
    color: #f5f3ee;
    box-shadow: 0 12px 28px rgba(15, 16, 18, 0.16);
  }
  .card-flagship h2 {
    color: var(--gold-light);
  }
  .card-flagship .field label {
    color: #e6e3dc;
  }
  .card-flagship .hint {
    color: #9da1ac;
  }
  .card-flagship input[type="file"],
  .card-flagship textarea {
    background: #1d1f24;
    border: 1px solid #30333b;
    color: #f5f3ee;
  }
  .drop-zone {
    border: 1px dashed rgba(212, 175, 110, 0.55);
    border-radius: 12px;
    padding: 12px;
    background: rgba(212, 175, 110, 0.05);
  }
  .drop-zone-head {
    display: flex;
    align-items: center;
    gap: 6px;
    font-size: 12px;
    color: var(--gold-light);
    margin-bottom: 8px;
  }
  .live-match-card {
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 12px;
    border-radius: 12px;
    background: #faf9f6;
    border: 1px solid var(--line);
  }
  .live-match-thumb {
    width: 64px;
    height: 64px;
    border-radius: 10px;
    background: #efede6;
    border: 1px solid var(--line);
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    flex-shrink: 0;
    color: #9b9588;
  }
  .live-match-thumb img {
    width: 100%;
    height: 100%;
    object-fit: cover;
  }
  .live-match-info { min-width: 0; flex: 1; }
  .live-match-name {
    font-size: 15px;
    font-weight: 600;
    color: var(--text);
  }
  .live-match-meta {
    display: flex;
    align-items: center;
    gap: 10px;
    margin-top: 4px;
  }
  .live-match-price {
    font-size: 20px;
    font-weight: 700;
    color: var(--gold-deep);
  }
  .live-match-empty {
    font-size: 13px;
    color: var(--muted);
    padding: 6px 2px;
  }
  .stats-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
    gap: 10px;
  }
  .stat-box {
    border: 1px solid var(--line);
    border-radius: 12px;
    padding: 14px 12px;
    background: #faf9f6;
  }
  .stat-label { font-size: 12px; color: var(--muted); }
  .stat-val { font-size: 24px; font-weight: 700; margin-top: 4px; color: var(--obsidian); }
  .preset-row {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 8px;
    margin-bottom: 12px;
  }
  .preset-btn {
    border: 1px solid var(--line);
    background: #faf9f6;
    color: var(--text);
    padding: 11px 12px;
    border-radius: 10px;
    text-align: left;
    cursor: pointer;
    font-size: 13px;
    transition: border-color 0.16s, background 0.16s;
  }
  .preset-btn:hover {
    border-color: var(--gold);
    background: #fffdf8;
  }
  .preset-btn strong { display: block; margin-bottom: 2px; color: var(--obsidian); }
  .preset-btn span { font-size: 12px; color: var(--muted); }
  .field { margin-bottom: 12px; }
  .field label {
    display: block;
    font-size: 13px;
    font-weight: 500;
    margin-bottom: 5px;
    color: #34363d;
  }
  .field input[type="text"],
  .field input[type="url"],
  .field input[type="password"],
  .field input[type="number"],
  .field select,
  .field textarea {
    width: 100%;
    padding: 9px 11px;
    border: 1px solid var(--line);
    border-radius: 10px;
    font-size: 14px;
    font-family: inherit;
    background: #fff;
    color: var(--text);
  }
  .field input:focus,
  .field select:focus,
  .field textarea:focus {
    outline: none;
    border-color: var(--gold);
    box-shadow: 0 0 0 3px rgba(212, 175, 110, 0.16);
  }
  .field textarea { min-height: 76px; resize: vertical; }
  input[type="range"] {
    accent-color: #c59d54;
  }
  input[type="checkbox"] {
    accent-color: #c59d54;
  }
  .range-row {
    display: flex;
    align-items: center;
    gap: 10px;
  }
  .range-row input[type="range"] { flex: 1; }
  .range-val { min-width: 58px; text-align: right; font-size: 13px; color: var(--gold-deep); font-weight: 600; }
  .row-2 {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
  }
  @media (max-width: 640px) {
    .row-2 { grid-template-columns: 1fr; }
  }
  .btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 9px 16px;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: #fff;
    color: var(--text);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    text-decoration: none;
    transition: all 0.15s ease;
  }
  .btn:hover { border-color: #d1cbc0; background: #faf9f6; }
  .btn-primary {
    background: var(--obsidian-card);
    color: var(--gold-light);
    border-color: var(--obsidian-card);
  }
  .btn-primary:hover {
    background: #23252b;
    border-color: #23252b;
  }
  .btn-gold {
    background: linear-gradient(135deg, #dfbf82, #c59d54);
    color: #0f1012;
    border-color: #c59d54;
    font-weight: 600;
  }
  .btn-gold:hover {
    background: linear-gradient(135deg, #e8cca0, #d4af6e);
    border-color: #d4af6e;
  }
  .btn-ghost-dark {
    background: rgba(255, 255, 255, 0.06);
    color: var(--gold-light);
    border: 1px solid rgba(212, 175, 110, 0.35);
  }
  .btn-ghost-dark:hover {
    background: rgba(212, 175, 110, 0.16);
    border-color: var(--gold);
  }
  .btn-danger {
    color: var(--err);
    border-color: #f3c8c4;
    background: #fef5f4;
  }
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 10px;
  }
  .toast {
    position: fixed;
    left: 50%;
    transform: translateX(-50%);
    bottom: 22px;
    padding: 10px 18px;
    border-radius: 999px;
    font-size: 13px;
    background: var(--obsidian-card);
    color: var(--gold-light);
    border: 1px solid rgba(212, 175, 110, 0.4);
    box-shadow: 0 10px 26px rgba(0, 0, 0, 0.28);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.2s;
    z-index: 50;
    max-width: 90vw;
    text-align: center;
  }
  .toast.show { opacity: 1; }
  .toast.ok { border-color: rgba(78, 197, 162, 0.55); color: #bdf2e2; }
  .toast.err { border-color: rgba(224, 108, 108, 0.6); color: #f8b4b4; }
  .hint { font-size: 12px; color: var(--muted); margin-top: 4px; }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 13px;
  }
  th, td {
    border-bottom: 1px solid var(--line);
    padding: 10px 6px;
    text-align: left;
    vertical-align: middle;
  }
  th { color: var(--muted); font-weight: 500; font-size: 12px; }
  .table-wrap { overflow-x: auto; }
  .cat-thumb {
    width: 48px;
    height: 48px;
    border-radius: 8px;
    object-fit: cover;
    border: 1px solid var(--line);
    background: #f2efe9;
    flex-shrink: 0;
  }
  .cat-thumb-empty {
    width: 48px;
    height: 48px;
    border-radius: 8px;
    border: 1px solid var(--line);
    background: #f2efe9;
    color: #9e9788;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }
  .price-gold {
    color: var(--gold-deep);
    font-weight: 700;
    white-space: nowrap;
  }
  .qr-preview {
    width: 168px;
    height: 168px;
    border: 1px dashed #d3cbb9;
    border-radius: 10px;
    display: flex;
    align-items: center;
    justify-content: center;
    background: #faf9f6;
    overflow: hidden;
    color: var(--muted);
    font-size: 12px;
    margin-top: 8px;
  }
  .card-flagship .qr-preview {
    background: #1d1f24;
    border-color: rgba(212, 175, 110, 0.4);
    color: #9da1ac;
  }
  .qr-preview img { width: 100%; height: 100%; object-fit: contain; }
  .tag {
    display: inline-block;
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 500;
    background: #ece9e1;
    color: #4f5057;
    white-space: nowrap;
  }
  .tag.ok { background: var(--ok-bg); color: var(--ok); }
  .tag.warn { background: var(--warn-bg); color: var(--warn); }
  .tag.err { background: var(--err-bg); color: var(--err); }
  .sim-reply {
    background: var(--obsidian-card);
    color: #f5f3ee;
    border: 1px solid rgba(212, 175, 110, 0.45);
    border-radius: 10px;
    padding: 12px 14px;
    font-size: 14px;
    line-height: 1.6;
  }
  .sim-reply-label {
    font-size: 11px;
    letter-spacing: 0.6px;
    color: var(--gold-light);
    margin-bottom: 4px;
    font-weight: 600;
  }
  .sim-meta {
    margin-top: 8px;
    font-size: 12px;
    color: var(--muted);
    background: #faf9f6;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 8px 10px;
  }
  .sim-match-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-top: 10px;
  }
  .sim-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
  }
  .sim-chat-log {
    display: flex;
    flex-direction: column;
    gap: 10px;
    max-height: 320px;
    overflow-y: auto;
    padding: 10px;
    border-radius: 10px;
    background: #faf9f6;
    border: 1px solid var(--line);
    margin-bottom: 10px;
  }
  .sim-msg {
    max-width: 92%;
    padding: 10px 12px;
    border-radius: 10px;
    font-size: 13.5px;
    line-height: 1.55;
    word-break: break-word;
  }
  .sim-msg-user {
    align-self: flex-end;
    background: #efeae0;
    color: var(--text);
    border: 1px solid #dfd7c6;
  }
  .sim-msg-ai {
    align-self: flex-start;
    background: var(--obsidian-card);
    color: #f5f3ee;
    border: 1px solid rgba(212, 175, 110, 0.45);
  }
  .sim-msg-img {
    display: block;
    width: 72px;
    height: 72px;
    object-fit: cover;
    border-radius: 6px;
    margin-bottom: 6px;
    border: 1px solid rgba(0, 0, 0, 0.08);
  }
  .sim-msg-actions {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 6px;
  }
  .sim-play-btn {
    background: rgba(212, 175, 110, 0.16);
    color: var(--gold-light);
    border: 1px solid rgba(212, 175, 110, 0.4);
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 11px;
    cursor: pointer;
  }
  .sim-chips {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 10px;
  }
  .sim-chip {
    background: #f4f1ea;
    color: #4f483b;
    border: 1px solid #e2dac9;
    border-radius: 999px;
    padding: 4px 10px;
    font-size: 12px;
    cursor: pointer;
  }
  .sim-chip:hover { border-color: var(--gold); color: var(--gold-deep); }
</style>
</head>
<body>
<header>
  <div class="brand-wrap">
    <div class="brand-mark" aria-hidden="true">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
        <path d="M12 3v18M7 8v8M17 8v8M3 11v2M21 11v2"/>
      </svg>
    </div>
    <div style="min-width:0;">
      <h1 id="headerTitle">DeskGreeter 门店接待管理台</h1>
      <div class="brand-sub">AI CONCIERGE CONSOLE</div>
    </div>
  </div>
  <span id="runtimeStatus" class="status-pill">待机中</span>
</header>

<div class="container">
  <div class="tabs">
    <button class="tab-btn active" data-tab="dashboard">今日看板</button>
    <button class="tab-btn" data-tab="traces">模型决策日志</button>
    <button class="tab-btn" data-tab="shop">店铺与预设</button>
    <button class="tab-btn" data-tab="catalog">商品与 OCR</button>
    <button class="tab-btn" data-tab="notify">通知与硬件</button>
  </div>

  <!-- 今日看板 -->
  <section id="tab-dashboard" class="panel active">
    <div class="card">
      <h2>今日客流与留资概览</h2>
      <div class="stats-grid">
        <div class="stat-box">
          <div class="stat-label">今日接待数</div>
          <div class="stat-val" id="statSessions">0</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">今日留资数</div>
          <div class="stat-val" id="statLeads">0</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">平均接待时长</div>
          <div class="stat-val" id="statAvgDur">0s</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">在售商品数</div>
          <div class="stat-val" id="statCatalog">0</div>
        </div>
      </div>
      <div class="actions">
        <button class="btn" id="btnRefresh">刷新数据</button>
        <a class="btn btn-primary" href="/api/leads/export.csv" download="leads.csv">导出留资 CSV</a>
      </div>
      <div class="hint" id="syncHint">配置状态：已同步</div>
    </div>

    <div class="card">
      <h2>前台实时问价核对</h2>
      <div id="liveMatchBox">
        <div class="live-match-empty">前台待机中，客人举物问价时将在此实时呈现核对商品</div>
      </div>
    </div>

    <div class="card">
      <h2>模拟接待员 · 语音 + 拍照实测</h2>
      <div class="sim-toolbar">
        <label style="display:flex;align-items:center;gap:6px;margin:0;cursor:pointer;font-size:12px;color:var(--text);">
          <input id="simAutoSpeak" type="checkbox" checked>
          AI 语音播报（面壁 VoxCPM2）
        </label>
        <button type="button" class="btn" id="btnSimClear" style="padding:5px 10px;font-size:12px;">清空对话</button>
      </div>
      <div id="simChatLog" class="sim-chat-log">
        <div class="live-match-empty" style="padding:10px;">可以直接语音/打字咨询门店与商品，或拍一张商品照一起发问，AI 会查库报价并用 VoxCPM2 语音回答。</div>
      </div>
      <div class="sim-chips" id="simChips">
        <button type="button" class="sim-chip" data-q="磁吸手机支架多少钱？还有货吗？">磁吸支架多少钱？</button>
        <button type="button" class="sim-chip" data-q="如果我装电动窗帘，有哪几种电机可以选？">电动窗帘电机选哪款？</button>
        <button type="button" class="sim-chip" data-q="妙控旋钮V1有哪些款式，什么价格？">妙控旋钮 V1 价格</button>
        <button type="button" class="sim-chip" data-q="你们店几点营业，有Wi-Fi吗？">营业时间与 Wi-Fi</button>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="simAskFile">可选：举物拍照或选图（可单独拍照，也可配语音提问）</label>
          <input id="simAskFile" type="file" accept="image/*" capture="environment">
          <div id="simAskPreview" class="qr-preview" style="width:108px;height:108px;margin-top:8px;">未附加商品图</div>
        </div>
        <div>
          <div class="field">
            <label for="simAskNote">顾客说话内容（语音输入或打字）</label>
            <input id="simAskNote" type="text" placeholder="例如：这个多少钱？/ 电动窗帘电机有哪些？">
          </div>
          <div class="actions">
            <button type="button" class="btn" id="btnSimVoice">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>
                <path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v4M8 23h8"/>
              </svg>
              <span>语音提问</span>
            </button>
            <button type="button" class="btn btn-gold" id="btnSimAsk">发送 / 拍照问价</button>
          </div>
          <div class="hint" id="simAskHint">支持纯语音问价、纯拍照识物、或拍照+语音同时发问，只读查库不改库存。</div>
        </div>
      </div>
      <audio id="simVoiceAudio" playsinline style="display:none"></audio>
      <div id="simAskResult" style="margin-top:12px;display:none"></div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:8px;">
        <h2 style="margin:0;">经营复盘与留资盘点（日 / 周 / 月）</h2>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn btn-primary" data-review-period="day" id="btnReviewDay">当日</button>
          <button type="button" class="btn" data-review-period="week" id="btnReviewWeek">近7日周报</button>
          <button type="button" class="btn" data-review-period="month" id="btnReviewMonth">本月汇总</button>
          <button type="button" class="btn" id="btnRefreshReview">刷新</button>
          <button type="button" class="btn" id="btnCopyReview">复制脱敏报表</button>
        </div>
      </div>
      <div id="dailyReviewBox" class="hint" style="margin-top:0;white-space:pre-line;line-height:1.6;">正在汇总接待人次、留资转化、待跟进线索、兴趣商品热度与选品缺口...</div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:8px;">
        <h2 style="margin:0;">最近留资记录</h2>
        <label style="display:inline-flex;align-items:center;gap:6px;font-size:12px;color:#475569;cursor:pointer;user-select:none;">
          <input type="checkbox" id="privacyMaskToggle" checked>
          <span>隐私脱敏展示（录屏/演示默认隐藏姓名、手机号与地址）</span>
        </label>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>时间</th><th>姓名</th><th>联系方式</th><th>意向</th><th>通知状态</th></tr>
          </thead>
          <tbody id="leadsTbody">
            <tr><td colspan="5" style="color:#64748b">暂无留资记录</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>最近接待会话</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr><th>开始时间</th><th>触发方式</th><th>时长</th><th>结束原因</th><th>摘要</th></tr>
          </thead>
          <tbody id="sessionsTbody">
            <tr><td colspan="5" style="color:#64748b">暂无接待记录</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 模型决策日志（供评审复核与 3-5 秒录屏取证） -->
  <section id="tab-traces" class="panel">
    <div class="card">
      <h2>模型分工与实时决策追踪</h2>
      <div class="hint" style="margin-top:0;margin-bottom:10px;">
        <strong>核心智能决策：</strong><code>MiniCPM-o-5.0</code>（云端全双工视听 + Function Call）、<code>MiniCPM-V-4.7-35B-A3B</code>（MAP API 拍照建档 / 价目表 OCR）、<code>MiniCPM5-15B-A2.5B</code>（模拟接待歧义追问）。<br>
        <strong>辅助通道（不参与业务决策）：</strong><code>YOLO11n</code>（松果 CAM 端侧 NPU 离线人形守门）、<code>VoxCPM2</code>（MAP API 迎宾语音合成）。
      </div>
      <div class="stats-grid">
        <div class="stat-box">
          <div class="stat-label">MiniCPM 决策调用</div>
          <div class="stat-val" id="traceMiniCpmCount">0</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">防胡报价 / 转人工兜底</div>
          <div class="stat-val" id="traceFallbackCount">0</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">留资 / 外呼触发</div>
          <div class="stat-val" id="traceLeadCount">0</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">本地检索平均耗时</div>
          <div class="stat-val" id="traceAvgLookupMs">0 ms</div>
        </div>
      </div>
      <div class="actions">
        <button class="btn" id="btnRefreshTraces">刷新日志</button>
        <button class="btn" id="btnToggleTracePoll">自动刷新：开启 (3s)</button>
        <a class="btn btn-primary" href="/api/traces/export.json" download="desk_greeter_model_traces.json">导出脱敏 JSON</a>
        <a class="btn btn-gold" href="/api/traces/export.md" download="desk_greeter_model_traces.md">导出脱敏 Markdown</a>
      </div>
      <div class="hint" id="traceStatusHint">展示最近 50 条已自动脱敏的模型调用、SQLite 检索、防胡报价兜底与 AgentHand 外呼轨迹。</div>
    </div>

    <div class="card">
      <h2>实时调用轨迹（最新在前）</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>时间</th>
              <th>模型与部署位置</th>
              <th>工具 / 阶段</th>
              <th>脱敏入参</th>
              <th>决策与兜底判定</th>
              <th>耗时</th>
            </tr>
          </thead>
          <tbody id="tracesBody">
            <tr><td colspan="6" style="text-align:center;color:var(--muted);">暂无调用轨迹，发起一次举物问价、留资或拍照上新后将实时显示</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 店铺与预设 -->
  <section id="tab-shop" class="panel">
    <div class="card">
      <h2>行业预设一键填充</h2>
      <div id="presetGrid" class="preset-row"></div>
      <div class="hint">点击预设会填充下方表单，并可勾选是否同时导入示例商品；确认无误后点击保存生效。</div>
    </div>

    <div class="card">
      <h2>店铺基础信息</h2>
      <div class="row-2">
        <div class="field">
          <label for="shopName">店名</label>
          <input id="shopName" type="text" placeholder="例如：Aqara智能家居门店">
        </div>
        <div class="field">
          <label for="statusLabel">待机屏状态标签</label>
          <input id="statusLabel" type="text" placeholder="例如：营业中">
        </div>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="businessHours">营业时间</label>
          <input id="businessHours" type="text" placeholder="例如：09:00 - 21:00">
        </div>
        <div class="field">
          <label for="voiceName">接待音色</label>
          <input id="voiceName" type="text" placeholder="builtin:zh-female-bright">
        </div>
      </div>
      <div class="field">
        <label for="welcomeMessage">欢迎语</label>
        <textarea id="welcomeMessage" placeholder="您好，欢迎光临，请问有什么可以帮您？"></textarea>
      </div>
      <div class="field">
        <label for="shopAddress">门店地址 / 补充说明</label>
        <input id="shopAddress" type="text" placeholder="例如：一楼沿街铺面，支持微信/支付宝">
      </div>
      <div class="field">
        <label for="wifiInfo">Wi-Fi 信息（可选，兼容旧字段）</label>
        <input id="wifiInfo" type="text" placeholder="例如：SSID / 密码">
      </div>
      <div class="row-2">
        <div class="field">
          <label for="wifiSsid">Wi-Fi 名称（SSID）</label>
          <input id="wifiSsid" type="text" placeholder="例如：Shop-Guest-WiFi">
        </div>
        <div class="field">
          <label for="wifiPassword">Wi-Fi 密码</label>
          <input id="wifiPassword" type="text" placeholder="留空表示无密码">
        </div>
      </div>
      <div class="field">
        <label for="faqText">常见问题 FAQ（供 AI 准确应答）</label>
        <textarea id="faqText" placeholder="停车说明、预约规则、售后政策等"></textarea>
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="btnSaveShop">保存店铺设置并同步</button>
      </div>
    </div>

    <div class="card">
      <h2>Aqara 门店场景 MCP（开店营业 / 闭店安防）</h2>
      <div class="hint" style="margin-top:0;margin-bottom:10px;">
        仅开放白名单两个场景：喊「早上好松果，准备开始营业」触发开店场景；喊「松果，下班了」触发闭店场景（关闭全屋灯光、摄像头安防就位）。Token 仅保存在板端私有 <code>data/aqara_mcp.json</code>，永不回显。
      </div>
      <div class="row-2">
        <div class="field">
          <label for="aqaraMcpUrl">Aqara MCP 地址（HTTPS）</label>
          <input id="aqaraMcpUrl" type="text" placeholder="https://.../mcp">
        </div>
        <div class="field">
          <label for="aqaraMcpToken">Bearer Token（留空保持原值）</label>
          <input id="aqaraMcpToken" type="password" placeholder="仅在本机输入，保存后不回显">
        </div>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="aqaraOpenSceneSelect">开店场景（open_shop · 下拉选择或手填 ID）</label>
          <select id="aqaraOpenSceneSelect" style="margin-bottom:6px;">
            <option value="">-- 拉取场景后从此处选择开店场景 --</option>
          </select>
          <input id="aqaraOpenScene" type="text" placeholder="场景 ID（选中下拉框自动填入）">
        </div>
        <div class="field">
          <label for="aqaraCloseSceneSelect">闭店场景（close_shop · 下拉选择或手填 ID）</label>
          <select id="aqaraCloseSceneSelect" style="margin-bottom:6px;">
            <option value="">-- 拉取场景后从此处选择闭店场景 --</option>
          </select>
          <input id="aqaraCloseScene" type="text" placeholder="场景 ID（先仅绑独立展示灯，隔离安防）">
        </div>
      </div>
      <div class="field">
        <label for="aqaraVoicePassphrase">店长专属口令（可选，推荐设置；留空保持原值，永不回显）</label>
        <input id="aqaraVoicePassphrase" type="password" placeholder="例如：火星一号 / 芝麻开门（语音触发开闭店前核验）">
      </div>
      <div class="field">
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
          <input type="checkbox" id="aqaraEnabled">
          <span>启用 Aqara MCP 开店 / 闭店场景联动</span>
        </label>
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;margin-top:6px;">
          <input type="checkbox" id="aqaraAllowVoice">
          <span>允许语音口令直接触发开闭店场景（默认关闭，防访客误触发）</span>
        </label>
        <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;margin-top:6px;">
          <input type="checkbox" id="aqaraClearPassphrase">
          <span>保存时清空已设置的专属口令</span>
        </label>
        <div class="hint" id="aqaraStatusHint">状态：加载中...</div>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="aqaraHomeSelect">门店家庭选择（多家庭账号请先拉取并手动切换）</label>
          <select id="aqaraHomeSelect">
            <option value="">-- 请先点击右侧「拉取家庭列表」 --</option>
          </select>
        </div>
        <div class="field" style="display:flex;align-items:flex-end;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn" id="btnFetchAqaraHomes">拉取家庭列表</button>
          <button type="button" class="btn" id="btnSwitchAqaraHome">切换门店家庭</button>
        </div>
      </div>
      <div class="actions" style="flex-wrap:wrap;gap:8px;">
        <button type="button" class="btn btn-primary" id="btnSaveAqara">保存场景配置</button>
        <button type="button" class="btn" id="btnFetchAqaraScenes">拉取场景列表</button>
        <button type="button" class="btn" id="btnFetchAqaraLights">拉取照明设备</button>
        <button type="button" class="btn" id="btnTestAqaraOpen">预览开店</button>
        <button type="button" class="btn" id="btnTestAqaraClose">预览闭店</button>
      </div>
      <div class="hint" id="aqaraSceneListBox" style="margin-top:8px;"></div>

      <div style="border-top:1px solid var(--line);margin-top:14px;padding-top:12px;">
        <h3 style="margin:0 0 8px 0;font-size:15px;">展厅实时灯光演示白名单（全双工边聊边控灯）</h3>
        <div class="hint" style="margin-top:0;margin-bottom:8px;">
          仅允许在实时语音交互中控制下方勾选的「演示灯光场景」与「授权照明灯具」（自动屏蔽门锁、安防与传感器）。拉取后可按房间一键全选灯具，点击上方「保存场景配置」生效。
        </div>
        <div class="field">
          <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">
            <input type="checkbox" id="aqaraDemoLightingEnabled">
            <span>启用全双工实时语音控灯演示（支持切换场景与单灯开关 / 亮度 / 色温）</span>
          </label>
        </div>
        <div class="row-2">
          <div class="field">
            <label>授权演示灯光场景（多选）</label>
            <div id="aqaraDemoScenesBox" style="max-height:180px;overflow:auto;border:1px solid var(--line);border-radius:8px;padding:8px;font-size:13px;color:var(--muted);">
              请先点击「拉取场景列表」，勾选需要语音演示的场景（如暖光、观影、明亮、关闭）。
            </div>
          </div>
          <div class="field">
            <label>授权演示照明灯具（按房间分组，支持全选本房间）</label>
            <div id="aqaraDemoLightsBox" style="max-height:180px;overflow:auto;border:1px solid var(--line);border-radius:8px;padding:8px;font-size:13px;color:var(--muted);">
              请先点击「拉取照明设备」，勾选需要授权语音控制的灯具（如某房间所有灯）。
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>老板微信二维码（待机屏右侧展示）</h2>
      <input id="qrFileInput" type="file" accept="image/png">
      <div class="hint">仅支持 PNG 格式，最大 2 MB。上传后自动更新板端 data/owner_qr.png。</div>
      <div class="actions">
        <button class="btn" id="btnUploadQr">上传二维码</button>
      </div>
      <div class="qr-preview" id="qrPreviewBox">尚未上传二维码</div>
    </div>
  </section>

  <!-- 商品与 OCR -->
  <section id="tab-catalog" class="panel">
    <!-- 拍照说价 · 一键入库 -->
    <div class="card card-flagship">
      <h2>拍照说价 · 一键入库</h2>
      <div class="row-2">
        <div class="field">
          <div class="drop-zone">
            <div class="drop-zone-head">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/>
                <circle cx="12" cy="13" r="4"/>
              </svg>
              <span>对着商品拍照或选择图片</span>
            </div>
            <label for="quickAddFile" style="display:none;">对着商品拍照或选择图片</label>
            <input id="quickAddFile" type="file" accept="image/*" capture="environment">
            <div id="quickAddPreview" class="qr-preview" style="width:120px;height:120px;margin-top:8px;">暂无商品图片</div>
          </div>
        </div>
        <div>
          <div class="field">
            <label for="quickAddNote">口语备注（价格 / 库存 / 卖点）</label>
            <textarea id="quickAddNote" placeholder="例如：这个卖10元，只剩几个"></textarea>
            <div class="actions" style="margin-top:6px;">
              <button type="button" class="btn btn-ghost-dark" id="btnVoiceNote">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>
                  <path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v4M8 23h8"/>
                </svg>
                <span>语音输入</span>
              </button>
            </div>
            <div class="hint" id="voiceHint">点击语音输入说出价格与备注，不支持的浏览器可直接使用输入法语音。</div>
          </div>
          <div class="field">
            <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
              <input id="quickAddAutoSave" type="checkbox" checked>
              识别后直接入库
            </label>
          </div>
        </div>
      </div>
      <div class="actions">
        <button type="button" class="btn btn-gold" id="btnQuickAdd">识别并直接入库</button>
      </div>
      <div class="hint" id="quickAddHint">拍照后会由视觉模型自动提取外观关键词（颜色/形状/材质/包装），便于后续举物问价命中。</div>
    </div>

    <div class="card">
      <h2>拍照上传价目表 OCR 建库</h2>
      <div class="row-2">
        <div class="field">
          <label for="ocrFileInput">选择或拍摄价目表图片</label>
          <input id="ocrFileInput" type="file" accept="image/*" capture="environment">
        </div>
        <div class="field">
          <label for="ocrModel">视觉 / OCR 模型</label>
          <input id="ocrModel" type="text" list="ocrModelList" value="MiniCPM-V-4.7-35B-A3B" placeholder="选择或输入自定义模型名">
          <datalist id="ocrModelList">
            <option value="MiniCPM-V-4.7-35B-A3B"></option>
            <option value="MiniCPM-V-4.7-1B"></option>
            <option value="MiniCPM-OCR-1.0"></option>
            <option value="MiniCPM-o-5.0"></option>
          </datalist>
        </div>
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="btnRunOcr">开始识别并预览</button>
        <button class="btn" id="btnSaveOcrBatch" style="display:none">将识别结果全部入库</button>
      </div>
      <div class="hint" id="ocrHint">需要环境变量或后台配置 MODELBEST_API_KEY；识别结果可核对后再入库。</div>
      <div id="ocrPreviewWrap" class="table-wrap" style="margin-top:10px;display:none">
        <table>
          <thead><tr><th>名称</th><th>分类</th><th>价格</th><th>状态</th><th>卖点</th></tr></thead>
          <tbody id="ocrPreviewTbody"></tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>新增 / 编辑商品</h2>
      <input id="itemId" type="hidden">
      <div class="row-2">
        <div class="field">
          <label for="itemName">商品名称 *</label>
          <input id="itemName" type="text" placeholder="例如：美式咖啡">
        </div>
        <div class="field">
          <label for="itemAliases">别名（逗号分隔）</label>
          <input id="itemAliases" type="text" placeholder="例如：冰美式,黑咖啡">
        </div>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="itemCategory">分类</label>
          <input id="itemCategory" type="text" placeholder="例如：咖啡">
        </div>
        <div class="field">
          <label for="itemPrice">价格</label>
          <input id="itemPrice" type="text" placeholder="例如：22元 / 待确认">
        </div>
      </div>
      <div class="row-2">
        <div class="field">
          <label for="itemStock">库存状态</label>
          <select id="itemStock">
            <option value="在售">在售</option>
            <option value="紧张">紧张</option>
            <option value="售罄">售罄</option>
            <option value="待确认">待确认</option>
          </select>
        </div>
        <div class="field">
          <label for="itemHighlights">卖点 / 备注</label>
          <input id="itemHighlights" type="text" placeholder="例如：可选热/冰，中浅烘">
        </div>
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="btnSaveItem">保存商品</button>
        <button class="btn" id="btnResetItem">清空表单</button>
      </div>
    </div>

    <div class="card">
      <h2>当前商品库</h2>
      <div class="field">
        <input id="catalogSearch" type="text" placeholder="输入名称、别名或分类过滤...">
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>名称</th><th>分类</th><th>价格</th><th>状态</th><th>操作</th></tr></thead>
          <tbody id="catalogTbody">
            <tr><td colspan="5" style="color:#64748b">暂无商品数据</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 通知与硬件 -->
  <section id="tab-notify" class="panel">
    <div class="card">
      <h2>老板通知 Webhook 配置</h2>
      <div class="field">
        <label for="notifyChannel">默认主通知通道</label>
        <select id="notifyChannel">
          <option value="agenthand">AgentHand AI 电话（接待时可转达店长回复）</option>
          <option value="pushplus">个人微信（PushPlus）</option>
          <option value="serverchan">个人微信（Server酱）</option>
          <option value="feishu">飞书机器人</option>
          <option value="wecom">企业微信机器人</option>
          <option value="dingtalk">钉钉机器人</option>
          <option value="webhook">通用 HTTP Webhook</option>
        </select>
      </div>
      <div class="field">
        <label for="agenthandPhone">AgentHand 接听手机号（收到留资时自动拨打此号码）</label>
        <input id="agenthandPhone" type="text" placeholder="例如 13800138000 或已保存联系人姓名">
        <div class="hint">接听时请说「告诉客户，下午三点可以上门」。仅向当前顾客转达，最长等待 70 秒。测试通知只验证外呼。</div>
      </div>
      <div class="field">
        <label for="pushplusUrl">PushPlus Token（或完整推送 URL，微信扫码获取）</label>
        <input id="pushplusUrl" type="text" placeholder="直接粘贴 32 位 Token 或 https://www.pushplus.plus/send?token=...">
      </div>
      <div class="field">
        <label for="serverchanUrl">Server酱 SendKey（或完整推送 URL）</label>
        <input id="serverchanUrl" type="text" placeholder="直接粘贴 SCT... 或 https://sctapi.ftqq.com/SCT....send">
      </div>
      <div class="field">
        <label for="feishuUrl">飞书 Webhook URL</label>
        <input id="feishuUrl" type="url" placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...">
      </div>
      <div class="field">
        <label for="wecomUrl">企业微信 Webhook URL</label>
        <input id="wecomUrl" type="url" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...">
      </div>
      <div class="field">
        <label for="dingtalkUrl">钉钉 Webhook URL</label>
        <input id="dingtalkUrl" type="url" placeholder="https://oapi.dingtalk.com/robot/send?access_token=...">
      </div>
      <div class="field">
        <label for="genericWebhookUrl">通用 Webhook URL</label>
        <input id="genericWebhookUrl" type="url" placeholder="https://example.com/hook">
      </div>
      <div class="field">
        <label for="ocrApiKey">MAP API Key（仅用于后台 OCR，可留空使用环境变量）</label>
        <input id="ocrApiKey" type="password" placeholder="留空则保留现有值或环境变量 MODELBEST_API_KEY">
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="btnSaveNotify">保存配置</button>
        <button class="btn" id="btnTestNotify">发送测试通知</button>
      </div>
    </div>

    <div class="card">
      <h2>设备音量与唤醒阈值</h2>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input id="autoWakeEnabled" type="checkbox" checked>
          启用近距人形自动唤醒（关闭后仅支持触屏或手动触发）
        </label>
      </div>
      <div class="field">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input id="voiceWakeEnabled" type="checkbox" checked>
          启用「你好松果」待机语音唤醒（喊“你好松果”进入实时音视频交互，可与人形/触屏并存）
        </label>
      </div>
      <div class="field">
        <label for="outputVolume">输出音量（0 - 100）</label>
        <div class="range-row">
          <input id="outputVolume" type="range" min="0" max="100" step="1" value="80">
          <span class="range-val" id="outputVolumeVal">80%</span>
        </div>
      </div>
      <div class="field">
        <label for="minBoxRatio">唤醒灵敏度（近距人形面积占比阈值，越小越灵敏）</label>
        <div class="range-row">
          <input id="minBoxRatio" type="range" min="0.05" max="0.40" step="0.01" value="0.12">
          <span class="range-val" id="minBoxRatioVal">0.12</span>
        </div>
      </div>
      <div class="field">
        <label for="holdSeconds">连续停留确认时间（秒）</label>
        <div class="range-row">
          <input id="holdSeconds" type="range" min="0.5" max="5.0" step="0.1" value="1.5">
          <span class="range-val" id="holdSecondsVal">1.5s</span>
        </div>
      </div>
      <div class="field">
        <label for="idleTimeoutSec">静音自动结束超时（秒）</label>
        <div class="range-row">
          <input id="idleTimeoutSec" type="range" min="15" max="120" step="5" value="35">
          <span class="range-val" id="idleTimeoutSecVal">35s</span>
        </div>
      </div>
      <div class="field">
        <label for="maxDurationSec">单次接待硬上限时长（秒）</label>
        <div class="range-row">
          <input id="maxDurationSec" type="range" min="60" max="300" step="10" value="180">
          <span class="range-val" id="maxDurationSecVal">180s</span>
        </div>
      </div>
      <div class="field" style="border-top:1px solid var(--line);padding-top:12px;margin-top:12px;">
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
          <input id="agenthandMcpEnabled" type="checkbox">
          预留：启用 AgentHand Streamable HTTP MCP 扩展
        </label>
      </div>
      <div class="field">
        <label for="agenthandMcpUrl">AgentHand MCP 服务地址（可选）</label>
        <input id="agenthandMcpUrl" type="url" placeholder="http://127.0.0.1:8090/mcp">
      </div>
      <div class="actions">
        <button class="btn btn-primary" id="btnSaveHardware">保存设备参数并同步</button>
      </div>
    </div>
  </section>
</div>

<div id="toast" class="toast"></div>

<script>
(function() {
  var state = { settings: {}, presets: [], catalog: [], leads: [], sessions: [] };
  var pendingOcrItems = [];
  var traceAutoPoll = true;
  var tracePollTimer = null;

  function $(id) { return document.getElementById(id); }

  function showToast(msg, kind) {
    var el = $('toast');
    el.textContent = msg;
    el.className = 'toast show' + (kind ? ' ' + kind : '');
    clearTimeout(el._timer);
    el._timer = setTimeout(function() { el.className = 'toast'; }, 2800);
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function apiJson(url, opts) {
    opts = opts || {};
    opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
    return fetch(url, opts).then(function(res) {
      return res.json().then(function(data) {
        if (!res.ok) {
          throw new Error(data.error || ('请求失败: HTTP ' + res.status));
        }
        return data;
      });
    });
  }

  function bindTabs() {
    var btns = document.querySelectorAll('.tab-btn');
    for (var i = 0; i < btns.length; i++) {
      btns[i].addEventListener('click', function() {
        var target = this.getAttribute('data-tab');
        for (var j = 0; j < btns.length; j++) btns[j].classList.remove('active');
        this.classList.add('active');
        var panels = document.querySelectorAll('.panel');
        for (var k = 0; k < panels.length; k++) panels[k].classList.remove('active');
        $('tab-' + target).classList.add('active');
        if (target === 'traces') {
          loadTraces();
        }
      });
    }
  }

  function bindSliders() {
    $('outputVolume').addEventListener('input', function() {
      $('outputVolumeVal').textContent = this.value + '%';
    });
    $('minBoxRatio').addEventListener('input', function() {
      $('minBoxRatioVal').textContent = Number(this.value).toFixed(2);
    });
    $('holdSeconds').addEventListener('input', function() {
      $('holdSecondsVal').textContent = Number(this.value).toFixed(1) + 's';
    });
    $('idleTimeoutSec').addEventListener('input', function() {
      $('idleTimeoutSecVal').textContent = this.value + 's';
    });
    $('maxDurationSec').addEventListener('input', function() {
      $('maxDurationSecVal').textContent = this.value + 's';
    });
  }

  function isTruthy(val, fallback) {
    if (val === undefined || val === null || val === '') return fallback;
    if (typeof val === 'boolean') return val;
    var s = String(val).trim().toLowerCase();
    return s === '1' || s === 'true' || s === 'yes' || s === 'on';
  }

  function fillSettingsForm(s) {
    $('shopName').value = s.shop_name || '';
    $('statusLabel').value = s.shop_status || s.status_label || '营业中';
    $('statusLabel').dataset.loaded = $('statusLabel').value;
    $('businessHours').value = s.open_hours || s.business_hours || '';
    $('voiceName').value = s.voice || 'builtin:zh-female-bright';
    $('welcomeMessage').value = s.welcome_msg || s.welcome_message || '';
    $('shopAddress').value = s.address || '';
    $('wifiInfo').value = s.wifi_info || '';
    $('wifiSsid').value = s.wifi_ssid || '';
    $('wifiPassword').value = s.wifi_password || '';
    $('faqText').value = s.faq || '';

    $('notifyChannel').value = s.notify_channel || 'feishu';
    $('agenthandPhone').value = s.agenthand_webhook || s.agenthand_webhook_url || '';
    $('pushplusUrl').value = s.pushplus_webhook || s.pushplus_webhook_url || '';
    $('serverchanUrl').value = s.serverchan_webhook || s.serverchan_webhook_url || '';
    $('feishuUrl').value = s.feishu_webhook || s.feishu_webhook_url || '';
    $('wecomUrl').value = s.wecom_webhook || s.wecom_webhook_url || '';
    $('dingtalkUrl').value = s.dingtalk_webhook || s.dingtalk_webhook_url || '';
    $('genericWebhookUrl').value = s.generic_webhook || s.webhook_webhook_url || '';

    $('autoWakeEnabled').checked = isTruthy(s.auto_wake_enabled, true);
    if ($('voiceWakeEnabled')) $('voiceWakeEnabled').checked = isTruthy(s.voice_wake_enabled, true);
    var vol = s.output_volume != null ? Number(s.output_volume) : 80;
    var ratio = s.min_box_ratio != null ? Number(s.min_box_ratio) : 0.12;
    var hold = s.hold_seconds != null ? Number(s.hold_seconds) : 1.5;
    var idle = s.idle_timeout != null ? Number(s.idle_timeout) : (s.idle_timeout_sec != null ? Number(s.idle_timeout_sec) : 35);
    var maxDur = s.max_duration != null ? Number(s.max_duration) : (s.max_duration_sec != null ? Number(s.max_duration_sec) : 180);
    $('outputVolume').value = vol;
    $('outputVolumeVal').textContent = vol + '%';
    $('minBoxRatio').value = ratio;
    $('minBoxRatioVal').textContent = ratio.toFixed(2);
    $('holdSeconds').value = hold;
    $('holdSecondsVal').textContent = hold.toFixed(1) + 's';
    $('idleTimeoutSec').value = idle;
    $('idleTimeoutSecVal').textContent = idle + 's';
    $('maxDurationSec').value = maxDur;
    $('maxDurationSecVal').textContent = maxDur + 's';
    $('agenthandMcpEnabled').checked = isTruthy(s.agenthand_mcp_enabled, false);
    $('agenthandMcpUrl').value = s.agenthand_mcp_url || '';

    $('headerTitle').textContent = (s.shop_name ? s.shop_name + ' - ' : '') + 'DeskGreeter 管理台';
  }

  function renderPresets(presets) {
    var grid = $('presetGrid');
    if (!presets || !presets.length) {
      grid.innerHTML = '<div class="hint">暂无可用预设</div>';
      return;
    }
    grid.innerHTML = presets.map(function(p) {
      return '<button type="button" class="preset-btn" data-id="' + escapeHtml(p.id) + '">' +
        '<strong>' + escapeHtml(p.label || p.name || p.id) + '</strong>' +
        '<span>' + escapeHtml(p.description || p.status_label || '') + '</span></button>';
    }).join('');
    var btns = grid.querySelectorAll('.preset-btn');
    for (var i = 0; i < btns.length; i++) {
      btns[i].addEventListener('click', function() {
        var pid = this.getAttribute('data-id');
        applyPreset(pid);
      });
    }
  }

  function applyPreset(pid) {
    var p = (state.presets || []).find(function(x) { return x.id === pid; });
    if (!p) return;
    $('shopName').value = p.shop_name || '';
    $('statusLabel').value = p.status_label || '营业中';
    $('businessHours').value = p.business_hours || '';
    $('voiceName').value = p.voice || 'builtin:zh-female-bright';
    $('welcomeMessage').value = p.welcome_message || '';
    $('faqText').value = p.faq || '';
    showToast('已填充预设：' + (p.label || p.name || pid) + '，点击保存生效');
  }

  function normalizeStockLabel(status) {
    var s = String(status || '').trim();
    if (!s || s === 'in_stock' || s === 'available' || s === '有货' || s === '在售') return '在售';
    if (s === 'low_stock' || s === 'low' || s === 'limited' || s === '少量' || s === '紧张') return '紧张';
    if (s === 'out_of_stock' || s === 'sold_out' || s === '缺货' || s === '售罄') return '售罄';
    if (s === 'pending' || s === '待确认') return '待确认';
    return s;
  }

  function renderCatalog(items, filterText) {
    var q = (filterText || '').trim().toLowerCase();
    var filtered = (items || []).filter(function(it) {
      if (!q) return true;
      var hay = [it.name, it.aliases, it.category, it.highlights].join(' ').toLowerCase();
      return hay.indexOf(q) !== -1;
    });
    var tb = $('catalogTbody');
    if (!filtered.length) {
      tb.innerHTML = '<tr><td colspan="5" style="color:#64748b">无匹配商品</td></tr>';
      return;
    }
    tb.innerHTML = filtered.map(function(it) {
      var stLabel = normalizeStockLabel(it.stock_status);
      var cls = stLabel === '售罄' ? 'err' : (stLabel === '紧张' ? 'warn' : 'ok');
      var placeholderSvg = '<span class="cat-thumb-empty" aria-hidden="true">' +
        '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">' +
        '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/>' +
        '<path d="M21 15l-5-5L5 21"/></svg></span>';
      var thumb = it.image_url
        ? '<img class="cat-thumb" src="' + escapeHtml(it.image_url) + '" alt="">'
        : placeholderSvg;
      return '<tr>' +
        '<td><div style="display:flex;align-items:center;gap:10px;">' + thumb +
        '<div><strong>' + escapeHtml(it.name) + '</strong><div class="hint">' + escapeHtml(it.aliases || '') + '</div></div></div></td>' +
        '<td>' + escapeHtml(it.category || '通用') + '</td>' +
        '<td><span class="price-gold">' + escapeHtml(it.price || '待确认') + '</span></td>' +
        '<td><span class="tag ' + cls + '">' + escapeHtml(stLabel) + '</span></td>' +
        '<td><button class="btn" data-edit="' + escapeHtml(it.id) + '">编辑</button> ' +
        '<button class="btn btn-danger" data-del="' + escapeHtml(it.id) + '" data-name="' + escapeHtml(it.name || '') + '">删除</button></td>' +
        '</tr>';
    }).join('');

    var edits = tb.querySelectorAll('[data-edit]');
    for (var i = 0; i < edits.length; i++) {
      edits[i].addEventListener('click', function() {
        var id = this.getAttribute('data-edit');
        var found = state.catalog.find(function(x) { return String(x.id) === String(id); });
        if (!found) return;
        $('itemId').value = found.id;
        $('itemName').value = found.name || '';
        $('itemAliases').value = found.aliases || '';
        $('itemCategory').value = found.category || '';
        $('itemPrice').value = found.price || '';
        $('itemStock').value = normalizeStockLabel(found.stock_status);
        $('itemHighlights').value = found.highlights || '';
        window.scrollTo({ top: 0, behavior: 'smooth' });
      });
    }
    var dels = tb.querySelectorAll('[data-del]');
    for (var j = 0; j < dels.length; j++) {
      dels[j].addEventListener('click', function() {
        var id = this.getAttribute('data-del');
        var name = this.getAttribute('data-name') || '该商品';
        if (!window.confirm('确认删除商品「' + name + '」吗？')) return;
        apiJson('/api/catalog?id=' + encodeURIComponent(id), { method: 'DELETE' })
          .then(function() { showToast('已删除商品', 'ok'); loadState(); })
          .catch(function(e) { showToast(e.message, 'err'); });
      });
    }
  }

  var lastDashboardData = null;

  function maskVisitorNameUi(name) {
    var s = String(name || '').trim();
    if (!s || s === '未留名访客' || s === '未留名') return s;
    return s.length === 1 ? (s + '*') : (s.slice(0, 1) + '*'.repeat(Math.min(s.length - 1, 2)));
  }

  function maskContactUi(val) {
    var s = String(val || '').trim();
    if (!s) return '';
    var m = s.replace(/(^|\D)(1[3-9]\d)\d{4}(\d{4})(\D|$)/g, '$1$2****$3$4');
    if (m !== s) return m;
    m = s.replace(/(\d{3})\d{4,8}(\d{2,4})/g, '$1****$2');
    if (m !== s) return m;
    return s.length >= 4 ? (s.slice(0, 2) + '****' + s.slice(-2)) : '***';
  }

  function maskSummaryUi(val) {
    var s = String(val || '').trim();
    if (!s) return '';
    s = s.replace(/(^|\D)(1[3-9]\d)\d{4}(\d{4})(\D|$)/g, '$1$2****$3$4');
    s = s.replace(/[\u4e00-\u9fa5A-Za-z0-9]{2,12}(?:省|市|区|县|镇|街道|大道|路|街|巷|弄|小区|花园|大厦|广场|号楼|栋|单元|室|号)/g, '[地址已脱敏]');
    return s;
  }

  function renderDashboard(data) {
    lastDashboardData = data;
    var privacyOn = !$('privacyMaskToggle') || $('privacyMaskToggle').checked;
    var st = data.stats || {};
    $('statSessions').textContent = st.sessions_count != null ? st.sessions_count : (st.sessions_today != null ? st.sessions_today : 0);
    $('statLeads').textContent = st.leads_count != null ? st.leads_count : (st.leads_today != null ? st.leads_today : 0);
    var avg = st.avg_duration_sec != null ? Math.round(st.avg_duration_sec) : 0;
    $('statAvgDur').textContent = avg + 's';
    $('statCatalog').textContent = st.catalog_enabled != null ? st.catalog_enabled : (data.catalog || []).length;

    var rt = data.runtime || {};
    var pill = $('runtimeStatus');
    if (rt.active) {
      pill.textContent = '接待中';
      pill.className = 'status-pill active';
    } else {
      pill.textContent = '待机中';
      pill.className = 'status-pill';
    }
    $('syncHint').textContent = rt.pending_sync
      ? '配置状态：存在待同步变更（当前接待结束后自动写入）'
      : '配置状态：已同步';

    var leads = data.recent_leads || [];
    $('leadsTbody').innerHTML = leads.length ? leads.map(function(l) {
      var ntag = l.notified ? '<span class="tag ok">已发起通知</span>' : '<span class="tag warn">未通知</span>';
      var vname = privacyOn ? maskVisitorNameUi(l.visitor_name || '') : (l.visitor_name || '');
      var vcontact = privacyOn ? maskContactUi(l.contact || '') : (l.contact || '');
      var vintent = privacyOn ? maskSummaryUi(l.intent || '') : (l.intent || '');
      return '<tr><td>' + escapeHtml((l.created_at || '').slice(5, 19)) + '</td>' +
        '<td>' + escapeHtml(vname) + '</td>' +
        '<td>' + escapeHtml(vcontact) + '</td>' +
        '<td>' + escapeHtml(vintent) + '</td>' +
        '<td>' + ntag + '</td></tr>';
    }).join('') : '<tr><td colspan="5" style="color:#64748b">暂无留资记录</td></tr>';

    var sess = data.recent_sessions || [];
    $('sessionsTbody').innerHTML = sess.length ? sess.map(function(s) {
      var ssum = privacyOn ? maskSummaryUi(s.summary || '') : (s.summary || '');
      return '<tr><td>' + escapeHtml((s.started_at || '').slice(5, 19)) + '</td>' +
        '<td>' + escapeHtml(s.trigger_type || '') + '</td>' +
        '<td>' + escapeHtml(Math.round(Number(s.duration_sec || 0)) + 's') + '</td>' +
        '<td>' + escapeHtml(s.end_reason || '') + '</td>' +
        '<td>' + escapeHtml(ssum) + '</td></tr>';
    }).join('') : '<tr><td colspan="5" style="color:#64748b">暂无接待记录</td></tr>';

    var qrBox = $('qrPreviewBox');
    if (data.has_qrcode) {
      qrBox.innerHTML = '<img src="/api/qrcode.png?t=' + Date.now() + '" alt="老板微信二维码">';
    } else {
      qrBox.textContent = '尚未上传二维码';
    }

    var liveBox = $('liveMatchBox');
    if (liveBox) {
      var lm = data.last_matched_item;
      if (lm && lm.name) {
        var lmStatus = normalizeStockLabel(lm.stock_status);
        var lmCls = lmStatus === '售罄' ? 'err' : (lmStatus === '紧张' ? 'warn' : 'ok');
        var lmThumb = lm.image_url
          ? '<img src="' + escapeHtml(lm.image_url) + '" alt="">'
          : '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>';
        liveBox.innerHTML = '<div class="live-match-card">' +
          '<div class="live-match-thumb">' + lmThumb + '</div>' +
          '<div class="live-match-info">' +
          '<div class="live-match-name">' + escapeHtml(lm.name) + '</div>' +
          '<div class="live-match-meta">' +
          '<span class="live-match-price">' + escapeHtml(lm.price || '待确认') + '</span>' +
          '<span class="tag ' + lmCls + '">' + escapeHtml(lmStatus) + '</span>' +
          '</div></div></div>';
      } else {
        liveBox.innerHTML = '<div class="live-match-empty">前台待机中，客人举物问价时将在此实时呈现核对商品</div>';
      }
    }
  }

  function renderTraces(data) {
    var summary = (data && data.summary) || {};
    var traces = (data && data.traces) || [];
    if ($('traceMiniCpmCount')) $('traceMiniCpmCount').textContent = summary.minicpm_decisions || 0;
    if ($('traceFallbackCount')) $('traceFallbackCount').textContent = summary.fallback_guards || 0;
    if ($('traceLeadCount')) $('traceLeadCount').textContent = summary.lead_notify_calls || 0;
    if ($('traceAvgLookupMs')) $('traceAvgLookupMs').textContent = (summary.avg_lookup_ms || 0) + ' ms';
    var tb = $('tracesBody');
    if (!tb) return;
    if (!traces.length) {
      tb.innerHTML = '<tr><td colspan="6" style="text-align:center;color:var(--muted);">暂无调用轨迹，发起一次举物问价、留资或拍照上新后将实时显示</td></tr>';
      return;
    }
    var flagLabels = {
      exact_model_match: { text: '型号硬约束命中', cls: 'ok' },
      catalog_matched: { text: '商品库命中', cls: 'ok' },
      ambiguous_match: { text: '需确认具体型号', cls: 'warn' },
      quote_changed: { text: '商品变更，报价已撤回', cls: 'warn' },
      fallback_unpriced: { text: '未定价转人工兜底', cls: 'warn' },
      fallback_not_found: { text: '无记录拒胡报', cls: 'warn' },
      vague_clarify: { text: '防盲猜引导拿近', cls: 'warn' },
      guard_blocked: { text: '防误挂断拦截', cls: 'warn' },
      owner_received: { text: '已收到店长回复', cls: 'ok' },
      owner_unconfirmed: { text: '未收到可转达回复', cls: 'warn' },
      lead_notified: { text: '已发起通知', cls: 'ok' },
      lead_saved: { text: '已留资待人工跟进', cls: 'warn' },
      vision_cataloged: { text: '视觉特征已建档', cls: 'ok' },
      aux_standby_guard: { text: '端侧离线守门', cls: '' },
      aux_tts_channel: { text: '语音合成通道', cls: '' },
      error: { text: '调用失败', cls: 'err' },
      ok: { text: '完成', cls: 'ok' }
    };
    var html = '';
    for (var i = 0; i < traces.length; i++) {
      var tr = traces[i];
      var fInfo = flagLabels[tr.guardrail_flag] || { text: tr.guardrail_flag || 'ok', cls: '' };
      var ts = String(tr.created_at || '').replace('T', ' ').slice(5);
      html += '<tr>' +
        '<td style="white-space:nowrap;font-size:12px;">' + escapeHtml(ts) + '</td>' +
        '<td><div style="font-weight:600;font-size:12px;">' + escapeHtml(tr.model_name || '') + '</div>' +
        '<div style="font-size:11px;color:var(--muted);">' + escapeHtml(tr.deployment || '') + '</div></td>' +
        '<td><code style="font-size:12px;">' + escapeHtml(tr.tool_name || tr.stage || '') + '</code></td>' +
        '<td style="max-width:220px;word-break:break-word;font-size:12px;">' + escapeHtml(tr.input_summary || '-') + '</td>' +
        '<td style="max-width:280px;word-break:break-word;font-size:12px;">' +
        '<span class="tag ' + fInfo.cls + '" style="margin-right:6px;">' + escapeHtml(fInfo.text) + '</span>' +
        escapeHtml(tr.decision_summary || '') + '</td>' +
        '<td style="white-space:nowrap;font-size:12px;">' + escapeHtml(String(tr.latency_ms || 0)) + ' ms</td>' +
        '</tr>';
    }
    tb.innerHTML = html;
  }

  function loadTraces() {
    return apiJson('/api/traces?limit=50').then(function(data) {
      renderTraces(data);
    }).catch(function(e) {
      if ($('traceStatusHint')) $('traceStatusHint').textContent = '加载追踪日志失败: ' + e.message;
    });
  }

  function loadState() {
    return apiJson('/api/state').then(function(data) {
      state = data;
      fillSettingsForm(data.settings || {});
      renderPresets(data.presets || []);
      renderCatalog(data.catalog || [], $('catalogSearch').value);
      renderDashboard(data);
    }).catch(function(e) {
      showToast('加载状态失败: ' + e.message, 'err');
    });
  }

  function collectSettings() {
    var statusVal = $('statusLabel').value.trim() || '营业中';
    var hoursVal = $('businessHours').value.trim();
    var welcomeVal = $('welcomeMessage').value.trim();
    var idleVal = Number($('idleTimeoutSec').value);
    var maxDurVal = Number($('maxDurationSec').value);
    var payload = {
      shop_name: $('shopName').value.trim(),
      shop_status: statusVal,
      status_label: statusVal,
      open_hours: hoursVal,
      business_hours: hoursVal,
      voice: $('voiceName').value.trim() || 'builtin:zh-female-bright',
      welcome_msg: welcomeVal,
      welcome_message: welcomeVal,
      address: $('shopAddress').value.trim(),
      wifi_info: $('wifiInfo').value.trim(),
      wifi_ssid: $('wifiSsid').value.trim(),
      wifi_password: $('wifiPassword').value.trim(),
      faq: $('faqText').value.trim(),
      notify_channel: $('notifyChannel').value,
      agenthand_webhook_url: $('agenthandPhone').value.trim(),
      agenthand_webhook: $('agenthandPhone').value.trim(),
      pushplus_webhook_url: $('pushplusUrl').value.trim(),
      serverchan_webhook_url: $('serverchanUrl').value.trim(),
      feishu_webhook_url: $('feishuUrl').value.trim(),
      wecom_webhook_url: $('wecomUrl').value.trim(),
      dingtalk_webhook_url: $('dingtalkUrl').value.trim(),
      webhook_webhook_url: $('genericWebhookUrl').value.trim(),
      pushplus_webhook: $('pushplusUrl').value.trim(),
      serverchan_webhook: $('serverchanUrl').value.trim(),
      feishu_webhook: $('feishuUrl').value.trim(),
      wecom_webhook: $('wecomUrl').value.trim(),
      dingtalk_webhook: $('dingtalkUrl').value.trim(),
      generic_webhook: $('genericWebhookUrl').value.trim(),
      auto_wake_enabled: $('autoWakeEnabled').checked,
      voice_wake_enabled: $('voiceWakeEnabled') ? $('voiceWakeEnabled').checked : true,
      output_volume: Number($('outputVolume').value),
      min_box_ratio: Number($('minBoxRatio').value),
      hold_seconds: Number($('holdSeconds').value),
      idle_timeout: idleVal,
      idle_timeout_sec: idleVal,
      max_duration: maxDurVal,
      max_duration_sec: maxDurVal,
      agenthand_mcp_enabled: $('agenthandMcpEnabled').checked,
      agenthand_mcp_url: $('agenthandMcpUrl').value.trim()
    };
    var ocrKey = $('ocrApiKey').value.trim();
    if (ocrKey) payload.ocr_api_key = ocrKey;
    if (statusVal === $('statusLabel').dataset.loaded) {
      delete payload.shop_status;
      delete payload.status_label;
    }
    return payload;
  }

  function saveSettings() {
    apiJson('/api/settings', { method: 'POST', body: JSON.stringify(collectSettings()) })
      .then(function(res) {
        $('ocrApiKey').value = '';
        var msg = res.sync_status === 'deferred'
          ? '已保存（当前接待中，结束时自动同步）'
          : '设置已保存并同步';
        showToast(msg, 'ok');
        loadState();
      })
      .catch(function(e) { showToast(e.message, 'err'); });
  }

  function resetItemForm() {
    $('itemId').value = '';
    $('itemName').value = '';
    $('itemAliases').value = '';
    $('itemCategory').value = '';
    $('itemPrice').value = '';
    $('itemStock').value = '在售';
    $('itemHighlights').value = '';
  }

  function fileToDataUrl(file) {
    return new Promise(function(resolve, reject) {
      var reader = new FileReader();
      reader.onload = function() { resolve(reader.result); };
      reader.onerror = function() { reject(new Error('读取文件失败')); };
      reader.readAsDataURL(file);
    });
  }

  function compressImageToDataUrl(file, maxEdge, quality) {
    maxEdge = maxEdge || 1024;
    quality = quality || 0.82;
    return fileToDataUrl(file).then(function(dataUrl) {
      return new Promise(function(resolve) {
        var img = new Image();
        img.onload = function() {
          try {
            var w = img.naturalWidth || img.width;
            var h = img.naturalHeight || img.height;
            if (!w || !h) { resolve(dataUrl); return; }
            var scale = Math.min(1, maxEdge / Math.max(w, h));
            var tw = Math.max(1, Math.round(w * scale));
            var th = Math.max(1, Math.round(h * scale));
            var canvas = document.createElement('canvas');
            canvas.width = tw;
            canvas.height = th;
            var ctx = canvas.getContext('2d');
            if (!ctx) { resolve(dataUrl); return; }
            ctx.drawImage(img, 0, 0, tw, th);
            resolve(canvas.toDataURL('image/jpeg', quality));
          } catch (e) {
            resolve(dataUrl);
          }
        };
        img.onerror = function() { resolve(dataUrl); };
        img.src = dataUrl;
      });
    });
  }

  function init() {
    bindTabs();
    bindSliders();
    $('btnRefresh').addEventListener('click', loadState);
    if ($('btnRefreshTraces')) {
      $('btnRefreshTraces').addEventListener('click', loadTraces);
    }
    if ($('btnToggleTracePoll')) {
      $('btnToggleTracePoll').addEventListener('click', function() {
        traceAutoPoll = !traceAutoPoll;
        this.textContent = traceAutoPoll ? '自动刷新：开启 (3s)' : '自动刷新：已暂停';
        if (traceAutoPoll) loadTraces();
      });
    }
    tracePollTimer = setInterval(function() {
      var panel = $('tab-traces');
      if (traceAutoPoll && panel && panel.classList.contains('active')) {
        loadTraces();
      }
    }, 3000);
    $('btnSaveShop').addEventListener('click', saveSettings);
    $('btnSaveNotify').addEventListener('click', saveSettings);
    $('btnSaveHardware').addEventListener('click', saveSettings);
    $('btnResetItem').addEventListener('click', resetItemForm);
    $('catalogSearch').addEventListener('input', function() {
      renderCatalog(state.catalog || [], this.value);
    });

    $('btnSaveItem').addEventListener('click', function() {
      var name = $('itemName').value.trim();
      if (!name) { showToast('请填写商品名称', 'err'); return; }
      var body = {
        name: name,
        aliases: $('itemAliases').value.trim(),
        category: $('itemCategory').value.trim() || '通用',
        price: $('itemPrice').value.trim() || '待确认',
        stock_status: $('itemStock').value,
        highlights: $('itemHighlights').value.trim()
      };
      var idVal = $('itemId').value.trim();
      if (idVal) body.id = Number(idVal);
      apiJson('/api/catalog', { method: 'POST', body: JSON.stringify(body) })
        .then(function() { showToast('商品已保存', 'ok'); resetItemForm(); loadState(); })
        .catch(function(e) { showToast(e.message, 'err'); });
    });

    $('btnUploadQr').addEventListener('click', function() {
      var f = $('qrFileInput').files[0];
      if (!f) { showToast('请先选择 PNG 二维码文件', 'err'); return; }
      fileToDataUrl(f).then(function(dataUrl) {
        return apiJson('/api/qrcode', { method: 'POST', body: JSON.stringify({ image_base64: dataUrl }) });
      }).then(function() {
        showToast('二维码上传成功', 'ok');
        loadState();
      }).catch(function(e) { showToast(e.message, 'err'); });
    });

    $('btnTestNotify').addEventListener('click', function() {
      var payload = { channel: $('notifyChannel').value };
      apiJson('/api/notify/test', { method: 'POST', body: JSON.stringify(payload) })
        .then(function(res) {
          if (res.ok) showToast('测试通知发送成功 (' + (res.channel || '') + ')', 'ok');
          else showToast('通知失败: ' + (res.detail || res.error || '未知错误'), 'err');
        })
        .catch(function(e) { showToast(e.message, 'err'); });
    });

    // 拍照说价 · 一键入库
    function formatOcrError(msg) {
      var text = String(msg || '未知错误');
      if (text.indexOf('MODELBEST_API_KEY') !== -1 || text.indexOf('API Key') !== -1) {
        return text + '（请前往「通知与硬件」填写 MAP API Key）';
      }
      if (text.indexOf('model_not_found') !== -1) {
        return text + '（请在下方「视觉 / OCR 模型」中改用 MiniCPM-V-4.7-35B-A3B、MiniCPM-V-4.7-1B 或 MiniCPM-OCR-1.0）';
      }
      return text;
    }

    var quickFileInput = $('quickAddFile');
    if (quickFileInput) {
      quickFileInput.addEventListener('change', function() {
        var f = this.files[0];
        var box = $('quickAddPreview');
        if (!f) {
          box.textContent = '暂无商品图片';
          return;
        }
        fileToDataUrl(f).then(function(url) {
          box.textContent = '';
          var img = document.createElement('img');
          img.src = url;
          img.alt = '商品预览';
          box.appendChild(img);
        }).catch(function() {
          box.textContent = '预览失败';
        });
      });
    }

    var voiceBtn = $('btnVoiceNote');
    if (voiceBtn) {
      voiceBtn.addEventListener('click', function() {
        var SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        if (!SR) {
          $('voiceHint').textContent = '当前浏览器不支持原生语音识别，请点击输入框后使用手机输入法语音输入。';
          showToast('请使用输入法语音输入');
          return;
        }
        var recog = new SR();
        recog.lang = 'zh-CN';
        recog.interimResults = false;
        recog.maxAlternatives = 1;
        voiceBtn.disabled = true;
        voiceBtn.textContent = '正在聆听...';
        $('voiceHint').textContent = '请说出商品名称、价格或库存状态...';
        recog.onresult = function(ev) {
          var text = (ev.results && ev.results[0] && ev.results[0][0]) ? ev.results[0][0].transcript : '';
          if (text) {
            var old = $('quickAddNote').value.trim();
            $('quickAddNote').value = old ? (old + ' ' + text) : text;
            $('voiceHint').textContent = '已识别语音：' + text;
          }
        };
        recog.onerror = function(ev) {
          $('voiceHint').textContent = '语音识别未成功：' + (ev.error || '未知错误');
        };
        recog.onend = function() {
          voiceBtn.disabled = false;
          voiceBtn.textContent = '语音输入';
        };
        try {
          recog.start();
        } catch (err) {
          voiceBtn.disabled = false;
          voiceBtn.textContent = '语音输入';
          $('voiceHint').textContent = '无法启动语音识别：' + err.message;
        }
      });
    }

    var quickAddBtn = $('btnQuickAdd');
    if (quickAddBtn) {
      quickAddBtn.addEventListener('click', function() {
        var f = $('quickAddFile').files[0];
        if (!f) { showToast('请先拍摄或选择商品图片', 'err'); return; }
        var note = $('quickAddNote').value.trim();
        var autoSave = $('quickAddAutoSave').checked;
        quickAddBtn.disabled = true;
        $('quickAddHint').textContent = '正在识别商品外观并结合口语备注...';
        compressImageToDataUrl(f, 1024, 0.82).then(function(dataUrl) {
          return apiJson('/api/catalog/quick_add', {
            method: 'POST',
            body: JSON.stringify({
              image_base64: dataUrl,
              note: note,
              model: $('ocrModel').value,
              auto_save: autoSave
            })
          });
        }).then(function(res) {
          var it = res.item || {};
          if (res.saved) {
            var okMsg = '已入库：' + (it.name || '新商品') + '（' + (it.price || '待确认') + '）';
            $('quickAddHint').textContent = okMsg + '。外观关键词：' + (it.aliases || '');
            showToast(okMsg, 'ok');
            $('quickAddNote').value = '';
            if (quickFileInput) quickFileInput.value = '';
            $('quickAddPreview').textContent = '暂无商品图片';
            loadState();
          } else {
            $('itemId').value = '';
            $('itemName').value = it.name || '';
            $('itemAliases').value = it.aliases || '';
            $('itemCategory').value = it.category || '通用';
            $('itemPrice').value = it.price || '待确认';
            $('itemStock').value = it.stock_status || '在售';
            $('itemHighlights').value = it.highlights || '';
            $('quickAddHint').textContent = '已识别到商品信息，已填入下方表单供确认后保存。';
            showToast('识别完成，请确认后保存');
          }
        }).catch(function(e) {
          var errMsg = formatOcrError(e.message);
          $('quickAddHint').textContent = '识别失败：' + errMsg;
          showToast(errMsg, 'err');
        }).finally(function() {
          quickAddBtn.disabled = false;
        });
      });
    }

    $('btnRunOcr').addEventListener('click', function() {
      var f = $('ocrFileInput').files[0];
      if (!f) { showToast('请先选择价目表图片', 'err'); return; }
      $('ocrHint').textContent = '正在识别图片，请稍候...';
      compressImageToDataUrl(f, 1024, 0.82).then(function(dataUrl) {
        return apiJson('/api/catalog/ocr_import', {
          method: 'POST',
          body: JSON.stringify({ image_base64: dataUrl, model: $('ocrModel').value, save: false })
        });
      }).then(function(res) {
        pendingOcrItems = res.items || [];
        $('ocrHint').textContent = '识别成功，共 ' + pendingOcrItems.length + ' 条商品，核对后可一键入库。';
        $('ocrPreviewTbody').innerHTML = pendingOcrItems.map(function(it) {
          return '<tr><td>' + escapeHtml(it.name) + '</td><td>' + escapeHtml(it.category) +
            '</td><td>' + escapeHtml(it.price) + '</td><td>' + escapeHtml(it.stock_status) +
            '</td><td>' + escapeHtml(it.highlights) + '</td></tr>';
        }).join('');
        $('ocrPreviewWrap').style.display = 'block';
        $('btnSaveOcrBatch').style.display = pendingOcrItems.length ? 'inline-flex' : 'none';
      }).catch(function(e) {
        var errMsg = formatOcrError(e.message);
        $('ocrHint').textContent = '识别失败：' + errMsg;
        showToast(errMsg, 'err');
      });
    });

    $('btnSaveOcrBatch').addEventListener('click', function() {
      if (!pendingOcrItems.length) return;
      apiJson('/api/catalog', { method: 'POST', body: JSON.stringify({ items: pendingOcrItems }) })
        .then(function(res) {
          showToast('已入库 ' + (res.count || pendingOcrItems.length) + ' 条商品', 'ok');
          pendingOcrItems = [];
          $('btnSaveOcrBatch').style.display = 'none';
          $('ocrPreviewWrap').style.display = 'none';
          loadState();
        })
        .catch(function(e) { showToast(e.message, 'err'); });
    });

    var simHistory = [];
    var simCurrentAudioUrl = null;
    var simSpeakSeq = 0;
    var simAckText = '稍等，我看到了，我帮您查一下。';
    var simAckAudioBlob = null;
    var simSilentWav = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';

    function unlockSimAudio() {
      var audioEl = $('simVoiceAudio');
      if (!audioEl || !$('simAutoSpeak') || !$('simAutoSpeak').checked) return;
      try {
        audioEl.src = simSilentWav;
        var p = audioEl.play();
        if (p && p.catch) p.catch(function() {});
      } catch (e) {}
    }

    function fallbackBrowserSpeak(text) {
      if (!window.speechSynthesis || !text) return;
      try {
        window.speechSynthesis.cancel();
        var utter = new SpeechSynthesisUtterance(text);
        utter.lang = 'zh-CN';
        utter.rate = 1.02;
        window.speechSynthesis.speak(utter);
      } catch (e) {}
    }

    function playSimAudioBlob(blob, seq, btnEl) {
      if (seq !== simSpeakSeq) return;
      if (window.speechSynthesis) {
        try { window.speechSynthesis.cancel(); } catch (e) {}
      }
      var audioEl = $('simVoiceAudio');
      if (simCurrentAudioUrl) {
        URL.revokeObjectURL(simCurrentAudioUrl);
      }
      simCurrentAudioUrl = URL.createObjectURL(blob);
      if (audioEl) {
        audioEl.src = simCurrentAudioUrl;
        var p = audioEl.play();
        if (p && p.catch) {
          p.catch(function() {
            if (btnEl) showToast('语音已就绪，点击气泡下「重播语音」播放', 'ok');
          });
        }
      }
      if (btnEl) btnEl.textContent = '重播语音';
    }

    function speakSimText(text, btnEl, opts) {
      var clean = String(text || '').trim();
      if (!clean) return;
      var seq = ++simSpeakSeq;
      var cacheAck = !!(opts && opts.cacheAck);
      if (cacheAck && simAckAudioBlob) {
        playSimAudioBlob(simAckAudioBlob, seq, btnEl);
        return;
      }
      if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = '合成语音中...';
      }
      fetch('/api/sim/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: clean })
      }).then(function(r) {
        if (!r.ok) {
          return r.json().catch(function() { return {}; }).then(function(d) {
            throw new Error(d.error || ('HTTP ' + r.status));
          });
        }
        return r.blob();
      }).then(function(blob) {
        if (cacheAck) simAckAudioBlob = blob;
        playSimAudioBlob(blob, seq, btnEl);
      }).catch(function() {
        if (seq !== simSpeakSeq) return;
        fallbackBrowserSpeak(clean);
        if (btnEl) btnEl.textContent = '本地朗读';
      }).finally(function() {
        if (btnEl) btnEl.disabled = false;
      });
    }

    function appendSimMessage(role, text, imgUrl) {
      var log = $('simChatLog');
      if (!log) return null;
      var empty = log.querySelector('.live-match-empty');
      if (empty) log.textContent = '';
      var div = document.createElement('div');
      div.className = 'sim-msg ' + (role === 'user' ? 'sim-msg-user' : 'sim-msg-ai');
      if (imgUrl) {
        var img = document.createElement('img');
        img.className = 'sim-msg-img';
        img.src = imgUrl;
        img.alt = '实拍商品';
        div.appendChild(img);
      }
      var bodyDiv = document.createElement('div');
      bodyDiv.textContent = text;
      div.appendChild(bodyDiv);
      var playBtn = null;
      if (role === 'assistant') {
        var act = document.createElement('div');
        act.className = 'sim-msg-actions';
        playBtn = document.createElement('button');
        playBtn.type = 'button';
        playBtn.className = 'sim-play-btn';
        playBtn.textContent = '播放语音';
        playBtn.addEventListener('click', function() {
          speakSimText(text, playBtn);
        });
        act.appendChild(playBtn);
        div.appendChild(act);
      }
      log.appendChild(div);
      log.scrollTop = log.scrollHeight;
      return playBtn;
    }

    var simAskFile = $('simAskFile');
    if (simAskFile) {
      simAskFile.addEventListener('change', function() {
        var f = this.files[0];
        var box = $('simAskPreview');
        if (!f) {
          box.textContent = '未附加商品图';
          return;
        }
        fileToDataUrl(f).then(function(url) {
          box.textContent = '';
          var img = document.createElement('img');
          img.src = url;
          img.alt = '测试商品预览';
          box.appendChild(img);
        }).catch(function() {
          box.textContent = '预览失败';
        });
      });
    }

    function sendSimChat(overrideText) {
      var noteEl = $('simAskNote');
      var fileEl = $('simAskFile');
      var simAskBtn = $('btnSimAsk');
      var resultBox = $('simAskResult');
      var msgText = (overrideText !== undefined ? String(overrideText) : noteEl.value).trim();
      var f = fileEl && fileEl.files ? fileEl.files[0] : null;
      if (!msgText && !f) {
        showToast('请先说话、输入问题或拍摄一张商品图片', 'err');
        return;
      }
      unlockSimAudio();
      simAskBtn.disabled = true;
      $('simAskHint').textContent = f ? '正在看图识物、检索 736 款商品库并组织语音回复...' : '正在检索门店商品库并生成 AI 前台回复...';

      var imgPromise = f ? compressImageToDataUrl(f, 1024, 0.82) : Promise.resolve('');
      imgPromise.then(function(dataUrl) {
        appendSimMessage('user', msgText || '（举起商品问价）', dataUrl || '');
        noteEl.value = '';
        if (fileEl) fileEl.value = '';
        if ($('simAskPreview')) $('simAskPreview').textContent = '未附加商品图';
        if (dataUrl && $('simAutoSpeak') && $('simAutoSpeak').checked) {
          speakSimText(simAckText, null, { cacheAck: true });
        }
        return apiJson('/api/sim/chat', {
          method: 'POST',
          body: JSON.stringify({
            message: msgText,
            image_base64: dataUrl || '',
            history: simHistory.slice(-6),
            model: $('ocrModel').value
          })
        });
      }).then(function(res) {
        var replyText = String(res.reply || '').trim();
        var rec = res.recognized || {};
        var items = res.items || [];
        var playBtn = appendSimMessage('assistant', replyText, '');
        simHistory.push({ role: 'user', content: msgText || ('举起商品：' + (rec.name || '实物')) });
        simHistory.push({ role: 'assistant', content: replyText });
        if (simHistory.length > 12) simHistory = simHistory.slice(-12);

        if ($('simAutoSpeak') && $('simAutoSpeak').checked && replyText) {
          speakSimText(replyText, playBtn);
        }

        var metaParts = [];
        if (rec.name) metaParts.push('识别品名：' + rec.name);
        if (rec.highlights) metaParts.push('外观：' + rec.highlights);
        if (res.chat_model) metaParts.push('对话：' + res.chat_model);
        if (res.vision_model) metaParts.push('视觉：' + res.vision_model);
        var metaHtml = metaParts.length ? '<div class="sim-meta">' + escapeHtml(metaParts.join(' ｜ ')) + '</div>' : '';

        var listHtml = '';
        if (items.length) {
          listHtml = '<div class="sim-match-list">' + items.slice(0, 3).map(function(it, idx) {
            var stText = normalizeStockLabel(it.stock_status);
            var stCls = stText === '售罄' ? 'err' : (stText === '紧张' ? 'warn' : 'ok');
            var thumb = it.image_url
              ? '<img src="' + escapeHtml(it.image_url) + '" alt="">'
              : '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>';
            var badge = idx === 0 ? '<span class="tag ok">最佳匹配</span>' : '<span class="tag">候选</span>';
            var hl = it.highlights ? '<div class="hint" style="margin-top:4px;">' + escapeHtml(it.highlights) + '</div>' : '';
            return '<div class="live-match-card">' +
              '<div class="live-match-thumb">' + thumb + '</div>' +
              '<div class="live-match-info">' +
              '<div class="live-match-name">' + escapeHtml(it.name || '') + '</div>' +
              '<div class="live-match-meta">' +
              '<span class="live-match-price">' + escapeHtml(it.price || '待确认') + '</span>' +
              '<span class="tag ' + stCls + '">' + escapeHtml(stText) + '</span>' +
              badge +
              '</div>' + hl + '</div></div>';
          }).join('') + '</div>';
          $('simAskHint').textContent = '命中库内 ' + items.length + ' 款商品，上方「前台实时问价核对」已同步刷新。';
          loadState();
        } else {
          $('simAskHint').textContent = '已完成接待回复（只读查库，未修改库存）。';
        }
        resultBox.innerHTML = metaHtml + listHtml;
        resultBox.style.display = (metaHtml || listHtml) ? 'block' : 'none';
      }).catch(function(e) {
        var errMsg = formatOcrError(e.message);
        $('simAskHint').textContent = '模拟接待失败：' + errMsg;
        showToast(errMsg, 'err');
      }).finally(function() {
        simAskBtn.disabled = false;
      });
    }

    var simAskBtn = $('btnSimAsk');
    if (simAskBtn) {
      simAskBtn.addEventListener('click', function() { sendSimChat(); });
    }
    var simNoteInput = $('simAskNote');
    if (simNoteInput) {
      simNoteInput.addEventListener('keydown', function(ev) {
        if (ev.key === 'Enter') {
          ev.preventDefault();
          sendSimChat();
        }
      });
    }
    var simClearBtn = $('btnSimClear');
    if (simClearBtn) {
      simClearBtn.addEventListener('click', function() {
        simHistory = [];
        $('simChatLog').innerHTML = '<div class="live-match-empty" style="padding:10px;">对话已清空，可以继续语音、文字或拍照问价。</div>';
        $('simAskResult').style.display = 'none';
      });
    }
    var simChips = $('simChips');
    if (simChips) {
      simChips.addEventListener('click', function(ev) {
        var btn = ev.target.closest('.sim-chip');
        if (!btn) return;
        sendSimChat(btn.getAttribute('data-q') || '');
      });
    }
    var simVoiceBtn = $('btnSimVoice');
    if (simVoiceBtn) {
      var SimSR = window.SpeechRecognition || window.webkitSpeechRecognition;
      var simRec = null;
      var simListening = false;
      simVoiceBtn.addEventListener('click', function() {
        if (!SimSR || !window.isSecureContext) {
          $('simAskHint').textContent = '当前为 HTTP 局域网，浏览器限制网页直录：请直接点上方输入框，用手机键盘自带麦克风说话，或用 --https 启动本机服务解锁网页直录。';
          showToast('请点击输入框直接用手机键盘语音输入');
          if ($('simAskNote')) $('simAskNote').focus();
          return;
        }
        if (simListening && simRec) {
          simRec.stop();
          return;
        }
        unlockSimAudio();
        simRec = new SimSR();
        simRec.lang = 'zh-CN';
        simRec.interimResults = false;
        simRec.maxAlternatives = 1;
        simRec.onstart = function() {
          simListening = true;
          simVoiceBtn.textContent = '聆听中，点此停止';
          $('simAskHint').textContent = '请说出你的问题，说完会自动发送给 AI 接待员...';
        };
        simRec.onresult = function(ev) {
          var txt = (ev.results && ev.results[0] && ev.results[0][0]) ? ev.results[0][0].transcript : '';
          if (txt && txt.trim()) {
            $('simAskNote').value = txt.trim();
            sendSimChat(txt.trim());
          }
        };
        simRec.onerror = function() {
          $('simAskHint').textContent = '网页语音识别受限，可直接点击输入框使用手机键盘语音输入。';
          showToast('网页录音受限，可直接用键盘语音输入');
        };
        simRec.onend = function() {
          simListening = false;
          simVoiceBtn.textContent = '语音提问';
        };
        simRec.start();
      });
    }

    if ($('privacyMaskToggle')) {
      $('privacyMaskToggle').addEventListener('change', function() {
        if (lastDashboardData) renderDashboard(lastDashboardData);
      });
    }

    var aqaraScenesCache = [];
    function fillSceneSelects(scenes) {
      aqaraScenesCache = scenes || [];
      var pairs = [
        ['aqaraOpenSceneSelect', 'aqaraOpenScene', '-- 选择开店场景 --'],
        ['aqaraCloseSceneSelect', 'aqaraCloseScene', '-- 选择闭店场景 --']
      ];
      for (var p = 0; p < pairs.length; p++) {
        var sel = $(pairs[p][0]);
        var inp = $(pairs[p][1]);
        if (!sel) continue;
        var cur = inp ? inp.value.trim() : '';
        var opts = '<option value="">' + pairs[p][2] + '</option>';
        for (var i = 0; i < aqaraScenesCache.length; i++) {
          var s = aqaraScenesCache[i];
          var selected = cur && cur === s.id ? ' selected' : '';
          opts += '<option value="' + escapeHtml(s.id) + '" data-name="' + escapeHtml(s.name) + '"' + selected + '>' +
            escapeHtml(s.name) + ' (' + escapeHtml(s.id) + ')</option>';
        }
        sel.innerHTML = opts;
      }
    }
    if ($('aqaraOpenSceneSelect')) {
      $('aqaraOpenSceneSelect').addEventListener('change', function() {
        if (this.value && $('aqaraOpenScene')) $('aqaraOpenScene').value = this.value;
      });
    }
    if ($('aqaraCloseSceneSelect')) {
      $('aqaraCloseSceneSelect').addEventListener('change', function() {
        if (this.value && $('aqaraCloseScene')) $('aqaraCloseScene').value = this.value;
      });
    }

    function sceneNameById(id) {
      for (var i = 0; i < aqaraScenesCache.length; i++) {
        if (aqaraScenesCache[i].id === id) return aqaraScenesCache[i].name || '';
      }
      return '';
    }

    var aqaraDemoScenesSelected = [];
    var aqaraDemoLightsSelected = [];
    var aqaraLightsCache = [];

    function renderDemoScenesChecklist(allScenes, selectedList) {
      var box = $('aqaraDemoScenesBox');
      if (!box) return;
      var selMap = {};
      (selectedList || []).forEach(function(it) { if (it && it.id) selMap[it.id] = true; });
      var list = (allScenes && allScenes.length) ? allScenes : (selectedList || []);
      if (!list.length) {
        box.innerHTML = '请先点击「拉取场景列表」，勾选需要语音演示的场景。';
        return;
      }
      var html = '';
      for (var i = 0; i < list.length; i++) {
        var s = list[i];
        var checked = selMap[s.id] ? ' checked' : '';
        html += '<label style="display:flex;align-items:center;gap:6px;margin:4px 0;cursor:pointer;color:var(--text);">'
          + '<input type="checkbox" class="demo-scene-cb" value="' + escapeHtml(s.id) + '" data-name="' + escapeHtml(s.name || s.id) + '"' + checked + '>'
          + '<span>' + escapeHtml(s.name || s.id) + '</span></label>';
      }
      box.innerHTML = html;
    }

    function renderDemoLightsChecklist(allLights, selectedList) {
      var box = $('aqaraDemoLightsBox');
      if (!box) return;
      var selMap = {};
      (selectedList || []).forEach(function(it) { if (it && it.id) selMap[it.id] = true; });
      var list = (allLights && allLights.length) ? allLights : (selectedList || []);
      if (!list.length) {
        box.innerHTML = '请先点击「拉取照明设备」，勾选需要授权语音控制的灯具。';
        return;
      }
      var groups = {};
      var roomOrder = [];
      for (var i = 0; i < list.length; i++) {
        var lt = list[i];
        var room = lt.room || '未分房间';
        if (!groups[room]) {
          groups[room] = [];
          roomOrder.push(room);
        }
        groups[room].push(lt);
      }
      var html = '';
      for (var r = 0; r < roomOrder.length; r++) {
        var rName = roomOrder[r];
        var items = groups[rName];
        html += '<div style="margin-bottom:8px;padding-bottom:6px;border-bottom:1px dashed var(--line);">'
          + '<div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px;">'
          + '<strong style="color:var(--text);">' + escapeHtml(rName) + ' (' + items.length + ')</strong>'
          + '<button type="button" class="btn btn-room-select-all" data-room="' + escapeHtml(rName) + '" style="padding:2px 8px;font-size:12px;">全选本房间</button>'
          + '</div>';
        for (var j = 0; j < items.length; j++) {
          var dev = items[j];
          var checked = selMap[dev.id] ? ' checked' : '';
          html += '<label style="display:flex;align-items:center;gap:6px;margin:3px 0 3px 6px;cursor:pointer;color:var(--text);">'
            + '<input type="checkbox" class="demo-light-cb" value="' + escapeHtml(dev.id) + '" data-name="' + escapeHtml(dev.name || dev.id) + '" data-room="' + escapeHtml(dev.room || '') + '" data-type="' + escapeHtml(dev.device_type || 'Light') + '"' + checked + '>'
            + '<span>' + escapeHtml(dev.name || dev.id) + '</span></label>';
        }
        html += '</div>';
      }
      box.innerHTML = html;
      var btns = box.querySelectorAll('.btn-room-select-all');
      for (var b = 0; b < btns.length; b++) {
        btns[b].addEventListener('click', function() {
          var targetRoom = this.getAttribute('data-room');
          var cbs = box.querySelectorAll('.demo-light-cb');
          var allChecked = true;
          var roomCbs = [];
          for (var k = 0; k < cbs.length; k++) {
            var rVal = cbs[k].getAttribute('data-room') || '未分房间';
            if (rVal === targetRoom) {
              roomCbs.push(cbs[k]);
              if (!cbs[k].checked) allChecked = false;
            }
          }
          for (var k2 = 0; k2 < roomCbs.length; k2++) {
            roomCbs[k2].checked = !allChecked;
          }
        });
      }
    }

    function collectSelectedDemoScenes() {
      var box = $('aqaraDemoScenesBox');
      if (!box) return aqaraDemoScenesSelected;
      var cbs = box.querySelectorAll('.demo-scene-cb');
      if (!cbs.length) return aqaraDemoScenesSelected;
      var out = [];
      for (var i = 0; i < cbs.length; i++) {
        if (cbs[i].checked) {
          out.push({ id: cbs[i].value, name: cbs[i].getAttribute('data-name') || cbs[i].value });
        }
      }
      return out;
    }

    function collectSelectedDemoLights() {
      var box = $('aqaraDemoLightsBox');
      if (!box) return aqaraDemoLightsSelected;
      var cbs = box.querySelectorAll('.demo-light-cb');
      if (!cbs.length) return aqaraDemoLightsSelected;
      var out = [];
      for (var i = 0; i < cbs.length; i++) {
        if (cbs[i].checked) {
          out.push({
            id: cbs[i].value,
            name: cbs[i].getAttribute('data-name') || cbs[i].value,
            room: cbs[i].getAttribute('data-room') || '',
            device_type: cbs[i].getAttribute('data-type') || 'Light'
          });
        }
      }
      return out;
    }

    function fetchAqaraScenesList() {
      return apiJson('/api/aqara/scenes', { method: 'POST', body: '{}' })
        .then(function(res) {
          var scenes = res.scenes || [];
          var box = $('aqaraSceneListBox');
          fillSceneSelects(scenes);
          renderDemoScenesChecklist(scenes, collectSelectedDemoScenes());
          if (!scenes.length) {
            box.textContent = '未拉取到场景，请确认门店家庭与 Token 权限。';
            return;
          }
          box.textContent = '已拉取 ' + scenes.length + ' 个场景，可在上方选择开闭店场景，并在下方勾选语音演示场景后保存。';
          showToast('已拉取 ' + scenes.length + ' 个场景', 'ok');
        })
        .catch(function(e) { showToast(e.message, 'err'); });
    }

    function fetchAqaraLightsList() {
      return apiJson('/api/aqara/lights', { method: 'POST', body: '{}' })
        .then(function(res) {
          var lights = res.lights || [];
          aqaraLightsCache = lights;
          renderDemoLightsChecklist(lights, collectSelectedDemoLights());
          showToast(lights.length ? ('已拉取 ' + lights.length + ' 盏照明设备，请按房间勾选后点击保存') : '未拉取到照明设备', lights.length ? 'ok' : 'err');
        })
        .catch(function(e) { showToast(e.message, 'err'); });
    }

    function fetchAqaraHomesList(silent) {
      return apiJson('/api/aqara/homes', { method: 'POST', body: '{}' })
        .then(function(res) {
          var homes = res.homes || [];
          var sel = $('aqaraHomeSelect');
          if (sel) {
            var opts = '<option value="">-- 请选择门店家庭 (' + homes.length + ') --</option>';
            for (var i = 0; i < homes.length; i++) {
              opts += '<option value="' + escapeHtml(homes[i].name) + '">' + escapeHtml(homes[i].name) + '</option>';
            }
            sel.innerHTML = opts;
          }
          if (!silent) {
            showToast(homes.length ? ('已拉取 ' + homes.length + ' 个家庭，请选择后点击「切换门店家庭」') : '未拉取到家庭列表', homes.length ? 'ok' : 'err');
          }
        })
        .catch(function(e) { if (!silent) showToast(e.message, 'err'); });
    }

    function loadAqaraStatus() {
      if (!$('aqaraStatusHint')) return;
      apiJson('/api/aqara/status').then(function(res) {
        var st = res.aqara || {};
        if ($('aqaraEnabled')) $('aqaraEnabled').checked = !!st.enabled;
        if ($('aqaraAllowVoice')) $('aqaraAllowVoice').checked = !!st.allow_voice_control;
        if ($('aqaraOpenScene') && st.open_scene_id) $('aqaraOpenScene').value = st.open_scene_id;
        if ($('aqaraCloseScene') && st.close_scene_id) $('aqaraCloseScene').value = st.close_scene_id;
        if ($('aqaraDemoLightingEnabled')) $('aqaraDemoLightingEnabled').checked = !!st.demo_lighting_enabled;
        aqaraDemoScenesSelected = Array.isArray(st.demo_scenes) ? st.demo_scenes : [];
        aqaraDemoLightsSelected = Array.isArray(st.demo_lights) ? st.demo_lights : [];
        renderDemoScenesChecklist(aqaraScenesCache, aqaraDemoScenesSelected);
        renderDemoLightsChecklist(aqaraLightsCache, aqaraDemoLightsSelected);
        var parts = [];
        parts.push(st.enabled ? '已启用' : '未启用');
        parts.push(st.allow_voice_control ? '已授权语音直控' : '语音直控已锁定');
        parts.push(st.has_voice_passphrase ? '已设专属口令' : '未设专属口令');
        parts.push(st.demo_lighting_enabled
          ? ('灯光演示已开(' + aqaraDemoScenesSelected.length + '场景/' + aqaraDemoLightsSelected.length + '灯)')
          : '灯光演示未开');
        parts.push(st.has_mcp_url ? ('端点 ' + (st.mcp_url_masked || '已配置')) : '未填地址');
        parts.push(st.has_token ? 'Token 已保存' : '未配置 Token');
        $('aqaraStatusHint').textContent = '状态：' + parts.join(' · ');
        if (st.has_mcp_url && st.has_token) {
          fetchAqaraHomesList(true);
        }
      }).catch(function() {});
    }

    if ($('btnSaveAqara')) {
      $('btnSaveAqara').addEventListener('click', function() {
        var openId = $('aqaraOpenScene').value.trim();
        var closeId = $('aqaraCloseScene').value.trim();
        var payload = {
          enabled: !!($('aqaraEnabled') && $('aqaraEnabled').checked),
          allow_voice_control: !!($('aqaraAllowVoice') && $('aqaraAllowVoice').checked),
          voice_passphrase: $('aqaraVoicePassphrase') ? $('aqaraVoicePassphrase').value.trim() : '',
          clear_passphrase: !!($('aqaraClearPassphrase') && $('aqaraClearPassphrase').checked),
          mcp_url: $('aqaraMcpUrl').value.trim(),
          token: $('aqaraMcpToken').value.trim(),
          open_scene_id: openId,
          open_scene_name: sceneNameById(openId),
          close_scene_id: closeId,
          close_scene_name: sceneNameById(closeId),
          demo_lighting_enabled: !!($('aqaraDemoLightingEnabled') && $('aqaraDemoLightingEnabled').checked),
          demo_scenes: collectSelectedDemoScenes(),
          demo_lights: collectSelectedDemoLights()
        };
        if (!payload.mcp_url) delete payload.mcp_url;
        if (!payload.open_scene_name) delete payload.open_scene_name;
        if (!payload.close_scene_name) delete payload.close_scene_name;
        apiJson('/api/aqara/config', { method: 'POST', body: JSON.stringify(payload) })
          .then(function() {
            $('aqaraMcpToken').value = '';
            if ($('aqaraVoicePassphrase')) $('aqaraVoicePassphrase').value = '';
            if ($('aqaraClearPassphrase')) $('aqaraClearPassphrase').checked = false;
            showToast('Aqara 场景配置已保存', 'ok');
            loadAqaraStatus();
          })
          .catch(function(e) { showToast(e.message, 'err'); });
      });
    }
    if ($('btnFetchAqaraHomes')) {
      $('btnFetchAqaraHomes').addEventListener('click', function() { fetchAqaraHomesList(false); });
    }
    if ($('btnSwitchAqaraHome')) {
      $('btnSwitchAqaraHome').addEventListener('click', function() {
        var home = $('aqaraHomeSelect') ? $('aqaraHomeSelect').value.trim() : '';
        if (!home) { showToast('请先从下拉框选择门店家庭', 'err'); return; }
        apiJson('/api/aqara/switch_home', { method: 'POST', body: JSON.stringify({ home: home }) })
          .then(function() {
            showToast('已切换门店家庭，正在自动拉取场景列表...', 'ok');
            return fetchAqaraScenesList();
          })
          .catch(function(e) { showToast(e.message, 'err'); });
      });
    }
    if ($('btnFetchAqaraScenes')) {
      $('btnFetchAqaraScenes').addEventListener('click', fetchAqaraScenesList);
    }
    if ($('btnFetchAqaraLights')) {
      $('btnFetchAqaraLights').addEventListener('click', fetchAqaraLightsList);
    }
    function previewShop(action) {
      var open = $('btnTestAqaraOpen'), close = $('btnTestAqaraClose');
      open.disabled = close.disabled = true;
      function request(id) {
        return apiJson('/api/aqara/test', { method: 'POST',
          body: JSON.stringify({action: action, confirmed_scene_id: id}) });
      }
      request('').then(function(preview) {
        if (preview.scene_status !== 'preview') { showToast(preview.say, 'err'); return; }
        if (!window.confirm(preview.say)) return;
        return request(preview.scene_id).then(function(res) {
          if (res.scene_status === 'preview') {
            showToast('场景配置发生变化，请重新预览。', 'err');
            return;
          }
          showToast(res.say, res.ok ? 'ok' : 'err');
          loadState();
          loadDailyReview();
        });
      }).catch(function(e) { showToast(e.message, 'err'); })
        .finally(function() { open.disabled = close.disabled = false; });
    }
    $('btnTestAqaraOpen').addEventListener('click', function() { previewShop('open_shop'); });
    $('btnTestAqaraClose').addEventListener('click', function() { previewShop('close_shop'); });
    loadAqaraStatus();

    var lastReviewText = '', reviewVersion = 0;
    var currentReviewPeriod = 'day';
    function loadDailyReview(period) {
      if (period) currentReviewPeriod = period;
      var version = ++reviewVersion;
      lastReviewText = '';
      $('btnCopyReview').disabled = true;
      if (!$('dailyReviewBox')) return;
      $('dailyReviewBox').textContent = '正在读取经营复盘…';
      var btns = document.querySelectorAll('[data-review-period]');
      for (var i = 0; i < btns.length; i++) {
        var p = btns[i].getAttribute('data-review-period');
        btns[i].className = p === currentReviewPeriod ? 'btn btn-primary' : 'btn';
      }
      apiJson('/api/daily_review?period=' + encodeURIComponent(currentReviewPeriod)).then(function(res) {
        if (version !== reviewVersion) return;
        var rev = res.review || {};
        lastReviewText = rev.report_text || '';
        $('btnCopyReview').disabled = !lastReviewText;
        $('dailyReviewBox').textContent = lastReviewText || '当前周期暂无接待或留资数据。';
      }).catch(function() {
        if (version !== reviewVersion) return;
        $('dailyReviewBox').textContent = '经营复盘加载失败，请点击刷新重试。';
      });
    }
    var reviewPeriodBtns = document.querySelectorAll('[data-review-period]');
    for (var rp = 0; rp < reviewPeriodBtns.length; rp++) {
      reviewPeriodBtns[rp].addEventListener('click', function() {
        loadDailyReview(this.getAttribute('data-review-period'));
      });
    }
    if ($('btnRefreshReview')) {
      $('btnRefreshReview').addEventListener('click', function() { loadDailyReview(); });
    }
    if ($('btnCopyReview')) {
      $('btnCopyReview').addEventListener('click', function() {
        if (!lastReviewText) { showToast('暂无可复制的日报', 'err'); return; }
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(lastReviewText)
            .then(function() { showToast('已复制脱敏日报', 'ok'); })
            .catch(function() { showToast('复制失败，请手动选中复制', 'err'); });
        } else {
          showToast('当前浏览器不支持一键复制，请手动选中复制');
        }
      });
    }
    loadDailyReview();

    loadState();
  }

  document.addEventListener('DOMContentLoaded', init);
})();
</script>
</body>
</html>
"""


def _extract_png_bytes(body: bytes, content_type: str) -> bytes:
    """从原始 image/png 或 JSON {image_base64} 中提取并校验 PNG 二进制。"""
    ctype = (content_type or "").lower()
    if "application/json" in ctype or body.lstrip().startswith(b"{"):
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("JSON 请求体解析失败") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON 请求体必须为对象")
        raw_b64 = str(payload.get("image_base64") or payload.get("data") or "").strip()
        if raw_b64.startswith("data:"):
            m = re.match(r"^data:image/png;base64,(.+)$", raw_b64, flags=re.DOTALL | re.IGNORECASE)
            if not m:
                raise ValueError("仅支持 PNG 格式的 base64 图片（data:image/png;base64,...）")
            raw_b64 = m.group(1).strip()
        compact = re.sub(r"\s+", "", raw_b64)
        if not compact:
            raise ValueError("二维码图片数据为空")
        try:
            png_bytes = base64.b64decode(compact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("二维码 Base64 编码无效") from exc
    else:
        png_bytes = body

    if not png_bytes:
        raise ValueError("二维码文件为空")
    if len(png_bytes) > MAX_QR_BYTES:
        raise ValueError(f"二维码文件过大，最大支持 {MAX_QR_BYTES // (1024 * 1024)} MB")
    if not png_bytes.startswith(PNG_MAGIC):
        raise ValueError("文件头校验失败：仅接受有效的 PNG 图片文件")
    return png_bytes


def _detect_image_mime_and_ext(data: bytes) -> Optional[Tuple[str, str]]:
    """根据图片魔数识别 MIME 类型与扩展名，仅允许 PNG/JPEG/WEBP/GIF。"""
    if data.startswith(PNG_MAGIC):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", "gif"
    return None


def _extract_catalog_image_bytes(image_base64: str) -> Tuple[bytes, str]:
    """校验并解码商品入库照片（支持 PNG/JPEG/WEBP/GIF，上限 8 MB）。"""
    _, compact_b64 = ocr_importer.validate_image_base64(
        image_base64,
        max_bytes=MAX_CATALOG_IMAGE_BYTES,
    )
    img_bytes = base64.b64decode(compact_b64, validate=True)
    detected = _detect_image_mime_and_ext(img_bytes)
    if detected is None:
        raise ValueError("商品图片格式不受支持：仅接受有效的 PNG/JPEG/WEBP/GIF 文件")
    return img_bytes, detected[1]


def _is_path_within_dir(target: Path, base_dir: Path) -> bool:
    """校验目标路径解析后严格位于指定目录内（防止路径穿越）。"""
    try:
        resolved_target = target.resolve()
        resolved_base = base_dir.resolve()
        resolved_target.relative_to(resolved_base)
        return True
    except (OSError, ValueError):
        return False


def _validate_server_base_url(url: Optional[str]) -> Optional[str]:
    """校验服务端配置的 OCR base_url，仅允许 http/https 协议。"""
    cleaned = str(url or "").strip()
    if not cleaned:
        return None
    if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
        raise ValueError("OCR 服务地址 ocr_base_url 必须以 http:// 或 https:// 开头")
    return cleaned


_GENERIC_VISUAL_TERMS = frozenset({
    "黑色", "白色", "灰色", "银色", "金色", "红色", "蓝色", "绿色", "黄色", "粉色", "棕色",
    "透明", "深色", "浅色", "纯色", "金属", "金属材质", "塑料", "塑料材质", "玻璃", "木质",
    "布艺", "圆形", "方形", "长方形", "椭圆形", "简约", "简约设计", "现代", "经典", "小巧",
    "便携", "新款", "通用", "日用", "日用百货", "其他", "未知", "待确认",
})


def _split_visual_terms(text: Any) -> List[str]:
    """将逗号/顿号/空格分隔的外观词切分为去重后的有效词列表（过滤过短单字）。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    seen = set()
    terms: List[str] = []
    for part in re.split(r"[,，、;；/|\\\s]+", raw):
        tok = part.strip()
        low = tok.lower()
        if len(tok) >= 2 and low not in seen:
            seen.add(low)
            terms.append(tok)
    return terms


def _extract_visual_subtokens(terms: List[str], *, exclude_generic: bool = True) -> List[str]:
    """从视觉短语中提取去重的 2 字中文词块及英文数字型号（如 L型/FP2），用于近义兜底匹配。"""
    seen = set()
    tokens: List[str] = []
    for raw in terms:
        for seg in re.findall(r"[A-Za-z0-9]+[\u4e00-\u9fff]?|[\u4e00-\u9fff]+", str(raw or "")):
            if re.fullmatch(r"[\u4e00-\u9fff]+", seg):
                if len(seg) < 2:
                    continue
                parts = [seg[i : i + 2] for i in range(len(seg) - 1)]
            else:
                if len(seg) < 2:
                    continue
                parts = [seg]
            for part in parts:
                low = part.lower()
                if exclude_generic and part in _GENERIC_VISUAL_TERMS:
                    continue
                if low not in seen:
                    seen.add(low)
                    tokens.append(part)
    return tokens


def _count_non_overlapping_hits(tokens: List[str], haystack: str) -> int:
    """统计命中词块数（对连续中文 2-gram 去重相邻重叠，避免同一短词重复计分）。"""
    hits = 0
    prev_end = -1
    for tok in tokens:
        pos = haystack.find(tok.lower())
        if pos < 0:
            continue
        if pos < prev_end:
            continue
        hits += 1
        prev_end = pos + len(tok)
    return hits


def _visual_identity(recognized: Dict[str, Any]) -> str:
    name = str(recognized.get("name") or "").strip()
    # 识别结果和别名若给出不同型号，保留冲突，交由复核层拒绝。
    extra = quotes.models(recognized.get("aliases")) - quotes.models(name)
    return " ".join([name, *sorted(extra)]).strip()


def _match_catalog_from_vision(
    storage: Any,
    recognized: Dict[str, Any],
    limit: int = 5,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """根据视觉模型提取的名称、别名与外观词检索商品库，避免纯泛色词误命中。"""
    rec_name = str(recognized.get("name") or "").strip()
    alias_terms = _split_visual_terms(recognized.get("aliases"))
    highlight_terms = _split_visual_terms(recognized.get("highlights"))
    # 明确的型号在所有近义词和外观相似检索之前处理，防止后续加分复活不兼容候选。
    identity = _visual_identity(recognized)
    if quotes.models(identity):
        return storage.search_catalog(identity, limit=limit), [identity]
    specific_highlights = [t for t in highlight_terms if t not in _GENERIC_VISUAL_TERMS]

    strong_terms: List[str] = []
    seen_strong = set()
    for t in ([rec_name] if len(rec_name) >= 2 else []) + alias_terms:
        low = t.lower()
        if low not in seen_strong:
            seen_strong.add(low)
            strong_terms.append(t)

    scored: Dict[int, Tuple[int, Dict[str, Any]]] = {}

    def _add_hits(hits: List[Dict[str, Any]], weight: int) -> None:
        for rank, item in enumerate(hits):
            item_id = int(item.get("id") or 0)
            bonus = weight + max(0, 3 - rank)
            prev = scored.get(item_id)
            if prev is None:
                scored[item_id] = (bonus, item)
            else:
                scored[item_id] = (prev[0] + bonus, prev[1])

    # 第一轮：按识别名称与别名逐个强匹配
    for idx, term in enumerate(strong_terms[:6]):
        hits = storage.search_catalog(term, limit=limit)
        if hits:
            _add_hits(hits, weight=10 if idx == 0 and term == rec_name else 6)

    # 第二轮：无命中时尝试具体外观短语（排除纯颜色/材质泛词，避免误匹配无关商品）
    if not scored and specific_highlights:
        for term in specific_highlights[:6]:
            hits = storage.search_catalog(term, limit=limit)
            if hits:
                _add_hits(hits, weight=4)

    # 第三轮：仍有多个具体词但单短语未命中时，组合 AND/OR 检索并要求至少 2 个具体词重合
    feature_pool = strong_terms + specific_highlights
    if not scored and len(feature_pool) >= 2:
        combo = " ".join(feature_pool[:8])
        candidates = storage.search_catalog(combo, limit=limit)
        for item in candidates:
            haystack = " ".join(
                str(item.get(k) or "") for k in ("name", "aliases", "category", "highlights")
            ).lower()
            overlap = sum(1 for tok in feature_pool[:8] if tok.lower() in haystack)
            if overlap >= 2:
                _add_hits([item], weight=overlap * 3)

    # 第四轮：视觉模型常见近义改写（如“手机无线充电器支架”对应库内“磁吸手机支架”），
    # 拆出非泛词 2 字子词与外观词块做综合重合评分，并设双门槛防止泛词误命中。
    if not scored and strong_terms and hasattr(storage, "list_catalog_items"):
        name_subtokens = _extract_visual_subtokens(strong_terms, exclude_generic=True)
        hl_subtokens = _extract_visual_subtokens(specific_highlights, exclude_generic=False)
        if name_subtokens:
            for item in storage.list_catalog_items(enabled_only=True):
                name_alias = " ".join(
                    str(item.get(k) or "") for k in ("name", "aliases")
                ).lower()
                full_haystack = " ".join(
                    str(item.get(k) or "") for k in ("name", "aliases", "category", "highlights")
                ).lower()
                name_hits = _count_non_overlapping_hits(name_subtokens, name_alias)
                if name_hits == 0:
                    continue
                hl_hits = sum(1 for tok in hl_subtokens if tok.lower() in full_haystack)
                if name_hits >= 2 or (name_hits >= 1 and hl_hits >= 2):
                    item_id = int(item.get("id") or 0)
                    scored[item_id] = (name_hits * 6 + hl_hits * 2, item)

    # 对候选池叠加外观词重合分，保证最匹配的外观排第 1
    if scored and highlight_terms:
        for item_id, (base_score, item) in list(scored.items()):
            haystack = " ".join(
                str(item.get(k) or "") for k in ("name", "aliases", "category", "highlights")
            ).lower()
            extra = sum(1 for tok in highlight_terms[:8] if tok.lower() in haystack)
            scored[item_id] = (base_score + extra, item)

    ranked = sorted(scored.values(), key=lambda pair: (-pair[0], int(pair[1].get("id") or 0)))
    return [pair[1] for pair in ranked[:limit]], feature_pool[:8]


def _build_simulated_reply(recognized: Dict[str, Any], items: List[Dict[str, Any]]) -> str:
    """按门店数据库真实记录合成模拟接待员口播，严禁使用视觉模型猜测价格。"""
    rec_name = str(recognized.get("name") or "").strip()
    if not items:
        prefix = f"画面看起来像「{rec_name}」，但" if rec_name else ""
        return f"{prefix}门店商品库中暂未查到对应记录，为避免报错价，您可以扫码联系老板为您核实。"

    if ocr_importer.is_ambiguous_visual_match("", rec_name, items):
        label = rec_name or "这类商品"
        return f"我们库里有几种不同类型的相似{label}，您方便看一下具体型号告诉我，我帮您查吗？"

    top = items[0]
    name = str(top.get("name") or "该商品").strip()
    price = str(top.get("price") or "").strip()
    raw_status = str(top.get("stock_status") or "在售").strip()
    status_map = {
        "in_stock": "在售",
        "sold_out": "售罄",
        "out_of_stock": "售罄",
        "low_stock": "紧张",
        "limited": "紧张",
        "unknown": "待确认",
    }
    status = status_map.get(raw_status.lower(), raw_status or "在售")
    if not price or price == "待确认":
        return f"这款匹配到门店商品「{name}」，但标价目前为待确认，我不便猜测价格，请扫码联系老板为您核实。"
    if status == "售罄":
        return f"这款是「{name}」，店内标价 {price}，目前暂时售罄，您可以扫码联系老板预留或补货。"
    if status == "紧张":
        return f"这款是「{name}」，店内标价 {price}，目前库存紧张，建议您尽快确认。"
    return f"这款是「{name}」，店内标价 {price}，目前在售。"


_SPEECH_STOP_PATTERNS = re.compile(
    r"(请问|我想问|问一下|给我看一下|帮我查一下|帮我查|帮我看|看一下|介绍一下|推荐一下|推荐|"
    r"有没有|有哪几种|有几种|哪几种|有几款|哪几款|有哪些型号|有哪些|几种|几款|选哪款|哪一款|哪款|哪种|哪个|"
    r"什么型号|什么价格|什么价|多少钱|怎么卖|卖多少|售价|价格|都有啥|有啥|"
    r"还有货吗|有货吗|还有吗|在售吗|可以选|可以吗|如果我装|如果装|我要装|想买|想要|"
    r"的话|这个|这款|那个|这款产品|你们店|你们|店里|门店|一下|款式|吗|呢|呀|啊|吧)"
)

_SHOP_INFO_ONLY_WORDS = ("营业", "开门", "关门", "下班", "几点", "地址", "在哪", "wifi", "wi-fi", "无线网", "密码")

_ACCESSORY_QUERY_WORDS = ("配件", "轨道", "导轨", "传动箱", "遥控器", "适配器", "支架")
_ACCESSORY_NAME_SUFFIXES = ("轨道", "导轨", "传动箱", "遥控器", "适配器")


def _is_accessory_catalog_item(item: Dict[str, Any]) -> bool:
    """判断商品是否为轨道/传动箱/配件类辅件，避免顾客问主体设备时混入干扰项。"""
    cat = str(item.get("category") or "").strip()
    name = str(item.get("name") or "").strip()
    if cat == "配件" or "配件" in name:
        return True
    return any(name.endswith(suf) for suf in _ACCESSORY_NAME_SUFFIXES)


_VAGUE_LOOKUP_TERMS = frozenset({
    "传感器", "迷你传感器", "智能传感器", "控制器", "面板", "设备", "盒子", "包装盒", "产品", "商品", "配件", "开关",
})


def _is_too_vague_lookup(query: str) -> bool:
    """判断 O5 传入的查库词是否只有品牌/修饰词+裸泛词（如 'Aqara 迷你传感器'），缺少具体品名或型号。"""
    cleaned = re.sub(r"[？?！!。，,、；;：:\"'（）()\[\]]+", " ", str(query or "")).strip()
    if not cleaned:
        return False
    # 包含明确型号词（如 H1/T1/V1/FP2/M200）不算泛词
    if quotes.models(cleaned):
        return False
    ignore = {"aqara", "绿米", "智能", "迷你", "mini", "白色", "黑色", "灰色", "银色", "新款", "经典", "小巧"}
    parts = [p.strip().lower() for p in cleaned.split() if p.strip() and p.strip().lower() not in ignore]
    return bool(parts) and all(p in _VAGUE_LOOKUP_TERMS for p in parts)


_is_unpriced_item = quotes.is_unpriced


def _search_catalog_from_speech(storage: Any, message: str, limit: int = 12) -> List[Dict[str, Any]]:
    """从顾客自然口语中清洗问句套话并检索商品库，优先精确型号与品类词。"""
    text = str(message or "").strip()
    if not text:
        return []
    if quotes.models(text):
        return storage.search_catalog(text, limit=limit)
    low_msg = text.lower()
    cleaned = _SPEECH_STOP_PATTERNS.sub(" ", text)
    cleaned = re.sub(r"[？?！!。，,、；;：:\"'（）()\[\]]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return []

    # 纯问营业时间/地址/Wi-Fi 且未包含常见型号字母数字时，避免误捞商品
    if any(w in low_msg for w in _SHOP_INFO_ONLY_WORDS) and not re.search(r"[a-zA-Z]\d|\d[a-zA-Z]", cleaned):
        non_info = re.sub(r"(营业时间|营业|开门|关门|下班|几点|地址|在哪|wi-?fi|无线网|密码|和|与|及)", "", cleaned, flags=re.IGNORECASE).strip()
        if len(non_info) < 2:
            return []

    tokens: List[str] = []
    seen = set()
    for seg in cleaned.split():
        # 分离“妙控旋钮V1”为“妙控旋钮”与“V1”，提升中英文型号混合检索命中率
        sub_parts = re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", seg)
        candidates = [seg] + (sub_parts if len(sub_parts) > 1 else [])
        for part in candidates:
            tok = part.strip()
            low = tok.lower()
            if len(tok) >= 2 and low not in seen:
                seen.add(low)
                tokens.append(tok)

    fetch_limit = max(limit * 3, 30)
    scored: Dict[int, Tuple[int, Dict[str, Any]]] = {}

    def _add(hits: List[Dict[str, Any]], weight: int) -> None:
        for rank, it in enumerate(hits):
            iid = int(it.get("id") or 0)
            bonus = weight + max(0, 4 - rank)
            prev = scored.get(iid)
            scored[iid] = (bonus, it) if prev is None else (prev[0] + bonus, prev[1])

    combo = " ".join(tokens[:6])
    if combo:
        hits = storage.search_catalog(combo, limit=fetch_limit)
        if hits:
            _add(hits, weight=8)

    for tok in tokens[:6]:
        if tok in _GENERIC_VISUAL_TERMS:
            continue
        hits = storage.search_catalog(tok, limit=fetch_limit)
        if hits:
            _add(hits, weight=6 if re.search(r"[A-Za-z0-9]", tok) else 4)

    # 补充：如“电动窗帘电机”/“开合帘电机”在库里常写作“窗帘电机”或“电机”
    if not scored:
        for kw in ("窗帘电机", "管状电机", "吸顶灯", "筒射灯", "窗帘", "电机", "旋钮", "开关", "传感器", "门锁", "网关", "支架"):
            if kw in text:
                hits = storage.search_catalog(kw, limit=fetch_limit)
                if hits:
                    _add(hits, weight=5)
                    break

    # 按命中词个数与品类精确匹配加权，确保主体品类排最前
    if scored and tokens:
        token_lows = [t.lower() for t in tokens[:6]]
        for iid, (base_score, it) in list(scored.items()):
            cat_low = str(it.get("category") or "").strip().lower()
            hay = " ".join(str(it.get(k) or "") for k in ("name", "aliases", "category", "highlights")).lower()
            overlap = sum(1 for t in token_lows if t in hay)
            cat_bonus = 6 if (cat_low and any(t == cat_low or cat_low in t for t in token_lows)) else 0
            scored[iid] = (base_score + overlap * 4 + cat_bonus, it)

    ranked = sorted(scored.values(), key=lambda p: (-p[0], int(p[1].get("id") or 0)))
    results = [p[1] for p in ranked]

    # 顾客未主动问配件/轨道/传动箱时，若已有主体商品则过滤配件类，避免把配件混进主体清单
    if results and not any(w in text for w in _ACCESSORY_QUERY_WORDS):
        main_items = [it for it in results if not _is_accessory_catalog_item(it)]
        if main_items:
            results = main_items

    return results[:limit]


def lookup_quote(storage: Any, query: str) -> quotes.Quote:
    """O5 与离线评测共用的唯一查价入口。"""
    q = query.strip()
    if not q or _is_too_vague_lookup(q):
        return quotes.blocked("vague_clarify")
    if len(quotes.models(q)) > 1:
        return quotes.blocked("ambiguous_match")
    rows = storage.search_catalog(q, limit=12)
    if not quotes.models(q) and (not rows or len(q.split()) > 1):
        speech = _search_catalog_from_speech(storage, q)
        rows = list({r["id"]: r for r in speech + rows}.values())
    quote = quotes.verify_quote(storage, q, rows)
    # 实时视频 OCR 易把中文小字读偏（如“阿关 M200 智能家庭控制中枢”），但大号型号准确：
    # 仅当该型号全库唯一存在且无任何品类/配件/规格冲突时，才按唯一型号安全回退核价。
    if quote.flag == "fallback_not_found":
        codes = quotes.models(q)
        if len(codes) == 1:
            code = next(iter(codes))
            by_code = storage.search_catalog(code, limit=5)
            if (
                len(by_code) == 1
                and not quotes.has_category_or_spec_conflict(q, by_code[0])
                and not quotes.accessory_mismatch(q, by_code[0])
            ):
                return quotes.verify_quote(storage, code, by_code)
    return quote


def _review_visual(storage: Any, rec: Dict[str, Any], message: str, rows: List[Dict[str, Any]]) -> quotes.Quote:
    identity = _visual_identity(rec)
    # 图片和口述型号必须相符；不能在识图失败后仅用口述价格或旧物品继续报价。
    if not identity.strip():
        return quotes.blocked("vague_clarify")
    if quotes.models(message) or quotes.terms(message):
        quote = quotes.verify_quote(storage, identity + " " + message, rows)
        # 识图结果中的“底座”等字样不能替代顾客口述的商品身份。
        if quote.item and quotes.accessory_mismatch(message, quote.item):
            return quotes.blocked("ambiguous_match", [quote.item])
        return quote
    return quotes.verify_quote(storage, identity, rows, visual=True)


def _explicit_farewell(text: str) -> bool:
    """仅接受独立告别语。摘要里的礼貌用语、采购或留资都不等于离开。"""
    line = re.sub(r"[ \t，,。.!！、～~“”「」]", "", text)
    return bool(re.fullmatch(
        r"(?:(?:顾客|访客|客户)(?:说|表示)?)?(?:好[的吧]?)?(?:谢谢[你您]?)?"
        r"(?:再见|拜拜|回头见|下次再来|(?:我|我们)?(?:先)?走了|(?:我)?不看了|"
        r"(?:我)?不需要了|不用了|结束接待|结束会话)(?:啦|哈|吧)?(?:谢谢[你您]?)?", line
    ))


_PLACEHOLDER_PHONES = frozenset(
    {
        "13800138000",
        "13812345678",
        "13912345678",
        "13900139000",
        "13012345678",
        "13112345678",
        "13312345678",
        "13512345678",
        "13612345678",
        "13712345678",
        "15812345678",
        "18812345678",
        "12345678901",
        "12345678900",
        "13800000000",
        "13900000000",
        "13888888888",
        "13999999999",
        "18888888888",
    }
)
_PLACEHOLDER_CONTACT_RE = re.compile(
    r"(?:未提供|暂无|未知|示例|样例|假号|测试号|placeholder|unknown|none|null|\*{3,}|x{3,})",
    re.IGNORECASE,
)


def _is_placeholder_contact(contact: str) -> bool:
    """识别并拦截大模型自行编造的经典占位手机号或占位文本，避免假资料落库与乱拨电话。"""
    raw = str(contact or "").strip()
    if not raw:
        return False
    if _PLACEHOLDER_CONTACT_RE.search(raw):
        return True
    digits = re.sub(r"[\s()-]", "", raw)
    digits = re.sub(r"^(?:\+?86|0086)(?=1\d{10}$)", "", digits)
    if digits in _PLACEHOLDER_PHONES:
        return True
    if re.fullmatch(r"1\d{10}", digits):
        tail8 = digits[3:]
        if tail8 in ("12345678", "87654321", "01234567", "98765432") or len(set(tail8)) == 1:
            return True
    return False


def _is_loopback_client(client_address: Any) -> bool:
    """判断请求来源是否为本机回环地址。"""
    if not client_address:
        return False
    host = str(client_address[0] or "").strip().lower()
    return host in _LOOPBACK_HOSTS


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """原子写入二进制文件，防止写入中断导致文件损坏。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    with open(tmp_path, "wb") as fp:
        fp.write(data)
        fp.flush()
        os.fsync(fp.fileno())
    os.replace(tmp_path, target_path)


class WebAppContext:
    """Web 服务运行时上下文，集中封装存储、通知、配置同步与监督器回调。"""

    def __init__(
        self,
        storage: Any,
        notifier: Any = None,
        presets_module: Any = None,
        config_sync_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        on_end_session: Optional[Callable[[str], None]] = None,
        on_catalog_matched: Optional[Callable[[Dict[str, Any]], None]] = None,
        is_active_fn: Optional[Callable[[], bool]] = None,
        pending_sync_fn: Optional[Callable[[], bool]] = None,
        get_session_id_fn: Optional[Callable[[], Optional[int]]] = None,
        data_dir: Optional[Path] = None,
        ocr_api_key: Optional[str] = None,
        ocr_base_url: Optional[str] = None,
        allow_remote_tools: bool = False,
        on_customer_activity: Optional[Callable[[], None]] = None,
    ) -> None:
        self.storage = storage
        self.notifier = notifier
        self.presets_module = presets_module
        self.config_sync_fn = config_sync_fn
        self.on_end_session = on_end_session
        self.on_customer_activity = on_customer_activity
        self.on_catalog_matched = on_catalog_matched
        self.is_active_fn = is_active_fn or (lambda: False)
        self.pending_sync_fn = pending_sync_fn or (lambda: False)
        self.get_session_id_fn = get_session_id_fn or (lambda: None)
        self.allow_remote_tools = bool(allow_remote_tools)
        self.owner_relay = owner_reply.OwnerRelay(
            lambda: self.get_session_id_fn() if self.is_active_fn() else None
        )
        self.data_dir = Path(data_dir) if data_dir else Path("data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.qr_path = self.data_dir / "owner_qr.png"
        # 默认与数据库文件同级的 catalog_images 目录
        db_path_attr = getattr(storage, "db_path", None)
        if db_path_attr and str(db_path_attr) != ":memory:":
            self.catalog_images_dir = Path(db_path_attr).resolve().parent / "catalog_images"
        else:
            self.catalog_images_dir = self.data_dir.resolve() / "catalog_images"
        self.catalog_images_dir.mkdir(parents=True, exist_ok=True)
        self.ocr_api_key = ocr_api_key
        self.ocr_base_url = ocr_base_url
        self._lock = threading.Lock()
        self.pending_sync = False
        self._last_matched_item: Optional[Dict[str, Any]] = None
        self._last_matched_ts: float = 0.0
        self._last_matched_session_id: Optional[int] = None
        self._matched_revision = None
        self._last_owner_reply_ts: float = 0.0
        self._last_owner_reply_sid: Optional[int] = None
        self._pending_shop_action: Optional[str] = None
        self._lookup_seq: int = 0

    def set_pending_shop_action(self, action: Optional[str]) -> None:
        """记录由待机屏「开始营业 / 闭店打烊」按钮触发的待核验门店动作。"""
        with self._lock:
            self._pending_shop_action = str(action).strip().lower() if action else None

    def get_pending_shop_action(self) -> Optional[str]:
        with self._lock:
            return self._pending_shop_action

    def attach_image_url(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """为存在 image_path 的商品字典补充 image_url。"""
        out = dict(item)
        img_path = str(out.get("image_path") or "").strip()
        item_id = out.get("id")
        if img_path and item_id is not None:
            out["image_url"] = f"/api/catalog/image/{item_id}"
        else:
            out["image_url"] = ""
        return out

    def begin_lookup(self) -> tuple[int, Optional[int]]:
        """发起新一轮查价时递增序号并清空旧卡片，避免迟到结果覆盖新商品或跨访客残留。"""
        with self._lock:
            self._lookup_seq += 1
            self._last_matched_item = None
            self._last_matched_ts = 0.0
            self._last_matched_session_id = self.get_session_id_fn()
            return self._lookup_seq, self._last_matched_session_id

    def lookup_current(self, seq: int, session_id: Optional[int]) -> bool:
        with self._lock:
            return seq == self._lookup_seq and session_id == self.get_session_id_fn()

    def set_last_matched_item(
        self,
        item: Optional[Dict[str, Any]],
        *,
        seq: Optional[int] = None,
        session_id: Optional[int] = None,
    ) -> bool:
        """线程安全地记录最近一次 lookup_catalog 命中的商品；若序号或会话已过期则丢弃。"""
        with self._lock:
            if seq is not None and seq != self._lookup_seq:
                return False
            cur_sid = self.get_session_id_fn()
            if (seq is not None or session_id is not None) and cur_sid != session_id:
                return False
            if not item:
                self._last_matched_item = None
                self._last_matched_ts = 0.0
                self._last_matched_session_id = None
                return True
            enriched = self.attach_image_url(item)
            now_epoch = time.time()
            self._last_matched_item = {
                "id": enriched.get("id"),
                "name": str(enriched.get("name") or ""),
                "price": str(enriched.get("price") or ""),
                "stock_status": str(enriched.get("stock_status") or ""),
                "highlights": str(enriched.get("highlights") or "")[:80],
                "image_path": str(enriched.get("image_path") or ""),
                "image_url": str(enriched.get("image_url") or ""),
                "matched_at": now_epoch,
            }
            self._matched_revision = getattr(self.storage, "catalog_revision", None)
            self._last_matched_ts = now_epoch
            self._last_matched_session_id = cur_sid
            return True

    def get_last_matched_item(self, max_age_sec: float = 20.0) -> Optional[Dict[str, Any]]:
        """线程安全地读取最近命中商品；超过 max_age_sec 秒或已切换会话则自动清空返回 None。"""
        with self._lock:
            if self._last_matched_item is None:
                return None
            # 新插入同型号冲突项也可能使旧价格失效。目录变更后要求重新核价。
            if (self._last_matched_session_id != self.get_session_id_fn()
                    or self._matched_revision != getattr(self.storage, "catalog_revision", None)):
                self._last_matched_item = None
                return None
            if max_age_sec >= 0 and (time.time() - self._last_matched_ts) > max_age_sec:
                return None
            last = self._last_matched_item
            row = self.storage.get_catalog_item(last["id"])
            if not row or not row.get("enabled") or any(
                row.get(k) != last[k] for k in ("name", "price", "stock_status")
            ):
                self._last_matched_item = None
                return None
            return dict(last)

    def resolve_catalog_image_path(self, image_path: str) -> Optional[Path]:
        """安全解析商品图片路径，向后兼容旧绝对路径与新便携相对路径。"""
        raw = str(image_path or "").strip()
        if not raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate.resolve() if _is_path_within_dir(candidate, self.catalog_images_dir) else None
        # 拒绝包含 .. 的相对路径，统一按文件名映射到 catalog_images_dir
        if ".." in candidate.parts or not candidate.name:
            return None
        target = self.catalog_images_dir / candidate.name
        return target.resolve() if _is_path_within_dir(target, self.catalog_images_dir) else None

    def save_catalog_image(self, item_id: int, image_base64: str) -> str:
        """校验并原子保存商品入库照片至 catalog_images_dir，返回便携相对路径。"""
        img_bytes, ext = _extract_catalog_image_bytes(image_base64)
        self.catalog_images_dir.mkdir(parents=True, exist_ok=True)
        filename = f"item_{int(item_id)}.{ext}"
        target_path = self.catalog_images_dir / filename
        _atomic_write_bytes(target_path, img_bytes)
        return f"catalog_images/{filename}"

    def delete_catalog_image_safely(self, image_path: str) -> bool:
        """仅当 image_path 可安全解析到 catalog_images_dir 内时删除图片文件。"""
        resolved = self.resolve_catalog_image_path(image_path)
        if resolved is None:
            return False
        try:
            if resolved.is_file():
                resolved.unlink()
                return True
        except OSError:
            return False
        return False

    def list_presets(self) -> List[Dict[str, Any]]:
        """兼容获取 4 套行业预设列表。"""
        mod = self.presets_module
        if mod is None:
            return []
        if hasattr(mod, "list_presets"):
            return list(mod.list_presets())
        if hasattr(mod, "PRESETS") and isinstance(mod.PRESETS, dict):
            result = []
            for pid, pval in mod.PRESETS.items():
                if isinstance(pval, dict):
                    entry = dict(pval)
                    entry.setdefault("id", pid)
                    result.append(entry)
            return result
        return []

    def get_settings(self) -> Dict[str, Any]:
        """读取店铺设置字典（隐藏敏感 API Key 明文）。"""
        settings = dict(self.get_raw_settings())
        if settings.get("ocr_api_key"):
            settings["has_ocr_api_key"] = True
            settings["ocr_api_key"] = ""
        else:
            settings["has_ocr_api_key"] = bool(
                self.ocr_api_key or os.environ.get("MODELBEST_API_KEY")
            )
        return settings

    def get_raw_settings(self) -> Dict[str, Any]:
        """读取原始设置（供内部调用 OCR 与通知使用）。"""
        if hasattr(self.storage, "get_all_settings"):
            return dict(self.storage.get_all_settings() or {})
        return dict(self.storage.get_settings() or {})

    def list_catalog(self) -> List[Dict[str, Any]]:
        """兼容读取商品列表。"""
        if hasattr(self.storage, "list_catalog_items"):
            return list(self.storage.list_catalog_items(enabled_only=False) or [])
        return list(self.storage.list_catalog() or [])

    def save_catalog_item(self, item: Dict[str, Any]) -> int:
        """新增或更新单条商品记录，返回商品 ID。"""
        raw_id = item.get("id")
        fields = {
            "name": str(item.get("name") or "").strip(),
            "aliases": str(item.get("aliases") or "").strip(),
            "category": str(item.get("category") or "").strip(),
            "price": str(item.get("price") or "").strip(),
            "stock_status": str(item.get("stock_status") or "在售").strip(),
            "highlights": str(item.get("highlights") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
        }
        if not fields["name"]:
            raise ValueError("商品名称 name 不能为空")
        if hasattr(self.storage, "upsert_catalog_item"):
            res = self.storage.upsert_catalog_item(item)
            return int(res["id"] if isinstance(res, dict) else res)
        if raw_id is not None and str(raw_id).strip().isdigit():
            updated = self.storage.update_catalog_item(int(raw_id), **fields)
            if updated is not None:
                return int(updated["id"])
        created = self.storage.add_catalog_item(**fields)
        return int(created["id"] if isinstance(created, dict) else created)

    def save_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        """保存设置并调用 safe_sync 策略。"""
        allowed_keys = {
            "shop_name",
            "shop_status",
            "status_label",
            "open_hours",
            "business_hours",
            "voice",
            "welcome_msg",
            "welcome_message",
            "address",
            "wifi_info",
            "wifi_ssid",
            "wifi_password",
            "faq",
            "notify_channel",
            "notify_webhook_url",
            "agenthand_webhook_url",
            "agenthand_webhook",
            "pushplus_webhook_url",
            "serverchan_webhook_url",
            "feishu_webhook_url",
            "wecom_webhook_url",
            "dingtalk_webhook_url",
            "webhook_webhook_url",
            "pushplus_webhook",
            "serverchan_webhook",
            "feishu_webhook",
            "wecom_webhook",
            "dingtalk_webhook",
            "generic_webhook",
            "auto_wake_enabled",
            "voice_wake_enabled",
            "output_volume",
            "min_box_ratio",
            "hold_seconds",
            "cooldown_seconds",
            "idle_timeout",
            "idle_timeout_sec",
            "max_duration",
            "max_duration_sec",
            "agenthand_mcp_enabled",
            "agenthand_mcp_url",
            "ocr_api_key",
            "ocr_base_url",
            "ocr_model",
        }
        int_ranges = {
            "output_volume": (0, 100),
            "idle_timeout": (10, 600),
            "idle_timeout_sec": (10, 600),
            "max_duration": (30, 1800),
            "max_duration_sec": (30, 1800),
        }
        float_ranges = {
            "min_box_ratio": (0.03, 0.80),
            "hold_seconds": (0.2, 10.0),
            "cooldown_seconds": (0.0, 60.0),
        }
        clean: Dict[str, Any] = {}
        for k, v in updates.items():
            if k not in allowed_keys:
                continue
            if k in int_ranges:
                try:
                    num = int(float(v))
                except (TypeError, ValueError):
                    raise ValueError(f"参数 {k} 必须为整数")
                lo, hi = int_ranges[k]
                if not (lo <= num <= hi):
                    raise ValueError(f"参数 {k} 超出允许范围 [{lo}, {hi}]")
                clean[k] = str(num)
            elif k in float_ranges:
                try:
                    num_f = float(v)
                except (TypeError, ValueError):
                    raise ValueError(f"参数 {k} 必须为数字")
                lo_f, hi_f = float_ranges[k]
                if not (lo_f <= num_f <= hi_f):
                    raise ValueError(f"参数 {k} 超出允许范围 [{lo_f}, {hi_f}]")
                clean[k] = str(num_f)
            elif k == "ocr_base_url":
                validated = _validate_server_base_url(v)
                clean[k] = validated or ""
            elif k in ("auto_wake_enabled", "voice_wake_enabled", "agenthand_mcp_enabled"):
                if isinstance(v, bool):
                    clean[k] = "true" if v else "false"
                else:
                    clean[k] = "true" if str(v).strip().lower() in ("1", "true", "yes", "on") else "false"
            else:
                clean[k] = "" if v is None else str(v).strip()

        # 双向同步 PRD 键名与兼容别名，保证 board_ui / o5_config_gen / main.py 读取一致
        alias_pairs = (
            ("shop_status", "status_label"),
            ("welcome_msg", "welcome_message"),
            ("open_hours", "business_hours"),
            ("idle_timeout", "idle_timeout_sec"),
            ("max_duration", "max_duration_sec"),
        )
        for primary, legacy in alias_pairs:
            if primary in clean and legacy not in clean:
                clean[legacy] = clean[primary]
            elif legacy in clean and primary not in clean:
                clean[primary] = clean[legacy]

        if hasattr(self.storage, "update_settings"):
            self.storage.update_settings(clean)
        else:
            for k, v in clean.items():
                self.storage.set_setting(k, v)

        # 调用注入的配置安全同步函数
        sync_status = "skipped"
        merged = self.get_raw_settings()
        if self.config_sync_fn is not None:
            sync_res = self.config_sync_fn(merged)
            if isinstance(sync_res, dict):
                is_pending = bool(sync_res.get("pending_sync", sync_res.get("pending", False)))
                sync_status = str(sync_res.get("status") or ("deferred" if is_pending else "synced"))
                if is_pending and sync_status in ("synced", "skipped", ""):
                    sync_status = "deferred"
                self.pending_sync = is_pending or (sync_status == "deferred")
            elif isinstance(sync_res, bool):
                sync_status = "synced" if sync_res else "deferred"
                self.pending_sync = not sync_res
        elif self.is_active_fn():
            sync_status = "deferred"
            self.pending_sync = True
        else:
            sync_status = "saved_only"
            self.pending_sync = False

        return {"ok": True, "sync_status": sync_status, "settings": self.get_settings()}

    def _resolve_webhook_url(self, settings: Dict[str, Any], channel: str) -> str:
        """按通道解析 Webhook URL，兼容多种键名。"""
        ch = (channel or "feishu").strip().lower()
        candidates = [
            settings.get(f"{ch}_webhook_url"),
            settings.get(f"{ch}_webhook"),
            settings.get("generic_webhook") if ch == "webhook" else None,
            settings.get("notify_webhook_url"),
        ]
        for c in candidates:
            val = str(c or "").strip()
            if val:
                return val
        return ""

    def contact_owner(self, session_id: Optional[int], **kwargs: Any) -> tuple[bool, str, str, dict[str, str]]:
        """只为本次接待发起的呼叫接收回话。测试通知、普通推送维持单向。"""
        settings = self.get_raw_settings()
        channel = (settings.get("notify_channel") or "feishu").strip().lower()
        if channel != "agenthand" or session_id is None or not self.is_active_fn():
            return (*self._dispatch_notify(channel=channel, **kwargs), {})
        ticket = self.owner_relay.begin(session_id)
        if ticket is None:
            return False, channel, "会话已失效或正在等待店长回复，无需重复呼叫", {"owner_reply_status": "busy"}
        try:
            ok, ch, detail = self._dispatch_notify(channel=channel, ticket=ticket, **kwargs)
            if not ok:
                self.owner_relay.abort(ticket)
                return ok, ch, detail, {"owner_reply_status": "unavailable"}
            relay = self.owner_relay.finish(ticket, self.notifier.read_call)
        except Exception:
            self.owner_relay.abort(ticket)
            return False, channel, "未确认电话结果，请联系店长核实", {"owner_reply_status": "unavailable"}
        state = relay["owner_reply_status"]
        self.record_trace(
            stage="owner_reply", model_name="AgentHand", deployment="手机转写与板端本地匹配",
            tool_name="owner_reply", decision_summary=f"回话状态 {state}",
            guardrail_flag="owner_received" if state == "received" else "owner_unconfirmed",
        )
        return ok, ch, detail, relay

    def current_reply(self, sid: Optional[int], result: dict[str, str]) -> dict[str, str]:
        if result and (sid != self.get_session_id_fn() or not self.is_active_fn()):
            return {"owner_reply_status": "cancelled"}
        if result.get("owner_reply_status") == "received" and self.owner_relay.view()[1] != result.get("owner_reply"):
            return {"owner_reply_status": "cancelled"}
        if result.get("owner_reply_status") == "received":
            with self._lock:
                self._last_owner_reply_ts = time.time()
                self._last_owner_reply_sid = sid
        return result

    def _dispatch_notify(
        self,
        title: str,
        message: str,
        urgency: str = "normal",
        dedup_key: str = "default",
        channel: Optional[str] = None,
        bypass_cooldown: bool = False,
        ticket: Optional[owner_reply.Ticket] = None,
    ) -> Tuple[bool, str, str]:
        """统一调度 notifier，返回 (ok, channel, detail)。"""
        if self.notifier is None:
            return False, channel or "none", "未配置通知器"
        settings = self.get_raw_settings()
        target_channel = (channel or settings.get("notify_channel") or "feishu").strip().lower()
        webhook_url = self._resolve_webhook_url(settings, target_channel)
        res = self.notifier.send(
            channel=target_channel,
            webhook_url=webhook_url,
            title=title,
            message=message,
            urgency=urgency,
            key=dedup_key,
            bypass_cooldown=bypass_cooldown,
            **({"ticket": ticket} if ticket else {}),
        )
        if isinstance(res, tuple) and len(res) == 3:
            return bool(res[0]), str(res[1]), str(res[2])
        if isinstance(res, dict):
            return bool(res.get("ok")), str(res.get("channel", target_channel)), str(res.get("detail", ""))
        return bool(res), target_channel, ""

    def record_trace(
        self,
        *,
        stage: str,
        model_name: str,
        deployment: str,
        tool_name: str,
        input_summary: str = "",
        decision_summary: str = "",
        guardrail_flag: str = "ok",
        latency_ms: float = 0.0,
        candidates_count: int = 0,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """安全写入脱敏模型决策追踪，异常不影响主业务流程。"""
        if not hasattr(self.storage, "add_model_trace"):
            return
        try:
            self.storage.add_model_trace(
                stage=stage,
                model_name=model_name,
                deployment=deployment,
                tool_name=tool_name,
                input_summary=input_summary,
                decision_summary=decision_summary,
                guardrail_flag=guardrail_flag,
                latency_ms=latency_ms,
                candidates_count=candidates_count,
                detail=detail or {},
            )
        except Exception:
            pass


def _make_handler_class(ctx: WebAppContext):
    """生成绑定上下文的 BaseHTTPRequestHandler 子类。"""

    class GreeterRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # 保持日志简洁，不打印敏感 query/body
            return

        def _send_bytes(
            self,
            status: int,
            payload: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                return

        def _send_json(self, status: int, data: Dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _read_body(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return b""
            try:
                length = int(raw_len)
            except ValueError:
                raise ValueError("Content-Length Header 无效")
            if length < 0:
                raise ValueError("Content-Length 不能为负数")
            if length > max_bytes:
                raise OverflowError(f"请求体超过大小限制（最大 {max_bytes} 字节）")
            if length == 0:
                return b""
            return self.rfile.read(length)

        def _read_json(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> Dict[str, Any]:
            raw = self._read_body(max_bytes=max_bytes)
            if not raw or not raw.strip():
                return {}
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"无效的 JSON 请求体：{exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON 请求体顶层必须为对象（{}）")
            return parsed

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, OverflowError):
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "error": str(exc)})
            elif isinstance(exc, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            else:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"服务器内部错误：{type(exc).__name__}"},
                )

        # ---------------------- GET 路由 ----------------------
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                if path == "/" or path == "/index.html":
                    self._send_bytes(
                        HTTPStatus.OK,
                        ADMIN_HTML.encode("utf-8"),
                        "text/html; charset=utf-8",
                    )
                    return

                if path == "/api/state":
                    stats = ctx.storage.get_today_stats() if hasattr(ctx.storage, "get_today_stats") else {}
                    catalog = [ctx.attach_image_url(it) for it in ctx.list_catalog()]
                    leads = ctx.storage.list_recent_leads(limit=20) if hasattr(ctx.storage, "list_recent_leads") else []
                    sessions = (
                        ctx.storage.list_recent_sessions(limit=20)
                        if hasattr(ctx.storage, "list_recent_sessions")
                        else []
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "settings": ctx.get_settings(),
                            "presets": ctx.list_presets(),
                            "stats": stats,
                            "catalog": catalog,
                            "recent_leads": leads,
                            "recent_sessions": sessions,
                            "last_matched_item": ctx.get_last_matched_item(),
                            "has_qrcode": ctx.qr_path.is_file(),
                            "runtime": {
                                "active": bool(ctx.is_active_fn()),
                                "pending_sync": bool(ctx.pending_sync or ctx.pending_sync_fn()),
                                "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
                            },
                        },
                    )
                    return

                if path == "/api/catalog":
                    q = (qs.get("q") or [""])[0].strip()
                    if q and hasattr(ctx.storage, "search_catalog"):
                        raw_items = ctx.storage.search_catalog(q)
                    else:
                        raw_items = ctx.list_catalog()
                    items = [ctx.attach_image_url(it) for it in raw_items]
                    self._send_json(HTTPStatus.OK, {"ok": True, "items": items, "count": len(items)})
                    return

                if path.startswith("/api/catalog/image/"):
                    item_id_str = path.split("/api/catalog/image/", 1)[1].strip()
                    if not item_id_str.isdigit():
                        raise ValueError("商品图片 id 必须为正整数")
                    item = ctx.storage.get_catalog_item(int(item_id_str)) if hasattr(ctx.storage, "get_catalog_item") else None
                    if not item:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "商品不存在"})
                        return
                    img_path_str = str(item.get("image_path") or "").strip()
                    if not img_path_str:
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "商品未保存图片"})
                        return
                    img_path = ctx.resolve_catalog_image_path(img_path_str)
                    if img_path is None or not img_path.is_file():
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "商品图片文件不存在"})
                        return
                    mime = _MIME_BY_EXT.get(img_path.suffix.lower(), "application/octet-stream")
                    data = img_path.read_bytes()
                    self._send_bytes(
                        HTTPStatus.OK,
                        data,
                        mime,
                        extra_headers={"Cache-Control": "public, max-age=300"},
                    )
                    return

                if path == "/api/qrcode.png":
                    if not ctx.qr_path.is_file():
                        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "尚未上传二维码"})
                        return
                    data = ctx.qr_path.read_bytes()
                    self._send_bytes(HTTPStatus.OK, data, "image/png")
                    return

                if path == "/api/leads/export.csv":
                    csv_text = ctx.storage.export_leads_csv()
                    if not csv_text.startswith("\ufeff"):
                        csv_text = "\ufeff" + csv_text
                    raw = csv_text.encode("utf-8")
                    self._send_bytes(
                        HTTPStatus.OK,
                        raw,
                        "text/csv; charset=utf-8",
                        extra_headers={
                            "Content-Disposition": 'attachment; filename="leads.csv"',
                        },
                    )
                    return

                if path == "/api/traces":
                    limit_raw = (qs.get("limit") or ["50"])[0].strip()
                    limit_val = int(limit_raw) if limit_raw.isdigit() else 50
                    model_filter = (qs.get("model") or [""])[0].strip()
                    stage_filter = (qs.get("stage") or [""])[0].strip()
                    traces = (
                        ctx.storage.list_model_traces(
                            limit=limit_val,
                            model_filter=model_filter,
                            stage_filter=stage_filter,
                        )
                        if hasattr(ctx.storage, "list_model_traces")
                        else []
                    )
                    summary = (
                        ctx.storage.get_model_trace_summary(limit=200)
                        if hasattr(ctx.storage, "get_model_trace_summary")
                        else {}
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "count": len(traces), "summary": summary, "traces": traces},
                    )
                    return

                if path == "/api/traces/export.json":
                    payload_text = (
                        ctx.storage.export_model_traces_json(limit=100)
                        if hasattr(ctx.storage, "export_model_traces_json")
                        else "{}"
                    )
                    self._send_bytes(
                        HTTPStatus.OK,
                        payload_text.encode("utf-8"),
                        "application/json; charset=utf-8",
                        extra_headers={
                            "Content-Disposition": 'attachment; filename="desk_greeter_model_traces.json"',
                        },
                    )
                    return

                if path == "/api/traces/export.md":
                    md_text = (
                        ctx.storage.export_model_traces_markdown(limit=100)
                        if hasattr(ctx.storage, "export_model_traces_markdown")
                        else "# 暂无追踪日志\n"
                    )
                    self._send_bytes(
                        HTTPStatus.OK,
                        md_text.encode("utf-8"),
                        "text/markdown; charset=utf-8",
                        extra_headers={
                            "Content-Disposition": 'attachment; filename="desk_greeter_model_traces.md"',
                        },
                    )
                    return

                if path == "/api/aqara/status":
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "aqara": aqara_mcp.get_public_aqara_status(cfg_path)},
                    )
                    return

                if path == "/api/daily_review":
                    day = (qs.get("date") or [""])[0].strip()
                    period = (qs.get("period") or ["day"])[0].strip().lower()
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "review": aqara_mcp.build_period_review(ctx.storage, period=period, anchor_date=day)},
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
            except Exception as exc:
                self._handle_error(exc)

        # ---------------------- POST 路由 ----------------------
        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path

            try:
                if path.startswith("/api/tools/") and not ctx.allow_remote_tools and not _is_loopback_client(self.client_address):
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "O5 工具端点仅允许本机回环地址访问"})
                    return

                if ctx.on_customer_activity and path in (
                    "/api/tools/lookup_catalog", "/api/tools/get_shop_info",
                    "/api/tools/save_lead", "/api/tools/notify_owner",
                ):
                    ctx.on_customer_activity()

                if path == "/api/settings":
                    body = self._read_json()
                    result = ctx.save_settings(body)
                    self._send_json(HTTPStatus.OK, result)
                    return

                if path == "/api/catalog":
                    body = self._read_json()
                    if isinstance(body.get("items"), list):
                        saved_ids = []
                        for entry in body["items"]:
                            if not isinstance(entry, dict) or not str(entry.get("name", "")).strip():
                                continue
                            saved_ids.append(ctx.save_catalog_item(entry))
                        self._send_json(HTTPStatus.OK, {"ok": True, "count": len(saved_ids), "ids": saved_ids})
                        return
                    if not str(body.get("name", "")).strip():
                        raise ValueError("商品名称 name 不能为空")
                    item_id = ctx.save_catalog_item(body)
                    self._send_json(HTTPStatus.OK, {"ok": True, "id": item_id})
                    return

                if path == "/api/catalog/quick_add":
                    body = self._read_json(max_bytes=MAX_UPLOAD_BODY_BYTES)
                    img_b64 = str(body.get("image_base64") or "")
                    if not img_b64:
                        raise ValueError("缺少 image_base64 图片数据")
                    note = str(body.get("note") or "").strip()
                    auto_save_raw = body.get("auto_save", True)
                    if isinstance(auto_save_raw, bool):
                        auto_save = auto_save_raw
                    else:
                        auto_save = str(auto_save_raw).strip().lower() not in ("0", "false", "no", "off")

                    raw_settings = ctx.get_raw_settings()
                    api_key = (
                        str(body.get("api_key") or "").strip()
                        or raw_settings.get("ocr_api_key")
                        or ctx.ocr_api_key
                        or os.environ.get("MODELBEST_API_KEY")
                    )
                    # 防 SSRF：不接受请求体覆盖服务端 OCR base_url
                    base_url = _validate_server_base_url(
                        raw_settings.get("ocr_base_url")
                        or ctx.ocr_base_url
                        or os.environ.get("MODELBEST_BASE_URL")
                    )
                    model = str(body.get("model") or raw_settings.get("ocr_model") or "").strip() or None

                    # 若需自动入库，先校验图片格式与大小上限，避免无谓调用云端识别
                    if auto_save:
                        _extract_catalog_image_bytes(img_b64)

                    t0 = time.monotonic()
                    desc_res = ocr_importer.describe_product_from_image(
                        image_base64=img_b64,
                        note=note,
                        api_key=api_key,
                        base_url=base_url,
                        model=model,
                    )
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if not desc_res.get("ok") or not desc_res.get("item"):
                        ctx.record_trace(
                            stage="vision_quick_add",
                            model_name=str(desc_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                            deployment="面壁 MAP API",
                            tool_name="describe_product_from_image",
                            input_summary=f"拍照说价 note={note or '(无口述)'}",
                            decision_summary=f"识别失败: {desc_res.get('error', 'unknown')}",
                            guardrail_flag="error",
                            latency_ms=elapsed_ms,
                        )
                        self._send_json(HTTPStatus.BAD_REQUEST, desc_res)
                        return

                    item = dict(desc_res["item"])
                    saved = False
                    item_id: Optional[int] = None
                    if auto_save:
                        item_id = ctx.save_catalog_item(item)
                        try:
                            saved_img_path = ctx.save_catalog_image(item_id, img_b64)
                        except Exception:
                            # 图片落盘失败时回滚刚插入的商品记录，避免无图脏数据
                            if hasattr(ctx.storage, "delete_catalog_item"):
                                ctx.storage.delete_catalog_item(item_id)
                            raise
                        item["id"] = item_id
                        saved = True
                        item["image_path"] = saved_img_path
                        if hasattr(ctx.storage, "update_catalog_item"):
                            updated = ctx.storage.update_catalog_item(item_id, image_path=saved_img_path)
                            if isinstance(updated, dict):
                                item.update(updated)
                        item = ctx.attach_image_url(item)
                    ctx.record_trace(
                        stage="vision_quick_add",
                        model_name=str(desc_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                        deployment="面壁 MAP API",
                        tool_name="describe_product_from_image",
                        input_summary=f"拍照说价 note={note or '(无口述)'}",
                        decision_summary=f"提取品名「{item.get('name', '')}」价格「{item.get('price', '待确认')}」{'并入库 #' + str(item_id) if saved else '（预览未入库）'}",
                        guardrail_flag="fallback_unpriced" if _is_unpriced_item(item) else "vision_cataloged",
                        latency_ms=elapsed_ms,
                        candidates_count=1,
                        detail={"item_id": item_id, "name": item.get("name", ""), "price": item.get("price", ""), "saved": saved},
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "saved": saved,
                            "id": item_id,
                            "model": desc_res.get("model", ""),
                            "item": item,
                            "voice_note": desc_res.get("voice_note", {}),
                        },
                    )
                    return

                if path == "/api/catalog/visual_lookup":
                    body = self._read_json(max_bytes=MAX_UPLOAD_BODY_BYTES)
                    img_b64 = str(body.get("image_base64") or "")
                    if not img_b64:
                        raise ValueError("缺少 image_base64 图片数据")
                    _extract_catalog_image_bytes(img_b64)
                    note = str(body.get("note") or "").strip()

                    raw_settings = ctx.get_raw_settings()
                    api_key = (
                        str(body.get("api_key") or "").strip()
                        or raw_settings.get("ocr_api_key")
                        or ctx.ocr_api_key
                        or os.environ.get("MODELBEST_API_KEY")
                    )
                    base_url = _validate_server_base_url(
                        raw_settings.get("ocr_base_url")
                        or ctx.ocr_base_url
                        or os.environ.get("MODELBEST_BASE_URL")
                    )
                    model = str(body.get("model") or raw_settings.get("ocr_model") or "").strip() or None

                    t0 = time.monotonic()
                    desc_res = ocr_importer.describe_product_from_image(
                        image_base64=img_b64,
                        note=note,
                        api_key=api_key,
                        base_url=base_url,
                        model=model,
                    )
                    if not desc_res.get("ok") or not desc_res.get("item"):
                        ctx.record_trace(
                            stage="sim_vision",
                            model_name=str(desc_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                            deployment="面壁 MAP API",
                            tool_name="visual_lookup",
                            input_summary=f"视觉问价 note={note or '(仅拍照)'}",
                            decision_summary=f"识别失败: {desc_res.get('error', 'unknown')}",
                            guardrail_flag="error",
                            latency_ms=(time.monotonic() - t0) * 1000.0,
                        )
                        self._send_json(HTTPStatus.BAD_REQUEST, desc_res)
                        return

                    rec = dict(desc_res["item"])
                    matched_raw, search_terms = _match_catalog_from_vision(ctx.storage, rec, limit=5)
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    quote = _review_visual(ctx.storage, rec, note, matched_raw)
                    items = [ctx.attach_image_url(it) for it in quote.items]
                    if not ctx.is_active_fn():
                        ctx.set_last_matched_item(quote.item)
                    reply = quote.speech
                    v_flag = quote.flag
                    ctx.record_trace(
                        stage="sim_vision",
                        model_name=str(desc_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                        deployment="面壁 MAP API",
                        tool_name="visual_lookup",
                        input_summary=f"识别词={rec.get('name', '')} / 检索词={','.join(search_terms[:4])}",
                        decision_summary=f"视觉查价复核 {quote.flag}，候选 {len(items)} 款",
                        guardrail_flag=v_flag,
                        latency_ms=elapsed_ms,
                        candidates_count=len(items),
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "model": desc_res.get("model", ""),
                            "matched": quote.verified,
                            "quote_verified": quote.verified,
                            "guardrail_flag": quote.flag,
                            "count": len(items),
                            "search_terms": search_terms,
                            "recognized": {
                                "name": rec.get("name", ""),
                                "aliases": rec.get("aliases", ""),
                                "category": rec.get("category", ""),
                                "highlights": rec.get("highlights", ""),
                            },
                            "items": items,
                            "reply": reply,
                        },
                    )
                    return

                if path == "/api/sim/tts":
                    body = self._read_json()
                    text = str(body.get("text") or "").strip()
                    if not text:
                        raise ValueError("缺少播报文本 text")
                    raw_settings = ctx.get_raw_settings()
                    api_key = (
                        str(body.get("api_key") or "").strip()
                        or raw_settings.get("ocr_api_key")
                        or ctx.ocr_api_key
                        or os.environ.get("MODELBEST_API_KEY")
                    )
                    base_url = _validate_server_base_url(
                        raw_settings.get("ocr_base_url")
                        or ctx.ocr_base_url
                        or os.environ.get("MODELBEST_BASE_URL")
                    )
                    tts_model = str(body.get("model") or "").strip() or None
                    t0 = time.monotonic()
                    tts_res = ocr_importer.synthesize_speech_wav(
                        text=text,
                        api_key=api_key,
                        base_url=base_url,
                        model=tts_model,
                    )
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if not tts_res.get("ok") or not tts_res.get("audio_bytes"):
                        ctx.record_trace(
                            stage="sim_tts",
                            model_name=str(tts_model or "VoxCPM2"),
                            deployment="面壁 MAP API（仅语音合成通道）",
                            tool_name="synthesize_speech_wav",
                            input_summary=f"文本长度 {len(text)} 字",
                            decision_summary=f"合成失败: {tts_res.get('error', 'unknown')}",
                            guardrail_flag="error",
                            latency_ms=elapsed_ms,
                        )
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": tts_res.get("error") or "语音合成失败"},
                        )
                        return
                    ctx.record_trace(
                        stage="sim_tts",
                        model_name=str(tts_model or "VoxCPM2"),
                        deployment="面壁 MAP API（仅语音合成通道）",
                        tool_name="synthesize_speech_wav",
                        input_summary=f"文本长度 {len(text)} 字",
                        decision_summary=f"已合成 WAV 语音 {len(tts_res['audio_bytes'])} 字节（仅播报，不参与决策）",
                        guardrail_flag="aux_tts_channel",
                        latency_ms=elapsed_ms,
                    )
                    self._send_bytes(HTTPStatus.OK, tts_res["audio_bytes"], "audio/wav")
                    return

                if path == "/api/sim/chat":
                    body = self._read_json(max_bytes=MAX_UPLOAD_BODY_BYTES)
                    message = str(body.get("message") or "").strip()
                    img_b64 = str(body.get("image_base64") or "").strip()
                    history = body.get("history") if isinstance(body.get("history"), list) else []
                    if not message and not img_b64:
                        raise ValueError("请提供语音/文字内容或商品图片")

                    raw_settings = ctx.get_raw_settings()
                    api_key = (
                        str(body.get("api_key") or "").strip()
                        or raw_settings.get("ocr_api_key")
                        or ctx.ocr_api_key
                        or os.environ.get("MODELBEST_API_KEY")
                    )
                    base_url = _validate_server_base_url(
                        raw_settings.get("ocr_base_url")
                        or ctx.ocr_base_url
                        or os.environ.get("MODELBEST_BASE_URL")
                    )
                    vision_model = str(body.get("model") or raw_settings.get("ocr_model") or "").strip() or None
                    chat_model = str(body.get("chat_model") or "").strip() or None

                    recognized: Dict[str, Any] = {}
                    matched_raw: List[Dict[str, Any]] = []
                    used_vision_model = ""

                    if img_b64:
                        _extract_catalog_image_bytes(img_b64)
                        desc_res = ocr_importer.describe_product_from_image(
                            image_base64=img_b64,
                            note=message,
                            api_key=api_key,
                            base_url=base_url,
                            model=vision_model,
                        )
                        if not desc_res.get("ok") or not desc_res.get("item"):
                            self._send_json(HTTPStatus.BAD_REQUEST, desc_res)
                            return
                        rec = dict(desc_res["item"])
                        used_vision_model = str(desc_res.get("model") or "")
                        recognized = {
                            "name": rec.get("name", ""),
                            "aliases": rec.get("aliases", ""),
                            "category": rec.get("category", ""),
                            "highlights": rec.get("highlights", ""),
                        }
                        matched_raw, _ = _match_catalog_from_vision(ctx.storage, rec, limit=5)

                    def review() -> quotes.Quote:
                        if img_b64:
                            return _review_visual(ctx.storage, recognized, message, matched_raw)
                        return lookup_quote(ctx.storage, message)

                    before = review()
                    items = [ctx.attach_image_url(it) for it in before.items]
                    t0_chat = time.monotonic()
                    chat_res = ocr_importer.chat_reception_reply(
                        user_text=message or "顾客举起了画面中的这件商品，请根据商品库如实介绍和报价。",
                        shop_info=raw_settings,
                        matched_items=items,
                        history=history,
                        visual_desc=recognized or None,
                        api_key=api_key,
                        base_url=base_url,
                        model=chat_model,
                    )
                    chat_elapsed_ms = (time.monotonic() - t0_chat) * 1000.0
                    fallback = False
                    if chat_res.get("ok") and chat_res.get("reply"):
                        reply = str(chat_res["reply"])
                        used_chat_model = str(chat_res.get("model") or "")
                    else:
                        fallback = True
                        used_chat_model = "local-fallback"
                        reply = _build_simulated_reply(recognized, items)
                    # 云端聊天期间可有店主改价/下架。发送前独立重读，不沿用模型收到的旧标价。
                    quote = review()
                    if before != quote:
                        quote = quotes.blocked("quote_changed")
                    items = [ctx.attach_image_url(it) for it in quote.items]
                    if not ctx.is_active_fn():
                        ctx.set_last_matched_item(quote.item)
                    checked = quotes.checked_reply(message, reply, quote, visual=bool(img_b64))
                    corrected = checked != reply
                    reply = checked
                    ctx.record_trace(
                        stage="sim_chat",
                        model_name=used_chat_model or ocr_importer.DEFAULT_CHAT_MODEL,
                        deployment="面壁 MAP API" if not fallback else "本地规则兜底",
                        tool_name="chat_reception_reply",
                        input_summary=f"问句={message or '(视觉拍照)'}" + (f" / 视觉={used_vision_model}" if used_vision_model else ""),
                        decision_summary=f"复核 {quote.flag}，已替换模型草稿={corrected}",
                        guardrail_flag=quote.flag,
                        latency_ms=chat_elapsed_ms,
                        candidates_count=len(items),
                    )

                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "reply": reply,
                            "matched": quote.verified,
                            "quote_verified": quote.verified,
                            "guardrail_flag": quote.flag,
                            "count": len(items),
                            "items": items[:5],
                            "recognized": recognized,
                            "chat_model": used_chat_model,
                            "vision_model": used_vision_model,
                            "fallback": fallback,
                        },
                    )
                    return

                if path == "/api/catalog/ocr_import":
                    body = self._read_json(max_bytes=MAX_UPLOAD_BODY_BYTES)
                    img_b64 = str(body.get("image_base64") or "")
                    if not img_b64:
                        raise ValueError("缺少 image_base64 图片数据")
                    raw_settings = ctx.get_raw_settings()
                    api_key = (
                        str(body.get("api_key") or "").strip()
                        or raw_settings.get("ocr_api_key")
                        or ctx.ocr_api_key
                        or os.environ.get("MODELBEST_API_KEY")
                    )
                    # 防 SSRF：不接受请求体覆盖服务端 OCR base_url
                    base_url = _validate_server_base_url(
                        raw_settings.get("ocr_base_url")
                        or ctx.ocr_base_url
                        or os.environ.get("MODELBEST_BASE_URL")
                    )
                    model = str(body.get("model") or raw_settings.get("ocr_model") or "").strip() or None
                    t0 = time.monotonic()
                    ocr_res = ocr_importer.import_catalog_from_image(
                        image_base64=img_b64,
                        api_key=api_key,
                        base_url=base_url,
                        model=model,
                    )
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    if not ocr_res.get("ok"):
                        ctx.record_trace(
                            stage="vision_ocr",
                            model_name=str(ocr_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                            deployment="面壁 MAP API",
                            tool_name="import_catalog_from_image",
                            input_summary="纸质价目表 OCR 批量建库",
                            decision_summary=f"OCR 解析失败: {ocr_res.get('error', 'unknown')}",
                            guardrail_flag="error",
                            latency_ms=elapsed_ms,
                        )
                        self._send_json(HTTPStatus.BAD_REQUEST, ocr_res)
                        return
                    unpriced_cnt = sum(1 for it in ocr_res.get("items", []) if _is_unpriced_item(it))
                    if body.get("save"):
                        ids = [ctx.save_catalog_item(it) for it in ocr_res["items"]]
                        ocr_res["saved_ids"] = ids
                    ctx.record_trace(
                        stage="vision_ocr",
                        model_name=str(ocr_res.get("model") or model or ocr_importer.DEFAULT_OCR_MODEL),
                        deployment="面壁 MAP API",
                        tool_name="import_catalog_from_image",
                        input_summary=f"价目表 OCR（自动入库={'是' if body.get('save') else '否'}）",
                        decision_summary=f"解析 {len(ocr_res.get('items', []))} 款商品，其中 {unpriced_cnt} 款无标价已强制标「待确认」",
                        guardrail_flag="fallback_unpriced" if unpriced_cnt > 0 else "vision_cataloged",
                        latency_ms=elapsed_ms,
                        candidates_count=len(ocr_res.get("items", [])),
                    )
                    self._send_json(HTTPStatus.OK, ocr_res)
                    return

                if path == "/api/qrcode":
                    raw = self._read_body(max_bytes=MAX_UPLOAD_BODY_BYTES)
                    png_bytes = _extract_png_bytes(raw, self.headers.get("Content-Type", ""))
                    _atomic_write_bytes(ctx.qr_path, png_bytes)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "size": len(png_bytes), "url": "/api/qrcode.png"},
                    )
                    return

                if path == "/api/notify/test":
                    body = self._read_json()
                    channel = str(body.get("channel") or "").strip() or None
                    shop_name = ctx.get_raw_settings().get("shop_name") or "Aqara智能家居门店"
                    ok, used_channel, detail = ctx._dispatch_notify(
                        title=f"[{shop_name}] 测试通知",
                        message="这是一条来自 DeskGreeter 管理台的测试消息，收到说明通知通道工作正常。",
                        urgency="normal",
                        dedup_key="admin_test",
                        channel=channel,
                        bypass_cooldown=True,
                    )
                    status_code = HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST
                    self._send_json(
                        status_code,
                        {"ok": ok, "channel": used_channel, "detail": detail},
                    )
                    return

                # ---------------- 6 个 O5 HTTP 工具端点 ----------------
                if path == "/api/tools/lookup_catalog":
                    t0 = time.monotonic()
                    body = self._read_json()
                    query = str(body.get("query") or "").strip()
                    from_vision = bool(body.get("from_vision", False))
                    raw_queries = body.get("queries")
                    batch_queries: List[str] = []
                    seen_q: set[str] = set()
                    for cand_q in ([query] + (raw_queries if isinstance(raw_queries, list) else [])):
                        cq = str(cand_q or "").strip()
                        if cq and cq not in seen_q:
                            seen_q.add(cq)
                            batch_queries.append(cq)
                        if len(batch_queries) >= 3:
                            break
                    if len(batch_queries) > 1:
                        lookup_seq, lookup_sid = ctx.begin_lookup()
                        per_results: List[Dict[str, Any]] = []
                        all_items: List[Dict[str, Any]] = []
                        speeches: List[str] = []
                        last_verified_item: Optional[Dict[str, Any]] = None
                        verified_count = 0
                        for sub_q in batch_queries:
                            sub_quote = lookup_quote(ctx.storage, sub_q)
                            sub_items = [ctx.attach_image_url(it) for it in sub_quote.items]
                            if sub_quote.item is not None:
                                verified_count += 1
                                last_verified_item = sub_quote.item
                                if hasattr(ctx.storage, "record_product_metric"):
                                    try:
                                        ctx.storage.record_product_metric("hot", str(sub_quote.item.get("name") or sub_q))
                                    except Exception:
                                        pass
                            elif sub_quote.flag == "fallback_not_found" and hasattr(ctx.storage, "record_product_metric"):
                                try:
                                    ctx.storage.record_product_metric("missing", sub_q)
                                except Exception:
                                    pass
                            per_results.append({
                                "query": sub_q,
                                "count": len(sub_items),
                                "items": sub_items,
                                "quote_verified": sub_quote.verified,
                                "guardrail_flag": sub_quote.flag,
                                "quote_text": sub_quote.speech,
                                "note": sub_quote.note,
                            })
                            all_items.extend(sub_items)
                            speeches.append(
                                sub_quote.speech if sub_quote.verified else f"关于「{sub_q}」：{sub_quote.speech}"
                            )
                        updated = ctx.set_last_matched_item(last_verified_item, seq=lookup_seq, session_id=lookup_sid)
                        stale = not updated or not ctx.lookup_current(lookup_seq, lookup_sid)
                        if not stale and last_verified_item is not None and callable(ctx.on_catalog_matched):
                            try:
                                ctx.on_catalog_matched({**last_verified_item, "_from_vision": from_vision})
                            except Exception:
                                pass
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        if stale:
                            stale_q = quotes.blocked("stale_lookup")
                            self._send_json(HTTPStatus.OK, {
                                "ok": True, "query": "", "count": 0, "items": [], "results": [],
                                "quote_verified": False, "guardrail_flag": stale_q.flag,
                                "quote_text": stale_q.speech, "note": stale_q.note,
                            })
                            return
                        combined_speech = " ".join(speeches)
                        batch_flag = "exact_model_match" if verified_count == len(batch_queries) else (
                            "partial_match" if verified_count > 0 else "fallback_not_found"
                        )
                        ctx.record_trace(
                            stage="o5_tool_call",
                            model_name="MiniCPM-o-5.0",
                            deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                            tool_name="lookup_catalog",
                            input_summary="queries=" + " / ".join(batch_queries),
                            decision_summary=f"多品独立核价 {verified_count}/{len(batch_queries)} 命中：{combined_speech[:160]}",
                            guardrail_flag=batch_flag,
                            latency_ms=elapsed_ms,
                            candidates_count=len(all_items),
                            detail={"queries": batch_queries, "verified_count": verified_count,
                                    "item_ids": [r["id"] for r in all_items]},
                        )
                        self._send_json(HTTPStatus.OK, {
                            "ok": True,
                            "query": query,
                            "queries": batch_queries,
                            "count": len(all_items),
                            "items": all_items,
                            "results": per_results,
                            "quote_verified": verified_count > 0,
                            "guardrail_flag": batch_flag,
                            "quote_text": combined_speech,
                            "note": combined_speech + " 请只按已核验的 quote_text 原文逐项报价，未核验项严禁猜测价格。",
                        })
                        return

                    lookup_seq, lookup_sid = ctx.begin_lookup()
                    quote = lookup_quote(ctx.storage, query)
                    updated = ctx.set_last_matched_item(quote.item, seq=lookup_seq, session_id=lookup_sid)
                    if not updated:
                        quote = quotes.blocked("stale_lookup")
                    elif quote.item is not None:
                        if hasattr(ctx.storage, "record_product_metric"):
                            try:
                                ctx.storage.record_product_metric("hot", str(quote.item.get("name") or query))
                            except Exception:
                                pass
                        if callable(ctx.on_catalog_matched) and ctx.lookup_current(lookup_seq, lookup_sid):
                            try:
                                ctx.on_catalog_matched({**quote.item, "_from_vision": from_vision})
                            except Exception:
                                pass
                    elif query and quote.flag == "fallback_not_found" and hasattr(ctx.storage, "record_product_metric"):
                        try:
                            ctx.storage.record_product_metric("missing", query)
                        except Exception:
                            pass
                    if not ctx.lookup_current(lookup_seq, lookup_sid):
                        quote = quotes.blocked("stale_lookup")
                    items = [ctx.attach_image_url(it) for it in quote.items]
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                        tool_name="lookup_catalog",
                        input_summary=f"query={query or '(空)'}",
                        decision_summary=f"独立核价 {quote.flag}，候选 {len(items)} 款，"
                                         + (quote.speech if quote.verified else "已阻止报价"),
                        guardrail_flag=quote.flag,
                        latency_ms=elapsed_ms,
                        candidates_count=len(items),
                        detail={"query": query, "model_tokens": sorted(quotes.models(query)),
                                "verified": quote.verified, "item_ids": [r["id"] for r in items]},
                    )
                    # 记录日志期间也可能换人或换品，不能把旧价格交给 O5。
                    if not ctx.lookup_current(lookup_seq, lookup_sid):
                        quote, items = quotes.blocked("stale_lookup"), []
                        query = ""
                    self._send_json(HTTPStatus.OK, {
                        "ok": True, "query": query, "count": len(items), "items": items,
                        "quote_verified": quote.verified, "guardrail_flag": quote.flag,
                        "quote_text": quote.speech, "note": quote.note,
                    })
                    return

                if path == "/api/tools/get_shop_info":
                    t0 = time.monotonic()
                    _ = self._read_json()
                    s = ctx.get_raw_settings()
                    info = {
                        "shop_name": s.get("shop_name", ""),
                        "shop_status": s.get("shop_status") or s.get("status_label", "营业中"),
                        "status_label": s.get("status_label") or s.get("shop_status", "营业中"),
                        "open_hours": s.get("open_hours") or s.get("business_hours", ""),
                        "business_hours": s.get("business_hours") or s.get("open_hours", ""),
                        "address": s.get("address", ""),
                        "wifi_info": s.get("wifi_info", ""),
                        "wifi_ssid": s.get("wifi_ssid", ""),
                        "wifi_password": s.get("wifi_password", ""),
                        "welcome_msg": s.get("welcome_msg") or s.get("welcome_message", ""),
                        "welcome_message": s.get("welcome_message") or s.get("welcome_msg", ""),
                        "faq": s.get("faq", ""),
                        "has_owner_qr": ctx.qr_path.is_file(),
                    }
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                        tool_name="get_shop_info",
                        input_summary="查询门店基础信息",
                        decision_summary=f"返回门店「{info.get('shop_name') or '默认门店'}」营业状态「{info.get('shop_status')}」与 FAQ",
                        guardrail_flag="ok",
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "shop": info})
                    return

                if path == "/api/tools/save_lead":
                    sid = ctx.get_session_id_fn()
                    t0 = time.monotonic()
                    body = self._read_json()
                    visitor_name = str(body.get("visitor_name") or "").strip()
                    contact = str(body.get("contact") or "").strip()
                    intent = str(body.get("intent") or "").strip()
                    urgency = str(body.get("urgency") or "normal").strip() or "normal"
                    if not contact and not visitor_name:
                        raise ValueError("visitor_name 与 contact 至少需要填写一项")
                    if _is_placeholder_contact(contact):
                        elapsed_ms = (time.monotonic() - t0) * 1000.0
                        ctx.record_trace(
                            stage="o5_tool_call",
                            model_name="MiniCPM-o-5.0",
                            deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                            tool_name="save_lead",
                            input_summary=f"visitor={storage_mod.mask_visitor_name(visitor_name or '未留名')}, contact={storage_mod.mask_contact(contact)}",
                            decision_summary="占位假号硬拦截：拒绝入库与外呼，要求向顾客核实亲口提供的真实联系方式",
                            guardrail_flag="guard_blocked",
                            latency_ms=elapsed_ms,
                        )
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {
                                "ok": False,
                                "guardrail_flag": "guard_blocked",
                                "notified": False,
                                "error": "检测到疑似占位或虚构联系方式，已拒绝登记和拨号。请先请顾客亲口提供真实称呼与手机号或微信号，严禁自行编造。",
                            },
                        )
                        return
                    if not intent:
                        intent = "到店咨询"

                    lead_res, created = ctx.storage.save_visit_lead(
                        visitor_name=visitor_name or "未留名访客",
                        contact=contact,
                        intent=intent,
                        urgency=urgency,
                        session_id=sid,
                    )
                    lead_id = int(lead_res["id"])
                    if not created:
                        self._send_json(HTTPStatus.OK, {
                            "ok": True, "lead_id": lead_id, "duplicate": True,
                            "notified": lead_res["notified"], "notify_channel": lead_res["notify_channel"],
                            "owner_reply_status": "busy" if ctx.owner_relay.view()[0] else "no_reply",
                            "notify_detail": "本次接待已登记相同需求，不重复拨号或转述。请以首次回执为准。",
                        })
                        return
                    ok, ch, detail, relay = ctx.contact_owner(
                        sid,
                        title=f"新访客留资：{visitor_name or '未留名'}",
                        message=f"联系方式：{contact or '未提供'}\n咨询意向：{intent}\n紧急度：{urgency}",
                        urgency=urgency,
                        dedup_key=f"lead:{contact or visitor_name}",
                        bypass_cooldown=False,
                    )
                    if hasattr(ctx.storage, "update_lead_notification"):
                        ctx.storage.update_lead_notification(lead_id, ok, ch)
                    elif hasattr(ctx.storage, "mark_lead_notified"):
                        ctx.storage.mark_lead_notified(lead_id, ok, ch)
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    masked_name = (
                        storage_mod.mask_visitor_name(visitor_name or "未留名访客")
                        if hasattr(storage_mod, "mask_visitor_name")
                        else "访客*"
                    )
                    masked_contact = (
                        storage_mod.mask_contact(contact)
                        if hasattr(storage_mod, "mask_contact")
                        else ""
                    )
                    channel_desc = "AgentHand call_dial AI外呼" if ch == "agenthand" else f"{ch} 推送"
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                        tool_name="save_lead",
                        input_summary=f"visitor={masked_name}, contact={masked_contact or '无'}, urgency={urgency}, intent={intent[:40]}",
                        decision_summary=f"留资 #{lead_id} 已入 SQLite · {channel_desc}{'成功' if ok else '未触发(' + detail[:40] + ')'}",
                        guardrail_flag="lead_notified" if ok else "lead_saved",
                        latency_ms=elapsed_ms,
                        detail={
                            "lead_id": lead_id,
                            "visitor_name": visitor_name or "未留名访客",
                            "contact": contact,
                            "urgency": urgency,
                            "notify_channel": ch,
                            "notified": ok,
                            "notify_detail": detail,
                        },
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            **ctx.current_reply(sid, relay),
                            "lead_id": lead_id,
                            "notified": ok,
                            "notify_channel": ch,
                            "notify_detail": detail,
                        },
                    )
                    return

                if path == "/api/tools/notify_owner":
                    sid = ctx.get_session_id_fn()
                    t0 = time.monotonic()
                    body = self._read_json()
                    reason = str(body.get("reason") or "").strip()
                    if not reason:
                        raise ValueError("reason 不能为空")
                    urgency = str(body.get("urgency") or "normal").strip() or "normal"
                    visitor_name = str(body.get("visitor_name") or "").strip()
                    contact = str(body.get("contact") or "").strip()
                    if _is_placeholder_contact(contact):
                        ctx.record_trace(
                            stage="o5_tool_call",
                            model_name="MiniCPM-o-5.0",
                            deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                            tool_name="notify_owner",
                            input_summary=f"urgency={urgency}, reason={reason[:50]}",
                            decision_summary="占位假号硬拦截：拒绝无真实联系方式外呼",
                            guardrail_flag="guard_blocked",
                            latency_ms=(time.monotonic() - t0) * 1000.0,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": False,
                                "guardrail_flag": "guard_blocked",
                                "notified": False,
                                "owner_reply_status": "no_reply",
                                "detail": "检测到疑似虚构占位联系方式，已拦截。请先向顾客采集真实称呼与手机号后再调用 save_lead。",
                            },
                        )
                        return
                    purchase_words = ("购买", "订购", "下单", "采购", "送到", "发货", "买一个", "买两", "买这")
                    vague_stripped = re.sub(
                        r"(?:访客|顾客|客户|客人|希望|要求|想要|需要|请|帮我|帮忙|直接|联系|呼叫|找|电话|沟通|咨询|一下|店长|老板|事宜|事情|[，。！!？?\s])+",
                        "",
                        reason,
                    )
                    if (
                        urgency not in ("urgent", "high")
                        and not contact
                        and (any(w in reason for w in purchase_words) or len(vague_stripped) < 2)
                    ):
                        ctx.record_trace(
                            stage="o5_tool_call",
                            model_name="MiniCPM-o-5.0",
                            deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                            tool_name="notify_owner",
                            input_summary=f"urgency={urgency}, reason={reason[:50]}",
                            decision_summary="缺具体事项或联系方式拦截：先采集称呼、手机号及具体商品/需求再走 save_lead",
                            guardrail_flag="guard_blocked",
                            latency_ms=(time.monotonic() - t0) * 1000.0,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": False,
                                "guardrail_flag": "guard_blocked",
                                "notified": False,
                                "owner_reply_status": "no_reply",
                                "detail": "请先向顾客确认具体想购买的商品或需求，并礼貌采集顾客的真实称呼和手机号，再用 save_lead 登记并联系店长；切勿未要联系方式或未说明具体需求就拨号。",
                            },
                        )
                        return
                    lines = [f"事项：{reason}", f"紧急度：{urgency}"]
                    if visitor_name:
                        lines.append(f"访客：{visitor_name}")
                    if contact:
                        lines.append(f"联系：{contact}")
                    ok, ch, detail, relay = ctx.contact_owner(
                        sid,
                        title="门店呼叫老板提醒",
                        message="\n".join(lines),
                        urgency=urgency,
                        dedup_key=f"owner:{urgency}:{reason[:40]}",
                        bypass_cooldown=False,
                    )
                    elapsed_ms = (time.monotonic() - t0) * 1000.0
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                        tool_name="notify_owner",
                        input_summary=f"urgency={urgency}, reason={reason[:50]}",
                        decision_summary=f"触发 {ch} 呼叫老板{'成功' if ok else '失败(' + detail[:40] + ')'}",
                        guardrail_flag="lead_notified" if ok else "error",
                        latency_ms=elapsed_ms,
                        detail={"channel": ch, "notified": ok, "visitor_name": visitor_name, "contact": contact},
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": ok, "channel": ch, "detail": detail, **ctx.current_reply(sid, relay)},
                    )
                    return

                if path == "/api/tools/run_shop_scene":
                    t0 = time.monotonic()
                    body = self._read_json()
                    pending_action = ctx.get_pending_shop_action()
                    action = pending_action or str(body.get("action") or "").strip().lower()
                    passphrase = str(body.get("passphrase") or "").strip()
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    scene_source = "touch_passphrase" if pending_action else "voice"
                    res = aqara_mcp.run_shop_scene(
                        ctx.storage,
                        action,
                        config_path=cfg_path,
                        source=scene_source,
                        passphrase=passphrase,
                    )
                    if pending_action:
                        ctx.set_pending_shop_action(None)
                        # 触屏口令核验后（无论成功或拒绝）延时结束本次核验会话回待机，确保屏幕按钮立即可再次点击
                        if ctx.on_end_session is not None and res.get("scene_status") in (
                            "executed",
                            "passphrase_invalid",
                            "passphrase_not_configured",
                            "cooldown",
                            "error",
                        ):
                            ctx.on_end_session(f"触屏门店状态核验: {res.get('scene_status')}")
                    flag = "ok" if res.get("ok") else str(res.get("scene_status") or "error")
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> Aqara MCP",
                        tool_name="run_shop_scene",
                        input_summary=f"action={action}",
                        decision_summary=str(res.get("say") or "")[:200],
                        guardrail_flag=flag,
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                        detail={
                            "action": action,
                            "scene_status": res.get("scene_status"),
                            "shop_status": res.get("shop_status"),
                        },
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/tools/demo_lighting":
                    t0 = time.monotonic()
                    body = self._read_json()
                    action = str(body.get("action") or "list").strip().lower()
                    target = str(body.get("target") or "").strip()
                    brightness = body.get("brightness")
                    color_temperature = body.get("color_temperature")
                    color = body.get("color")
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    res = aqara_mcp.control_demo_lighting(
                        action,
                        target,
                        brightness=brightness,
                        color_temperature=color_temperature,
                        color=color,
                        config_path=cfg_path,
                    )
                    flag = "ok" if res.get("ok") else str(res.get("demo_status") or "error")
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> Aqara MCP",
                        tool_name="demo_lighting",
                        input_summary=f"action={action}, target={target[:40]}",
                        decision_summary=str(res.get("say") or "")[:200],
                        guardrail_flag=flag,
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                        detail={
                            "action": action,
                            "demo_status": res.get("demo_status"),
                        },
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/aqara/config":
                    body = self._read_json()
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    aqara_mcp.save_aqara_config(body, config_path=cfg_path)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "aqara": aqara_mcp.get_public_aqara_status(cfg_path)},
                    )
                    return

                if path == "/api/aqara/homes":
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    cfg = aqara_mcp.load_aqara_config(cfg_path)
                    if not cfg.get("mcp_url") or not cfg.get("token"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "请先保存 Aqara MCP 地址与 Token"},
                        )
                        return
                    try:
                        client = aqara_mcp.AqaraMcpClient(
                            mcp_url=str(cfg["mcp_url"]),
                            token=str(cfg["token"]),
                        )
                        homes = client.list_homes()
                        self._send_json(HTTPStatus.OK, {"ok": True, "homes": homes})
                    except (ValueError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)[:180]})
                    return

                if path == "/api/aqara/switch_home":
                    body = self._read_json()
                    home = str(body.get("home") or "").strip()
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    cfg = aqara_mcp.load_aqara_config(cfg_path)
                    if not cfg.get("mcp_url") or not cfg.get("token"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "请先保存 Aqara MCP 地址与 Token"},
                        )
                        return
                    try:
                        client = aqara_mcp.AqaraMcpClient(
                            mcp_url=str(cfg["mcp_url"]),
                            token=str(cfg["token"]),
                        )
                        res = client.switch_home(home)
                        self._send_json(HTTPStatus.OK, {"ok": True, "home": res["home"]})
                    except (ValueError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)[:180]})
                    return

                if path == "/api/aqara/scenes":
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    cfg = aqara_mcp.load_aqara_config(cfg_path)
                    if not cfg.get("mcp_url") or not cfg.get("token"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "请先保存 Aqara MCP 地址与 Token"},
                        )
                        return
                    try:
                        client = aqara_mcp.AqaraMcpClient(
                            mcp_url=str(cfg["mcp_url"]),
                            token=str(cfg["token"]),
                        )
                        scenes, tool_name, id_param = client.list_scenes()
                        aqara_mcp.save_aqara_config(
                            {"scene_tool_name": tool_name, "scene_id_param": id_param},
                            config_path=cfg_path,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": True,
                                "scenes": scenes,
                                "scene_tool_name": tool_name,
                                "scene_id_param": id_param,
                            },
                        )
                    except (ValueError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)[:180]})
                    return

                if path == "/api/aqara/lights":
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    cfg = aqara_mcp.load_aqara_config(cfg_path)
                    if not cfg.get("mcp_url") or not cfg.get("token"):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"ok": False, "error": "请先保存 Aqara MCP 地址与 Token"},
                        )
                        return
                    try:
                        client = aqara_mcp.AqaraMcpClient(
                            mcp_url=str(cfg["mcp_url"]),
                            token=str(cfg["token"]),
                        )
                        lights = client.list_lights()
                        self._send_json(HTTPStatus.OK, {"ok": True, "lights": lights})
                    except (ValueError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)[:180]})
                    return

                if path == "/api/aqara/demo_test":
                    t0 = time.monotonic()
                    body = self._read_json()
                    action = str(body.get("action") or "list").strip().lower()
                    target = str(body.get("target") or "").strip()
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    res = aqara_mcp.control_demo_lighting(
                        action,
                        target,
                        brightness=body.get("brightness"),
                        color_temperature=body.get("color_temperature"),
                        color=body.get("color"),
                        config_path=cfg_path,
                    )
                    ctx.record_trace(
                        stage="admin_aqara_demo_test",
                        model_name="Aqara-MCP",
                        deployment="管理台演示测试 -> Aqara MCP",
                        tool_name="demo_lighting",
                        input_summary=f"action={action}, target={target[:40]}",
                        decision_summary=str(res.get("say") or "")[:200],
                        guardrail_flag="ok" if res.get("ok") else str(res.get("demo_status") or "error"),
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/aqara/test":
                    t0 = time.monotonic()
                    body = self._read_json()
                    action = str(body.get("action") or "").strip().lower()
                    cfg_path = ctx.data_dir / "aqara_mcp.json"
                    res = aqara_mcp.run_shop_scene(
                        ctx.storage, action, config_path=cfg_path, source="test",
                        confirmed_scene_id=str(body.get("confirmed_scene_id") or ""),
                    )
                    if res.get("scene_status") == "preview":
                        self._send_json(HTTPStatus.OK, res)
                        return
                    ctx.record_trace(
                        stage="admin_aqara_test",
                        model_name="Aqara-MCP",
                        deployment="管理台手动测试 -> Aqara MCP",
                        tool_name="run_shop_scene",
                        input_summary=f"action={action}",
                        decision_summary=str(res.get("say") or "")[:200],
                        guardrail_flag="ok" if res.get("ok") else str(res.get("scene_status") or "error"),
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/tools/end_session":
                    t0 = time.monotonic()
                    body = self._read_json()
                    summary = str(body.get("summary") or "接待结束").strip()
                    # 新版工具要求独立的顾客原话，旧版只兼容整句为明确告别的摘要；
                    # 刚查完商品 25 秒内若 summary 仅描述查价结果且无告别意图，也拦截防模型编造 farewell 误挂。
                    farewell = str(body.get("farewell", summary) or "").strip()
                    summary_farewell_hints = ("再见", "拜拜", "先走", "离开", "离店", "告别", "不看", "不需要", "结束", "走了")
                    recent_lookup_no_leave = (
                        ctx.get_last_matched_item(max_age_sec=25.0) is not None
                        and not any(w in summary for w in summary_farewell_hints)
                    )
                    with ctx._lock:
                        recent_owner_reply = (
                            ctx._last_owner_reply_ts > 0
                            and ctx._last_owner_reply_sid == ctx.get_session_id_fn()
                            and (time.time() - ctx._last_owner_reply_ts) < 10.0
                        )
                    recent_reply_no_leave = recent_owner_reply and not any(
                        w in summary for w in summary_farewell_hints
                    )
                    if ctx.is_active_fn() and (
                        not _explicit_farewell(farewell) or recent_lookup_no_leave or recent_reply_no_leave
                    ):
                        waiting = ctx.owner_relay.view()[0]
                        guidance = (
                            "仍在等待店长回话，请保留接待。"
                            if waiting
                            else (
                                "刚刚收到店长回话，请先把店长回复完整播报给顾客，不要立刻结束会话。"
                                if recent_reply_no_leave
                                else "顾客尚未明确道别，请继续接待并等待回应。"
                            )
                        )
                        ctx.record_trace(
                            stage="o5_tool_call",
                            model_name="MiniCPM-o-5.0",
                            deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                            tool_name="end_session",
                            input_summary=f"summary={summary[:50]}",
                            decision_summary=guidance,
                            guardrail_flag="guard_blocked",
                            latency_ms=(time.monotonic() - t0) * 1000.0,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "ok": False,
                                "summary": summary,
                                "message": guidance,
                            },
                        )
                        return
                    ctx.owner_relay.cancel(ctx.get_session_id_fn())
                    if ctx.on_end_session is not None:
                        ctx.on_end_session(summary)
                    ctx.record_trace(
                        stage="o5_tool_call",
                        model_name="MiniCPM-o-5.0",
                        deployment="松果 CAM o5-harness-rs -> 面壁云端全双工",
                        tool_name="end_session",
                        input_summary=f"summary={summary[:50]}",
                        decision_summary="判定顾客对话完成，通知主控约 3s 后切回 YOLO11n 低功耗待机",
                        guardrail_flag="ok",
                        latency_ms=(time.monotonic() - t0) * 1000.0,
                    )
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "ok": True,
                            "summary": summary,
                            "message": "已通知系统在约 3 秒后结束当前接待并切回待机",
                        },
                    )
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
            except Exception as exc:
                self._handle_error(exc)

        # ---------------------- DELETE 路由 ----------------------
        def do_DELETE(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            try:
                item_id_str = ""
                if path == "/api/catalog":
                    item_id_str = (qs.get("id") or [""])[0].strip()
                    if not item_id_str:
                        body = self._read_json()
                        item_id_str = str(body.get("id") or "").strip()
                elif path.startswith("/api/catalog/"):
                    item_id_str = path.split("/api/catalog/", 1)[1].strip()
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "接口不存在"})
                    return

                if not item_id_str.isdigit():
                    raise ValueError("商品 id 必须为正整数")
                item_id = int(item_id_str)
                existing_item = (
                    ctx.storage.get_catalog_item(item_id)
                    if hasattr(ctx.storage, "get_catalog_item")
                    else None
                )
                deleted = ctx.storage.delete_catalog_item(item_id)
                if deleted and isinstance(existing_item, dict):
                    ctx.delete_catalog_image_safely(str(existing_item.get("image_path") or ""))
                self._send_json(HTTPStatus.OK, {"ok": bool(deleted), "id": item_id})
            except Exception as exc:
                self._handle_error(exc)

    return GreeterRequestHandler


class GreeterWebServer:
    """对 ThreadingHTTPServer 的轻量封装，支持后台线程启停。"""

    def __init__(
        self,
        context: WebAppContext,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
    ) -> None:
        self.context = context
        self.host = host
        self.port = port
        handler_cls = _make_handler_class(context)
        self.httpd = ThreadingHTTPServer((host, port), handler_cls)
        self.httpd.daemon_threads = True
        self.bound_host, self.bound_port = self.httpd.server_address[:2]
        self._thread: Optional[threading.Thread] = None

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def start_background(self) -> threading.Thread:
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        t = threading.Thread(target=self.httpd.serve_forever, name="greeter-web-8088", daemon=True)
        t.start()
        self._thread = t
        return t

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)


def create_web_server(
    context: WebAppContext,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> GreeterWebServer:
    """工厂函数：创建并绑定 GreeterWebServer 实例。"""
    return GreeterWebServer(context=context, host=host, port=port)
