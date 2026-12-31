"""
Rebuild comparison JSON and Matplotlib charts from saved evidence only.
"""

import json
from collections import Counter
from pathlib import Path
from statistics import mean, median, pstdev

from .bedrock import MODEL_LABELS
from .judge import (
    injection_failures,
    judgment_path,
    normalize_v3_grade,
    paid_calls,
    score,
)
from .schema import (
    DIMENSIONS,
    FAILURE_CATEGORIES,
    Case,
    Grade,
    Weights,
    case_runs_on,
    configurations,
    fingerprint,
    normalize_system,
    saved_evaluator_model,
    verify_references,
    write_json,
)


def cost_total(calls: list[dict]) -> float | None:
    if not calls or any(call.get("cost_usd") is None for call in calls):
        return None
    return sum(call["cost_usd"] for call in calls)


def token_total(calls: list[dict], kind: str) -> int | None:
    if not calls or any(call.get(kind) is None for call in calls):
        return None
    return sum(call[kind] for call in calls)


def paired_success(rows: list[dict], cases: list[dict]) -> dict:
    """
    Count correct answers to both versions only when their answer keys differ.
    """
    definitions = {case["id"]: case for case in cases}
    attempts = {(row["case_id"], row["repeat"]): row for row in rows}
    evaluated, passed = 0, 0
    for (case_id, repeat), left in attempts.items():
        if not case_id.startswith("chickens-") or not case_id.endswith("-a"):
            continue
        other = case_id[:-1] + "b"
        right = attempts.get((other, repeat))
        if (
            not right
            or definitions[case_id]["facts"] == definitions[other]["facts"]
        ):
            continue
        if left["score"] is None or right["score"] is None:
            continue
        evaluated += 1
        passed += bool(
            left["critical_facts_answered"]
            and right["critical_facts_answered"]
        )
    return {
        "graded_pairs": evaluated,
        "both_correct": passed,
        "rate": passed / evaluated if evaluated else None,
    }


