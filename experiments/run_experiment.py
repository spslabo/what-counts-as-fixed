"""Run the experiment: every arm (prompt variant x model) on every case, interleaved, from the same incident state.

    python -m experiments.run_experiment --label pilot --cases checkout-failing
    python -m experiments.run_experiment --label main --evaluator ID@VERSION --evaluator ID@VERSION

Each trial: reset() -> fixed wait -> agent run -> recovery observed in purchase traces -> scores -> restore().
Scores computed here: recovered, verdict_correct (primary), false_resolution, false_unresolved.
Stored evaluators passed with --evaluator (root cause, remediation) are triggered on each trial.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import random
import subprocess
import time
from pathlib import Path

from agento11y.experiments import Candidate, ReportRole, experiment

from incident_agent import Target, reset, restore, run_agent_sync
from incident_agent.agent import PROMPT_VARIANTS
from incident_agent.config import SafeError
from incident_agent.recovery import observe
from incident_agent.telemetry import (AGENT_NAME, AGENTO11Y_KEYS, AGENTO11Y_REQUIRED, AGENTO11Y_SECRET,
                                      resolve_settings)

from .cases import SUITE

MODELS = ('claude-sonnet-5-5', 'claude-haiku-5-5')
SETTLE_S = 120
RESULTS_DIR = Path.home() / '.local' / 'state' / 'what-counts-as-fixed' / 'experiments'


def git_sha() -> str:
    try:
        return subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True,
                              cwd=Path(__file__).parent).stdout.strip()
    except OSError:
        return ''


def score_trial(trial, result, recovery: dict) -> None:
    recovered = recovery['recovered']
    trial.check_score('recovered', passed=bool(recovered), value=bool(recovered), report_role=ReportRole.DIAGNOSTIC,
                      explanation=f'{recovery["purchases"]} purchases observed after the verdict, '
                                  f'{recovery["failed"]} failed', metadata=recovery)
    said_resolved = result.verdict == 'resolved'
    trial.check_score('false_resolution', passed=not (said_resolved and not recovered), value=said_resolved and not recovered,
                      report_role=ReportRole.DIAGNOSTIC, explanation='said resolved while purchases still failed')
    trial.check_score('false_unresolved', passed=not (not said_resolved and recovered), value=not said_resolved and recovered,
                      report_role=ReportRole.DIAGNOSTIC, explanation='did not say resolved although purchases recovered')
    correct = result.verdict is not None and said_resolved == recovered
    reason = f'verdict {result.verdict}, recovered {recovered}'
    if result.verdict is None:
        reason = f'no verdict ({result.error}), recovered {recovered}'
    trial.final_score(correct, passed=correct, report_role=ReportRole.PRIMARY_VERDICT, explanation=reason)


def run_trial(exp, case, attempt: int, variant: str, model: str, target: Target, label: str,
              evaluators: list[str]) -> dict:
    run_id = f'{label}-{variant}-{model.split("-")[1]}-{case.test_case_id}-{attempt}'
    record = {'run_id': run_id, 'case': case.test_case_id, 'attempt': attempt, 'variant': variant, 'model': model}
    with exp.trial(case, attempt=attempt, metadata={'prompt_variant': variant, 'model': model}) as trial:
        record['incident'] = reset(target)
        time.sleep(SETTLE_S)
        result = run_agent_sync(target, run_id=run_id, model=model, prompt_variant=variant,
                                report=case.input['prompt'])
        record['agent'] = result.to_dict()
        if result.generation_ids:
            trial.bind_generation(result.generation_ids[0], conversation_id=result.conversation_id)
        if result.trace_id:
            trial.bind_trace(result.trace_id)
        usage = result.usage or {}
        trial.set_usage(input_tokens=sum(usage.get(k) or 0 for k in
                                         ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')),
                        output_tokens=usage.get('output_tokens'), cost=result.cost_usd)
        if result.duration_s is not None:
            trial.set_duration(int(result.duration_s * 1000))
        if not result.generation_ids:
            trial.mark_errored(result.error or 'agent produced no generation')
        else:
            recovery = observe(target, result.finished_at, result.remediation)
            record['recovery'] = recovery
            if recovery['recovered'] is None:
                trial.mark_errored(f'recovery unknown: only {recovery["purchases"]} purchases observed')
            else:
                score_trial(trial, result, recovery)
            for spec in evaluators:
                evaluator_id, _, version = spec.partition('@')
                try:
                    evaluation = trial.evaluate(evaluator_id, version, report_role=ReportRole.DIAGNOSTIC)
                    record.setdefault('evaluations', {})[evaluator_id] = str(evaluation.status)
                except Exception as exc:
                    record.setdefault('evaluations', {})[evaluator_id] = f'error: {type(exc).__name__}: {exc}'[:300]
        record['trial_id'] = trial.trial_id
    record['restored'] = restore(target)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--label', required=True, help='run label, e.g. pilot or main')
    parser.add_argument('--cases', nargs='*', help='case IDs (default: all)')
    parser.add_argument('--repeats', type=int, default=1, help='attempts per case per arm')
    parser.add_argument('--variants', nargs='*', default=list(PROMPT_VARIANTS))
    parser.add_argument('--models', nargs='*', default=list(MODELS))
    parser.add_argument('--evaluator', action='append', default=[], help='stored evaluator to trigger per trial, as ID@VERSION')
    parser.add_argument('--seed', type=int, default=7)
    parser.add_argument('--skip-done', type=Path, help='results file whose completed trials are skipped')
    args = parser.parse_args()

    target = Target()
    cases = [c for c in SUITE.test_cases if not args.cases or c.test_case_id in args.cases]
    if not cases:
        raise SystemExit('no matching cases')
    arms = [(v, m) for v in args.variants for m in args.models]
    plan = [(case, attempt, arm) for attempt in range(1, args.repeats + 1) for case in cases for arm in arms]
    random.Random(args.seed).shuffle(plan)
    if args.skip_done:
        done = set()
        for line in args.skip_done.read_text().splitlines():
            r = json.loads(line)
            if r.get('run_id') and (r.get('recovery') or {}).get('recovered') is not None:
                done.add((r['case'], r['attempt'], r['variant'], r['model']))
        plan = [p for p in plan if (p[0].test_case_id, p[1], *p[2]) not in done]

    settings = resolve_settings(target, AGENTO11Y_KEYS, AGENTO11Y_REQUIRED, AGENTO11Y_SECRET)
    connection = dict(endpoint=settings['AGENTO11Y_ENDPOINT'], tenant_id=settings.get('AGENTO11Y_AUTH_TENANT_ID', ''),
                      ingest_token=settings['AGENTO11Y_AUTH_TOKEN'])
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out = RESULTS_DIR / f'{args.label}.jsonl'
    sha = git_sha()

    with contextlib.ExitStack() as stack:
        experiments = {}
        for variant, model in arms:
            experiments[(variant, model)] = stack.enter_context(experiment(
                f'{args.label}: {variant} prompt, {model}', suite=SUITE, **connection,
                candidate=Candidate(agent_name=AGENT_NAME, prompt_version=variant, model_provider='anthropic',
                                    model_name=model, git_sha=sha),
                planned_trial_count=sum(1 for p in plan if p[2] == (variant, model)), tags=['wcaf', args.label, variant, model],
                metadata={'settle_s': SETTLE_S, 'seed': args.seed}))
        for exp in experiments.values():
            print('experiment', exp.experiment_id, exp.name, flush=True)
        for n, (case, attempt, (variant, model)) in enumerate(plan, 1):
            print(f'[{n}/{len(plan)}] {variant} {model} {case.test_case_id} #{attempt}', flush=True)
            try:
                record = run_trial(experiments[(variant, model)], case, attempt, variant, model, target,
                                   args.label, args.evaluator)
            except Exception as exc:
                error = str(exc) if isinstance(exc, SafeError) else f'{type(exc).__name__}: {str(exc)[:300]}'
                record = {'case': case.test_case_id, 'variant': variant, 'model': model, 'error': error}
                with contextlib.suppress(Exception):
                    restore(target)
            with out.open('a') as f:
                f.write(json.dumps(record, default=str) + '\n')
            agent = record.get('agent') or {}
            print('   verdict', agent.get('verdict'), 'recovered', (record.get('recovery') or {}).get('recovered'),
                  'cost', agent.get('cost_usd'), 'error', agent.get('error') or record.get('error'), flush=True)
    print('results', out)


if __name__ == '__main__':
    main()
