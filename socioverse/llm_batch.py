"""Batched, retrying, resumable LLM calls for decision models.

A real-LLM ``DecisionModel.decide_batch`` sends many requests per step. Three failure modes keep
recurring when a study hand-rolls that loop, and this helper handles all three in one place:

* **Truncated output.** A fixed ``max_tokens`` that is too small for a batch cuts the JSON off
  mid-way (``finish_reason == "length"``) and the whole run dies on a parse error. Here the output
  budget grows with the batch (``base_tokens + tokens_per_item * n``), self-calibrates from what the
  model actually returned, and a truncated batch is split in half and retried instead of failing.
* **Transient upstream errors.** 429 / 5xx / timeouts are retried with backoff; a bad reply (parse or
  validation failure) is retried once, then split down to single agents. Only an agent that still
  fails on its own is an error, and you choose whether that raises (default) or is skipped and
  reported (``on_failure="skip"``). Non-transient errors (400 model not allowed, 402 quota
  exhausted) raise immediately, they are not retried.
* **A step longer than the time you can wait.** The engine only persists COMPLETE steps, so a run
  interrupted inside a long step used to lose every finished batch of that step. When the engine
  binds a run directory (``bind_run``, called automatically by ``LongitudinalSimulator.run``), each
  finished item is appended to ``trajectory/llm_cache.jsonl``; resuming the same run (warm start from
  ``panel_live.jsonl``) re-serves those answers and only pays for what is missing. A cold run (or a
  branch replay) starts with an empty cache, so a fresh run never reuses old answers.

Usage inside a decision model::

    from socioverse.llm_batch import BatchedLLM

    self.llm = BatchedLLM(model=model, batch_size=10, max_workers=4, tokens_per_item=220)
    rows = self.llm.request(items,                       # [{"id": agent_id, ...per-agent data}, ...]
                            tag=f"t{step}-express",      # unique per (step, phase)
                            instructions="...",          # what to do with each item
                            output='{"agents": [{"id": str, "choice": str, "reason": str}]}',
                            validate=check_row)          # optional: raise ValueError on a bad row
    # rows == {agent_id: row_dict}

Per-agent prompts (one call per agent) use ``complete`` with ``batch_size`` irrelevant::

    text = self.llm.complete([{"role": "user", "content": prompt}], tag=f"t{ob.step}", cache_id=ob.agent_id)

Before a large run, ``probe(sample_items, ...)`` measures one real batch (latency, tokens per item) and
``estimate_seconds(n_items, latency)`` turns that into a wall-clock figure per call phase.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}
_TRANSIENT_NAMES = {"APITimeoutError", "APIConnectionError", "RateLimitError", "InternalServerError",
                    "ConnectError", "ConnectTimeout", "ReadTimeout", "RemoteProtocolError"}
CACHE_FILE = "llm_cache.jsonl"


class LLMBatchError(RuntimeError):
    """An item's reply stayed unusable (truncated at the cap / invalid) after retries and splitting.
    Decision models may catch THIS to fall back for that agent; API errors (quota, bad model, an
    upstream that stays down) are raised as-is and should stop the run (it resumes from the cache)."""


class LLMConfigError(RuntimeError):
    """No credentials / unusable configuration — never a per-agent fallback case."""


def _load_env_fallback() -> None:
    """Fill SV_LLM_* from .env when the process env lacks them (the framework's documented lookup
    order: $SV_HOME/.env, ./.env, then the repo root; the process environment always wins)."""
    from .external_events import _load_dotenv

    _load_dotenv()


def _is_transient(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status in RETRYABLE_STATUS
    return type(exc).__name__ in _TRANSIENT_NAMES or isinstance(exc, (TimeoutError, ConnectionError))


_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.S)


def default_parse(text: str, batch: list[dict], *, id_key: str = "id", list_key: str = "agents") -> dict[str, dict]:
    """Parse ``{"<list_key>": [{"<id_key>": ..., ...}, ...]}`` (or a bare list) and require exactly the
    batch's ids, each once. Raises ValueError otherwise."""
    obj = json.loads(_FENCE.sub("", text or "").strip() or "null")
    rows = obj.get(list_key) if isinstance(obj, dict) else obj
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError(f"reply is not a JSON list of objects under '{list_key}'")
    ids = [str(r.get(id_key)) for r in rows]
    want = {str(it[id_key]) for it in batch}
    if len(ids) != len(set(ids)) or set(ids) != want:
        raise ValueError(f"reply ids {sorted(set(ids))[:5]}… do not match the batch ids exactly")
    return {str(r[id_key]): r for r in rows}