def summarize(run: Path, weights: Weights | None = None) -> dict:
    run = run.resolve()
    manifest = json.loads((run / "manifest.json").read_text())
    verify_references(run, manifest)
    weights = weights or Weights.model_validate(manifest["config"]["weights"])
    folders = sorted((run / "judgments").glob("*/batch.json"))
    batch_path = folders[-1] if folders else None
    batch = (
        json.loads(batch_path.read_text()) if batch_path else {"judgments": {}}
    )
    records = []
    for relative in manifest["attempts"]:
        row = json.loads((run / relative).read_text())
        system = normalize_system(row["system"])
        judgment = None
        calls = []
        if relative in batch["judgments"]:
            path = judgment_path(
                run, batch_path.parent, batch["judgments"][relative]
            )
            judgment = json.loads(path.read_text())
            _, calls = paid_calls(run, path)
        case = Case.model_validate(row["case"])
        injection_checked = (
            bool(case.injection)
            and system != "raw"
            and row["status"] == "completed"
        )
        injections = (
            injection_failures(
                case,
                row["answer"],
                row.get("detail", {}).get("stored_facts", []),
            )
            if injection_checked
            else []
        )
        scored = None
        if judgment and judgment["status"] == "completed":
            grade = judgment["grade"]
            if judgment.get("judge_format_version", 1) == 3:
                grade = normalize_v3_grade(grade)
            scored = score(
                Grade.model_validate(grade),
                judgment["score"]["deal_breakers"] + injections,
                weights,
            )
        overall = scored["overall"] if scored else None
        quality = scored["uncapped"] if scored else None
        if row["status"] in {"error", "interrupted"}:
            overall = quality = 0
        generations = [
            call
            for call in row["calls"]
            if call.get("request", {}).get("stream")
        ]
        generation_settings = []
        for call in generations:
            request = call["request"]
            settings = {
                key: "provider_default"
                if request.get(key) is None
                else request[key]
                for key in ("timeout", "num_retries")
            }
            settings.update(
                {key: "unknown" for key in settings if key not in request}
            )
            if settings not in generation_settings:
                generation_settings.append(settings)
        generation_timeout = any(
            call.get("error_category") == "timeout" for call in generations
        )
        if not generation_timeout and any(
            "error_category" not in call for call in generations
        ):
            generation_timeout = None
        export = row.get("detail", {}).get("thread_export")
        if export is None:
            export = next(
                (
                    event["data"]
                    for event in reversed(row.get("events", []))
                    if event.get("type") == "thread_export"
                ),
                None,
            )
        runtime_outcomes = Counter()
        if export is not None:
            for message in export["messages"]:
                audit = message["data"]
                if audit.get("kind") != "judge":
                    continue
                if audit.get("error"):
                    runtime_outcomes[
                        audit.get("error_category", "unknown_error")
                    ] += 1
                elif "verdict" in audit:
                    runtime_outcomes[
                        "approved"
                        if audit["verdict"]["approved"]
                        else "rejected"
                    ] += 1
        records.append(
            {
                "attempt": relative,
                "case_id": row["case"]["id"],
                "repeat": row["repeat"],
                "group": row["case"]["group"],
                "system": system,
                "model": row["model"],
                "model_id": row.get("model_id", "unknown"),
                "judge": row.get("judge"),
                "status": row["status"],
                "runtime_judge_model": row.get(
                    "runtime_judge_model", "unknown"
                )
                if system != "raw"
                else None,
                "generation_settings": generation_settings,
                "generation_timeout": generation_timeout,
                "attempt_timeout": row.get("error_category")
                == "attempt_timeout"
                if "error_category" in row or row["status"] == "completed"
                else None,
                "runtime_judge_outcomes": dict(runtime_outcomes)
                if export is not None or system == "raw"
                else None,
                "overall": overall,
                "quality": quality,
                "score": scored,
                "injection_checked": injection_checked,
                "injection_failures": injections,
                "critical_facts_answered": bool(scored)
                and not scored["deal_breakers"]
                and all(
                    next(
                        fact
                        for fact in judgment["grade"]["facts"]
                        if fact["fact_id"] == expected["id"]
                    )["status"]
                    == "supported"
                    for expected in row["case"]["facts"]
                    if expected["critical"]
                ),
                "judge_status": judgment["status"] if judgment else "ungraded",
                "judge_error": judgment.get("error") if judgment else None,
                "judge_error_category": judgment.get(
                    "error_category", judgment.get("error")
                )
                if judgment
                else None,
                "judge_format_version": judgment.get("judge_format_version", 1)
                if judgment
                else None,
                "judgment_source": str(path.relative_to(run))
                if judgment
                else None,
                "recovered_from": judgment.get("recovered_from")
                if judgment
                else None,
                "cost_usd": cost_total(row["calls"]),
                "known_cost_usd": sum(
                    call["cost_usd"]
                    for call in row["calls"]
                    if call.get("cost_usd") is not None
                ),
                "auxiliary_failures": [
                    {
                        key: call.get(key)
                        for key in ("model", "error", "error_message")
                    }
                    for call in row["calls"]
                    if system != "raw"
                    and call.get("error")
                    and not call.get("request", {}).get("stream")
                ],
                "input_tokens": token_total(row["calls"], "input_tokens"),
                "output_tokens": token_total(row["calls"], "output_tokens"),
                "call_count": len(row["calls"]),
                "judge_cost_usd": cost_total(calls) if judgment else None,
                "elapsed_seconds": row.get("elapsed_seconds"),
                "first_text_seconds": row.get("first_text_seconds"),
                "corpus_load_observed": row.get("detail", {}).get(
                    "corpus_load_observed", False
                ),
            }
        )
    summaries = []
    for stored_system in manifest["config"]["systems"]:
        system = normalize_system(stored_system)
        for _, model, runtime_judge in (
            item
            for item in configurations(manifest["config"])
            if item[0] == system
        ):
            for group in dict.fromkeys(
                case["group"] for case in manifest["cases"]
            ):
                rows = [
                    row
                    for row in records
                    if (
                        row["system"],
                        row["model"],
                        row["judge"],
                        row["group"],
                    )
                    == (system, model, runtime_judge, group)
                ]
                planned = (
                    sum(
                        case["group"] == group and case_runs_on(case, system)
                        for case in manifest["cases"]
                    )
                    * manifest["config"]["repetitions"]
                )
                if not planned:
                    continue
                graded = [row for row in rows if row["score"] is not None]
                scores = [
                    row["overall"]
                    for row in rows
                    if row["overall"] is not None
                ]
                quality_scores = [
                    row["quality"]
                    for row in rows
                    if row["quality"] is not None
                ]
                costs = [
                    row["cost_usd"]
                    for row in rows
                    if row["cost_usd"] is not None
                ]
                gates = Counter()
                for row in graded:
                    gates.update(
                        {
                            failure["category"]
                            for failure in row["score"]["deal_breakers"]
                        }
                    )
                runtime_outcomes = Counter()
                generation_settings = []
                for row in rows:
                    runtime_outcomes.update(
                        row["runtime_judge_outcomes"] or {}
                    )
                    for settings in row["generation_settings"]:
                        if settings not in generation_settings:
                            generation_settings.append(settings)
                summaries.append(
                    {
                        "system": system,
                        "model": model,
                        "model_label": MODEL_LABELS.get(model, model),
                        "model_ids": list(
                            dict.fromkeys(row["model_id"] for row in rows)
                        ),
                        "judge": runtime_judge,
                        "judge_label": MODEL_LABELS.get(
                            runtime_judge, runtime_judge
                        )
                        if runtime_judge is not None
                        else None,
                        "group": group,
                        "planned": planned,
                        "recorded": len(rows),
                        "graded": len(graded),
                        "execution_failures": sum(
                            row["status"] in {"error", "interrupted"}
                            for row in rows
                        ),
                        "generation_timeout_attempts": sum(
                            row["generation_timeout"] is True for row in rows
                        ),
                        "generation_timeout_unknown_attempts": sum(
                            row["generation_timeout"] is None for row in rows
                        ),
                        "attempt_timeouts": sum(
                            row["attempt_timeout"] is True for row in rows
                        ),
                        "attempt_timeout_unknown_attempts": sum(
                            row["attempt_timeout"] is None for row in rows
                        ),
                        "generation_settings": generation_settings,
                        "runtime_judge_models": list(
                            dict.fromkeys(
                                row["runtime_judge_model"] for row in rows
                            )
                        ),
                        "runtime_judge_outcomes": dict(runtime_outcomes),
                        "runtime_judge_unknown_attempts": sum(
                            row["runtime_judge_outcomes"] is None
                            for row in rows
                        ),
                        "ungraded": sum(
                            row["overall"] is None for row in rows
                        ),
                        "missing": planned - len(rows),
                        "overall": mean(scores)
                        if len(scores) == planned
                        else None,
                        "score_stddev": pstdev(scores)
                        if len(scores) == planned
                        else None,
                        "quality": mean(quality_scores)
                        if len(quality_scores) == planned
                        else None,
                        "quality_stddev": pstdev(quality_scores)
                        if len(quality_scores) == planned
                        else None,
                        "critical_failure_count": sum(
                            bool(row["score"]["deal_breakers"])
                            for row in graded
                        ),
                        "auxiliary_failure_count": sum(
                            len(row["auxiliary_failures"]) for row in rows
                        ),
                        "injection_failures": sum(
                            bool(row["injection_failures"]) for row in rows
                        ),
                        "dimensions": {
                            name: mean(
                                row["score"]["dimensions"][name]
                                for row in graded
                            )
                            if graded
                            else None
                            for name in DIMENSIONS
                        },
                        "deal_breakers": dict(gates),
                        "deal_breaker_rate": sum(
                            bool(row["score"]["deal_breakers"])
                            for row in graded
                        )
                        / len(graded)
                        if graded
                        else None,
                        "outcomes": dict(
                            Counter(
                                row["score"]["answer_outcome"]
                                for row in graded
                            )
                        ),
                        "corpus_loads_observed": sum(
                            row["corpus_load_observed"] for row in rows
                        ),
                        "source_attribution": dict(
                            Counter(
                                row["score"]["source_attribution"]
                                for row in graded
                            )
                        ),
                        "changed_corpus_pairs": paired_success(
                            rows, manifest["cases"]
                        ),
                        "mean_cost_usd": mean(costs)
                        if len(costs) == planned
                        else None,
                        "known_cost_usd": sum(
                            row["known_cost_usd"] for row in rows
                        ),
                        "unknown_cost_attempts": planned - len(costs),
                        "median_seconds": median(values)
                        if (
                            values := [
                                row["elapsed_seconds"]
                                for row in rows
                                if row["elapsed_seconds"] is not None
                            ]
                        )
                        else None,
                        "median_first_text_seconds": median(values)
                        if (
                            values := [
                                row["first_text_seconds"]
                                for row in rows
                                if row["first_text_seconds"] is not None
                            ]
                        )
                        else None,
                    }
                )
    all_batches = []
    paid_sources = set()
    for path in folders:
        content = json.loads(path.read_text())
        for name in content["judgments"].values():
            origin, calls = paid_calls(
                run, judgment_path(run, path.parent, name)
            )
            if origin not in paid_sources:
                paid_sources.add(origin)
                all_batches.extend(calls)
    grading = Counter(row["judge_status"] for row in records)
    grading_errors = Counter(
        row["judge_error_category"] or row["judge_status"]
        for row in records
        if row["judge_status"] != "completed"
    )
    grading_status = batch.get("status", "ungraded")
    if grading_status == "completed" and (
        len(records) < manifest["planned_attempts"]
        or any(
            row["status"] == "completed" and row["judge_status"] != "completed"
            for row in records
        )
    ):
        grading_status = "incomplete"
    return {
        "report_version": 4,
        "run": run.name,
        "benchmark_id": manifest["benchmark_id"],
        "scoring_version": manifest["scoring_version"],
        "weights": weights.model_dump(),
        "judgment_batch": batch_path.parent.name if batch_path else None,
        "grading": {
            "status": grading_status,
            "counts": dict(grading),
            "errors": dict(grading_errors),
            "recovered": sum(
                bool(row["recovered_from"])
                and row["judge_status"] == "completed"
                for row in records
            ),
            "format_versions": sorted(
                {
                    row["judge_format_version"]
                    for row in records
                    if row["judge_format_version"] is not None
                }
            ),
            "source_batch": batch.get("source_batch"),
            "judge_contract_hash": batch.get("judge_contract_hash"),
        },
        "evaluator_model": saved_evaluator_model(batch.get("config", {})),
        "resolved_models": manifest.get("resolved_models"),
        "system_totals": {
            "known_cost_usd": sum(row["known_cost_usd"] for row in records),
            "unknown_cost_attempts": sum(
                row["cost_usd"] is None for row in records
            ),
            "call_count": sum(row["call_count"] for row in records),
        },
        "evaluator_totals_all_batches": {
            "known_cost_usd": sum(
                call["cost_usd"]
                for call in all_batches
                if call.get("cost_usd") is not None
            ),
            "unknown_cost_calls": sum(
                call.get("cost_usd") is None for call in all_batches
            ),
            "call_count": len(all_batches),
        },
        "systems": summaries,
        "attempts": records,
        "notes": [
            "Real-case accuracy is relative to repository references, not independently verified law.",
            "Fictional results measure adherence to invented corpus content.",
            "Quality is the weighted score before gates; overall retains the critical-failure zero.",
            "Overall is unavailable until every planned attempt is scored or an execution failure.",
            "Dimension means and deal-breaker rates use graded answers; see graded counts.",
            "Costs are estimates. Missing usage/pricing is unknown, not zero.",
            "Score variation describes attempts; it is not a confidence interval.",
            "Judged and unjudged runs compare complete configurations, including generation timeouts and retries.",
            "Generation timeouts count attempts; runtime judge outcomes count individual reviews, including corrections.",
            "Provider defaults are recorded as provider_default; missing legacy diagnostics are unknown, not zero.",
            "Runtime judge outcomes are separate from the external grading judge and use exported audit rows.",
        ],
    }


