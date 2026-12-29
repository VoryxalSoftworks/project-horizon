"""Command line: `python -m horizon.benchmarks run|compare|list|prepare-m5|grid`."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from horizon.benchmarks.compare import COVERAGE_BAND, compare, is_judged, outside_band
from horizon.benchmarks.m5 import prepare
from horizon.benchmarks.manifest import load_manifest
from horizon.benchmarks.results import INTERMITTENT_PREFIX, Result
from horizon.benchmarks.runner import pretrained, run


def _number(value: float | None) -> str:
    return "-" if value is None else f"{value:.4f}"


def _run(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.manifest)
    extra = {}
    for named in args.pretrained:
        model, _, directory = named.partition("=")
        if not directory:
            print("run: --pretrained takes NAME=DIRECTORY", file=sys.stderr)
            return 2
        try:
            extra[model] = pretrained(model, Path(directory))
        except KeyError:
            print(f"run: {model} is not a pretrained model", file=sys.stderr)
            return 2
    result, path = run(
        manifest, args.dataset, args.data_dir, every_model=args.every_model, extra=extra, chosen=args.chosen
    )
    split = result.split
    print(
        f"{result.dataset}: {split.series} series, {split.train_periods} training periods, "
        f"{split.horizon} test periods from {split.test_start}, {split.intermittent_series} intermittent or lumpy"
    )
    for name, model in result.models.items():
        whole = {m: v for m, v in model.metrics.items() if not m.startswith(INTERMITTENT_PREFIX)}
        apart = {m.removeprefix(INTERMITTENT_PREFIX): v for m, v in model.metrics.items() if m not in whole}
        print(f"  {name} ({model.seconds:.2f} s): " + "  ".join(f"{m} {_number(v)}" for m, v in whole.items()))
        if apart:
            print("    intermittent and lumpy: " + "  ".join(f"{m} {_number(v)}" for m, v in apart.items()))
    if result.chosen_coverage:
        print("  coverage of the chosen forecast's 80 % interval, by scope (share, periods):")
        print("    " + "  ".join(f"{c.scope} {_number(c.share)} ({c.periods})" for c in result.chosen_coverage))
        print("  coverage of the range of groups of series, by level (share, periods):")
        shown = [
            f"{c.scope} {_number(c.share)} ({c.periods}{'' if is_judged(result, c) else ', not judged'})"
            for c in result.level_coverage
        ]
        print("    " + "  ".join(shown))
        _print_outside(result)
    print(f"written to {path}")
    if result.commit == "unknown":
        print("warning: not in a git repository, so the result records no commit", file=sys.stderr)
    return 0


def _print_outside(result: Result) -> None:
    for scope in outside_band(result):
        band = f"{COVERAGE_BAND[0]:.0%}-{COVERAGE_BAND[1]:.0%}"
        print(f"  coverage of the chosen forecast, {scope.scope}: {_number(scope.share)}  <- outside {band}")


def _compare(args: argparse.Namespace) -> int:
    base, head = Result.read(args.base), Result.read(args.head)
    print(f"{base.dataset}: {base.commit[:12]} -> {head.commit[:12]}")
    if base.host != head.host:
        print("note: the results come from different machines or library versions; run times are not comparable")
    for change in compare(base, head):
        relative = "" if change.relative is None else f" ({change.relative:+.2%})"
        flag = f"  <- {change.reason}" if change.flagged else ""
        print(f"  {change.model} {change.metric}: {_number(change.base)} -> {_number(change.head)}{relative}{flag}")
    _print_outside(head)
    return 0


def _list(args: argparse.Namespace) -> int:
    for name, dataset in load_manifest(args.manifest).datasets.items():
        print(f"{name}  [{dataset.source}]  {dataset.description}")
    return 0


def _prepare_m5(args: argparse.Namespace) -> int:
    prepared = prepare(args.source, args.out, store=args.store)
    print(
        f"{args.store}: {prepared.series} series ({prepared.never_sold} items never sold, left out), weeks "
        f"{prepared.first_period} to {prepared.last_period}, written to {args.out.resolve()}"
    )
    print(f'sha256 = "{prepared.sha256}"')
    return 0


def _grid(args: argparse.Namespace) -> int:
    from horizon.benchmarks import grid  # noqa: PLC0415 - the API and its settings load only for this one

    size = grid.Size(args.millions * grid.MILLION if args.millions else 1)
    text, within = grid.report(*grid.run(args.repeats, Path(__file__).resolve().parents[3], size), size)
    print(text)
    return 0 if within else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m horizon.benchmarks", description="Run the forecasting benchmark suite."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    manifest = argparse.ArgumentParser(add_help=False)
    manifest.add_argument("--manifest", type=Path, default=Path("benchmarks/datasets.toml"), help="datasets manifest")

    run_parser = commands.add_parser("run", parents=[manifest], help="score every model on one dataset")
    run_parser.add_argument("dataset", help="dataset name from the manifest (`list` shows them)")
    run_parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data/benchmarks"),
        help="generated datasets and results (git-ignored)",
    )
    run_parser.add_argument(
        "--every-model", action="store_true", help="also score the models runs compute only on request (AutoARIMA)"
    )
    run_parser.add_argument(
        "--chosen",
        action="store_true",
        help="also score what a run would publish: the models chosen per series and their calibrated intervals",
    )
    run_parser.add_argument(
        "--pretrained",
        action="append",
        default=[],
        metavar="NAME=DIRECTORY",
        help="also score a pretrained model from a local copy of its pinned weights; repeatable",
    )
    run_parser.set_defaults(handler=_run)

    compare_parser = commands.add_parser("compare", help="compare two result files of the same dataset")
    compare_parser.add_argument("base", type=Path, help="result of the base commit")
    compare_parser.add_argument("head", type=Path, help="result of the head commit")
    compare_parser.set_defaults(handler=_compare)

    list_parser = commands.add_parser("list", parents=[manifest], help="list the datasets of the manifest")
    list_parser.set_defaults(handler=_list)

    m5_parser = commands.add_parser("prepare-m5", help="turn the public M5 files into one store's weekly dataset")
    m5_parser.add_argument("source", type=Path, help="directory with the M5 calendar, sales and price files")
    m5_parser.add_argument("out", type=Path, help="directory for the canonical files to upload")
    m5_parser.add_argument("--store", default="CA_1", help="M5 store id (default CA_1), or ALL for the ten stores")
    m5_parser.set_defaults(handler=_prepare_m5)

    grid_parser = commands.add_parser("grid", help="time the planning grid on 200,000 series, on the local stack")
    grid_parser.add_argument("--repeats", type=int, default=200, help="requests of each kind of query (default 200)")
    grid_parser.add_argument("--millions", type=int, help="time only metric queries, on this many million series")
    grid_parser.set_defaults(handler=_grid)

    args = parser.parse_args(argv)
    try:
        code: int = args.handler(args)
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
