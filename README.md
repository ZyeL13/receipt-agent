# Receipt Agent — No Receipt, No Claim

A personal agent living on a [Fly Sprite](https://fly.io) that audits other
AI agents' claims ("bug fixed", "tests pass", "shipped") while its owner
sleeps through a night shift.

**Verdicts are deterministic. No LLM decides.** Evidence is fetched live
through Sprites connectors; missing evidence never becomes ACCEPTED.

- **ACCEPTED** — commit exists, PR merged (when claimed), CI checks passing
- **NEEDS EVIDENCE** — something required is missing or unfinished
- **REJECTED** — evidence contradicts the claim

## How it works

1. A claim arrives at the Sprite's one-page UI (claim, type, GitHub repo,
   PR number or commit SHA).
2. Evidence is fetched through the **GitHub connector** (the token never
   touches the Sprite): PR merge state, commit existence, check runs.
3. `receipt_agent.evaluate()` judges the structured evidence, fail-closed.
4. The receipt is appended to a **hash-chained ledger** on the Sprite disk;
   tampering with any entry breaks `verify()`.
5. The evidence pack JSON is archived to **Box** through its connector.
6. The claim is embedded into **Pinecone** (`receipt-memory`, integrated
   `multilingual-e5-large` embedding) so paraphrased duplicate claims are
   caught semantically, with a local Jaccard fallback.

All three connectors are access-scoped to the `receipt-agent` name prefix.
No API keys live on the Sprite; the connector gateway attaches credentials.

## Run it

Stdlib-only Python, no dependencies:

```bash
python3 app.py            # PORT env, default 8080
python3 -m unittest -q    # core verdict + ledger tests
```

On a Sprite, register it as the `http` service:

```bash
fly sprites services register http --port 8080 --cwd /home/sprite/app \
  --restart always -- python3 app.py
```

Connect GitHub, Box, and Pinecone in the Fly dashboard with access name
prefix matching your Sprite, and create the Pinecone index once:

```bash
curl -X POST "$PINECONE_GATEWAY/indexes/create-for-model" \
  -H "x-pinecone-api-version: 2025-04" -H "Content-Type: application/json" \
  -d '{"name":"receipt-memory","cloud":"aws","region":"us-east-1",
       "embed":{"model":"multilingual-e5-large","field_map":{"text":"claim"}}}'
```

## Verified live (26 Dec 2026)

- Claim without evidence → NEEDS EVIDENCE
- Real commit, no CI → NEEDS EVIDENCE (not waved through)
- Real commit with passing CI → ACCEPTED
- Paraphrased repeat claim → duplicate flagged via Pinecone (score 0.92)
- Evidence packs archived to Box; hash chain valid

Built during Fly.io Hack-mas (26 Dec 2026 – 1 Jan 2027) by
[@ZyeL13](https://github.com/ZyeL13). MIT licensed.
