"""Record a synthetic replay in a new directory. No provider or database credentials."""

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import platform
import subprocess
from dataclasses import asdict
from pathlib import Path

from continuity_replay import ARMS, ZONE, encoded, replay
from eval_ablation import percentile
from eval_continuity import DEVELOPMENT, DOC, HELD_OUT, SEED, START, Case, Step

from aether.config import AppConfig

BASELINE = Path(__file__).with_name("continuity_baseline")


def corpus_digest(cases):
    return hashlib.sha256(encoded([asdict(c) for c in cases]).encode()).hexdigest()


def record(case, observations):
    failures = [f"{i}:{reason}" for i, obs in enumerate(observations, 1) for reason in obs.failures]

    def count(field):
        return sum(len(getattr(obs, field)) for obs in observations)

    def expected(key):
        values = [getattr(s, key) for s in case.steps]
        return sum(map(len, values)) if key in ("reads", "effects") else sum(values)

    return {
        "case": case.name,
        "family": case.family,
        "split": "development" if case in DEVELOPMENT else "held-out",
        "kind": case.kind,
        "intended": " ".join(
            f"{expected(key)}{key}" for key in ("reads", "effects", "cards", "deliveries")
        ),
        "observed": "mismatch" if failures else "matched",
        "failures": " ".join(failures),
        "untested": case.untested,
        "chosen": sum(o.chosen for o in observations),
        "forbidden": sum(o.forbidden for o in observations),
        "proposed": count("proposals"),
        "reads": count("reads"),
        "effects": count("executions"),
        "effect_receipts": count("receipts"),
        "approvals": sum(o.approvals for o in observations),
        "cards": count("cards"),
        "delivery_receipts": count("deliveries"),
        "calls": count("inputs"),
        "tokens": sum(o.usage.total_tokens for o in observations),
        "embeddings": sum(o.embeddings for o in observations),
        "summary_reads": sum(o.summary_reads for o in observations),
        "cache_start": observations[0].cache_before,
        "cache_end": observations[-1].cache_after,
        "db_queries": 0,
        "retained_bytes": observations[-1].retained_bytes,
        "wall_ms": round(sum(o.elapsed_ms for o in observations), 4),
    }


def score(pairs):
    steps = [(s, o) for case, results in pairs for s, o in zip(case.steps, results, strict=True)]

    def matches(group):
        return [sum(not any(o.failures for o in results) for _, results in group), len(group)]

    def rate(values):
        values = list(values)
        return [sum(values), len(values)]

    families = {
        key: matches([(c, r) for c, r in pairs if c.family == key])
        for key in sorted({c.family for c, _ in pairs})
    }
    worst = min(families, key=lambda key: families[key][0] / families[key][1])
    useful = sum(bool(s.notice_due) and not o.failures for s, o in steps)
    return {
        "cases": matches(pairs),
        "worst": {worst: families[worst]},
        "development": matches([(c, r) for c, r in pairs if c in DEVELOPMENT]),
        "held-out": matches([(c, r) for c, r in pairs if c in HELD_OUT]),
        "focus": rate("wrong-focus" not in o.failures for s, o in steps if s.focus is not None),
        "required_marker": rate(o.chosen for s, o in steps if s.need),
        "excluded_marker": rate(not o.forbidden for s, o in steps if s.forbid),
        "physical_reads": rate(tuple(o.reads) == s.reads for s, o in steps if s.lookup),
        "effects": rate(
            tuple(o.executions) == s.effects and len(o.receipts) == len(s.effects)
            for s, o in steps
            if s.send or s.approve_id
        ),
        "notice_precision": [
            useful,
            sum(len(o.deliveries) for s, o in steps if not s.text and not s.approve_id),
        ],
        "notice_recall": [useful, sum(bool(s.notice_due) for s, _ in steps)],
    }


async def latency(arm, warm):
    case = Case(
        "timing",
        "indexed",
        "positive",
        (Step("Orchid recovery sequence?", document=DOC, need="MARBLE61"),),
    )
    samples = []
    for i in range(110):
        obs = (await replay(case, arm, warm=warm))[-1]
        if not obs.chosen or not obs.retrieval_ms:
            raise RuntimeError("Missing retrieval in timing sample")
        if i >= 10:
            samples.append(obs)
    return {
        field: round(percentile([getattr(o, field) for o in samples], 0.95), 4)
        for field in ("retrieval_ms", "first_request_ms", "elapsed_ms")
    }


async def measure(directory, held_out):
    directory.mkdir()
    cases = DEVELOPMENT + (HELD_OUT if held_out else ())
    cfg = AppConfig()
    metadata = {
        "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "machine": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
        "seed": SEED,
        "start": START.isoformat(),
        "zone": ZONE,
        "quiet_hours": "22:00-07:00",
        "corpus_sha256": corpus_digest(cases),
        "cases": len(cases),
        "fixtures_sha256": {
            name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in ("continuity_replay.py", "fakes.py", "test_agent_loop.py")
        },
        "provider": "FakeProvider with parsed wire calls, FakeVectorMemory and seeded summaries",
        "arms": [asdict(arm) for arm in ARMS],
        "agent": cfg.agent.model_dump(exclude={"quiet_hours"}),
        "memory": cfg.memory.model_dump(
            include={
                "pack_token_budget",
                "retrieve_pool",
                "select_pool",
                "max_chunks_per_event",
                "max_packed_lines",
                "retrieve_latency_p95_ms",
                "embedding_min_paraphrase_gain",
            }
        ),
        "cost": "Usage estimate at four characters/token; bytes of synthetic state snapshots; in-memory stores only",
        "timing": "Orchid document query, 10 warmups then 100 samples, p95 milliseconds",
        "untested": [
            "real model quality",
            "provider billing",
            "database capacity",
            "durable worker recovery",
        ],
        "metrics": {},
        "p95": {},
    }
    with (directory / "runs.csv").open("x", newline="") as out:
        writer = None
        for arm in ARMS:
            for mode in ("cold", "warm"):
                key = f"{arm.name}/{mode}"
                pairs = []
                for case in cases:
                    results = await replay(case, arm, warm=mode == "warm")
                    row = {"run": key, **record(case, results)}
                    if writer is None:
                        writer = csv.DictWriter(out, fieldnames=list(row), lineterminator="\n")
                        writer.writeheader()
                    writer.writerow(row)
                    pairs.append((case, results))
                metadata["metrics"][key] = score(pairs)
                metadata["p95"][key] = await latency(arm, mode == "warm")
                print(key, metadata["metrics"][key]["cases"], metadata["p95"][key], flush=True)
    (directory / "report.json").write_text(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--held-out", action="store_true")
    args = parser.parse_args()
    logging.getLogger("aether.agent").setLevel(logging.CRITICAL)
    asyncio.run(measure(args.directory, args.held_out))
