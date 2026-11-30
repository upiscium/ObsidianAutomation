"""Loopback-only, read-only ObsidianAutomation status dashboard (experimental).

No login because the listener is loopback only; not a public administration server.
No mutating method or arbitrary service/unit name is accepted.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Sequence

from .admin_status import aggregate_status
from .admin_ai_status import load_ai_health
from .admin_cleanup_status import load_cleanup_status
from .cleanup_status_path import unprivileged_uid, valid_source

HTML = """<!doctype html>
<html lang="ja">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>ObsidianAutomation | Status</title>
  <link rel="stylesheet" href="/static/style.css">
  <script defer src="/static/app.js"></script>
</head>
<body>
  <main class="frame">
    <header>
      <div><p class="eyebrow">OBSIDIAN AUTOMATION</p>
        <h1>サービスの稼働状況</h1>
        <p class="desc">読み取り専用の管理Dashboard（試作版）</p></div>
      <button id="refresh" type="button">状態を更新</button>
    </header>
    <section aria-label="システムの説明" class="notice">
      <strong>Observation only</strong>
      <span>この画面からサービスの起動・停止やVaultへの書き込みはできません。</span>
    </section>
    <div class="summary">
      <span id="updated" aria-live="polite">状態を取得しています…</span>
      <span id="count">—</span>
    </div>
    <section id="pipeline" class="pipeline" aria-label="AI Pipeline" aria-live="polite">
      <h2>AI Pipeline</h2>
      <p id="pipeline-summary">AIの運用状況を取得しています…</p>
      <div id="pipeline-details" class="pipeline-details"></div>
    </section>
    <section id="cleanup-status" class="pipeline" aria-label="拒否世代の削除状況" aria-live="polite">
      <h2>拒否世代の削除状況</h2>
      <p id="cleanup-summary">記録を確認しています…</p>
      <p id="cleanup-asof">観測日時: 未確認</p>
      <div id="cleanup-cases" class="cards"></div>
      <p>削除ジャーナルの観測時点の記録です。この画面から削除・再送・照合は行いません。通常のValidation棄却は障害ではなく、人による確認操作も不要です。</p>
    </section>
    <section id="services" class="cards" aria-label="サービス一覧" aria-live="polite"></section>
    <p id="error" class="error" role="status"></p>
    <footer>サービスの状態はsystemdの直近の観測結果です。削除の完了やVaultの完全性を証明するものではありません。</footer>
  </main>
