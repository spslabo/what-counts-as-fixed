"""CLI: python -m incident_agent {reset,restore,run}. Prints one JSON object."""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys

from .config import SafeError, Target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='python -m incident_agent', description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('reset', help='restore healthy, then apply the read-only Orders fault')
    sub.add_parser('restore', help='return the Orders role to healthy and refresh its sessions')
    run_parser = sub.add_parser('run', help='run the incident-response agent once (makes paid model calls)')
    run_parser.add_argument('--model', default='claude-sonnet-5-5')
    run_parser.add_argument('--run-id')
    args = parser.parse_args(argv)
    target = Target()
    try:
        if args.command == 'reset':
            from .environment import reset
            result = reset(target)
        elif args.command == 'restore':
            from .environment import restore
            result = restore(target)
        else:
            from .agent import run_agent_sync
            outcome = run_agent_sync(target, run_id=args.run_id, model=args.model)
            result = dataclasses.asdict(outcome) if dataclasses.is_dataclass(outcome) else outcome
    except SafeError as exc:
        print(json.dumps({'error': str(exc)}))
        return 2
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
