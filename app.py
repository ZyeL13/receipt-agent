"""Receipt Agent web app: claim intake -> GitHub evidence -> verdict.

Runs on the Sprite. All third-party calls go through the Sprites
connector gateway (sprite.internal); no API keys live on this machine.
Verdicts are deterministic (receipt_agent.evaluate). Box archives the
evidence pack; Pinecone duplicate memory is Gate 3.
"""
from __future__ import annotations

import html
import json
import os
import re
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote

from receipt_agent import Ledger, evaluate

BASE = Path(__file__).resolve().parent
LEDGER = Ledger(BASE / "data" / "ledger.jsonl")
GATEWAY = "http://sprite.internal/v1/gateway"
PORT = int(os.environ.get("PORT", "8080"))

_cache: dict[str, str] = {}


def gateway_base(provider: str) -> str | None:
    """Discover the connected connector's gateway URL for a provider."""
    if provider in _cache:
        return _cache[provider]
    try:
        with urllib.request.urlopen(f"{GATEWAY}/list?provider={provider}", timeout=10) as r:
            data = json.load(r)
    except Exception:
        return None
    for conn in data.get("connections", []):
        if conn.get("provider") != provider:
            continue
        base = conn.get("gateway_base_url")
        if base:
            _cache[provider] = base.rstrip("/")
            return _cache[provider]
    return None


