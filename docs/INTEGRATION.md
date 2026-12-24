# Integration surfaces

What another system on the same machine or network can use today, and what it cannot.

## Run the agent on a different model server

H3RO talks to any OpenAI-compatible endpoint.

| Setting | Meaning |
|---|---|
| `OLLAMA_BASE_URL` | Base URL of the model server, ending in `/v1` |
| `H3RO_PLANNER_MODEL` | Model name the agent uses |
| `AGENT_CONTEXT_TOKENS` | That model's context window, so the prompt is budgeted to fit |
| `MODEL_PROVIDER_ALLOWLIST` | Required when the server is not on this machine; add its host |

The server must support OpenAI-style tool calls. The default setup is `qwen2.5:7b-instruct` with an 8K
window, created from `backend/models/h3ro-planner.Modelfile`.

## Read FOUND3RY's memory from other AI tools (MCP)

```bash
python backend/scripts/mcp_memory_server.py --db <sqlite file> --email <account>
```

stdio transport. Tools: `memory_search`, `workspace_snapshot`, and `memory_add` only with
`--allow-write` (stored as `agent_inferred`). It reads the SQLite file directly, so it has exactly the
access of whoever can run it: there is no separate authentication, and it is local only.

## Signed job records

On local (SQLite) installs, or wherever `JOB_RECORD_DIR` is set, every agent turn appends a record to `JOB_RECORD_DIR` (default `~/.found3ry/node`): model, endpoint host,
model time, token counts, tools, approved changes, and SHA-256 digests of the request and answer. Records
are signed with the machine's Ed25519 key and hash-chained.

```bash
python backend/scripts/verify_job_records.py <job_records.jsonl> --key <node public key>
```

`GET /api/jobs` lists the signed-in workspace's records; `GET /api/jobs/verify` checks the ledger.

Limits: the key is a file on the same machine, nobody countersigns, token counts are the model server's own
report, energy is not measured, account deletion does not purge the ledger, and dropping the newest records is only detectable against a saved head hash.

## Not provided

No OpenAI-compatible API is served by FOUND3RY itself, there is no federation or remote job protocol, and
the hosted Postgres deployment has not been exercised with the MCP server.

## Accuracy check

`backend/scripts/eval_agent_accuracy.py` asks graded questions against a seeded local workspace and checks
task changes in the database. Question sets: `--set core | holdout | fresh | final`.
