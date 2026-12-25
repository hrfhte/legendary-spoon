# -*- coding: utf-8 -*-
"""
Scratch スタジオ招待ツール (Python / Flask + Render 版)
元のブックマークレットをサーバーサイドに移植したもの。
"""

import json
import os
import re
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor

import requests
from flask import Flask, jsonify, redirect, request, session

app = Flask(__name__)

API_BASE = "https://api.scratch.mit.edu"
SITE_BASE = "https://scratch.mit.edu"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# 永続ディスク対応: Renderの Blueprint (render.yaml) で DATA_DIR=/var/data を
# マウントすれば、招待済み履歴が再デプロイ・スリープでも消えなくなります。
# 未設定なら従来どおり ./data を使います。
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data")

# ログイン認証（Renderの Environment で APP_USER / APP_PASS / SECRET_KEY を設定）
APP_USER = os.environ.get("APP_USER", "")
APP_PASS = os.environ.get("APP_PASS", "")
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(32)
WORKERS = 10        # 同時招待数（Scratchのレート制限を避けるため控えめ）
MAX_GOAL = 5000     # 1回の実行で招待できる上限

# ---------------------------------------------------------------- NG判定（元ツールから移植）
NG_JA = re.compile(
    r"(?:無差別(?:[\s・]*な?招待)?|スタジオ(?:[\s・]*の?招待)?|"
    r"キュレーター(?:[\s・]*の?招待)?|ランダム(?:[\s・]*な?招待)?|"
    r"勝手に招待|招待)"
    r"(?:[はがもをのにってとご・:：=＝→\s〜~]|絶対|一切|基本|原則){0,8}"
    r"(?:ng|×|✕|✖|✖️|❌|🚫|🙅|だめ|ダメ|無理|ムリ|禁止|不可|お断り|おことわり|"
    r"断り|辞退|やめ|遠慮|不要|"
    r"受け?付け(?:ない|てない|ていません|ません|てません|ておりません|不可|ng)|"
    r"うけつけ(?:ない|てない|ていません|ません|てません|ておりません|不可|ng)|"
    r"しないで|控えて|お控え)"
    r"(?!\s*(?:じゃ|では?)ない|\s*ではありません)",
    re.IGNORECASE,
)
NG_EN = re.compile(
    r"\b(?:no\s+(?:random|mass|unsolicited|indiscriminate|studio)?\s*invites?|"
    r"do\s*not\s+invite|don'?t\s+invite|"
    r"invites?\s*(?:are\s+)?(?:off|closed|disabled|not\s+allowed))\b",
    re.IGNORECASE,
)

NG_CACHE = {}
_NG_LOCK = threading.Lock()
JOBS = {}
JOBS_LOCK = threading.Lock()


def _norm(text):
    return unicodedata.normalize("NFKC", text or "").lower()


def log(job, msg):
    job["log"].append(time.strftime("%H:%M:%S ") + msg)
    if len(job["log"]) > 200:
        del job["log"][:100]


def is_ng(username):
    """プロフィールに無差別招待NGの記載があるか判定（キャッシュ付き）"""
    key = username.lower()
    with _NG_LOCK:
        if key in NG_CACHE:
            return NG_CACHE[key]
    for attempt in range(2):
        try:
            r = requests.get(f"{API_BASE}/users/{username}",
                             headers={"User-Agent": UA}, timeout=15)
            if r.status_code == 429:
                time.sleep(0.6)
                continue
            if r.ok:
                prof = (r.json() or {}).get("profile") or {}
                text = _norm((prof.get("bio") or "") + "\n" + (prof.get("status") or ""))
                ng = bool(NG_JA.search(text) or NG_EN.search(text))
                with _NG_LOCK:
                    NG_CACHE[key] = ng
                return ng
            break
        except requests.RequestException:
            if attempt == 0:
                time.sleep(0.2)
    with _NG_LOCK:
        NG_CACHE[key] = False
    return False


# ---------------------------------------------------------------- 招待済み記録
def _invited_path(target_id):
    return os.path.join(DATA_DIR, f"invited_{target_id}.json")


def load_invited(target_id):
    try:
        with open(_invited_path(target_id), encoding="utf-8") as f:
            return set(str(x).lower() for x in json.load(f))
    except Exception:
        return set()


def save_invited(target_id, invited):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        path = _invited_path(target_id)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(invited), f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


# ---------------------------------------------------------------- Scratch API
def fetch_members(kind, studio_id, max_users, start_offset=0):
    """スタジオの curators / managers を40件ずつ取得"""
    out, seen, offset = [], set(), start_offset
    while len(out) < max_users:
        page = None
        for _ in range(3):
            try:
                r = requests.get(f"{API_BASE}/studios/{studio_id}/{kind}",
                                 params={"limit": 40, "offset": offset},
                                 headers={"User-Agent": UA}, timeout=20)
                if r.status_code == 429:
