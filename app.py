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
from flask import Flask, jsonify, request

app = Flask(__name__)

API_BASE = "https://api.scratch.mit.edu"
SITE_BASE = "https://scratch.mit.edu"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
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
                    time.sleep(0.7)
                    continue
                if r.ok:
                    page = r.json()
                break
            except requests.RequestException:
                time.sleep(0.3)
        if not isinstance(page, list) or not page:
            break
        for u in page:
            name = (u or {}).get("username")
            if not name:
                continue
            k = name.lower()
            if k not in seen:
                seen.add(k)
                out.append(name)
        offset += len(page)
        if len(page) < 40:
            break
    return out


def build_auth(sessionid):
    """scratchsessionsid から CSRFトークンを取得し、ログイン確認する"""
    headers = {
        "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest",
        "Origin": SITE_BASE,
        "Referer": SITE_BASE + "/",
    }
    cookies = {"scratchsessionsid": sessionid, "scratchsessionid": sessionid}
    try:
        r = requests.get(SITE_BASE + "/csrf_token/", headers=headers,
                         cookies=cookies, timeout=20)
        csrf = None
        if r.ok:
            try:
                csrf = (r.json() or {}).get("csrf_token")
            except ValueError:
                csrf = None
        if not csrf:
            csrf = r.cookies.get("scratchcsrftoken")
    except requests.RequestException as e:
        raise RuntimeError(f"Scratchに接続できません: {e}")
    if not csrf:
        raise RuntimeError("CSRFトークンを取得できませんでした")
    headers["X-CSRFToken"] = csrf
    try:
        me = requests.get(SITE_BASE + "/session/", headers=headers,
                          cookies=cookies, timeout=20)
        username = ((me.json() or {}).get("user") or {}).get("username")
    except (requests.RequestException, ValueError):
        username = None
    if not username:
        raise RuntimeError(
            "セッションが無効です。ログイン中の scratchsessionsid を入力してください")
    return headers, cookies, username


def send_invite(headers, cookies, target_id, name, members, invited, job):
    key = name.lower()
    if key in members or key in invited:
        job["fail"] += 1
        log(job, f"スキップ(重複): {name}")
        return
    if is_ng(name):
        job["ng_skip"] += 1
        log(job, f"NG除外: {name}")
        return
    for attempt in range(3):
        try:
            r = requests.put(
                f"{SITE_BASE}/site-api/users/curators-in/{target_id}/invite_curator/",
                params={"usernames": name}, headers=headers, cookies=cookies,
                timeout=25)
            if r.status_code == 429 and attempt < 2:
                time.sleep(1.0 * (attempt + 1))
                continue
            if r.ok:
                rejected = False
                try:
                    body = r.json()
                    if isinstance(body, dict) and (
                            body.get("status") == "error"
                            or body.get("success") is False
                            or body.get("errors")):
                        rejected = True
                except ValueError:
                    pass
                if rejected:
                    job["fail"] += 1
                    invited.add(key)
                    log(job, f"失敗: {name}")
                else:
                    job["ok"] += 1
                    members.add(key)
                    invited.add(key)
                    log(job, f"✓ 招待: {name}")
            else:
                job["fail"] += 1
                if r.status_code in (400, 403):
                    invited.add(key)
                log(job, f"失敗({r.status_code}): {name}")
            return
        except requests.RequestException:
            if attempt == 2:
                job["fail"] += 1
                log(job, f"通信エラー: {name}")


# ---------------------------------------------------------------- ジョブ実行
def run_job(job_id, source_id, target_id, goal_raw, sessionid):
    job = JOBS[job_id]
    all_mode = goal_raw == "all"
    try:
        job["phase"] = "ログイン確認中…"
        headers, cookies, username = build_auth(sessionid)
        log(job, f"ログイン確認OK: {username}")

        invited = load_invited(target_id)
        members = set()
        job["phase"] = "招待先メンバーを取得中…"
        for kind in ("curators", "managers"):
            for name in fetch_members(kind, target_id, 2400):
                members.add(name.lower())
        log(job, f"招待先メンバー: {len(members)}人")

        pool = []
        seen_source = set()
        source_offset = 0
        source_done = False

        def fetch_source_chunk():
            nonlocal source_offset, source_done
            if source_done:
                return []
            users = fetch_members("curators", source_id, 400,
                                  start_offset=source_offset)
            source_offset += len(users)
            if len(users) < 400:
                source_done = True
            return users

        def add_chunk(users):
            added = 0
            for name in users:
                k = name.lower()
                if k in seen_source:
                    continue
                seen_source.add(k)
                if k != username.lower() and k not in members and k not in invited:
                    pool.append(name)
                    added += 1
            return added

        job["phase"] = "取得元キュレーターを取得中…"
        initial_need = 2000 if all_mode else 800
        while len(pool) < initial_need and not source_done:
            add_chunk(fetch_source_chunk())
        job["fetched"] = len(seen_source)
        goal = len(pool) if all_mode else goal_raw
        job["goal"] = goal

        if not pool:
            job["status"] = "done"
            job["phase"] = "完了"
            job["elapsed"] = round(time.time() - job["started"], 1)
            job["error"] = "招待対象がいません（参加済み・招待済みのみ）"
            return

        log(job, f"候補 {len(pool)}人 / 目標 {goal if not all_mode else '全件'} → 招待開始")
        job["phase"] = "招待送信中…"
        started = time.time()

        cursor = 0
        while all_mode or job["ok"] < goal:
            if cursor >= len(pool):
                if source_done:
                    break
                add_chunk(fetch_source_chunk())
                if all_mode:
                    job["goal"] = len(pool)
                if cursor >= len(pool):
                    break
                continue
            batch = pool[cursor:cursor + 40]
            cursor += len(batch)
            if len(pool) - cursor < 40 and not source_done:
                add_chunk(fetch_source_chunk())
                if all_mode:
                    job["goal"] = len(pool)
            with ThreadPoolExecutor(max_workers=WORKERS) as ex:
                futures = [ex.submit(send_invite, headers, cookies, target_id,
                                     name, members, invited, job)
                           for name in batch
                           if all_mode or job["ok"] < goal]
                for f in futures:
                    f.result()
            save_invited(target_id, invited)
        save_invited(target_id, invited)

        job["elapsed"] = round(time.time() - started, 1)
        job["status"] = "done"
        job["phase"] = "完了 🎉"
        if not all_mode and job["ok"] < goal:
            log(job, "※ 候補が尽きたため目標人数には届きませんでした")
    except Exception as e:
        job["status"] = "error"
        job["phase"] = "エラー"
        job["error"] = str(e)


# ---------------------------------------------------------------- ルート
@app.route("/")
def index():
    return PAGE


@app.route("/api/start", methods=["POST"])
def api_start():
    data = request.get_json(silent=True) or {}
    sid = (data.get("sessionid") or "").strip()
    src = (data.get("source_id") or "").strip()
    dst = (data.get("target_id") or "").strip()
    cnt = (data.get("count") or "300").strip().lower()

    if not sid:
        return jsonify({"error": "scratchsessionsid を入力してください"}), 400
    if not re.fullmatch(r"\d+", src) or not re.fullmatch(r"\d+", dst):
        return jsonify({"error": "スタジオIDは半角数字で入力してください"}), 400
    if src == dst:
        return jsonify({"error": "取得元と招待先が同じです"}), 400
    if cnt == "all":
        goal = "all"
    elif re.fullmatch(r"\d+", cnt) and int(cnt) >= 1:
        goal = min(int(cnt), MAX_GOAL)
    else:
        return jsonify({"error": "人数は半角数字または all で入力してください"}), 400

    job_id = uuid.uuid4().hex[:12]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "status": "running", "phase": "準備中…",
            "ok": 0, "ng_skip": 0, "fail": 0,
            "goal": 0, "fetched": 0, "elapsed": None,
            "log": [], "error": None, "started": time.time(),
        }
    threading.Thread(target=run_job, args=(job_id, src, dst, goal, sid),
                     daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/status/<job_id>")
def api_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "job not found"}), 404
        snap = {k: (list(v) if isinstance(v, list) else v) for k, v in job.items()}
    if snap["status"] == "running":
        snap["elapsed"] = round(time.time() - snap["started"], 1)
    snap.pop("started", None)
    snap["percent"] = (snap["ok"] / snap["goal"] * 100) if snap.get("goal") else 0
    snap["log"] = snap["log"][-40:]
    return jsonify(snap)


