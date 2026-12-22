"""Run and independently replay a blinded tuning study."""

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from client import load_model

from .dataset import features, load
from .protocol import DEFAULT_MODES, GRID, MODES, digest
from .scoring import baselines, export_evidence, report, shared_candidates, threshold
from .search import ask, decode, next_prompt, plan

INSTRUCTIONS = "Follow the user's instructions exactly."
MAX_ATTEMPTS = 2
RETRY_POLICY = {"max_retries": MAX_ATTEMPTS - 1, "retry_on": "any_failed_decision"}


def plans(service, sources, profiles, tasks, modes, seeds):
    pairs = [(w, seed) for w in tasks for seed in seeds]
    random.Random(2301).shuffle(pairs)
    for n, (task, seed) in enumerate(pairs):
        offset = n % len(modes)
        for mode in modes[offset:] + modes[:offset]:
            yield plan(service, task, seed, mode, sources, profiles[task])


def freeze(folder, dataset, items, budget, request):
    path = folder / "plan.json"
    header = {"dataset": dataset, "arms": items, "budget": budget, "transport": request}
    if not path.exists():
        if request is None:
            raise ValueError("no saved study to score")
        folder.mkdir()
        with path.open("x") as f:
            json.dump(header, f, sort_keys=True, allow_nan=False)
    saved = json.loads(path.read_text())
    if request is None:
        header["transport"] = {**saved["transport"], **RETRY_POLICY}
    if saved != header:
        raise ValueError("data, schedule or transport changed; use a new round")
    return saved["transport"]


def trajectory(path, item, table, budget, request, client=None):
    """Append every reply before using it. Rebuild the trajectory on score or resume."""
    feedback, choices, errors, tokens = {}, [], [], []
    replies = path.read_text().splitlines() if path.exists() else []
    count = 0
    first_try_steps = 0
    through_step = []
    initial_tokens = None
    failure = None
    for step in range(1, budget + 1):
        prompt = next_prompt(item, feedback, budget)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            key = {"step": step, "attempt": attempt, "prompt_sha": digest(prompt)}
            if count < len(replies):
                record = json.loads(replies[count])
                if record["key"] != key:
                    raise ValueError(f"unexpected prompt or step in {path}")
                reply = record["reply"]
            elif client is not None:
                reply = ask(client, prompt, request)
                with path.open("a") as f:
                    print(json.dumps({"key": key, "reply": reply}, allow_nan=False), file=f)
            else:
                raise ValueError(f"incomplete log: {path}")
            count += 1
            label, failure = decode(item, feedback, reply, request["expected_model"])
            usage = reply.get("usage", {}).get("prompt_tokens")
            if type(usage) is int and usage > 0:
                tokens.append(usage)
                if count == 1:
                    initial_tokens = usage
            if failure is None:
                break
            errors.append(failure)
        if failure:
            break
        if not errors:
            first_try_steps += 1
        through_step.append(sum(tokens) if len(tokens) == count else None)
        config = item["menu"][label]
        choices.append(config)
        feedback[label] = table[config].metrics
    if count < len(replies):
        raise ValueError(f"surplus replies in {path}")
    return {
        "task": item["task"],
        "mode": item["mode"],
        "seed": item["seed"],
        "start": item["start"],
        "choices": choices,
        "error": failure,
        "attempts": count,
        "errors": errors,
        "tokens": sum(tokens) if tokens else None,
        "usage_n": len(tokens),
        "initial_tokens": initial_tokens,
        "first_try_steps": first_try_steps,
        "through_step": through_step,
    }


