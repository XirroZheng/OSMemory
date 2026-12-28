"""Hold L3 search trials fixed and vary only the model and the visible source history."""

import argparse
import json
import random
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from itertools import combinations, product
from pathlib import Path
from statistics import mean

from client import load_model
from retrieval.tuning import aggregate

from .deployment import compare
from .online import (
    ARMS,
    BLOCK_IDS,
    STEPS,
    TEST,
    decide,
    histories,
    menu_labels,
    question,
    read,
    requests,
    save,
    source_bank,
)
from .paired import interval, paired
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


def run(output, queries, clients=None, workers=1, *, passes=PASSES):
    """Seal the prompt digests up front. Replay saved calls without reading model credentials."""
    plan = output / "plan.json"
    if clients:
        output.mkdir(mode=0o700, exist_ok=True)
    saved = json.loads(plan.read_text()) if plan.exists() else None
    specs = requests(clients) if clients else saved["models"]
    inputs_id = digest([(key, queries[key]) for key in sorted(queries)])
    manifest = {"inputs": inputs_id, "models": specs, "passes": list(passes)}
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
        for repeat in passes:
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


def disagreement(left, right=None):
    """Unordered within-condition pairs, or all pairs across two conditions."""
    pairs = combinations(left, 2) if right is None else product(left, right)
    return mean(a != b for a, b in pairs)


def effect(changes):
    """Exact service-stratified resampling, keeping both trajectories and all passes together."""
    groups = [
        [sum(x for (s, t, _), x in changes.items() if s == service and t == task) for task in TEST]
        for service in SERVICES
    ]
    scale = 100 / len(changes)
    return [round(n * scale, 2) for n in (sum(changes.values()), *interval(groups))]


def summary(rows):
    """Estimate the value of history separately from repeated-decision variation."""
    failed = sum(r["choice"] is None for r in rows)
    cases = defaultdict(lambda: defaultdict(list))
    for r in rows:
        cases[r["profile"], r["arm"]][r["service"], r["task"], r["seed"]].append(r)
    models = sorted({p for p, _ in cases})
    gains = {}
    results = {"failed": failed}
    for name in models:
        baseline = cases[name, "current"]
        for arm in ARMS:
            group = cases[name, arm]
            corrections, regressions, switched, within, excess = [], [], [], [], []
            changes = {}
            following = conflicts = errors_in_conflict = missing_a = missing_b = errors_a = errors_b = 0
            rates = []
            for key, trials in group.items():
                a, b = baseline[key], trials
                if any(sorted(r["pass"] for r in rs) != list(PASSES) for rs in (a, b)):
                    raise ValueError("incomplete repeat group")
                a, b = ([r for r in rs if r["choice"] is not None] for rs in (a, b))
                if min(len(a), len(b)) < 2:
                    return {"failed": failed, "insufficient_repeats": True}
                x, y = ([r["choice"] for r in rs] for rs in (a, b))
                ea, eb = (sum(r["error"] for r in rs) for rs in (a, b))
                errors_a += ea
                errors_b += eb
                missing_a += len(PASSES) - len(a)
                missing_b += len(PASSES) - len(b)
                # Integer counts over unequal repeat counts must not change a trajectory's weight.
                rates.append(Fraction(eb, len(b)))
                changes[key] = Fraction(ea, len(a)) - rates[-1]
                if b[0]["current"] != b[0]["history"]:
                    conflicts += len(b)
                    errors_in_conflict += sum(r["error"] for r in b)
                    following += sum(r["choice"] == r["history"] for r in b)
                within.append(disagreement(y))
                if arm != "current":
                    switched.append(disagreement(x, y))
                    excess.append(switched[-1] - (disagreement(x) + within[-1]) / 2)
                    # Average over all pairs; independent calls have no shared model seed.
                    corrections.append(mean(i["error"] > j["error"] for i, j in product(a, b)))
                    regressions.append(mean(i["error"] < j["error"] for i, j in product(a, b)))
            item = results[f"{name}/{arm}"] = {
                "errors": errors_b,
                "missing": missing_b,
                "error_pct": round(float(mean(rates)) * 100, 2),
                "unstable": sum(u > 0 for u in within),
                "within": mean(within),
                "follow_history": following,
                "conflicts": conflicts,
                "errors_in_conflict": errors_in_conflict,
            }
            if arm != "current":
                item.update(
                    gain_pp=effect(changes),
                    missing_bounds_pp=[
                        round(100 * d / (len(group) * len(PASSES)), 2)
                        for d in (errors_a - errors_b - missing_b, errors_a - errors_b + missing_a)
                    ],
                    switch=mean(switched),
                    excess=mean(excess),
                    corrected=mean(corrections),
                    introduced=mean(regressions),
                )
            if arm == "repeat":
                gains[name] = changes
    for a, b in combinations(models, 2):
        results[f"{a}-{b}"] = effect({k: x - gains[b][k] for k, x in gains[a].items()})
    return results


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
    print(json.dumps(summary(rows), indent=2))


if __name__ == "__main__":
    main()