</body>
</html>
"""

CSS = """
:root { color-scheme: light dark; font: 15px/1.6 system-ui, -apple-system, sans-serif;
  --bg:#f7f8fb; --surface:#ffffff; --ink:#182536; --muted:#5c6979;
  --border:#dce2e9; --accent:#315cb5; --focus:#3169db }
@media (prefers-color-scheme: dark) { :root { --bg:#111820; --surface:#1a2632; --ink:#f1f5fa;
  --muted:#b2becd; --border:#344455; --accent:#8dacff; --focus:#8dacff } }
* { box-sizing: border-box }
body { background:var(--bg); color:var(--ink); margin:0 }
.frame { max-width:1080px; padding:40px 22px; margin:auto }
header { display:flex; justify-content:space-between; align-items:center; gap:24px }
h1 { font-size:clamp(1.5rem, 4vw, 2.15rem); letter-spacing:-.04em; margin:.1em 0 .2em }
.eyebrow { color:var(--accent); font-weight:750; letter-spacing:.12em; font-size:.73rem; margin:0 }
.desc,.summary,footer { color:var(--muted) }
.desc { margin:.15em 0 }
button { background:var(--accent); color:var(--bg); border:0; padding:9px 16px; border-radius:9px;
  font:inherit; font-weight:700; cursor:pointer; white-space:nowrap }
button:focus-visible { outline:3px solid var(--focus); outline-offset:3px }
button:disabled { opacity:.55; cursor:wait }
.notice { background:var(--surface); border:1px solid var(--border); border-left:4px solid var(--accent);
  border-radius:10px; padding:13px 16px; display:flex; gap:16px; margin:26px 0 22px; flex-wrap:wrap }
.summary { display:flex; justify-content:space-between; gap:12px; margin:0 0 15px }
.pipeline { background:var(--surface); border:1px solid var(--border); border-radius:14px;
  padding:18px 19px; margin:0 0 16px }
.pipeline h2 { margin:0; font-size:1.1rem }
.pipeline p { color:var(--muted); margin:5px 0 12px }
.pipeline-details { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:8px 18px }
.metric { display:flex; flex-direction:column; font-size:.82rem; color:var(--muted) }
.metric strong { font-size:1.08rem; color:var(--ink) }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:16px }
.card { background:var(--surface); border:1px solid var(--border); border-radius:14px;
  padding:18px 19px; min-height:168px }
.card h2 { margin:0; font-size:1.08rem }
.card .small { font-size:.81rem; color:var(--muted); margin-top:8px; overflow-wrap:anywhere }
.headline { display:flex; justify-content:space-between; align-items:center; gap:8px }
.state { padding:3px 9px; border:1px solid var(--border); border-radius:999px;
  color:var(--muted); white-space:nowrap; font-size:.73rem; font-weight:700 }
.state[data-health="healthy"] { color:#2e9164 }
.state[data-health="failed"] { color:#cf5b51 }
.state[data-health="paused"] { color:#a77d2d }
.rowline { display:flex; justify-content:space-between; gap:12px; font-size:.88rem; margin-top:12px }
.rowline .value { color:var(--muted); text-align:right }
.error { color:#cb4545; min-height:1.5em }
footer { margin-top:32px; font-size:.78rem }
@media (max-width:620px) { .frame { padding:26px 14px } header { align-items:start; flex-direction:column }
  button { width:100% } .notice { margin-top:18px } }
"""

JS = """
"use strict";
const labels = {
  healthy:"正常", failed:"異常", paused:"一時停止", unknown:"未確認",
  unverified:"未検証", scheduled:"待機中", triggering:"起動処理中",
  not_installed:"未導入", blocked:"ブロック", stopped:"停止",
  no_next_run:"次回未設定", running:"実行中", succeeded:"直近成功",
  not_observed:"実行記録なし", fresh:"最新", stale:"古い状態", unavailable:"未取得",
  invalid:"不正な状態", ok:"Pre-reviewの既知障害なし",
  warning:"Pre-review失敗・再試行待ち", critical:"Pre-review障害",
  observed_success:"直近成功（鮮度未検証）"
};
const $ = (id) => document.getElementById(id);
const stateText = (value) => labels[value] || "不明";
function line(name, value) {
  const row = document.createElement("div");
  row.className = "rowline";
  const label = document.createElement("span");
  label.textContent = name;
  const content = document.createElement("span");
  content.className = "value";
  content.textContent = stateText(value);
  row.append(label, content);
  return row;
}
function card(service) {
  const box = document.createElement("article");
  box.className = "card";
  const top = document.createElement("div");
  top.className = "headline";
  const title = document.createElement("h2");
  title.textContent = service.label;
  const status = document.createElement("span");
  status.className = "state";
  status.dataset.health = service.health;
  status.textContent = stateText(service.health);
  top.append(title, status);
  const name = document.createElement("div");
  name.className = "small";
  name.textContent = service.id;
  box.append(top, name, line("定期実行", service.schedule), line("直近の実行", service.latest_execution));
  return box;
}
function renderAi(p) {
  if (!p || !["fresh","stale","unavailable","invalid"].includes(p.freshness)) {
    throw Error("invalid_ai_projection");
  }
  $("pipeline-summary").textContent = p.freshness === "fresh"
    ? "Pipeline: " + stateText(p.health)
    : "Pipeline: " + stateText(p.freshness) + "（現在の状態は未確認）";
  const value = (v) => Number.isSafeInteger(v) && v >= 0 ? String(v) : "—";
  const metric = (name, v) => {
    const box = document.createElement("div");
    box.className = "metric";
    const label = document.createElement("span");
    label.textContent = name;
    const strong = document.createElement("strong");
    strong.textContent = v;
    box.append(label, strong);
    return box;
  };
  $("pipeline-details").replaceChildren(
    metric("Review待ち", value(p.review_count)),
    metric("要対応エラー", value(p.operational_failures)),
    metric("失敗・再試行待ち（予算未確認）", value(p.pending_retry_failures)),
    metric("Validation棄却（正常）", value(p.deterministic_rejections)),
    metric("Backpressure", p.backpressure === null ? "—" : p.backpressure === true ? "有効" : "無効"),
    metric("観測経過", p.age_seconds === null ? "—" : value(p.age_seconds) + "秒"),
  );
  const knownIncidents = {
    blocked_generations: "Blocked",
    retry_exhausted_generations: "Retry exhausted",
    retryable_failure_pending: "失敗後の再試行待ち"
  };
  const incidents = p.freshness === "fresh" && Array.isArray(p.incidents)
    ? p.incidents : [];
  for (const incident of incidents.slice(0, 3)) {
    if (!Object.hasOwn(knownIncidents, incident.code)) continue;
    $("pipeline-details").append(
      metric(knownIncidents[incident.code], value(incident.affected))
    );
  }
}
async function refresh() {
  $("error").textContent = "";
  try {
    const response = await fetch("/api/v1/status", {cache:"no-store", credentials:"same-origin"});
    if (!response.ok) throw Error("server");
    const data = await response.json();
    if (data.version !== 1 || !Array.isArray(data.services)) throw Error("schema");
    renderAi(data.ai_pipeline);
    $("services").replaceChildren(...data.services.map(card));
    $("updated").textContent = "観測日時: " + data.generated_at;
    $("count").textContent = data.services.length + " services";
  } catch {
    // Previous observations must never remain visible as current on errors.
    $("services").replaceChildren();
    $("pipeline-details").replaceChildren();
    $("pipeline-summary").textContent = "Pipeline: 現在の状態は未確認";
    $("updated").textContent = "観測失敗";
    $("count").textContent = "—";
    $("error").textContent = "状態を取得できませんでした。サーバー側の設定を確認してください。";
  }
}
const cleanupStates = {
  not_attempted:"未試行", reply_missing:"応答記録なし・照合待ち",
  response_unknown:"応答不明・照合待ち", http_uncertain:"応答だけでは不在未確認・照合待ち",
  awaiting_readback:"応答確認済み・不在の読戻し待ち", conflict_412:"競合停止（HTTP 412）",
  refused_http:"削除停止（不在未確認）", absent_after_ack:"応答確認後に不在",
  absent_after_uncertain:"不確定応答後に不在"
};
const cleanupStages = {input:"Input",context:"Context",generation:"Generation",validation:"Validation"};
const cleanupHolds = {target_reappeared:"対象が再出現",ack_not_absent:"応答後も対象あり",
  content_changed:"内容変更",etag_changed:"ETag変更",unexpected_absence:"予期しない不在"};
function renderCleanup(data) {
  const fresh = ["fresh","stale","unavailable","invalid","disabled"].includes(data?.freshness);
  const coverage = ["complete","partial","unknown"].includes(data?.coverage);
  if (!fresh || !coverage || !Array.isArray(data.cases) || data.cases.length > 32
      || !(data.observed_at === null || typeof data.observed_at === "string")) throw Error("schema");
  const coverageText = {complete:"全記録を確認（削除状況の完了を示すものではありません）",
    partial:"一部のみ確認（未確認の対象あり）",unknown:"網羅性未確認"};
  $("cleanup-summary").textContent = data.freshness === "disabled"
    ? "観測は無効です（操作はありません）"
    : data.freshness !== "fresh" || data.coverage === "unknown"
      ? "現在の状態は未確認: " + stateText(data.freshness) + " / " + coverageText[data.coverage]
      : data.coverage === "complete" && !data.cases.length
        ? "観測した範囲に削除ジャーナルはありません" : coverageText[data.coverage];
  $("cleanup-asof").textContent = "観測日時: " + (data.observed_at || "未確認");
  const cards = (data.freshness === "fresh" && data.coverage !== "unknown" ? data.cases : []).map(c => {
    if (typeof c.generation_id !== "string" || !/^[a-f0-9]{64}$/.test(c.generation_id)
        || !(c.targets === null && data.coverage === "partial" || Array.isArray(c.targets))) throw Error("case");
    const box = document.createElement("article"); box.className = "card";
    const id = document.createElement("h2"); id.textContent = c.generation_id; box.append(id);
    if (c.targets === null) { const p=document.createElement("p"); p.textContent="対象別の記録を検証できません"; box.append(p); }
    else {
      if (c.targets.length !== 4) throw Error("targets");
      for (const [i,t] of c.targets.entries()) {
        if (t.stage !== Object.keys(cleanupStages)[i] || !Number.isInteger(t.attempt) || t.attempt<0 || t.attempt>2
          || !Object.hasOwn(cleanupStates,t.state) || !(t.http_status===null || Number.isInteger(t.http_status) && t.http_status>=200 && t.http_status<=599)
          || !(t.hold===null || Object.hasOwn(cleanupHolds,t.hold))) throw Error("target");
        const p=document.createElement("p");
        p.textContent=cleanupStages[t.stage]+" / 試行 "+t.attempt+" / "+cleanupStates[t.state]
          +(t.http_status===null || t.state==="conflict_412"?"":" / HTTP "+t.http_status)
          +(t.hold===null?"":" / 削除停止: "+cleanupHolds[t.hold]);
        if (t.state === "absent_after_uncertain") p.textContent += "（不在の原因・帰属は未確認）";
        if (t.state === "response_unknown" || t.state === "reply_missing") p.textContent += "（再試行中ではありません）";
        box.append(p);
      }
    }
    return box;
  });
  $("cleanup-cases").replaceChildren(...cards);
}
async function cleanupRefresh() {
  try {
    const r=await fetch("/api/v1/cleanup-status",{cache:"no-store",credentials:"same-origin"});
    if (!r.ok) throw Error("unavailable");
    const d=await r.json();
    renderCleanup(d);
  } catch {
    $("cleanup-cases").replaceChildren();
    $("cleanup-summary").textContent="記録を取得できません（現在の状態は未確認）";
    $("cleanup-asof").textContent="観測日時: 未確認";
  }
}
async function refreshAll() {
  if ($("refresh").disabled) return;
  $("refresh").disabled = true;
  try { await Promise.allSettled([refresh(), cleanupRefresh()]); }
  finally { $("refresh").disabled = false; }
}
$("refresh").addEventListener("click", refreshAll);
refreshAll();
"""

Observer = Callable[[], list[dict[str, object]]]
AIObserver = Callable[[], dict[str, object]]


class Handler(BaseHTTPRequestHandler):
    server_version = "ObsidianStatus/0.1"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:
        # Never log a browser URL, user input, exception, or systemd data.
        return

    def _reply(self, status: int, body: bytes = b"", mime: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _origin_allowed(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        received_hosts = self.headers.get_all("Host", [])
        received_origins = self.headers.get_all("Origin", [])
        if len(received_hosts) != 1 or len(received_origins) > 1:
            return False
        origin = received_origins[0] if received_origins else None
        return (received_hosts[0] in hosts and (
            origin is None or origin in {f"http://{host}" for host in hosts}
        ))

    def do_GET(self) -> None:
        if not self._origin_allowed():
            self._reply(403, b"Forbidden")
            return
        if self.path == "/":
            self._reply(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/static/style.css":
            self._reply(200, CSS.encode("utf-8"), "text/css; charset=utf-8")
        elif self.path == "/static/app.js":
            self._reply(200, JS.encode("utf-8"), "text/javascript; charset=utf-8")
        elif self.path == "/api/v1/status":
            try:
                services = self.server.observer()
                ai_pipeline = self.server.ai_observer()
            except Exception:
                self._reply(503, b'{"error":"status_unavailable"}', "application/json")
                return
            data = json.dumps({
                "version": 1, "authority": "observation_only",
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "services": services,
                "ai_pipeline": ai_pipeline,
                "actions": {"start": False, "stop": False, "trigger": False},
            }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            self._reply(200, data, "application/json; charset=utf-8")
        elif self.path == "/api/v1/cleanup-status":
            try:
                data = load_cleanup_status(
                    path=self.server.cleanup_status_file,
                    sync_uid=self.server.cleanup_sync_uid,
                )
                body = json.dumps(data, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8")
                self._reply(200, body, "application/json; charset=utf-8")
            except Exception:
                self._reply(503, b'{"freshness":"unavailable","coverage":"unknown","observed_at":null,"cases":[]}',
                            "application/json; charset=utf-8")
        else:
            self._reply(404, b"Not found")

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        self._reply(405, b"Method not allowed")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST
    do_OPTIONS = do_POST


def make_server(
    *, port: int = 8370,
    observer: Observer = aggregate_status,
    ai_observer: AIObserver = load_ai_health,
    cleanup_status_file: Path | None = None,
    cleanup_sync_uid: int | None = None,
) -> ThreadingHTTPServer:
    if not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be between 0 and 65535")
    if (cleanup_status_file is None) != (cleanup_sync_uid is None):
        raise ValueError("cleanup status file and sync uid must be paired")
    if cleanup_status_file is not None:
        if not valid_source(cleanup_status_file, cleanup_sync_uid):
            raise ValueError("cleanup status requires a fixed absolute snapshot path and non-root Sync uid")
        if unprivileged_uid() == cleanup_sync_uid:
            raise ValueError("Dashboard must not run as Sync")
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.observer = observer
    server.ai_observer = ai_observer
    server.cleanup_status_file = cleanup_status_file
    server.cleanup_sync_uid = cleanup_sync_uid
    server.daemon_threads = True
    return server


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Experimental read-only localhost status dashboard")
    parser.add_argument("--port", type=int, default=8370)
    parser.add_argument("--cleanup-status-file", type=Path)
    parser.add_argument("--cleanup-sync-uid", type=int)
    args = parser.parse_args(argv)
    if (args.cleanup_status_file is None) != (args.cleanup_sync_uid is None):
        parser.error("--cleanup-status-file and --cleanup-sync-uid must be provided together")
    try:
        server = make_server(port=args.port, cleanup_status_file=args.cleanup_status_file,
                             cleanup_sync_uid=args.cleanup_sync_uid)
    except ValueError as exc:
        parser.error(str(exc))
    with server:
        server.serve_forever(poll_interval=0.25)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
