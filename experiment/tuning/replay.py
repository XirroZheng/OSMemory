"""Hold L3 search trials fixed and vary only the model and the visible source history."""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from itertools import product
from pathlib import Path

from client import load_model
from retrieval.tuning import aggregate

from .deployment import compare
from .online import (
    ARMS,
    BLOCK_IDS,
    INSTRUCTIONS,
    STEPS,
    TEST,
    decide,
    histories,
    menu_labels,
    question,
    read,
    save,
    source_bank,
)
from .paired import paired
from .protocol import config_id, digest, rank
from .scoring import write_csv
from .services import SERVICES

PASSES = (1, 2, 3)


def inputs(folders, bank):
    """Build each prompt only from the source bank and the isolated search store."""
    queries = {}
    for folder in folders:
        plan = json.loads((folder / "plan.json").read_text())
        service, seed = plan["service"], plan["seed"]
        sources, env = source_bank(bank / service / "sources", service)
        if plan["source_digest"] != digest(env):
            raise ValueError("source bank changed")
        for task in TEST:
            case = folder / task
            measured = read(case / "search", service, task)
            if [s.trial.block for s in measured] != list(range(STEPS + 1)):
                raise ValueError("incomplete search")
            candidates = [config_id(s.trial.settings) for s in measured]
            traffic = measured[0].trial.features
            rate, burst = traffic["rate"], traffic["burst"]
            labels = menu_labels(seed + 1000 * TEST.index(task))
            past, _ = histories(sources, service, rate, burst, labels, candidates)
            for arm in ARMS:
                key = (service, seed, task, arm)
                query = question(service, rate, burst, labels, past[arm], measured, True)
                if key in queries:
                    raise ValueError("duplicate decision")
                queries[key] = query
    return queries


def requests(profiles):
    settings = {(m.protocol, m.endpoint_sha256, m.reasoning_effort) for m in profiles.values()}
    if len(settings) != 1 or len({m.model for m in profiles.values()}) != len(profiles):
        raise ValueError("use distinct models on a common protocol, endpoint and effort")
    return {
        name: {
            "protocol": m.protocol,
            "endpoint": m.endpoint_sha256,
            "expected_model": m.model,
            "effort": m.reasoning_effort,
            "instructions": INSTRUCTIONS,
            "stream": True,
            "timeout": 90,
        }
        for name, m in profiles.items()
    }


def run(output, queries, clients=None, workers=1):
    """Seal the prompt digests up front. Replay saved calls without reading model credentials."""
    plan = output / "plan.json"
    if clients:
        output.mkdir(mode=0o700, exist_ok=True)
    saved = json.loads(plan.read_text()) if plan.exists() else None
    specs = requests(clients) if clients else saved["models"]
    inputs_id = digest([(key, queries[key]) for key in sorted(queries)])
    manifest = {"inputs": inputs_id, "models": specs, "passes": list(PASSES)}
    if saved is None:
        save(plan, manifest)
    elif manifest != saved:
        raise ValueError("decision inputs or models changed")

    def choose(job):
        profile, key, repeat = job
        path = output / ("-".join(map(str, (*key, profile, repeat))) + ".json")
        client = clients[profile] if clients and not path.exists() else None
        return decide(path, queries[key], specs[profile], client)

    choices = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for repeat in PASSES:
            jobs = list(product(sorted(specs), sorted(queries), [repeat]))
            random.Random(83000 + repeat).shuffle(jobs)
            for i in range(0, len(jobs), 12):
                batch = jobs[i : i + 12]
                choices.update(zip(batch, pool.map(choose, batch), strict=True))
                if clients:
                    print("pass", repeat, i + len(batch), "/", len(jobs), flush=True)
    return choices


def score(choices, pairs, folders):
    """Only the scoring pass opens blind stores. A failed response is explicit."""
    grids = {}
    for folder in folders:
        plan = json.loads((folder / "plan.json").read_text())
        service, seed = plan["service"], plan["seed"]
        for task in TEST:
            samples = read(folder / task / "blind", service, task)
            grid = aggregate(samples, config_key=config_id, blocks=BLOCK_IDS)[task]
            grids[service, task, seed] = {k: e.metrics for k, e in grid.items()}
    for (profile, (service, seed, task, arm), repeat), pick in sorted(choices.items()):
        case = service, task, seed
        ref = pairs[case]
        grid = grids[case]
        best = ref["current"]["best_seen"]
        current = ref["rule_current"]["deploy"]
        history = ref["rule_median"]["deploy"]
        yield {
            "service": service,
            "task": task,
            "seed": seed,
            "profile": profile,
            "arm": arm,
            "pass": repeat,
            "choice": pick,
            "current": current,
            "history": history,
            "best": best,
            "best_p99_ms": grid[best]["p99_ms"],
            "p99_ms": grid[pick]["p99_ms"] if pick is not None else None,
            "feasible": int(not rank(grid[pick])[0]) if pick is not None else None,
            "error": int(compare(grid[pick], grid[best]) == "loss") if pick is not None else None,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("infer", "score"))
    parser.add_argument("folders", type=Path, nargs="+")
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profiles", nargs="+")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    queries = inputs(args.folders, args.sources)
    if args.action == "infer":
        if not args.profiles:
            parser.error("infer requires --profiles")
        clients = {p: load_model(p) for p in args.profiles}
        run(args.output, queries, clients, args.workers)
        return
    choices = run(args.output, queries)
    pairs = paired(args.folders, args.sources)
    rows = list(score(choices, pairs, args.folders))
    for service in SERVICES:
        write_csv(service, args.output / f"{service}.csv", [r for r in rows if r["service"] == service])
    print(len(rows), "decisions,", sum(r["choice"] is None for r in rows), "failed")


if __name__ == "__main__":
    main()