class BatchedLLM:
    """OpenAI-compatible client wrapper: batching, output budgeting, retries, splitting, resumable cache.

    Thread-safe for the worker pool it runs itself; use one instance per decision model."""

    def __init__(self, model: str | None = None, *, temperature: float = 0.2, batch_size: int = 10,
                 max_workers: int = 4, tokens_per_item: int = 200, base_tokens: int = 100,
                 max_tokens: int | None = None, max_tokens_cap: int = 16000, retries: int = 3,
                 backoff: tuple[float, ...] = (2.0, 6.0, 20.0), timeout: float = 180.0,
                 on_failure: str = "raise", id_key: str = "id", client: Any = None,
                 base_url: str | None = None, create_kwargs: dict | None = None):
        if on_failure not in ("raise", "skip"):
            raise ValueError("on_failure must be 'raise' or 'skip'")
        _load_env_fallback()
        self.model = model or os.environ.get("SV_LLM_MODEL", "gpt-4o-mini")
        self.temperature = temperature
        self.batch_size = max(1, int(batch_size))
        self.max_workers = max(1, int(max_workers))
        self.tokens_per_item = max(1, int(tokens_per_item))
        self.base_tokens = max(0, int(base_tokens))
        self.max_tokens = max_tokens                     # fixed budget for complete(); None → base + per_item
        self.max_tokens_cap = max(1, int(max_tokens_cap))
        self.retries = max(0, int(retries))
        self.backoff = tuple(backoff) or (1.0,)
        self.timeout = timeout
        self.on_failure = on_failure
        self.id_key = id_key
        self.create_kwargs = dict(create_kwargs or {})
        self.base_url = base_url
        self._client = client
        self._lock = threading.Lock()
        self._obs_per_item = 0.0                         # largest completion tokens / item seen so far
        self._cache_path: Path | None = None
        self._cache: dict[str, list[Any]] = {}
        self._served: dict[str, int] = {}
        self.failures: list[dict] = []
        self.stats = {"requests": 0, "retries": 0, "truncations": 0, "splits": 0, "failures": 0,
                      "cache_hits": 0, "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0}

    # ---------- client ----------
    def _ensure(self):
        if self._client is None:
            from openai import OpenAI
            key = os.environ.get("SV_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
            if not key:
                raise LLMConfigError("no LLM credentials (SV_LLM_API_KEY / OPENAI_API_KEY)")
            # the SDK's own retries are off: this class owns the retry policy (no stacked waits)
            self._client = OpenAI(api_key=key, base_url=self.base_url or os.environ.get("SV_LLM_BASE_URL"),
                                  max_retries=0, timeout=self.timeout)
        return self._client

    def _bump(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                self.stats[k] += v

    def _create(self, messages: list[dict], max_tokens: int) -> tuple[str, str | None, int]:
        """One completion with transient-error retries → (text, finish_reason, completion_tokens)."""
        for attempt in range(self.retries + 1):
            t0 = time.time()
            try:
                resp = self._ensure().chat.completions.create(
                    model=self.model, temperature=self.temperature, max_tokens=max_tokens,
                    messages=messages, **self.create_kwargs)
            except Exception as e:                        # noqa: BLE001 — classified below
                self._bump(requests=1, seconds=time.time() - t0)
                if attempt < self.retries and _is_transient(e):
                    self._bump(retries=1)
                    time.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
                    continue
                raise
            usage = getattr(resp, "usage", None)
            pin = int(getattr(usage, "prompt_tokens", 0) or 0)
            pout = int(getattr(usage, "completion_tokens", 0) or 0)
            self._bump(requests=1, seconds=time.time() - t0, prompt_tokens=pin, completion_tokens=pout)
            choice = resp.choices[0]
            return (choice.message.content or ""), getattr(choice, "finish_reason", None), pout
        raise LLMBatchError("unreachable")                # pragma: no cover

    # ---------- cache (resume within a run) ----------
    def bind_run(self, run_dir: str | Path | None, resume: bool) -> None:
        """Called by the engine before step 1. Cold run → empty cache; resume → reuse finished items."""
        with self._lock:
            self._cache, self._served = {}, {}
            self._cache_path = None
            if run_dir is None:
                return
            path = Path(run_dir) / CACHE_FILE
            path.parent.mkdir(parents=True, exist_ok=True)
            if resume and path.is_file():
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        rec = json.loads(line)
                        self._cache.setdefault(rec["k"], []).append(rec["v"])
                    except (ValueError, KeyError, TypeError):
                        continue                          # a torn last line from a killed process
            else:
                path.write_text("", encoding="utf-8")
            self._cache_path = path

    def _key(self, tag: str | None, cache_id: str, messages: list[dict]) -> str | None:
        if self._cache_path is None:
            return None
        if not tag:
            raise ValueError("a cache-bound BatchedLLM call needs tag= (unique per step / phase)")
        raw = json.dumps([self.model, self.temperature, tag, cache_id, messages], ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _cache_get(self, key: str | None) -> tuple[bool, Any]:
        """n-th identical request in this process gets the n-th stored answer (identical prompts in two
        interaction rounds stay two samples); beyond what is stored → miss."""
        if key is None:
            return False, None
        with self._lock:
            n = self._served.get(key, 0)
            vals = self._cache.get(key, [])
            if n < len(vals):
                self._served[key] = n + 1
                self.stats["cache_hits"] += 1
                return True, vals[n]
        return False, None

    def _cache_put(self, key: str | None, value: Any) -> None:
        if key is None or self._cache_path is None:
            return
        with self._lock:
            vals = self._cache.setdefault(key, [])
            vals.append(value)
            self._served[key] = max(self._served.get(key, 0), len(vals))
            with self._cache_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"k": key, "v": value}, ensure_ascii=False) + "\n")

    # ---------- single call (per-agent prompts) ----------
    def complete(self, messages: list[dict], *, tag: str | None = None, cache_id: str | None = None,
                 max_tokens: int | None = None) -> str:
        """One prompt → reply text. Retries transient errors; a truncated reply is retried with a doubled
        budget up to ``max_tokens_cap`` and raises LLMBatchError if still truncated."""
        key = self._key(tag, str(cache_id), messages) if cache_id is not None else None
        hit, val = self._cache_get(key)
        if hit:
            return val
        budget = int(max_tokens or self.max_tokens or (self.base_tokens + self.tokens_per_item))
        while True:
            text, finish, _ = self._create(messages, min(budget, self.max_tokens_cap))
            if finish != "length":
                self._cache_put(key, text)
                return text
            self._bump(truncations=1)
            if budget >= self.max_tokens_cap:
                self._bump(failures=1)
                raise LLMBatchError(f"reply still truncated at max_tokens={self.max_tokens_cap}")
            budget *= 2

    # ---------- batched call ----------
    def _budget(self, n: int) -> int:
        per = max(self.tokens_per_item, math.ceil(1.3 * self._obs_per_item))
        return min(self.max_tokens_cap, self.base_tokens + per * n)

    def request(self, items: list[dict], *, tag: str | None = None,
                instructions: Any = None, output: str | None = None, system: str | None = None,
                list_key: str = "agents",
                build_messages: Callable[[list[dict]], list[dict]] | None = None,
                parse: Callable[[str, list[dict]], dict[str, dict]] | None = None,
                validate: Callable[[dict, dict], None] | None = None) -> dict[str, dict]:
        """Many items → {item_id: reply_row}. Items must carry ``id_key``; everything else in an item is
        sent as data. Default prompt: a JSON envelope {instructions, output, <list_key>: batch}; default
        parse: :func:`default_parse`. ``validate(item, row)`` may raise ValueError to reject a row."""
        if build_messages is None:
            if instructions is None:
                raise ValueError("request() needs instructions= or build_messages=")
            sys_msg = system or "You simulate the listed people. Return valid JSON only."

            def build_messages(batch, _i=instructions, _o=output, _s=sys_msg, _k=list_key):
                body = {"instructions": _i, list_key: batch}
                if _o:
                    body["output"] = _o
                return [{"role": "system", "content": _s},
                        {"role": "user", "content": json.dumps(body, ensure_ascii=False)}]
        if parse is None:
            def parse(text, batch, _k=list_key):
                return default_parse(text, batch, id_key=self.id_key, list_key=_k)

        out: dict[str, dict] = {}
        keys: dict[str, str | None] = {}
        pending: list[dict] = []
        for it in items:
            iid = str(it[self.id_key])
            keys[iid] = self._key(tag, iid, build_messages([it])) if self._cache_path is not None else None
            hit, val = self._cache_get(keys[iid])
            if hit:
                out[iid] = val
            else:
                pending.append(it)
        if not pending:
            return out

        def solve(batch: list[dict], budget: int | None = None) -> dict[str, dict]:
            budget = budget or self._budget(len(batch))
            bad_reply = None
            for attempt in range(2):                      # a bad reply gets one plain retry
                text, finish, pout = self._create(build_messages(batch), budget)
                if finish == "length":
                    self._bump(truncations=1)
                    with self._lock:                      # learn: these items need more room
                        self._obs_per_item = max(self._obs_per_item, pout / len(batch))
                    if len(batch) > 1:
                        return split(batch)
                    if budget < self.max_tokens_cap:
                        return solve(batch, min(self.max_tokens_cap, budget * 2))
                    return fail(batch, f"reply truncated at max_tokens={budget}")
                try:
                    rows = parse(text, batch)
                    if validate is not None:
                        for it in batch:
                            validate(it, rows[str(it[self.id_key])])
                except (ValueError, KeyError, TypeError) as e:
                    bad_reply = e
                    continue
                with self._lock:
                    self._obs_per_item = max(self._obs_per_item, pout / len(batch))
                for iid, row in rows.items():
                    self._cache_put(keys.get(iid), row)
                return rows
            if len(batch) > 1:
                return split(batch)
            return fail(batch, f"invalid reply: {bad_reply}")

        def split(batch):
            self._bump(splits=1)
            mid = len(batch) // 2
            return {**solve(batch[:mid]), **solve(batch[mid:])}

        def fail(batch, why):
            self._bump(failures=len(batch))
            for it in batch:
                with self._lock:
                    self.failures.append({"id": str(it[self.id_key]), "tag": tag, "error": why})
            if self.on_failure == "raise":
                raise LLMBatchError(f"{[str(it[self.id_key]) for it in batch]}: {why}")
            return {}

        chunks = [pending[i:i + self.batch_size] for i in range(0, len(pending), self.batch_size)]
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(chunks))) as pool:
            for rows in pool.map(solve, chunks):          # finished chunks are cached even if one raises
                out.update(rows)
        return out

    # ---------- pre-run measurement ----------
    def probe(self, items: list[dict], **request_kwargs) -> dict:
        """Run ONE real batch (the first ``batch_size`` items), bypassing the cache, and report latency
        and output size. Never raises; ``ok`` False carries the error text."""
        batch = items[:self.batch_size]
        saved_path, saved_policy = self._cache_path, self.on_failure
        before = dict(self.stats)
        self._cache_path, self.on_failure = None, "raise"
        t0 = time.time()
        try:
            rows = self.request(batch, **request_kwargs)
            ok, err = len(rows) == len(batch), None
        except Exception as e:                            # noqa: BLE001
            ok, err = False, f"{type(e).__name__}: {e}"[:300]
        finally:
            self._cache_path, self.on_failure = saved_path, saved_policy
        dt = time.time() - t0
        pout = self.stats["completion_tokens"] - before["completion_tokens"]
        return {"ok": ok, "error": err, "items": len(batch), "latency_s": round(dt, 1),
                "completion_tokens": pout, "tokens_per_item": round(pout / max(1, len(batch)), 1),
                "requests": self.stats["requests"] - before["requests"],
                "truncations": self.stats["truncations"] - before["truncations"]}

    def estimate_seconds(self, n_items: int, latency_s: float) -> float:
        """Wall clock for one request() over n_items at the measured per-batch latency."""
        return round(math.ceil(math.ceil(n_items / self.batch_size) / self.max_workers) * latency_s, 1)

    def summary(self) -> str:
        s = self.stats
        return (f"{s['requests']} requests, {s['retries']} retries, {s['truncations']} truncations, "
                f"{s['splits']} splits, {s['failures']} failed items, {s['cache_hits']} cache hits, "
                f"{s['prompt_tokens']}+{s['completion_tokens']} tokens")