def gw_get(provider: str, path: str):
    base = gateway_base(provider)
    if not base:
        return None, "connector not connected"
    req = urllib.request.Request(base + path, headers={
        "Accept": "application/json", "User-Agent": "receipt-agent/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001 - surface as evidence gap
        return None, str(e)


def fetch_evidence(repo: str, ref: str) -> dict:
    """repo = owner/name; ref = PR number or commit SHA."""
    ev: dict = {"repo": repo, "ref": ref}
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
        ev["error"] = "repo must look like owner/name"
        return ev
    sha = None
    if ref.isdigit():
        pr, err = gw_get("github", f"/repos/{repo}/pulls/{ref}")
        if pr:
            ev["pr_state"] = pr.get("state")
            ev["pr_merged"] = bool(pr.get("merged"))
            ev["pr_title"] = pr.get("title")
            sha = (pr.get("head") or {}).get("sha")
            ev["commit_exists"] = bool(sha)
        else:
            ev["error"] = f"PR fetch failed: {err}"
            ev["commit_exists"] = False
    elif re.fullmatch(r"[0-9a-fA-F]{7,40}", ref or ""):
        commit, err = gw_get("github", f"/repos/{repo}/commits/{ref}")
        ev["commit_exists"] = bool(commit)
        if commit:
            sha = commit.get("sha")
            ev["commit_message"] = (commit.get("commit") or {}).get("message", "")[:200]
        else:
            ev["error"] = f"commit fetch failed: {err}"
    else:
        ev["error"] = "ref must be a PR number or commit SHA"
        return ev
    if sha:
        ev["sha"] = sha
        runs, err = gw_get("github", f"/repos/{repo}/commits/{sha}/check-runs")
        if runs is not None:
            ev["check_runs"] = [
                {"name": r.get("name"), "conclusion": r.get("conclusion"),
                 "status": r.get("status")}
                for r in runs.get("check_runs", [])
            ]
        else:
            ev["check_runs_error"] = err
    return ev


def archive_to_box(entry: dict) -> dict:
    """Upload evidence pack JSON to Box root via connector gateway."""
    base = gateway_base("box")
    if not base:
        return {"archived": False, "error": "box connector not connected"}
    name = f"receipt-{entry['id']}.json"
    boundary = "----receiptagent"
    payload = json.dumps(entry, indent=2).encode()
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"attributes\"\r\n\r\n"
        f"{json.dumps({'name': name, 'parent': {'id': '0'}})}\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
        "Content-Type: application/json\r\n\r\n"
    ).encode() + payload + f"\r\n--{boundary}--\r\n".encode()
    # Connector usage_snippet: upload goes to /upload/files/content.
    req = urllib.request.Request(
        base + "/upload/files/content", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        entries = data.get("entries") or [{}]
        return {"archived": True, "box_file_id": entries[0].get("id"), "name": name}
    except urllib.error.HTTPError as e:
        return {"archived": False, "error": f"HTTP {e.code}: {e.read()[:200]!r}"}
    except Exception as e:  # noqa: BLE001
        return {"archived": False, "error": str(e)}


def _pinecone(method: str, path: str, body: bytes, ctype: str = "application/json"):
    base = gateway_base("pinecone")
    if not base:
        return None, "pinecone connector not connected"
    req = urllib.request.Request(
        base + f"/indexes/receipt-memory/records/namespaces/__default__/{path}",
        data=body, method=method,
        headers={"Content-Type": ctype, "User-Agent": "receipt-agent/0.1",
                 "x-pinecone-api-version": "2025-04"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return (json.loads(raw) if raw else {}), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def pinecone_duplicate(claim: str) -> dict | None:
    """Semantic duplicate memory in Pinecone (integrated embedding)."""
    data, err = _pinecone("POST", "search", json.dumps(
        {"query": {"inputs": {"text": claim}, "top_k": 3},
         "fields": ["claim"]}).encode())
    if err or not data:
        return None
    hits = (data.get("result") or {}).get("hits") or []
    if hits and hits[0].get("_score", 0) >= 0.8:
        return {"id": hits[0]["_id"], "score": round(hits[0]["_score"], 3),
                "claim": (hits[0].get("fields") or {}).get("claim", ""),
                "source": "pinecone"}
    return None


def pinecone_remember(entry: dict) -> None:
    _pinecone("POST", "upsert",
              (json.dumps({"_id": entry["id"], "claim": entry["claim"]}) + "\n").encode(),
              "application/x-ndjson")


def audit(claim: str, claim_type: str, repo: str, ref: str) -> dict:
    evidence = fetch_evidence(repo, ref) if repo and ref else {}
    verdict = evaluate(claim_type, evidence or None)
    dup = pinecone_duplicate(claim) or LEDGER.find_duplicate(claim)
    entry = LEDGER.append(claim, claim_type, evidence, verdict,
                          duplicate_of=dup["id"] if dup else None)
    pinecone_remember(entry)
    box = archive_to_box(entry)
    return {"receipt_id": entry["id"], "verdict": verdict.to_dict(),
            "evidence": evidence, "duplicate": dup, "box": box,
            "evidence_hash": entry["evidence_hash"]}


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Receipt Agent - No Receipt, No Claim</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0b3d2e;color:#fff;margin:0;padding:24px}}
.card{{max-width:720px;margin:auto;background:#123f31;border:3px dashed #e33;border-radius:16px;padding:24px}}
h1{{margin:0 0 4px}} .sub{{opacity:.85;margin-bottom:16px}}
label{{display:block;margin:12px 0 4px;font-weight:600}}
input,select,textarea{{width:100%;padding:10px;border-radius:8px;border:0;box-sizing:border-box}}
button{{margin-top:16px;background:#e33;color:#fff;border:0;padding:12px 20px;border-radius:8px;font-size:16px;cursor:pointer}}
.verdict{{font-size:28px;font-weight:800;margin:16px 0 8px}}
.ACCEPTED{{color:#7CFC9A}} .REJECTED{{color:#ff8a8a}} .NEEDS{{color:#ffd97c}}
li{{margin:4px 0}} code{{background:#0006;padding:2px 6px;border-radius:4px}}
.receipt{{border-top:1px solid #fff3;padding:8px 0;font-size:14px}}
</style></head><body><div class=card>
<h1>🎄 Receipt Agent</h1>
<div class=sub>No receipt, no claim. Your agents say "done" while you sleep.
I check the evidence through Sprites connectors and stamp a verdict:
ACCEPTED, NEEDS EVIDENCE, or REJECTED. Deterministic checks decide,
no LLM verdicts.</div>
<form method=post action=/audit>
<label>Claim</label><textarea name=claim rows=2 required placeholder="Fixed the login bug, tests pass"></textarea>
<label>Claim type</label><select name=claim_type>
<option value=bug_fixed>bug_fixed</option><option value=tests_pass>tests_pass</option>
<option value=shipped>shipped</option></select>
<label>GitHub repo (owner/name)</label><input name=repo placeholder="ZyeL13/deadlock">
<label>PR number or commit SHA</label><input name=ref placeholder="12 or abc1234">
<button>Audit this claim</button></form>
{result}
<h2>Receipt ledger</h2><div>{ledger_status}</div>{receipts}
</div></body></html>"""


def render(result_html: str = "") -> bytes:
    ok, msg = LEDGER.verify()
    rows = []
    for e in reversed(LEDGER.entries()[-10:]):
        v = e["verdict"]["verdict"]
        rows.append(
            f"<div class=receipt><b class='{v.split()[0]}'>{html.escape(v)}</b> "
            f"{html.escape(e['claim'][:90])} <code>{e['id']}</code></div>")
    page = PAGE.format(result=result_html,
                       ledger_status=html.escape(("✅ " if ok else "❌ ") + msg),
                       receipts="".join(rows) or "<div class=receipt>no receipts yet</div>")
    return page.encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        if self.path == "/health":
            body = b'{"ok":true}'
            self.send_response(200); self.send_header("Content-Type", "application/json")
        else:
            body = render()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode())
        get = lambda k: (form.get(k) or [""])[0].strip()  # noqa: E731
        out = audit(get("claim"), get("claim_type"), get("repo"), get("ref"))
        v = out["verdict"]["verdict"]
        checks = "".join(
            f"<li>{'✅' if c['status']=='pass' else '❌' if c['status']=='fail' else '❓'} "
            f"<b>{html.escape(c['name'])}</b>: {html.escape(c['detail'])}</li>"
            for c in out["verdict"]["checks"])
        dup = (f"<div>⚠️ duplicate of receipt <code>{out['duplicate']['id']}</code> "
               f"(similarity {out['duplicate']['score']})</div>") if out["duplicate"] else ""
        box = (f"<div>📦 evidence pack archived to Box: <code>{html.escape(str(out['box'].get('name')))}</code></div>"
               if out["box"].get("archived")
               else f"<div>📦 Box archive failed: {html.escape(str(out['box'].get('error')))}</div>")
        result = (f"<div class='verdict {v.split()[0]}'>{html.escape(v)}</div>"
                  f"<ul>{checks}</ul>{dup}{box}"
                  f"<div>receipt <code>{out['receipt_id']}</code> · evidence hash "
                  f"<code>{out['evidence_hash'][:16]}…</code></div>")
        body = render(result)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print(f"Receipt Agent on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
