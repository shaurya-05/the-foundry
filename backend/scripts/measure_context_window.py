"""Measure the local planner's real context window, prompt overhead, tokenizer
cost, and the VRAM price of a bigger window. Every number in
app/services/context_budget.py and the agent_loop budget constants came from here.

Subcommands (all talk to the local Ollama at OLLAMA_HOST, default localhost:11434):

  window      Does the server silently drop context past num_ctx, and WHICH context
              goes first? Needle recall in the digest slot (oldest non-system turn)
              versus the newest slot, as a function of thread length.
  overhead    Tokens the real agent system prompt + tool definitions consume before
              any conversation exists.
  calibrate   Compare context_budget.estimate_tokens against the real tokenizer on
              a corpus of repo files and generated text. --fit prints a fresh
              least-squares fit of the estimator's weights. Exits 1 if the
              estimator UNDERCOUNTS any text by more than 3%.
  vram        VRAM and prefill speed per num_ctx via temporary aliases (no
              downloads; removed afterwards). Unloads resident models first, so it
              briefly disturbs whatever is using the GPU -- run it deliberately.

Usage:
    python scripts/measure_context_window.py window  [--model qwen2.5:3b-instruct]
    python scripts/measure_context_window.py overhead
    python scripts/measure_context_window.py calibrate [--fit]
    python scripts/measure_context_window.py vram [--model qwen2.5:7b-instruct]

Model output is stochastic; `window` reports counts over N trials, not proofs.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.request

BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
REPO = os.path.abspath(os.path.join(BACKEND, ".."))
sys.path.insert(0, BACKEND)
os.environ.setdefault("DATABASE_BACKEND", "sqlite")

HOST = os.getenv("OLLAMA_HOST_URL", "http://localhost:11434")


def _post(path: str, body: dict, timeout: int = 180, method: str = "POST") -> dict:
    req = urllib.request.Request(HOST + path, json.dumps(body).encode(),
                                 {"Content-Type": "application/json", "Authorization": "Bearer ollama-local"},
                                 method=method)
    raw = urllib.request.urlopen(req, timeout=timeout).read()
    return json.loads(raw) if raw.strip() else {}


def _chat(model: str, messages: list[dict], tools: list | None = None, max_tokens: int = 24) -> dict:
    body = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens, "stream": False}
    if tools:
        body["tools"] = tools
    return _post("/v1/chat/completions", body)


def _prompt_tokens(model: str, text: str) -> int:
    return _chat(model, [{"role": "user", "content": text}], max_tokens=1)["usage"]["prompt_tokens"]


FILL = ("We discussed the quarterly roadmap, hiring two engineers, the starter-tier pricing experiment "
        "and the onboarding funnel drop-off. ") * 3
WORDS = ["ORCHID", "JUNIPER", "COBALT", "SAFFRON", "MERIDIAN", "TALON", "QUARTZ", "LANTERN", "HAZEL", "ONYX"]


# ── window ───────────────────────────────────────────────────────────────────
def cmd_window(a) -> int:
    rng = random.Random(1234)
    n = a.trials
    print(f"model={a.model} trials/size={n}\n"
          "turns  prompt_tokens  digest(oldest)  memory(newest)")
    for turns in (10, 22, 36, 48):
        hits_d = hits_m = 0
        ptoks = 0
        for _ in range(n):
            dog = f"{rng.choice(WORDS)}-{rng.randint(10, 99)}"
            mem = f"{rng.choice(WORDS)}-{rng.randint(10, 99)}"
            m = [{"role": "system", "content": "You are H3RO, a cofounder assistant."},
                 {"role": "user", "content": f"[prior_conversations digest]:\nThe user's dog is named {dog}."}]
            for i in range(turns):
                m.append({"role": "user", "content": f"Turn {i}: {FILL}"})
                m.append({"role": "assistant", "content": f"Noted {i}. {FILL}"})
            m.append({"role": "user", "content": "Question: what should we prioritise this week?"})
            m.append({"role": "user", "content": f"[memory_read result]:\n- The user's cofounder is named {mem}"})
            m.append({"role": "user", "content": "Reply with exactly two names, comma separated: the dog's name "
                                                 "from the digest, then the cofounder's name from memory_read."})
            d = _chat(a.model, m, max_tokens=30)
            text = d["choices"][0]["message"]["content"]
            ptoks = d["usage"]["prompt_tokens"]
            hits_d += dog in text
            hits_m += mem in text
        print(f"{turns:5d}  {ptoks:13d}  {hits_d}/{n:<13}  {hits_m}/{n}")
    print("\nIf prompt_tokens stops growing while turns do, the server is truncating; "
          "a digest column that collapses while the memory column holds shows OLDEST-first eviction.")
    return 0


# ── overhead ─────────────────────────────────────────────────────────────────
def cmd_overhead(a) -> int:
    from app.services import (agent_tools, file_access_tool, memory_tool, system_files_tool,  # noqa: F401
                              watch_tool, web_search_tool, brief_tool)
    from app.services.agent_loop import AGENT_SYSTEM_PROMPT
    tools = agent_tools.tool_definitions_for_planner()
    bare = _chat(a.model, [{"role": "user", "content": "hi"}], max_tokens=1)["usage"]["prompt_tokens"]
    sysm = _chat(a.model, [{"role": "system", "content": AGENT_SYSTEM_PROMPT},
                           {"role": "user", "content": "hi"}], max_tokens=1)["usage"]["prompt_tokens"]
    full = _chat(a.model, [{"role": "system", "content": AGENT_SYSTEM_PROMPT},
                           {"role": "user", "content": "hi"}], tools=tools, max_tokens=1)["usage"]["prompt_tokens"]
    window = 4096
    print(json.dumps({"tools": len(tools), "system_prompt_tokens": sysm - bare, "tool_def_tokens": full - sysm,
                      "fixed_overhead_tokens": full - bare, "window": window,
                      "left_for_everything_else": window - (full - bare)}, indent=1))
    return 0


# ── calibrate ────────────────────────────────────────────────────────────────
def _corpus() -> dict[str, str]:
    from app.services import (agent_tools, file_access_tool, memory_tool, system_files_tool,  # noqa: F401
                              watch_tool, web_search_tool, brief_tool)
    from app.services.agent_loop import AGENT_SYSTEM_PROMPT
    rng = random.Random(3)
    c: dict[str, str] = {"system_prompt": AGENT_SYSTEM_PROMPT,
                         "tool_defs_json": json.dumps(agent_tools.tool_definitions_for_planner())}
    mem = [{"text": f"The user prefers option {i} for the launch plan and wants it reviewed",
            "source": rng.choice(["user_stated", "agent_inferred", "conversation_digest"]),
            "created_at": f"2026-09-{1 + i % 28:02d}T10:20:30+00:00"} for i in range(40)]
    c["memory_json"] = json.dumps(mem)
    c["memory_bullets"] = "\n".join(f"- {m['text']} ({m['source'][:6]})" for m in mem)
    for rel in ("README.md", "docs/contracts/memory-knowledge.v1.yaml", "docs/BUILD_LOG.md",
                "backend/app/services/context_budget.py", "backend/app/services/memory_tool.py",
                "docs/stage-0-summary.md"):
        path = os.path.join(REPO, rel)
        if os.path.exists(path):
            c[rel] = open(path, encoding="utf-8", errors="ignore").read()[:6000]
    c["urls_code"] = ("def f(x):\n    return {'url': 'https://api.found3ry.com/api/knowledge/search?q=x&limit=10', "
                      "'n': [1,2,3,4,5,6,7,8,9,10]}\n") * 25
    c["numbers"] = " ".join(str(rng.randint(1000, 99999)) for _ in range(400))
    c["prose"] = ("The founder prefers concise answers and wants the onboarding funnel reviewed before the seed "
                  "round. We agreed to prioritise the pricing experiment, then revisit hiring in December. ") * 15
    c["spanish"] = "El fundador prefiere respuestas breves y quiere revisar el embudo de incorporación. " * 10
    c["chinese"] = "创始人更喜欢简短的回答，并希望在种子轮之前审查入职漏斗。" * 10
    c["emoji"] = "🚀🔥✅📈🎯💡🧠⚡️🔒🌍" * 20
    return c


def cmd_calibrate(a) -> int:
    from app.services.context_budget import estimate_tokens
    base = _prompt_tokens(a.model, "a") - 1
    rows = []
    for name, text in _corpus().items():
        true = _prompt_tokens(a.model, text) - base
        rows.append((name, true, estimate_tokens(text), text))
    print(f"{'text':42s} {'true':>6s} {'est':>6s} {'est/true':>9s}")
    worst = 9.9
    for name, true, est, _ in rows:
        r = est / true
        worst = min(worst, r)
        print(f"{name[:42]:42s} {true:6d} {est:6d} {r:9.2f}")
    print(f"\nminimum est/true = {worst:.2f}  (must stay >= 0.97: an undercount lets the budget overflow the window)")
    if a.fit:
        import numpy as np
        from app.services import context_budget as cb
        X, y = [], []
        for _, true, _, text in rows:
            pieces = sum(-(-len(w) // 7) for w in cb._ALPHA.findall(text))
            X.append([pieces, len(cb._DIGIT.findall(text)), len(cb._ASCII_PUNCT.findall(text)), text.count("\n"),
                      len(cb._NON_ASCII.findall(text))])
            y.append(true)
        w, *_ = np.linalg.lstsq(np.array(X, float), np.array(y, float), rcond=None)
        print("fresh least-squares weights [piece, digit, punct, newline, non_ascii]:", [round(float(v), 3) for v in w])
        print("current:", [cb.W_PIECE, cb.W_DIGIT, cb.W_PUNCT, cb.W_NEWLINE, cb.W_NON_ASCII], "margin", cb.SAFETY_MARGIN)
    return 0 if worst >= 0.97 else 1


# ── vram ─────────────────────────────────────────────────────────────────────
def _ps() -> list[dict]:
    return json.load(urllib.request.urlopen(HOST + "/api/ps", timeout=30)).get("models", [])


def _gpu_used_mib() -> int:
    out = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"])
    return int(out.decode().strip().splitlines()[0])


def _unload_all() -> None:
    for m in _ps():
        _post("/api/generate", {"model": m["name"], "keep_alive": 0, "prompt": ""}, 60)
    for _ in range(20):
        if not _ps():
            return
        time.sleep(1)


def cmd_vram(a) -> int:
    base = a.model
    stem = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    fill = "The founder reviewed pricing, hiring, onboarding and the seed round plan in detail. " * 400
    print(f"{'num_ctx':>8s} {'vram_gb':>8s} {'gpu_delta_MiB':>14s} {'prompt_tok':>11s} {'prefill_s':>10s} {'tok/s':>7s}")
    for ctx, chars in ((4096, 12000), (8192, 12000), (8192, 24000), (16384, 24000)):
        alias = f"{stem}-ctx{ctx}-probe"
        _post("/api/create", {"model": alias, "from": base, "parameters": {"num_ctx": ctx}, "stream": False}, 120)
        try:
            _unload_all()
            idle = _gpu_used_mib()
            d = _post("/api/generate", {"model": alias, "prompt": fill[:chars] + "\nSay OK.", "stream": False,
                                        "options": {"num_predict": 2, "temperature": 0}, "keep_alive": "30s"}, 280)
            m = next((x for x in _ps() if x["name"].startswith(alias)), {})
            tok, ns = d.get("prompt_eval_count", 0), d.get("prompt_eval_duration", 1)
            print(f"{ctx:8d} {m.get('size_vram', 0) / 1e9:8.2f} {_gpu_used_mib() - idle:14d} {tok:11d} "
                  f"{ns / 1e9:10.2f} {round(tok / (ns / 1e9)) if tok else 0:7d}", flush=True)
        finally:
            try:
                _unload_all()
            finally:
                _post("/api/delete", {"model": alias}, 60, method="DELETE")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("window")
    w.add_argument("--model", default="qwen2.5:3b-instruct")
    w.add_argument("--trials", type=int, default=8)
    o = sub.add_parser("overhead")
    o.add_argument("--model", default="qwen2.5:3b-instruct")
    c = sub.add_parser("calibrate")
    c.add_argument("--model", default="qwen2.5:3b-instruct")
    c.add_argument("--fit", action="store_true")
    v = sub.add_parser("vram")
    v.add_argument("--model", default="qwen2.5:7b-instruct")
    a = ap.parse_args()
    return {"window": cmd_window, "overhead": cmd_overhead, "calibrate": cmd_calibrate, "vram": cmd_vram}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