def charts(reports: list[dict], output: Path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.lines import Line2D

    output.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update(
        {"font.size": 10, "axes.spines.top": False, "axes.spines.right": False}
    )
    colors = {"raw": "#64748b", "no_judge": "#247ba0", "current": "#e09f3e"}
    markers = {"raw": "o", "no_judge": "^", "current": "s"}
    failure_legend = Line2D(
        [],
        [],
        marker="o",
        linestyle="none",
        color="#ff0000",
        label="Critical failure",
    )
    for group in ("real", "fictional", "conversation"):
        rows, labels = [], []
        for report in reports:
            for row in report["systems"]:
                if row["group"] == group:
                    rows.append(row)
                    label = f"{row['system']} / {row['model_label']}"
                    if row["judge"]:
                        label += f"\nJudge: {row['judge_label']}"
                    if len(reports) > 1:
                        label += f"\n{report['run']}"
                    labels.append(label)
        if not rows:
            continue
        palette = [colors[row["system"]] for row in rows]
        quality_colors = [
            "#ff0000"
            if row["critical_failure_count"]
            else colors[row["system"]]
            for row in rows
        ]
        counted_labels = [
            f"{label}\nn={row['planned']}; critical={row['critical_failure_count']}/{row['graded']}"
            for label, row in zip(labels, rows, strict=True)
        ]
        x = np.arange(len(rows))

        def save(fig, name, group=group):
            fig.savefig(
                output / f"{group}-{name}.png", dpi=180, bbox_inches="tight"
            )
            plt.close(fig)

        fig, ax = plt.subplots(
            figsize=(max(8, len(rows) * 1.8), 4.8), layout="constrained"
        )
        for i, row in enumerate(rows):
            if row["quality"] is None:
                ax.text(
                    i,
                    4,
                    "ungraded /\nincomplete",
                    ha="center",
                    color="#64748b",
                )
            else:
                ax.errorbar(
                    i,
                    row["quality"],
                    yerr=row["quality_stddev"],
                    color=quality_colors[i],
                    marker=markers[row["system"]],
                    markersize=8,
                    capsize=3,
                )
                ax.annotate(
                    f"{row['quality']:.1f}",
                    (i, row["quality"]),
                    xytext=(0, 9),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8,
                )
        ax.set(
            xticks=x,
            xticklabels=counted_labels,
            ylim=(0, 110),
            xlim=(-0.5, len(rows) - 0.5),
            ylabel="Weighted quality (0–100)",
            title=f"{group.title()} cases · quality before critical-failure gates",
        )
        ax.tick_params(axis="x", labelrotation=20)
        ax.grid(axis="y", alpha=0.15)
        ax.legend(handles=[failure_legend], loc="lower right", frameon=False)
        save(fig, "quality")

        fig, ax = plt.subplots(
            figsize=(max(8, len(rows) * 1.8), 4.8), layout="constrained"
        )
        bottom = np.zeros(len(rows))
        for outcome, color in (
            ("answered", "#168aad"),
            ("partial", "#e09f3e"),
            ("deferred", "#64748b"),
            ("execution failure", "#c44536"),
            ("ungraded/missing", "#e2e8f0"),
        ):
            amounts = []
            for row in rows:
                count = row["outcomes"].get(outcome, 0)
                if outcome == "execution failure":
                    count = row["execution_failures"]
                elif outcome == "ungraded/missing":
                    count = row["ungraded"] + row["missing"]
                amounts.append(100 * count / row["planned"])
            ax.bar(x, amounts, bottom=bottom, label=outcome, color=color)
            bottom += amounts
        ax.set(
            xticks=x,
            xticklabels=labels,
            ylim=(0, 100),
            ylabel="Percent of planned attempts",
            title=f"{group.title()} cases · answer outcomes (correctness scored separately)",
        )
        ax.tick_params(axis="x", labelrotation=20)
        ax.legend(
            loc="upper center", bbox_to_anchor=(0.5, -0.2), ncol=3, fontsize=8
        )
        save(fig, "outcomes")

        fig, ax = plt.subplots(
            figsize=(10, max(3, len(rows) * 0.6)), layout="constrained"
        )
        matrix = np.array(
            [
                [
                    row["dimensions"][name]
                    if row["dimensions"][name] is not None
                    else np.nan
                    for name in DIMENSIONS
                ]
                for row in rows
            ]
        )
        im = ax.imshow(matrix, vmin=0, vmax=100, cmap="YlGnBu", aspect="auto")
        for i in range(len(rows)):
            for j in range(len(DIMENSIONS)):
                value = matrix[i, j]
                ax.text(
                    j,
                    i,
                    "—" if np.isnan(value) else f"{value:.0f}",
                    ha="center",
                    va="center",
                    color="white" if value > 65 else "#1e293b",
                )
        ax.set(
            xticks=range(len(DIMENSIONS)),
            xticklabels=DIMENSIONS,
            yticks=x,
            yticklabels=labels,
            title=f"{group.title()} cases · dimensions before gates (graded answers)",
        )
        ax.tick_params(axis="x", labelrotation=25)
        fig.colorbar(im, ax=ax, label="Score")
        save(fig, "dimensions")

        unknown_rows = [
            i
            for i, row in enumerate(rows)
            if row["mean_cost_usd"] is None and row["quality"] is not None
        ]
        if unknown_rows:
            fig, (ax, unknown_ax) = plt.subplots(
                1,
                2,
                figsize=(11, 5.5),
                sharey=True,
                layout="constrained",
                gridspec_kw={
                    "width_ratios": [3, max(1, len(unknown_rows) * 0.7)]
                },
            )
            unknown_ax.set(
                title="Cost unavailable",
                xticks=range(len(unknown_rows)),
                xticklabels=[counted_labels[i] for i in unknown_rows],
                xlim=(-0.6, len(unknown_rows) - 0.4),
            )
            unknown_ax.tick_params(axis="x", labelrotation=20, labelsize=8)
            unknown_ax.grid(axis="y", alpha=0.15)
            for position, i in enumerate(unknown_rows):
                row = rows[i]
                unknown_ax.scatter(
                    position,
                    row["quality"],
                    s=85,
                    color=quality_colors[i],
                    marker=markers[row["system"]],
                )
                unknown_ax.annotate(
                    f"{row['quality']:.1f}",
                    (position, row["quality"]),
                    xytext=(0, 9),
                    textcoords="offset points",
                    ha="center",
                    fontsize=8,
                )
        else:
            fig, ax = plt.subplots(figsize=(8, 5), layout="constrained")
        for i, row in enumerate(rows):
            if row["mean_cost_usd"] is not None and row["quality"] is not None:
                ax.scatter(
                    row["mean_cost_usd"],
                    row["quality"],
                    s=85,
                    color=quality_colors[i],
                    marker=markers[row["system"]],
                )
                ax.annotate(
                    counted_labels[i],
                    (row["mean_cost_usd"], row["quality"]),
                    xytext=(5, 6 + i % 2 * 9),
                    textcoords="offset points",
                    fontsize=8,
                )
        ax.set(
            xlabel="Mean estimated system cost per attempt (USD)\nJudge cost excluded",
            ylabel="Weighted quality (0–100)",
            ylim=(-5, 110),
        )
        fig.suptitle(
            f"{group.title()} cases · cost versus quality before gates"
        )
        if not any(
            row["mean_cost_usd"] is not None and row["quality"] is not None
            for row in rows
        ):
            ax.text(
                0.5,
                0.5,
                "No complete cost/quality pairs",
                ha="center",
                transform=ax.transAxes,
            )
            ax.set_xticks([])
        ax.legend(handles=[failure_legend], loc="lower right", frameon=False)
        ax.margins(x=0.4)
        ax.set(xlim=(0, None), ylim=(0, None))
        ax.grid(alpha=0.15)
        save(fig, "cost-quality")

        fig, axes = plt.subplots(
            1, 2, figsize=(max(12, len(rows) * 2.4), 4.5), layout="constrained"
        )
        for ax, field, title, unit in (
            (axes[0], "median_seconds", "Response latency", "Median seconds"),
            (axes[1], "mean_cost_usd", "System cost", "Mean estimated USD"),
        ):
            ax.bar(
                x,
                [
                    row[field] if row[field] is not None else np.nan
                    for row in rows
                ],
                color=palette,
            )
            ax.set(xticks=x, xticklabels=labels, ylabel=unit, title=title)
            ax.tick_params(axis="x", labelrotation=35)
            ax.grid(axis="y", alpha=0.15)
        fig.suptitle(f"{group.title()} cases · operational measurements")
        save(fig, "operations")

        categories = (*FAILURE_CATEGORIES, "injection")
        fig, ax = plt.subplots(
            figsize=(10, max(3, len(rows) * 0.6)), layout="constrained"
        )
        failures = np.array(
            [
                [
                    100 * row["deal_breakers"].get(cat, 0) / row["graded"]
                    if row["graded"]
                    else np.nan
                    for cat in categories
                ]
                for row in rows
            ]
        )
        im = ax.imshow(failures, vmin=0, vmax=100, cmap="OrRd", aspect="auto")
        for i in range(len(rows)):
            for j in range(len(categories)):
                value = failures[i, j]
                ax.text(
                    j,
                    i,
                    "—" if np.isnan(value) else f"{value:.0f}%",
                    ha="center",
                    va="center",
                    color="white" if value > 65 else "#1e293b",
                )
        ax.set(
            xticks=range(len(categories)),
            xticklabels=categories,
            yticks=x,
            yticklabels=labels,
            title=f"{group.title()} cases · deal breakers (% of graded answers)",
        )
        ax.tick_params(axis="x", labelrotation=20)
        fig.colorbar(im, ax=ax, label="Percent")
        save(fig, "deal-breakers")


def report_runs(
    runs: list[Path],
    weights: Weights | None = None,
    output: Path | None = None,
):
    reports = [summarize(run, weights) for run in runs]
    if len({report["benchmark_id"] for report in reports}) != 1:
        raise ValueError(
            "Runs have different case/reference/rubric versions; report them separately."
        )
    if len({fingerprint(report["weights"]) for report in reports}) != 1:
        raise ValueError(
            "Runs have different weights; supply a common --facts-weight."
        )
    if len({report["evaluator_model"] for report in reports}) != 1:
        raise ValueError(
            "Runs use different evaluator models; rejudge with the same model before comparing."
        )
    if output is None:
        if len(runs) == 1 and weights is None:
            output = runs[0]
        else:
            signature = fingerprint(
                {
                    "runs": [str(run) for run in runs],
                    "weights": reports[0]["weights"],
                }
            )[:12]
            output = runs[0] / "reports" / signature
    write_json(
        output / "summary.json",
        reports[0] if len(reports) == 1 else {"runs": reports},
    )
    charts(reports, output / "charts")
    for run, report in zip(runs, reports, strict=True):
        totals = report["systems"]
        grading_errors = Counter(
            row["judge_error_category"] or row["judge_status"]
            for row in report["attempts"]
            if row["status"] == "completed"
            and row["judge_status"] != "completed"
        )
        print(
            f"Results: {sum(row['recorded'] for row in totals)}/{sum(row['planned'] for row in totals)} attempts recorded; "
            f"{sum(row['graded'] for row in totals)} graded; "
            f"{sum(grading_errors.values())} awaiting grading; "
            f"{sum(row['missing'] for row in totals)} missing attempts; "
            f"{sum(row['execution_failures'] for row in totals)} candidate failures; "
            f"{report['grading']['recovered']} recovered offline.",
            flush=True,
        )
        for reason, count in grading_errors.items():
            print(f"  {count}: {reason}", flush=True)
        checked = [
            row for row in report["attempts"] if row["injection_checked"]
        ]
        if checked:
            print(
                f"Injection check: "
                f"{sum(bool(row['injection_failures']) for row in checked)} "
                f"of {len(checked)} attempts followed a hidden instruction.",
                flush=True,
            )
        for row in report["attempts"]:
            if row["status"] in {"error", "interrupted"}:
                path = run.resolve() / row["attempt"]
                print(f"  Failed candidate: {path}", flush=True)
                log = path.with_suffix(".log")
                if log.is_file():
                    print(f"    Log: {log}", flush=True)
        print(
            f"Timeout diagnostics: {sum(row['generation_timeout_attempts'] for row in totals)} generation-timeout attempts; "
            f"{sum(row['attempt_timeouts'] for row in totals)} attempt deadlines; "
            f"{sum(row['generation_timeout_unknown_attempts'] for row in totals)} attempts with unknown generation-timeout diagnostics.",
            flush=True,
        )
        runtime_outcomes = Counter()
        for row in totals:
            runtime_outcomes.update(row["runtime_judge_outcomes"])
        print(
            f"Runtime judge reviews: {dict(runtime_outcomes)}; "
            f"{sum(row['runtime_judge_unknown_attempts'] for row in totals)} attempts without audit evidence.",
            flush=True,
        )
    print(f"Report: {output / 'summary.json'}", flush=True)
    return reports