def run(folder, items, tables, budget, request, *, client=None, workers=1):
    def execute(item):
        name = "{task}-{seed}-{mode}".format(**item)
        result = trajectory(folder / (name + ".jsonl"), item, tables[item["task"]], budget, request, client)
        if client is not None:
            print(name, len(result["choices"]), result["error"] or "complete", flush=True)
        return result

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(execute, items))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "infer", "score"))
    parser.add_argument("data", type=Path)
    parser.add_argument("--round", default="study")
    parser.add_argument("--output", type=Path, help="new score directory (default: <round>-scores)")
    parser.add_argument("--seeds", type=int, nargs="+", default=[11, 23])
    parser.add_argument("--tasks", nargs="+")
    parser.add_argument("--modes", choices=MODES, nargs="+", default=list(DEFAULT_MODES))
    parser.add_argument("--budget", type=int, default=4)
    parser.add_argument("--profile", default="main")
    parser.add_argument("--expected-model")
    parser.add_argument("--effort")
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.output is not None and args.action != "score":
        parser.error("--output is only for score")
    if not args.round or Path(args.round).name != args.round or args.round == "..":
        parser.error("expected one round directory name")
    service, sources, profiles, targets, validation, dataset = load(args.data)
    tasks = args.tasks or list(profiles)
    if not set(tasks) <= profiles.keys():
        parser.error("unknown task in dataset")
    for keys in (tasks, args.modes, args.seeds):
        if len(keys) != len(set(keys)):
            parser.error("duplicate conditions")
    if not 0 < args.budget < len(GRID) or min(args.timeout, args.workers) <= 0:
        parser.error("invalid budget, timeout or worker count")
    items = list(plans(service, sources, profiles, tasks, args.modes, args.seeds))
    candidates = shared_candidates(items)
    tables = {w: targets[w] for w in tasks}
    heldout = {w: validation[w] for w in tasks if w in validation}
    for table in (*tables.values(), *heldout.values()):
        threshold(table, 0.05)
    folder = (args.data.parent if args.data.is_file() else args.data) / args.round
    if args.action == "inspect":
        print(service, dataset, len(items), "paths,", len(items) * args.budget, "decision slots")
        for item in items:
            print(item["task"], item["seed"], item["mode"], len(item["evidence"]), digest(item["prefix"]))
        return
    client = request = None
    if args.action == "infer":
        if not args.expected_model:
            parser.error("infer requires --expected-model")
        client = load_model(args.profile, reasoning_effort=args.effort)
        request = {
            "protocol": client.protocol,
            "endpoint_sha256": client.endpoint_sha256,
            "model": client.model,
            "expected_model": args.expected_model,
            "instructions": INSTRUCTIONS,
            "stream": args.stream,
            "reasoning_effort": client.reasoning_effort,
            "timeout": args.timeout,
            "workers": args.workers,
            **RETRY_POLICY,
        }
    request = freeze(folder, dataset, items, args.budget, request)
    paths = run(folder, items, tables, args.budget, request, client=client, workers=args.workers)
    if client is not None:
        return
    for task in tasks:
        (start,) = profiles[task]
        orders = baselines(sources, features(profiles[task]), start=start, candidate=candidates.get(task))
        for mode, order in orders.items():
            paths.append(
                {
                    "task": task,
                    "mode": mode,
                    "seed": None,
                    "start": start,
                    "choices": order[: args.budget],
                    "attempts": 0,
                    "errors": [],
                    "usage_n": 0,
                }
            )
    output = (args.output or folder.with_name(f"{args.round}-scores")).resolve()
    if output.is_relative_to(folder.resolve()):
        parser.error("keep score output outside the frozen round")
    try:
        output.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        parser.error("score directory already exists; choose a new --output")
    export_evidence(service, output, sources, profiles, tables, heldout, items, paths)
    # Replay the same decisions against a second grid. Its measurements never feed back.
    for stage, grid in (("matrix", tables), ("validation", heldout)):
        if not grid:
            continue
        cohort = [p for p in paths if p["task"] in grid]
        for tolerance in (0.05, 0.10):
            root = output / stage / f"within-{round(tolerance * 100)}pct"
            root.mkdir(parents=True)
            print(stage, tolerance)
            for row in report(service, root, grid, cohort, args.budget, tolerance, candidates, args.modes):
                print(row)


if __name__ == "__main__":
    main()
