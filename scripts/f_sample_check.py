#!/usr/bin/env python3
"""Controlled F01-F11 business-sample checks through the delegation engine.

Starts local fixture HTTP endpoints and a stub model endpoint, creates a
temporary Vardnox home, runs fixed delegation plans via the CLI, and prints a
JSON report with per-scenario results and capability gaps.
"""

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STATE = {"page2_calls": 0, "model_calls": 0}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, ctype, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, data):
        self._send(status, "application/json", json.dumps(data, ensure_ascii=False).encode())

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        base = f"http://127.0.0.1:{self.server.server_port}"
        if path == "/f01/page1.json":
            self._json(200, [
                {"id": 101, "state": "open", "title": "bug one", "updated_at": "2027-01-01T00:00:00Z"},
                {"id": 102, "state": "open", "title": "bug two", "updated_at": "2027-01-01T00:00:00Z"},
                {"id": 103, "state": "closed", "title": "bug three", "updated_at": "2027-01-01T00:00:00Z"},
                {"id": 104, "state": "open", "title": "PR four", "pull_request": {"url": base + "/pr/4"},
                 "updated_at": "2027-01-01T00:00:00Z"}])
        elif path == "/f01/page2.json":
            STATE["page2_calls"] += 1
            if STATE["page2_calls"] == 1:
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.connection.close()
                return
            self._json(200, [
                {"id": 102, "state": "open", "title": "bug two", "updated_at": "2027-01-01T00:00:00Z"},
                {"id": 105, "state": "open", "title": "bug five reopened", "updated_at": "2027-01-02T00:00:00Z"}])
        elif path == "/f03/ok":
            self._send(200, "text/plain", b"OK-SERVICE")
        elif path == "/f03/503":
            self._send(503, "text/plain", b"Service Unavailable")
        elif path == "/f03/redirect-bad":
            self.send_response(302)
            self.send_header("Location", "http://198.18.0.3/secret")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/f04/ok.html":
            self._send(200, "text/html; charset=utf-8",
                       "<html><head><title>正常页</title></head><body><p>欢迎访问 MARKER-OK</p></body></html>".encode())
        elif path == "/f04/wrong.html":
            self._send(200, "text/html; charset=utf-8",
                       "<html><head><title>错误模板</title></head><body><p>系统维护中</p></body></html>".encode())
        elif path == "/f04/link.html":
            self._send(200, "text/html; charset=utf-8",
                       "<html><head><title>链接页</title></head><body>"
                       "<a href='/f04/missing'>broken link</a></body></html>".encode())
        elif path == "/f04/missing":
            self._send(404, "text/plain", b"missing")
        elif path == "/f04/redirect-ok":
            self.send_response(302)
            self.send_header("Location", "/f04/ok.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/f07/items.json":
            self._json(200, [
                {"url": base + "/f07/a?utm_source=x", "title": "需求A", "date": "2027-01-02", "source": "site1"},
                {"url": base + "/f07/a", "title": "需求A", "date": "2027-01-02", "source": "site1"},
                {"url": base + "/f07/repost", "title": "需求A", "date": "2027-01-03", "source": "site2"},
                {"url": base + "/f07/b", "title": "需求B", "source": "site1"}])
        elif path == "/f09/items.json":
            self._json(200, [
                {"url": base + "/ch/entry1", "title": "渠道X", "source": "dir"},
                {"url": base + "/ch/entry1?spm=abc", "title": "渠道X", "source": "dir"},
                {"url": base + "/ch/entry2", "title": "渠道X", "source": "dir"},
                {"url": base + "/other/entry2", "title": "渠道X", "source": "dir2"},
                {"url": base + "/login-wall", "title": "渠道Y", "source": "dir"}])
        elif path == "/login-wall":
            self._send(200, "text/html; charset=utf-8",
                       "<html><head><title>请登录</title></head><body><p>请先登录后查看内容</p></body></html>".encode())
        elif path == "/f11/v1.json":
            self._json(200, [
                {"key": "rule1", "text": "禁止外链", "checked": "2027-01-01"},
                {"key": "rule2", "text": "允许自荐", "checked": "2027-01-01"}])
        elif path == "/f11/v2.json":
            self._json(200, [
                {"key": "rule1", "text": "允许外链（需标注出处）", "checked": "2027-01-05"},
                {"key": "rule2", "text": "允许自荐", "checked": "2027-01-01"},
                {"key": "rule3", "text": "禁止广告", "checked": "2027-01-05"}])
        elif path == "/f11/v2copy.json":
            self._json(200, [
                {"key": "rule1", "text": "允许外链（需标注出处）", "checked": "2027-01-05"},
                {"key": "rule2", "text": "允许自荐", "checked": "2027-01-01"},
                {"key": "rule3", "text": "禁止广告", "checked": "2027-01-05"}])
        else:
            self._send(404, "text/plain", b"not found")


class ModelStub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        STATE["model_calls"] += 1
        text = json.dumps({"verdict": "needs_review", "note": "stub-model",
                           "evidence": ["E1", "E2"]}, ensure_ascii=False)
        data = json.dumps({"id": "resp_1", "status": "completed",
                           "output": [{"type": "message", "role": "assistant",
                                       "content": [{"type": "output_text", "text": text}]}],
                           "usage": {"total_tokens": 10}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def run_cli(home, args, env, timeout=120):
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(REPO)
    full_env.update(env)
    return subprocess.run([sys.executable, "-m", "vardnox", "--home", str(home), *args],
                          cwd=str(REPO), capture_output=True, text=True, timeout=timeout,
                          env=full_env)


def make_home(root: Path, fixtures: Path, base: str, extra_origins, model_base=None):
    home = root / "home"
    subprocess.run([sys.executable, "-m", "vardnox", "--home", str(home), "init"],
                   cwd=str(REPO), capture_output=True, text=True,
                   env=dict(os.environ, PYTHONPATH=str(REPO)))
    origins = [base, *extra_origins]
    model = ""
    if model_base:
        model = f'''
[[models.candidates]]
alias = "stub"
provider = "p"
model = "stub-model"
credential = "VNX_TEST_KEY"
enabled = true
permission = "auto"
pricing = "free"
data_classes = ["personal", "public"]

[providers.p]
base_url = "{model_base}/v1"
wire_api = "responses"

[quotas."p:VNX_TEST_KEY"]
max_requests = 100
'''
    (home / "config.toml").write_text(f'''execution_enabled = true
timeout_seconds = 60

[harness]
name = "codex"
executable = "codex"

[browser]
enabled = false

[policy]
failure_threshold = 100
daily_call_limit = 100

[delegation]
enabled = true
allowed_roots = [{json.dumps(str(fixtures))}]
max_steps = 15
max_revisions = 0
max_model_calls = 3
max_requests = 50
max_bytes = 2000000
max_items = 500
max_amount = 0
total_timeout_seconds = 120
retry_delays = [1, 1]
allow_network = true
web_endpoints = {json.dumps(origins)}
{model}''', encoding="utf-8")
    return home


def run_plan(home, root, name, plan, inputs=None, env=None):
    plan_path = root / f"{name}.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    args = ["delegate", f"F {name}", "--plan-file", str(plan_path)]
    for key, value in (inputs or {}).items():
        args += ["--input", f"{key}={value}"]
    env = env or {}
    out = run_cli(home, args, env)
    try:
        submitted = json.loads(out.stdout)
    except ValueError:
        return {"error": (out.stdout + out.stderr)[-300:]}
    run_cli(home, ["work", "--execute", "--once"], env)
    db = sqlite3.connect(str(home / "tasks/state.sqlite3"))
    db.row_factory = sqlite3.Row
    for _ in range(15):
        task = dict(db.execute("SELECT * FROM tasks WHERE run_id=? ORDER BY id DESC LIMIT 1",
                               (submitted["run_id"],)).fetchone())
        if task["status"] in ("succeeded", "failed", "cancelled", "interrupted"):
            break
        time.sleep(1)
        db.close()
        run_cli(home, ["work", "--execute", "--once"], env)
        db = sqlite3.connect(str(home / "tasks/state.sqlite3"))
        db.row_factory = sqlite3.Row
    run = db.execute("SELECT status,error_code,result FROM runs WHERE id=?",
                     (submitted["run_id"],)).fetchone()
    steps = {}
    for row in db.execute("SELECT step_id,status,error_code,attempts,result FROM run_steps "
                          "WHERE run_id=? ORDER BY id", (submitted["run_id"],)):
        steps[row["step_id"]] = {"status": row["status"], "error_code": row["error_code"],
                                 "attempts": row["attempts"],
                                 "result": json.loads(row["result"]) if row["result"] else None}
    db.close()
    contract = json.loads(run["result"]) if run and run["result"] else None
    return {"task_status": task["status"], "task_error": task["error_code"],
            "run_status": run["status"] if run else None, "error_code": run["error_code"] if run else None,
            "steps": steps, "contract": contract}


def main():
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name).resolve()
    fixtures = root / "fixtures"
    fixtures.mkdir()
    fixture_server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    base = f"http://127.0.0.1:{fixture_server.server_port}"
    threading.Thread(target=fixture_server.serve_forever, daemon=True).start()
    model_server = ThreadingHTTPServer(("127.0.0.1", 0), ModelStub)
    model_base = f"http://127.0.0.1:{model_server.server_port}"
    threading.Thread(target=model_server.serve_forever, daemon=True).start()
    refused = f"http://127.0.0.1:{closed_port()}"
    report = {}

    home = make_home(root / "main", fixtures, base, [refused], model_base=model_base)
    env = {"VNX_TEST_KEY": "synthetic-key"}

    # F01 GitHub issue incremental (partial: no merge/filter capability)
    prev = fixtures / "f01_prev.json"
    prev.write_text(json.dumps([
        {"id": 101, "state": "open", "title": "bug one", "updated_at": "2027-01-01T00:00:00Z"},
        {"id": 103, "state": "closed", "title": "bug three", "updated_at": "2027-01-01T00:00:00Z"}]))
    plan = {"revision": 1, "steps": [
        {"id": "p1", "cap": "web.fetch@1", "url": base + "/f01/page1.json"},
        {"id": "parse1", "cap": "json.parse@1", "text": "step:p1"},
        {"id": "p2", "cap": "web.fetch@1", "url": base + "/f01/page2.json"},
        {"id": "parse2", "cap": "json.parse@1", "text": "step:p2"},
        {"id": "prevread", "cap": "file.read@1", "input": "ref:prev"},
        {"id": "prevparse", "cap": "json.parse@1", "text": "step:prevread"},
        {"id": "diff1", "cap": "data.diff@1", "current": "step:parse1", "previous": "step:prevparse"},
        {"id": "diff2", "cap": "data.diff@1", "current": "step:parse2", "previous": "step:prevparse"}],
        "checks": []}
    res = run_plan(home, root, "f01", plan, {"prev": str(prev)}, env)
    d1 = res["steps"].get("diff1", {}).get("result") or {}
    d2 = res["steps"].get("diff2", {}).get("result") or {}
    report["F01"] = {
        "status": "PARTIAL",
        "checks": {
            "task_status": res["task_status"],
            "task_error": res.get("task_error"), "run_status": res.get("run_status"),
            "error_code": res.get("error_code"),
            "page2_attempts": res["steps"].get("p2", {}).get("attempts"),
            "page2_recovered": res["steps"].get("p2", {}).get("status") == "succeeded",
            "diff_page1_counts": d1.get("counts"),
            "diff_page2_counts": d2.get("counts"),
            "pr_included": any(i.get("id") == 104 for i in d1.get("added", [])),
        },
        "gaps": ["无列表合并/拼接能力：两页结果无法合成一份当前快照，分页水位仅能逐页对比",
                 "无字段过滤能力：PR 条目（pull_request）无法确定性排除",
                 "跨页重复 ID 仅在各页内解析，未做合并去重"]}

    # F03 site availability (partial)
    plan = {"revision": 1, "steps": [
        {"id": "ok", "cap": "web.fetch@1", "url": base + "/f03/ok"},
        {"id": "bad", "cap": "web.fetch@1", "url": base + "/f03/503"}], "checks": []}
    res = run_plan(home, root, "f03a", plan, None, env)
    ok = res["steps"].get("ok", {}).get("result") or {}
    bad = res["steps"].get("bad", {}).get("result") or {}
    plan = {"revision": 1, "steps": [{"id": "r", "cap": "web.fetch@1",
                                      "url": base + "/f03/redirect-bad"}], "checks": []}
    redirect = run_plan(home, root, "f03b", plan, None, env)
    plan = {"revision": 1, "steps": [{"id": "r", "cap": "web.fetch@1", "url": refused + "/"}],
            "checks": []}
    refused_res = run_plan(home, root, "f03c", plan, None, env)
    report["F03"] = {
        "status": "PARTIAL",
        "checks": {
            "ok_status": ok.get("status"), "ok_duration_ms_present": isinstance(ok.get("duration_ms"), int),
            "503_status": bad.get("status"),
            "redirect_forbidden_error": redirect["error_code"],
            "refused_error": refused_res["error_code"],
            "refused_attempts": refused_res["steps"].get("r", {}).get("attempts"),
        },
        "gaps": ["超时与证书失败未用真实网络复现（需慢响应/自签证书样本）",
                 "异常/恢复通知与基线需周期规则窗口，本样本未跑规则窗口"]}

    # F04 content health (partial)
    plan = {"revision": 1, "steps": [
        {"id": "ok", "cap": "web.fetch@1", "url": base + "/f04/ok.html"},
        {"id": "wrong", "cap": "web.fetch@1", "url": base + "/f04/wrong.html"},
        {"id": "link", "cap": "web.fetch@1", "url": base + "/f04/link.html"},
        {"id": "missing", "cap": "web.fetch@1", "url": base + "/f04/missing"},
        {"id": "redir", "cap": "web.fetch@1", "url": base + "/f04/redirect-ok"}], "checks": []}
    res = run_plan(home, root, "f04", plan, None, env)
    steps = res["steps"]
    report["F04"] = {
        "status": "PARTIAL",
        "checks": {
            "ok_has_marker": "MARKER-OK" in ((steps.get("ok", {}).get("result") or {}).get("text") or ""),
            "wrong_status": (steps.get("wrong", {}).get("result") or {}).get("status"),
            "wrong_lacks_marker": "MARKER-OK" not in ((steps.get("wrong", {}).get("result") or {}).get("text") or ""),
            "missing_status": (steps.get("missing", {}).get("result") or {}).get("status"),
            "redirect_final_url": (steps.get("redir", {}).get("result") or {}).get("url"),
            "redirect_count": len((steps.get("redir", {}).get("result") or {}).get("redirects", [])),
        },
        "gaps": ["无“期望标记包含/缺失”检查能力：需模型或新增检查能力",
                 "web.fetch 不提取页面链接：相对链接 404 需逐条另抓；web.browse 才有 links",
                 "页面限额用尽未在样本内触达"]}

    # F07 demand collection (partial)
    plan = {"revision": 1, "steps": [
        {"id": "src", "cap": "web.fetch@1", "url": base + "/f07/items.json"},
        {"id": "parse", "cap": "json.parse@1", "text": "step:src"},
        {"id": "dedupe", "cap": "data.dedupe@1", "items": "step:parse"}], "checks": []}
    res = run_plan(home, root, "f07", plan, None, env)
    ded = res["steps"].get("dedupe", {}).get("result") or {}
    items = ded.get("items", [])
    report["F07"] = {
        "status": "PARTIAL",
        "checks": {
            "task_status": res["task_status"],
            "count_before": (res["steps"].get("parse", {}).get("result") or {}).get("count"),
            "count_after": ded.get("count"),
            "tracking_merged": any(len(i.get("original_urls", [])) >= 2 for i in items),
            "missing_date_preserved": any(i.get("title") == "需求B" and "date" not in i for i in items),
            "repost_not_merged": sum(1 for i in items if i.get("title") == "需求A") >= 2,
        },
        "gaps": ["转载去重：不同 URL 同标题内容未合并（无内容指纹/转载判定能力）",
                 "日期缺失未补写（符合预期），但“不确定日期”标注需模型或新字段"]}

    # F08 screening with stub model and model-unavailable branch
    plan = {"revision": 1, "steps": [
        {"id": "src", "cap": "web.fetch@1", "url": base + "/f07/items.json"},
        {"id": "parse", "cap": "json.parse@1", "text": "step:src"},
        {"id": "dedupe", "cap": "data.dedupe@1", "items": "step:parse"},
        {"id": "analyze", "cap": "model.analyze@1", "prompt": "初筛并给出证据",
         "input": "step:dedupe"}], "checks": []}
    calls_before = STATE["model_calls"]
    res = run_plan(home, root, "f08", plan, None, env)
    analyze = res["steps"].get("analyze", {}).get("result") or {}
    report["F08"] = {"status": "PARTIAL", "checks": {
        "task_status": res["task_status"],
        "model_calls": STATE["model_calls"] - calls_before,
        "analyze_text_has_stub": "stub-model" in (analyze.get("text") or ""),
        "model_name": analyze.get("model"),
    }, "gaps": ["真实模型判断质量（正反证据、无依据评分）未验证，仅替身模型验证管线"]}
    no_key_home = make_home(root / "nokey", fixtures, base, [refused], model_base=model_base)
    res2 = run_plan(no_key_home, root, "f08-nokey", plan, None, {})
    contract = res2["contract"] or {}
    report["F08"]["checks"].update({
        "no_model_run_status": res2["run_status"],
        "no_model_collection_kept": res2["steps"].get("dedupe", {}).get("status") == "succeeded",
        "no_model_analyze_failed": res2["steps"].get("analyze", {}).get("status") == "failed",
        "no_model_evidence_count": len(contract.get("evidence") or []),
        "no_model_error_code": res2["error_code"],
    })

    # F09 channel discovery (partial)
    plan = {"revision": 1, "steps": [
        {"id": "src", "cap": "web.fetch@1", "url": base + "/f09/items.json"},
        {"id": "parse", "cap": "json.parse@1", "text": "step:src"},
        {"id": "dedupe", "cap": "data.dedupe@1", "items": "step:parse"},
        {"id": "login", "cap": "web.fetch@1", "url": base + "/login-wall"}], "checks": []}
    res = run_plan(home, root, "f09", plan, None, env)
    ded = res["steps"].get("dedupe", {}).get("result") or {}
    login = res["steps"].get("login", {}).get("result") or {}
    report["F09"] = {
        "status": "PARTIAL",
        "checks": {
            "task_status": res["task_status"],
            "count_after": ded.get("count"),
            "entry_tracking_merged": any(len(i.get("original_urls", [])) >= 2 for i in ded.get("items", [])),
            "same_name_other_site_kept": sum(1 for i in ded.get("items", []) if i.get("title") == "渠道X") >= 2,
            "login_wall_status": login.get("status"),
        },
        "gaps": ["同渠道不同入口（不同路径）未合并：无渠道归并/判定能力",
                 "登录墙识别仅 web.browse 返回 login_required；web.fetch 仅返回 200 页面文本",
                 "隐藏写入链接检测需链接提取与判定能力（web.browse 有 links，未做写入分类）"]}

    # F11 channel rule change tracking (partial)
    plan = {"revision": 1, "steps": [
        {"id": "v1", "cap": "web.fetch@1", "url": base + "/f11/v1.json"},
        {"id": "p1", "cap": "json.parse@1", "text": "step:v1"},
        {"id": "v2", "cap": "web.fetch@1", "url": base + "/f11/v2.json"},
        {"id": "p2", "cap": "json.parse@1", "text": "step:v2"},
        {"id": "diff", "cap": "data.diff@1", "current": "step:p2", "previous": "step:p1", "key": "key"}],
        "checks": []}
    res = run_plan(home, root, "f11a", plan, None, env)
    diff = res["steps"].get("diff", {}).get("result") or {}
    plan_same = {"revision": 1, "steps": [
        {"id": "v1", "cap": "web.fetch@1", "url": base + "/f11/v2.json"},
        {"id": "p1", "cap": "json.parse@1", "text": "step:v1"},
        {"id": "v2", "cap": "web.fetch@1", "url": base + "/f11/v2copy.json"},
        {"id": "p2", "cap": "json.parse@1", "text": "step:v2"},
        {"id": "diff", "cap": "data.diff@1", "current": "step:p2", "previous": "step:p1", "key": "key"}],
        "checks": []}
    res_same = run_plan(home, root, "f11b", plan_same, None, env)
    diff_same = res_same["steps"].get("diff", {}).get("result") or {}
    report["F11"] = {
        "status": "PARTIAL",
        "checks": {
            "task_status": res["task_status"],
            "step_statuses": {k: (v["status"], v["error_code"]) for k, v in res["steps"].items()},
            "changed_counts": diff.get("counts"),
            "changed_any": diff.get("changed_any"),
            "same_snapshot_changed_any": diff_same.get("changed_any"),
            "same_snapshot_counts": diff_same.get("counts"),
        },
        "gaps": ["临时失败不清基线、恢复不重复提醒需周期规则窗口（委派基线逻辑已有离线单测，本样本未跑）"]}

    # Scenarios blocked by missing deterministic capabilities / live state access
    report["F02"] = {"status": "BLOCKED", "gaps": [
        "需按目标提交与最新尝试筛选检查归属（过滤/选择/分组能力缺失）",
        "web.fetch 不带凭据：GitHub 私有仓库或受限 API 不可用（仅公开接口）"]}
    report["F05"] = {"status": "BLOCKED", "gaps": [
        "需数值比较与阈值告警（≤ 阈值）能力，现有目录无比较/算术能力且要求零模型调用",
        "本地账本不在委派可读根内（仅允许根文件）"]}
    report["F06"] = {"status": "BLOCKED", "gaps": [
        "需读取运行库中的配置/尝试/冷却状态；委派能力只能读允许根内文件，需导出快照或本地状态能力"]}
    report["F10"] = {"status": "PARTIAL", "checks": {
        "note": "规则分类/冲突判定依赖模型分析；替身模型仅验证管线，真实判断未验证",
        "fixture_pages": ["官方禁止", "条件允许", "第三方声称允许", "规则冲突", "缺页404"]},
        "gaps": ["未接真实模型做规则分类；冲突/缺失的“待核实”输出未验证"]}

    fixture_server.shutdown()
    model_server.shutdown()
    tmp.cleanup()
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
