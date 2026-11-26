"""socioverse.llm_batch.BatchedLLM — no tokens: a scripted fake OpenAI client."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from socioverse.llm_batch import BatchedLLM, LLMBatchError, default_parse


class APIStatusError(Exception):
    def __init__(self, status):
        super().__init__(f"status {status}")
        self.status_code = status


class FakeClient:
    """Answers a batch prompt {"agents": [...]} with one row per id. ``script`` is a list of per-call
    overrides consumed in order: an int status raises, "length" truncates, "junk" returns bad JSON.
    ``need`` = completion tokens per item; a budget below n*need truncates (like a real model)."""

    def __init__(self, script=None, need=50, then=None):
        self.script = list(script or [])
        self.then = then                                      # what every call returns once script runs out
        self.need = need
        self.calls = []
        self.lock = threading.Lock()
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, *, model, temperature, max_tokens, messages, **kw):
        body = json.loads(messages[-1]["content"]) if messages[-1]["content"].startswith("{") else None
        ids = [a["id"] for a in body["agents"]] if body else ["solo"]
        with self.lock:
            self.calls.append({"ids": ids, "max_tokens": max_tokens})
            step = self.script.pop(0) if self.script else self.then
        if isinstance(step, int):
            raise APIStatusError(step)
        need = self.need * len(ids)
        finish, out = "stop", need
        if step == "length" or max_tokens < need:
            finish, out = "length", max_tokens
        if step == "junk":
            text = '{"agents": [ {"id": '
        elif body is None:
            text = '{"opinion": 0.6, "reason": "ok"}' if finish == "stop" else '{"opin'

        else:
            text = json.dumps({"agents": [{"id": i, "reason": f"r-{i}"} for i in ids]})
            if finish == "length":
                text = text[: len(text) // 2]
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish)],
                               usage=SimpleNamespace(prompt_tokens=100, completion_tokens=out))


def _items(n):
    return [{"id": f"a{i:02d}", "x": i} for i in range(n)]


def _llm(client, **kw):
    kw.setdefault("backoff", (0.0,))
    return BatchedLLM(model="m", client=client, **kw)


def test_batches_and_maps_ids():
    c = FakeClient()
    llm = _llm(c, batch_size=4, max_workers=2)
    rows = llm.request(_items(10), instructions="do it")
    assert sorted(rows) == [f"a{i:02d}" for i in range(10)] and rows["a03"]["reason"] == "r-a03"
    assert sorted(len(x["ids"]) for x in c.calls) == [2, 4, 4]


def test_budget_grows_with_batch_size():
    c = FakeClient(need=10)
    _llm(c, batch_size=5, tokens_per_item=200, base_tokens=100).request(_items(5), instructions="i")
    assert c.calls[0]["max_tokens"] == 100 + 200 * 5


def test_truncated_batch_splits_and_learns_budget():
    """The v2 failure: 10 agents × ~185 tokens > 1700 budget → was a crash; now split, then wider budget."""
    c = FakeClient(need=185)
    llm = _llm(c, batch_size=10, max_workers=1, tokens_per_item=170, base_tokens=0)
    rows = llm.request(_items(20), instructions="i")
    assert len(rows) == 20 and llm.stats["truncations"] >= 1 and llm.stats["splits"] >= 1
    assert llm.stats["failures"] == 0
    assert c.calls[-1]["max_tokens"] >= 5 * 185                        # later batches got enough room


def test_transient_errors_retry_but_quota_and_bad_request_do_not():
    c = FakeClient(script=[429, 503])
    assert len(_llm(c).request(_items(3), instructions="i")) == 3
    assert len(c.calls) == 3
    for status in (402, 400):
        c = FakeClient(script=[status])
        with pytest.raises(APIStatusError):
            _llm(c).request(_items(3), instructions="i")
        assert len(c.calls) == 1


def test_bad_reply_retried_then_split():
    c = FakeClient(script=["junk"])
    llm = _llm(c, batch_size=4)
    assert len(llm.request(_items(4), instructions="i")) == 4 and llm.stats["splits"] == 0
    c = FakeClient(script=["junk", "junk"])
    llm = _llm(c, batch_size=4)
    assert len(llm.request(_items(4), instructions="i")) == 4 and llm.stats["splits"] == 1


def test_validate_rejection_and_failure_policy():
    def validate(item, row):
        if item["id"] == "a01":
            raise ValueError("bad row")
    with pytest.raises(LLMBatchError, match="a01"):
        _llm(FakeClient(), batch_size=4).request(_items(4), instructions="i", validate=validate)
    llm = _llm(FakeClient(), batch_size=4, on_failure="skip")
    rows = llm.request(_items(4), instructions="i", validate=validate)
    assert sorted(rows) == ["a00", "a02", "a03"] and [f["id"] for f in llm.failures] == ["a01"]


def test_cache_resumes_inside_a_step(tmp_path):
    """Run dies mid-step: the finished batches are re-served on resume; a cold run starts empty."""
    llm = _llm(FakeClient(script=[None, 402]), batch_size=5, max_workers=1)
    llm.bind_run(tmp_path, resume=False)
    with pytest.raises(APIStatusError):
        llm.request(_items(10), tag="t3-express", instructions="i")
    assert len((tmp_path / "llm_cache.jsonl").read_text().splitlines()) == 5

    c = FakeClient()
    llm = _llm(c, batch_size=5, max_workers=1)
    llm.bind_run(tmp_path, resume=True)
    assert len(llm.request(_items(10), tag="t3-express", instructions="i")) == 10
    assert [len(x["ids"]) for x in c.calls] == [5] and llm.stats["cache_hits"] == 5

    c = FakeClient()
    llm = _llm(c, batch_size=5, max_workers=1)
    llm.bind_run(tmp_path, resume=False)                                # cold run: no reuse
    llm.request(_items(10), tag="t3-express", instructions="i")
    assert len(c.calls) == 2 and llm.stats["cache_hits"] == 0


def test_cache_needs_tag_and_keeps_repeated_prompts_distinct(tmp_path):
    llm = _llm(FakeClient())
    llm.bind_run(tmp_path, resume=False)
    with pytest.raises(ValueError, match="tag"):
        llm.request(_items(2), instructions="i")
    c = FakeClient()
    llm = _llm(c)
    llm.bind_run(tmp_path, resume=False)
    llm.request(_items(2), tag="t1", instructions="i")
    llm.request(_items(2), tag="t1", instructions="i")                  # 2nd round, identical prompt
    assert len(c.calls) == 2 and llm.stats["cache_hits"] == 0           # fresh sample, not a replay


def test_complete_retries_truncation_with_bigger_budget(tmp_path):
    c = FakeClient(need=300)
    llm = _llm(c, max_tokens=120, max_tokens_cap=1000)
    assert llm.complete([{"role": "user", "content": "hi"}]).startswith('{"opinion"')
    assert [x["max_tokens"] for x in c.calls] == [120, 240, 480]
    with pytest.raises(LLMBatchError, match="truncated"):
        _llm(FakeClient(need=5000), max_tokens=120, max_tokens_cap=500).complete([{"role": "user", "content": "hi"}])
    c = FakeClient()
    llm = _llm(c)
    llm.bind_run(tmp_path, resume=False)
    llm.complete([{"role": "user", "content": "hi"}], tag="t1", cache_id="a1")
    llm2 = _llm(c)
    llm2.bind_run(tmp_path, resume=True)
    assert llm2.complete([{"role": "user", "content": "hi"}], tag="t1", cache_id="a1").startswith('{"opinion"')
    assert len(c.calls) == 1


def test_probe_and_estimate():
    llm = _llm(FakeClient(need=40), batch_size=5, max_workers=4)
    p = llm.probe(_items(12), instructions="i")
    assert p["ok"] and p["items"] == 5 and p["tokens_per_item"] == 40
    assert llm.estimate_seconds(1000, 13.0) == 50 * 13.0                # 200 batches / 4 workers × 13 s
    bad = _llm(FakeClient(script=[400]), batch_size=5).probe(_items(5), instructions="i")
    assert not bad["ok"] and "400" in bad["error"]


def test_default_parse_strips_fences_and_checks_ids():
    batch = [{"id": "a"}, {"id": "b"}]
    assert set(default_parse('```json\n{"agents":[{"id":"a"},{"id":"b"}]}\n```', batch)) == {"a", "b"}
    with pytest.raises(ValueError):
        default_parse('{"agents":[{"id":"a"},{"id":"a"}]}', batch)


def _opinion_sim(tmp_path, n_steps, client, warm_start=None):
    from socioverse.engine import build_simulator
    from socioverse.schemas import SimulationConfig
    from studies.opinion_diffusion.model import make_opinion_bundles
    _, env_b, pop_b, _ = make_opinion_bundles(n_agents=6, n_steps=n_steps)
    cfg = SimulationConfig(study_id="opinion_diffusion", n_steps=n_steps, seed=42,
                           decision_ref="opinion.decision",
                           decision_args={"llm_kind": "openai", "model": "m", "max_workers": 1},
                           collector_ref="opinion.collector", interaction_rounds=1, warm_start=warm_start)
    sim = build_simulator(env_bundle=env_b, pop_bundle=pop_b, sim_config=cfg,
                          store_path=tmp_path / "trajectory" / "study.duckdb")
    sim.decision.llm._client, sim.decision.llm.backoff = client, (0.0,)
    return sim


def test_engine_resume_reuses_finished_calls_of_the_interrupted_step(tmp_path):
    """Real loop, template decision (per-agent calls): quota runs out in the middle of step 2 → the run
    stops (no silent rule fallback); resuming from panel_live.jsonl pays only for step 2's missing agents."""
    from socioverse.schemas import WarmStartSpec
    c = FakeClient(script=[None] * 9, then=402)                        # 6 agents × step 1, 3 of step 2, then 402s
    with pytest.raises(APIStatusError):
        _opinion_sim(tmp_path, 3, c).run()
    traj = tmp_path / "trajectory"
    assert len((traj / "llm_cache.jsonl").read_text().splitlines()) == 9
    assert len(c.calls) == 12                                          # the other 3 agents of step 2 were refused

    c2 = FakeClient()
    ws = WarmStartSpec(source_version="interrupted", source_trajectory=str(traj / "panel_live.jsonl"), resume_from=1)
    sim = _opinion_sim(tmp_path, 3, c2, warm_start=ws)
    sim.run()
    assert sim.decision.llm.stats["cache_hits"] == 3                   # step 2's finished agents re-served
    assert len(c2.calls) == 3 + 6                                      # step 2's other 3 + all of step 3

    c3 = FakeClient()
    sim = _opinion_sim(tmp_path, 3, c3)                                 # cold re-run: nothing reused
    sim.run()
    assert sim.decision.llm.stats["cache_hits"] == 0 and len(c3.calls) == 18


def test_template_falls_back_only_on_unusable_replies(tmp_path):
    c = FakeClient(need=5000)                                           # every reply truncated even at the cap
    sim = _opinion_sim(tmp_path, 1, c)
    sim.decision.llm.max_tokens_cap = 500
    sim.run()                                                           # completes: those agents use the rule
    assert sim.decision.llm.stats["failures"] == 6


def test_engine_bind_block_present():
    import inspect
    from socioverse.engine.loop import LongitudinalSimulator
    src = inspect.getsource(LongitudinalSimulator.run)
    assert src.index("bind_run") < src.index("_replay_inherited")      # bound before any LLM step
