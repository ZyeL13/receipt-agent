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
    if not isinstance(data, dict):
        return None
    for conn in data.get("connections") or []:
        if not isinstance(conn, dict) or conn.get("provider") != provider:
            continue
        base = conn.get("gateway_base_url")
        if base:
            _cache[provider] = base.rstrip("/")
            return _cache[provider]
    return None


def gw_get(provider: str, path: str):
    """Returns (data, error, http_status). 404 is evidence; anything else
    is an infrastructure gap and must not stamp REJECTED."""
    base = gateway_base(provider)
    if not base:
        return None, "connector not connected", None
    req = urllib.request.Request(base + path, headers={
        "Accept": "application/json", "User-Agent": "receipt-agent/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r), None, r.status
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404, 410) and provider != "github":
            _cache.pop(provider, None)
        return None, f"HTTP {e.code}", e.code
    except Exception as e:  # noqa: BLE001 - surface as evidence gap
        _cache.pop(provider, None)
        return None, str(e), None


def fetch_evidence(repo: str, ref: str) -> dict:
    """repo = owner/name; ref = PR number or commit SHA."""
    ev: dict = {"repo": repo, "ref": ref}
    parts = (repo or "").split("/")
    if len(parts) != 2 or not all(re.fullmatch(r"[\w.-]+", x) and x not in (".", "..") for x in parts):
        ev["error"] = "repo must look like owner/name"
        return ev
    owner, name = (quote(x, safe="") for x in parts)
    repo_path = f"/repos/{owner}/{name}"
    meta, _, _ = gw_get("github", repo_path)
    if isinstance(meta, dict):
        ev["default_branch"] = meta.get("default_branch")
    sha = None
    if ref.isdigit():
        pr, err, status = gw_get("github", f"{repo_path}/pulls/{ref}")
        if isinstance(pr, dict):
            ev["pr_state"] = pr.get("state")
            ev["pr_merged"] = pr.get("merged") is True
            ev["pr_title"] = pr.get("title")
            ev["pr_base"] = (pr.get("base") if isinstance(pr.get("base"), dict) else {}).get("ref")
            ev["pr_merged_at"] = pr.get("merged_at")
            sha = (pr.get("head") if isinstance(pr.get("head"), dict) else {}).get("sha")
            if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", sha)):
                sha = None
            ev["commit_exists"] = bool(sha)
        elif status == 404:
            ev["error"] = "PR not found"
            ev["commit_exists"] = False
        else:
            ev["error"] = f"PR fetch failed: {err}"
    elif re.fullmatch(r"[0-9a-fA-F]{7,40}", ref or ""):
        commit, err, status = gw_get("github", f"{repo_path}/commits/{quote(ref, safe='')}")
        if isinstance(commit, dict):
            ev["commit_exists"] = True
            sha = commit.get("sha")
            if not (isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{7,40}", sha)
                    and sha.lower().startswith(ref.lower())):
                ev["commit_exists"] = False
                ev["error"] = "returned commit does not match requested ref"
                sha = None
            inner = commit.get("commit") if isinstance(commit.get("commit"), dict) else {}
            ev["commit_message"] = str(inner.get("message") or "")[:200]
        elif status == 404:
            ev["commit_exists"] = False
            ev["error"] = "commit not found"
        else:
            ev["error"] = f"commit fetch failed: {err}"
    else:
        ev["error"] = "ref must be a PR number or commit SHA"
        return ev
    if sha:
        ev["sha"] = sha
        runs, total, complete, seen_ids = [], None, False, set()
        for page in range(1, 21):
            data, err, _ = gw_get(
                "github",
                f"{repo_path}/commits/{quote(sha, safe='')}/check-runs"
                f"?per_page=100&page={page}")
            if not isinstance(data, dict):
                ev["check_runs_error"] = err
                break
            page_total = data.get("total_count")
            if not isinstance(page_total, int) or isinstance(page_total, bool) \
                    or page_total < 0 or (total is not None and page_total != total):
                ev["check_runs_error"] = "inconsistent total_count"
                break
            total = page_total
            batch = data.get("check_runs")
            if not isinstance(batch, list) or not all(isinstance(r, dict) for r in batch):
                ev["check_runs_error"] = "malformed check_runs"
                break
            ids = [r.get("id") for r in batch]
            if any(not isinstance(i, int) or isinstance(i, bool) for i in ids) \
                    or len(set(ids)) != len(ids) or seen_ids & set(ids):
                ev["check_runs_error"] = "duplicate or unidentified check runs"
                break
            seen_ids.update(ids)
            runs.extend(batch)
            if len(runs) == total:
                complete = True
                break
            if len(runs) > total or not batch:
                ev["check_runs_error"] = "check-run count does not match total"
                break
        ev["check_runs"] = [
            {"id": r.get("id"), "name": r.get("name"), "conclusion": r.get("conclusion"),
             "status": r.get("status")}
            for r in runs if isinstance(r, dict)
        ]
        ev["check_runs_total"] = total
        ev["check_runs_complete"] = complete and len(ev["check_runs"]) == len(runs)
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
    result = data.get("result") if isinstance(data.get("result"), dict) else {}
    hits = result.get("hits") if isinstance(result.get("hits"), list) else []
    hit = hits[0] if hits and isinstance(hits[0], dict) else None
    if hit and isinstance(hit.get("_score"), (int, float)) \
            and not isinstance(hit.get("_score"), bool) and hit["_score"] >= 0.8 \
            and isinstance(hit.get("_id"), str):
        fields = hit.get("fields") if isinstance(hit.get("fields"), dict) else {}
        return {"id": hit["_id"], "score": round(hit["_score"], 3),
                "claim": str(fields.get("claim") or ""), "source": "pinecone"}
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
        verdict_obj = e.get("verdict") if isinstance(e.get("verdict"), dict) else {}
        v = str(verdict_obj.get("verdict") or "UNKNOWN")
        rows.append(
            f"<div class=receipt><b class='{html.escape(v.split()[0])}'>{html.escape(v)}</b> "
            f"{html.escape(str(e.get('claim', ''))[:90])} "
            f"<code>{html.escape(str(e.get('id', '')))}</code></div>")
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
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_response(400); self.end_headers()
            self.wfile.write(b"bad Content-Length")
            return
        if length < 0 or length > 65536:
            self.send_response(413); self.end_headers()
            self.wfile.write(b"request too large")
            return
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        get = lambda k: (form.get(k) or [""])[0].strip()  # noqa: E731
        if not get("claim").strip():
            self.send_response(400); self.end_headers()
            self.wfile.write(b"claim required")
            return
        out = audit(get("claim")[:2000], get("claim_type"), get("repo")[:200], get("ref")[:100])
        v = out["verdict"]["verdict"]
        checks = "".join(
            f"<li>{'✅' if c['status']=='pass' else '❌' if c['status']=='fail' else '❓'} "
            f"<b>{html.escape(c['name'])}</b>: {html.escape(c['detail'])}</li>"
            for c in out["verdict"]["checks"])
        dup = (f"<div>⚠️ duplicate of receipt <code>{html.escape(str(out['duplicate']['id']))}</code> "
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
