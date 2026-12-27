"""Command-line configuration and JSON presentation for the R1 service."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from functools import partial
from pathlib import Path

from tqdm import tqdm

from tla_mcp.composition import WorkspaceService
from tla_mcp.config import load_config
from tla_mcp.domain import ExecutionLimits, ToolchainConfig


def parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='tla-mcp', description='Local TLA+ semantic navigation')
    parser.add_argument('--workspace', type=Path, required=True, help='Approved workspace directory')
    parser.add_argument('--java', type=Path, help='Approved absolute Java executable')
    parser.add_argument('--tla2tools-jar', type=Path, help='Approved absolute tla2tools JAR')
    parser.add_argument('--sany-helper', type=Path, help='Approved absolute SANY graph helper JAR')
    parser.add_argument('--tlapm', type=Path, help='Approved absolute TLAPM executable')
    parser.add_argument('--state-dir', type=Path, default=Path('.tla-mcp-state'), help='Approved index directory')
    parser.add_argument('--enable-execution', action='store_true', help='Approve local verification execution')
    parser.add_argument('--timeout-seconds', type=int, default=120)
    parser.add_argument('--max-workers', type=int, default=1, help='Maximum concurrent workers')
    parser.add_argument('--memory-mib', type=int, default=1024)
    commands = parser.add_subparsers(dest='command', required=True)
    index = commands.add_parser('index', help='Refresh and publish the semantic index')
    index.add_argument('--module', help='Refresh a workspace-relative module and affected dependencies first')
    commands.add_parser('status', help='Inspect published and current inputs')
    commands.add_parser('serve', help='Run the MCP stdio server')
    submit = commands.add_parser('submit-verification', help='Queue a snapshot-bound check')
    submit.add_argument('tool', choices=('sany', 'tlc', 'tlapm'))
    submit.add_argument('--proof', help='Indexed theorem or proof step for TLAPM')
    submit.add_argument('target')
    submit.add_argument('--configuration')
    submit.add_argument('--snapshot-id')
    submit.add_argument('--job-timeout-seconds', type=int)
    submit.add_argument('--job-memory-mib', type=int)
    submit.add_argument('--workers', type=int, default=1)
    evidence = commands.add_parser('get-evidence', help='Inspect retained verification evidence for a target')
    evidence.add_argument('target')
    evidence.add_argument('--snapshot-id', required=True)
    evidence.add_argument('--limit', type=int, default=50)
    evidence.add_argument('--cursor')
    for name in ('get-job-status', 'cancel-job', 'get-counterexample', 'get-obligations'):
        help_text = "Request cancellation and wait up to five seconds for cleanup" if name == "cancel-job" else None
        job = commands.add_parser(name, help=help_text)
        job.add_argument('job_id')
        if name in ('get-counterexample', 'get-obligations'):
            job.add_argument('--limit', type=int, default=50)
            job.add_argument('--cursor')
    for name in ('search', 'definition', 'references', 'dependencies', 'impact', 'proof-context', 'find-lemmas'):
        command = commands.add_parser(name)
        command.add_argument('text' if name == 'search' else 'selector')
        command.add_argument('--snapshot-id')
        if name in ('search', 'definition', 'references', 'dependencies', 'impact'):
            command.add_argument('--concise', action='store_true', help='Show query coverage without context details')
        if name == 'dependencies':
            command.add_argument('--edge-kind', choices=['cites', 'expands', 'references'],
                                 help='Limit direct dependencies to this relationship (use --depth 1)')
        command.add_argument('--context-id')
        if name == 'proof-context':
            command.add_argument('--job-id')
        command.add_argument('--limit', type=int, default=50, choices=range(1, 201), metavar='1..200')
        command.add_argument('--cursor')
        if name in ('dependencies', 'impact'):
            command.add_argument('--depth', type=int, default=2, choices=range(1, 9), metavar='1..8')
    return parser


def _index_progress(bar: tqdm, message: str, completed: int, total: int) -> None:
    # Keep paths with terminal control characters from corrupting the display.
    message = ''.join(character if character.isprintable() else '?' for character in message)
    bar.set_postfix_str(message, refresh=False)
    if total and bar.total is None:
        bar.reset(total=total)
    if not total or not bar.update(completed - bar.n):
        bar.refresh()


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        load = partial(load_config, args.workspace, toolchain=ToolchainConfig(args.java, args.tla2tools_jar,
                                                                              args.tlapm, args.sany_helper),
                             state_dir=args.state_dir, execution_limits=ExecutionLimits(
                                 enabled=args.enable_execution, timeout_seconds=args.timeout_seconds,
                                 max_workers=args.max_workers,
                                 memory_mib=args.memory_mib))
        service = WorkspaceService(load(), config_loader=load)
        if args.command == 'serve':
            from tla_mcp.mcp_server import create_server
            logging.basicConfig(level=logging.INFO, stream=sys.stderr)
            create_server(service).run(transport='stdio')
            return 0
        if args.command == 'index':
            if sys.stderr.isatty():
                with tqdm(desc='Indexing', unit='module', dynamic_ncols=True, file=sys.stderr) as bar:
                    response = service.refresh_index(args.module, progress=partial(_index_progress, bar))
                    bar.set_postfix_str('Index refresh complete')
            else:
                response = service.refresh_index(args.module)
        elif args.command == 'submit-verification':
            response = service.submit_verification(args.tool, args.target, args.configuration, args.snapshot_id,
                                                   args.job_timeout_seconds, args.job_memory_mib, args.workers,
                                                   args.proof)
        elif args.command == 'get-job-status':
            response = service.get_job_status(args.job_id)
        elif args.command == 'cancel-job':
            response = service.cancel_job(args.job_id)
        elif args.command == 'get-counterexample':
            response = service.get_counterexample(args.job_id, args.limit, args.cursor)
        elif args.command == 'get-obligations':
            response = service.get_obligations(args.job_id, args.limit, args.cursor)
        elif args.command == 'get-evidence':
            response = service.get_evidence(args.snapshot_id, args.target, args.limit, args.cursor)
        elif args.command == 'status':
            response = service.workspace_status()
        else:
            operations = {'search': service.search_symbols, 'definition': service.get_definition,
                          'references': service.get_references, 'dependencies': service.get_dependencies,
                          'impact': service.analyse_impact, 'proof-context': service.get_proof_context,
                          'find-lemmas': service.find_lemmas}
            options = {'snapshot_id': args.snapshot_id, 'context_id': args.context_id,
                       'limit': args.limit, 'cursor': args.cursor}
            if args.command in ('dependencies', 'impact'):
                options['depth'] = args.depth
            if args.command == 'dependencies':
                options['edge_kind'] = args.edge_kind
            if hasattr(args, 'concise'):
                options['concise'] = args.concise
            if args.command == 'proof-context':
                options['job_id'] = args.job_id
            response = operations[args.command](getattr(args, 'text', None) if args.command == 'search'
                                                else args.selector, **options)
        print(json.dumps(asdict(response), ensure_ascii=True))
        return 0
    except (ValueError, KeyError, OSError) as exc:
        print(f'tla-mcp: {exc}', file=sys.stderr)
        return 1
