"""Run from the project root with python3 -B -m experiment."""
import argparse
import fcntl
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import re
import sys

from client import Budget, ChatCompletions
from memory import MemoryReader
from .dataset import code_hash, dump, load, prepare
from .metrics import summarize_models, summarize_offline
from .offline import evaluate
from .trial import OPERATIONS, question, trial

RUNS = Path(__file__).resolve().parent / "runs"


def _name(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise argparse.ArgumentTypeError("use a short run name, not a path")
    return value


def parse():
    parser = argparse.ArgumentParser(description="运行记忆配对实验。仅 run 会连接模型。")
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare", help="生成冻结数据集并离线核验 L3/L4")
    run = commands.add_parser("run", help="用指定配置发起实际模型请求，可能计费")
    report = commands.add_parser("report", help="只读查看本地实验结果")
    for p in (prep, run, report):
        p.add_argument("name", type=_name, help="experiment/runs 下的数据集名")
    prep.add_argument("--source", choices=["synthetic", "live"], default="synthetic")
    prep.add_argument("--pairs", type=int, default=4)
    prep.add_argument("--rounds", type=int, default=16)
    prep.add_argument("--seed", type=int, default=42)
    prep.add_argument("--interval", type=float, default=.1, help="真实采集的目标轮间隔，秒")
    run.add_argument("--profile", required=True)
    run.add_argument("--model", help="可选的临时模型名")
    run.add_argument("--session", type=_name, required=True, help="结果批次名，同名同配置可续跑")
    run.add_argument("--pairs", type=int, required=True, help="只运行数据集前 N 对，每对 3 个问题 × 组数")
    run.add_argument("--groups", default="ABCD", help="默认 ABCD，可选 H（只开放 get_history）")
    run.add_argument("--bytes", type=int, default=65536, help="每题原始历史或工具回应总字节上限")
    run.add_argument("--max-rounds", type=int, default=6)
    run.add_argument("--max-calls", type=int, default=8)
    run.add_argument("--timeout", type=float, default=120)
    report.add_argument("--session", type=_name)
    return parser.parse_args()


def _digest(root):
    return sha256((root / "dataset.json").read_bytes()).hexdigest()


def offline(root, dataset):
    reader = MemoryReader(root / "snapshots")
    scores = []
    for c in dataset["cases"]:
        metrics = evaluate(reader, c)
        scores.append(dict(case_id=c["target"]["experiment"], pair=c["pair"], stratum=c["stratum"],
                           label=c["label"], metrics=metrics))
    summary = summarize_offline(scores)
    dump(root / "offline.json", dict(scores=scores, summary=summary, dataset_sha256=_digest(root)))
    return summary


def session_report(folder):
    config = load(folder / "config.json")
    rows = [load(path) for path in sorted(folder.glob("trial-*.json"))]
    return dict(planned=config["planned"], completed=len(rows), model=config["model"],
                **summarize_models(rows, config["seed"]))


def run(root, args):
    data = load(root / "dataset.json")
    if not 1 <= args.pairs <= data["pairs"]:
        raise ValueError("--pairs out of range")
    if not args.groups or len(set(args.groups)) != len(args.groups) or set(args.groups) - OPERATIONS.keys():
        raise ValueError("use distinct groups from ABCDH")
    audit = load(root / "offline.json")
    if audit["dataset_sha256"] != _digest(root):
        raise ValueError("dataset changed since the offline audit")
    if not all(row["metrics"][k] for row in audit["scores"]
               for k in ("context_ok", "changes_ok", "window_changes_ok")):
        raise ValueError("offline L3 or L4 consistency check failed; inspect offline.json")
    version = code_hash()
    if data["code_hash"] != version:
        print("Warning: runner source changed since capture. Recording both hashes.", file=sys.stderr)
    budget = Budget(max_rounds=args.max_rounds, max_calls=args.max_calls,
                    timeout_seconds=args.timeout, max_tool_bytes=args.bytes)
    jobs = [(case, group) for case in data["cases"] if case["pair"] < args.pairs for group in args.groups]
    random.Random(data["seed"]).shuffle(jobs)
    for case, group in jobs:
        question(case, group, args.bytes)  # Validate the full B payload before any paid call.
    client = ChatCompletions.from_profile(args.profile, model=args.model)
    config = dict(profile=args.profile, model=client.model, reasoning_effort=client.reasoning_effort,
                  groups=args.groups, pairs=args.pairs,
                  seed=data["seed"], planned=len(jobs), budget=asdict(budget),
                  source=data["source"], capture_hash=data["code_hash"], runner_hash=version,
                  dataset_sha256=audit["dataset_sha256"])
    folder = root / "sessions" / args.session
    if folder.exists():
        if load(folder / "config.json") != config:
            raise ValueError("session configuration changed; select a new --session")
    else:
        folder.mkdir(mode=0o700, parents=True)
        dump(folder / "config.json", config)
    with (folder / "config.json").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _execute(folder, MemoryReader(root / "snapshots"), jobs, client, budget)
    return session_report(folder)


def _execute(folder, reader, jobs, client, budget):
    for i, (case, group) in enumerate(jobs, 1):
        path = folder / f"trial-{i:05}.json"
        if path.exists():
            continue
        tmp = path.with_suffix(".tmp")
        if tmp.exists():
            raise ValueError(f"inspect incomplete file {tmp}")
        print(f"{i}/{len(jobs)} group {group}", flush=True)
        row = trial(client, reader, case, group, budget)
        dump(tmp, row)
        tmp.rename(path)
        reason = row["result"]["stop_reason"]
        print(reason, flush=True)
        if reason not in ("stop", "round_limit", "byte_limit", "call_limit", "length"):
            print("Transport/provider or format failure. Recorded; paused to avoid repeated requests.",
                  file=sys.stderr)
            break


def main():
    os.umask(0o077)
    args = parse()
    root = RUNS / args.name
    if args.command == "prepare":
        prepare(root, source=args.source, pairs=args.pairs, rounds=args.rounds, seed=args.seed,
                interval=args.interval)
        summary = offline(root, load(root / "dataset.json"))
        print(root)
    elif args.command == "run":
        summary = run(root, args)
    elif args.session:
        summary = session_report(root / "sessions" / args.session)
    else:
        summary = load(root / "offline.json")["summary"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"experiment: {exc}")