# ---------------------------------------------------------------- 画面
PAGE = """<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scratch スタジオ招待ツール</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { font-family: "Hiragino Sans","Noto Sans JP",sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }
  .card { max-width:560px; margin:0 auto; background:#1e293b; border:1px solid #334155; border-radius:14px; padding:24px; }
  h1 { font-size:20px; margin:0 0 4px; }
  p.sub { color:#94a3b8; font-size:13px; margin:0 0 20px; }
  label { display:block; font-size:13px; color:#cbd5e1; margin:14px 0 6px; }
  input { width:100%; padding:10px 12px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f1f5f9; font-size:14px; }
  button { margin-top:20px; width:100%; padding:12px; border:0; border-radius:8px; background:#4f46e5; color:#fff; font-size:15px; font-weight:bold; cursor:pointer; }
  button:disabled { background:#475569; cursor:default; }
  .hint { font-size:11px; color:#64748b; margin-top:4px; }
  #box { margin-top:22px; display:none; }
  .bar { height:12px; background:#0f172a; border-radius:6px; overflow:hidden; border:1px solid #334155; }
  .bar > div { height:100%; width:0; background:linear-gradient(90deg,#6366f1,#22d3ee); transition:width .4s; }
  .stats { display:flex; gap:12px; margin:12px 0; font-size:13px; flex-wrap:wrap; }
  .stats b { color:#f8fafc; }
  pre { background:#0f172a; border:1px solid #334155; border-radius:8px; padding:10px; font-size:11px; max-height:220px; overflow:auto; white-space:pre-wrap; margin:0; }
  .err { color:#f87171; font-size:13px; margin-top:10px; white-space:pre-wrap; }
</style>
</head>
<body>
<div class="card">
  <h1>⚡ Scratch スタジオ招待ツール</h1>
  <p class="sub">取得元スタジオのキュレーターを、別のスタジオに招待します（無差別招待NGのユーザーは自動スキップ）。</p>
  <form id="f">
    <label>scratchsessionsid（ログインCookieの値）</label>
    <input id="sid" type="password" autocomplete="off" required>
    <div class="hint">scratch.mit.edu にログインした状態で F12 → アプリケーション → Cookie → scratch.mit.edu の「scratchsessionsid」の値をコピー</div>
    <label>取得元スタジオID</label>
    <input id="src" inputmode="numeric" required>
    <label>招待先スタジオID</label>
    <input id="dst" inputmode="numeric" required>
    <label>招待する人数（半角数字、全員なら all）</label>
    <input id="cnt" value="300">
    <button id="btn" type="submit">招待開始</button>
  </form>
  <div id="err" class="err"></div>
  <div id="box">
    <div class="bar"><div id="barfill"></div></div>
    <div class="stats">
      <span>状態: <b id="phase">-</b></span>
      <span>成功: <b id="ok">0</b> / <b id="goal">?</b></span>
      <span>NG除外: <b id="ng">0</b></span>
      <span>失敗: <b id="fail">0</b></span>
      <span>経過: <b id="el">0</b>秒</span>
    </div>
    <pre id="logp"></pre>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
let timer = null;
$("f").addEventListener("submit", async e => {
  e.preventDefault();
  $("err").textContent = "";
  $("btn").disabled = true;
  try {
    const res = await fetch("/api/start", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({
        sessionid: $("sid").value.trim(),
        source_id: $("src").value.trim(),
        target_id: $("dst").value.trim(),
        count: $("cnt").value.trim()
      })
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "開始できませんでした");
    $("box").style.display = "block";
    if (timer) clearInterval(timer);
    timer = setInterval(() => poll(data.job_id), 900);
  } catch (err) {
    $("err").textContent = err.message;
    $("btn").disabled = false;
  }
});
async function poll(id) {
  try {
    const res = await fetch("/api/status/" + id);
    const j = await res.json();
    if (res.status === 404) { clearInterval(timer); $("btn").disabled = false; return; }
    $("phase").textContent = j.phase || "-";
    $("ok").textContent = j.ok;
    $("goal").textContent = j.goal || "?";
    $("ng").textContent = j.ng_skip;
    $("fail").textContent = j.fail;
    $("el").textContent = j.elapsed;
    $("barfill").style.width = Math.min(100, j.percent || 0) + "%";
    $("logp").textContent = (j.log || []).join("\\n");
    if (j.status !== "running") {
      clearInterval(timer);
      $("btn").disabled = false;
      if (j.error) $("err").textContent = j.error;
    }
  } catch (e) { /* ポーリング失敗は無視 */ }
}
</script>
</body>
</html>"""


if __name__ == "__main__":
    os.makedirs(DATA_DIR, exist_ok=True)
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
