"""Exercise the installed SDK client and CLI against a real semantic index."""
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryFile

import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

from tla_mcp.toolchain import discover_toolchain


@pytest.fixture
def launch(tmp_path, sany_helper):
    tc, errors = discover_toolchain()
    if tc is None:
        if os.environ.get('TLA_MCP_REQUIRE_TOOLCHAIN') == '1':
            pytest.fail('; '.join(errors))
        pytest.skip('; '.join(errors))
    (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nX == TRUE\nY == X\nTHEOREM Claim == Y\n====\n')
    (tmp_path / 'Other.tla').write_text('---- MODULE Other ----\nX == TRUE\n====\n')
    args = ['-m', 'tla_mcp.main', '--workspace', str(tmp_path), '--java',
            str(Path(shutil.which(tc.java) or tc.java).resolve()), '--tla2tools-jar', str(tc.jar), '--enable-execution']
    if sany_helper:
        args.extend(['--sany-helper', str(sany_helper)])
    return args


def cli(launch, *args):
    process = subprocess.run([sys.executable, *launch, *args], capture_output=True, text=True, check=False)
    assert process.returncode == 0, process.stderr
    return json.loads(process.stdout)


def test_stdio_cli_parity(launch):
    async def exercise(log):
        params = StdioServerParameters(command=sys.executable, args=[*launch, 'serve'])
        async with Client(stdio_client(params, errlog=log), mode='legacy', read_timeout_seconds=30) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == {'workspace_status', 'refresh_index', 'search_symbols', 'get_definition',
                                  'get_references', 'get_dependencies', 'analyse_impact',
                                  'get_proof_context', 'find_lemmas', 'submit_verification', 'get_job_status',
                                  'cancel_job', 'get_counterexample', 'get_obligations', 'get_evidence'}
            assert all('schema_version' in tool.output_schema['properties'] for tool in tools.values())

            async def call(name, arguments, command):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                payload = result.structured_content
                assert {'schema_version', 'snapshot_id', 'completeness', 'items', 'diagnostics', 'next_cursor'} <= payload.keys()
                assert payload['schema_version'] == 1
                assert json.loads(result.content[0].text) == payload
                assert cli(launch, *command) == payload
                return payload

            await call('workspace_status', {}, ['status'])
            indexed = await call('refresh_index', {}, ['index'])
            assert indexed['snapshot_id']
            assert set(indexed['coverage_details']) == set(indexed['context_ids'])
            assert all(d['bindings'] == 'complete' for d in indexed['coverage_details'].values())
            definition = await call('get_definition', {'selector': 'Tiny!X'}, ['definition', 'Tiny!X'])
            symbol, = definition['items']
            assert symbol['qualified_name'] == 'Tiny!X'
            assert symbol['id']
            concise = await call('get_dependencies', {'selector': 'Tiny!Claim', 'depth': 1,
                                                       'edge_kind': 'cites', 'concise': True},
                                 ['dependencies', 'Tiny!Claim', '--depth', '1', '--edge-kind', 'cites', '--concise'])
            assert concise['query_coverage']['edge_kind'] == 'cites'
            assert concise['query_coverage']['status'] == ('complete' if '--sany-helper' in launch else 'unknown')
            assert not concise['coverage_details'] and not concise['items']
            await call('search_symbols', {'text': 'X'}, ['search', 'X'])
            candidates = await call('get_dependencies', {'selector': 'X', 'limit': 1},
                                    ['dependencies', 'X', '--limit', '1'])
            assert candidates['next_cursor'] and candidates['items'][0]['qualified_name']
            assert any(d['code'] == 'ambiguous_selector' for d in candidates['diagnostics'])
            for operation, extra in [('analyse_impact', {}), ('get_definition', {}),
                                     ('get_dependencies', {'depth': 3})]:
                result = await client.call_tool(operation, {'selector': 'X', 'limit': 1,
                                                           'cursor': candidates['next_cursor'], **extra})
                assert result.is_error and 'cursor' in result.content[0].text.lower()
            next_page = await call('get_dependencies', {'selector': 'X', 'limit': 1,
                                                        'cursor': candidates['next_cursor']},
                                   ['dependencies', 'X', '--limit', '1', '--cursor', candidates['next_cursor']])
            assert next_page['items'] != candidates['items'] and next_page['next_cursor'] is None
            references = await call('get_references', {'selector': 'Tiny!X'}, ['references', 'Tiny!X'])
            assert any(item['source']['qualified_name'] == 'Tiny!Y' for item in references['items'])
            await call('get_dependencies', {'selector': 'Tiny!Y'}, ['dependencies', 'Tiny!Y'])
            await call('analyse_impact', {'selector': symbol['id']}, ['impact', symbol['id']])
            proof = await call('get_proof_context', {'target': 'Tiny!Claim'}, ['proof-context', 'Tiny!Claim'])
            assert proof['items'][0]['role'] == 'target'
            assert any(d['code'] == 'obligation_hypotheses_unavailable' for d in proof['diagnostics'])
            lemmas = await call('find_lemmas', {'goal': 'Y'}, ['find-lemmas', 'Y'])
            assert lemmas['items'][0]['symbol']['name'] == 'Claim'
            assert lemmas['items'][0]['provenance'] == 'heuristic'
            for invalid in ({'limit': 201}, {'limit': True}, {'limit': '50'}, {'snapshot_id': 'missing'}):
                result = await client.call_tool('search_symbols', {'text': 'X', **invalid})
                assert result.is_error
            result = await client.call_tool('get_dependencies', {'selector': 'Tiny!Y', 'depth': 9})
            assert result.is_error

    with TemporaryFile(mode='w+') as log:
        asyncio.run(exercise(log))
        log.seek(0)
        assert 'rejected arguments' in log.read()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux verification worker")
def test_verification_stdio_and_cli_share_jobs(launch, tmp_path):
    shutil.copytree(Path(__file__).parents[1] / "fixtures/verification", tmp_path, dirs_exist_ok=True)
    (tmp_path / "Tiny.tla").write_text("---- MODULE Tiny ----\nX == TRUE\nY == X\nTHEOREM Claim == Y OBVIOUS\n====\n")
    tlapm = tmp_path / "tlapm"
    tlapm.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1:] == ["--help"]:
    print("--threads\\n--strict\\n--nofp\\n--printallobs\\n--toolbox")
else:
    assert sys.argv[-4:] == ["--toolbox", "4", "4", "Tiny.tla"]
    sys.stderr.write('''@!!BEGIN
@!!type:obligation
@!!id:1
@!!loc:4:20:4:27
@!!status:to be proved
@!!obl:Y
@!!END
@!!BEGIN
@!!type:obligationsnumber
@!!count:1
@!!END
@!!BEGIN
@!!type:obligation
@!!id:1
@!!loc:4:20:4:27
@!!status:trivial
@!!prover:tlapm
@!!already:false
@!!obl:TRUE
@!!END
[INFO]: All 1 obligation proved.
''')
""")
    tlapm.chmod(0o700)
    launch.extend(["--tlapm", str(tlapm)])

    async def exercise(log):
        params = StdioServerParameters(command=sys.executable, args=[*launch, 'serve'])
        async with Client(stdio_client(params, errlog=log), mode='legacy', read_timeout_seconds=30) as client:
            async def call(name, **args):
                response = await client.call_tool(name, args)
                assert not response.is_error, response.content
                return response.structured_content

            async def wait_for(job_id):
                async with asyncio.timeout(15):
                    while True:
                        status = await call('get_job_status', job_id=job_id)
                        if status['items'][0]['result']:
                            return status
                        await asyncio.sleep(0.05)

            result = await call('submit_verification', tool='tlc', target='Counter.tla', configuration='Fail.cfg')
            job_id = result['items'][0]['job_id']
            status = await wait_for(job_id)
            assert status['items'][0]['result']['outcome'] == 'property_violated'
            assert cli(launch, 'get-job-status', job_id) == status
            assert await call('cancel_job', job_id=job_id) == cli(launch, 'cancel-job', job_id) == status
            assert await call('get_counterexample', job_id=job_id) == cli(launch, 'get-counterexample', job_id)
            result = cli(launch, 'submit-verification', 'sany', 'Tiny.tla')
            status = await wait_for(result['items'][0]['job_id'])
            assert status['items'][0]['result']['outcome'] == 'passed'
            await call('refresh_index')
            result = await call('submit_verification', tool='tlapm', target='Tiny.tla', proof='Tiny!Claim')
            job_id = result['items'][0]['job_id']
            status = await wait_for(job_id)
            assert status['items'][0]['result']['outcome'] == 'passed'
            assert await call('get_obligations', job_id=job_id) == cli(launch, 'get-obligations', job_id)
            snapshot = status['snapshot_id']
            page = await call('get_evidence', snapshot_id=snapshot, target='Tiny.tla')
            assert page == cli(launch, 'get-evidence', 'Tiny.tla', '--snapshot-id', snapshot)
            assert page['items'][-1]['kind'] == 'deductive-proof'
            assert page['items'][-1]['freshness'] == 'current'
            context = await call('get_proof_context', target='Tiny!Claim', job_id=job_id)
            assert context == cli(launch, 'proof-context', 'Tiny!Claim', '--job-id', job_id)
            assert any(item['role'] == 'obligation' and item['hypotheses'] is None for item in context['items'])
            assert not any(d['code'] == 'obligation_attempts_unavailable' for d in context['diagnostics'])

            # A partial Toolbox report keeps the first attempt and leaves the
            # second obligation pending. Both transports must report the gap.
            script = tlapm.read_text().replace(
                "@!!type:obligationsnumber",
                "@!!type:obligation\n@!!id:2\n@!!loc:4:20:4:27\n@!!status:to be proved\n"
                "@!!obl:Y\n@!!END\n@!!BEGIN\n@!!type:obligationsnumber",
            ).replace("@!!count:1", "@!!count:2").replace("[INFO]: All 1 obligation proved.", "@!!BEGIN")
            tlapm.write_text(script)
            await call('refresh_index')
            result = await call('submit_verification', tool='tlapm', target='Tiny.tla', proof='Tiny!Claim')
            partial_id = result['items'][0]['job_id']
            assert (await wait_for(partial_id))['items'][0]['result']['outcome'] == 'tool_error'
            context = await call('get_proof_context', target='Tiny!Claim', job_id=partial_id)
            assert context == cli(launch, 'proof-context', 'Tiny!Claim', '--job-id', partial_id)
            assert any(d['code'] == 'obligation_attempts_unavailable' and '2' in d['message']
                       for d in context['diagnostics'])
            obligations = await call('get_obligations', job_id=partial_id)
            assert obligations == cli(launch, 'get-obligations', partial_id)
            assert not obligations['items'][1]['attempts']

            # Simulate an interrupted monitor in the disposable database.
            database, = (tmp_path / '.tla-mcp-state').glob('jobs-*/jobs.sqlite3')
            with sqlite3.connect(database) as db:
                db.execute("UPDATE jobs SET state='running', result=NULL WHERE id=?", (partial_id,))
            pending = await call('cancel_job', job_id=partial_id)
            assert pending == cli(launch, 'cancel-job', partial_id)
            assert pending['completeness'] == 'partial'
            assert pending['items'][0]['result'] is None
            assert {'cancellation_pending', 'recovery_required'} <= {d['code'] for d in pending['diagnostics']}
            status = await call('get_job_status', job_id=partial_id)
            assert status == cli(launch, 'get-job-status', partial_id)
            assert any(d['code'] == 'cancellation_pending' for d in status['diagnostics'])

    with TemporaryFile(mode='w+') as log:
        asyncio.run(exercise(log))


def test_cli_rejects_inaccessible_workspace_and_bounds(launch, tmp_path):
    for args in (['--workspace', str(tmp_path / 'missing'), 'status'], [*launch[2:], 'search', 'X', '--limit', '201']):
        result = subprocess.run([sys.executable, '-m', 'tla_mcp.main', *args], capture_output=True, text=True, check=False)
        assert result.returncode != 0
        assert not result.stdout
        assert result.stderr


def test_slytheros_stdio_navigation(tmp_path, sany_helper):
    suite_var, tlaps_var = os.environ.get('TLA_MCP_INTERACTION'), os.environ.get('TLA_MCP_TLAPS')
    if not suite_var or not tlaps_var:
        if os.environ.get('TLA_MCP_REQUIRE_INTERACTION') == '1':
            pytest.fail('Set TLA_MCP_INTERACTION and TLA_MCP_TLAPS to pinned R0 inputs')
        pytest.skip('Pinned SlytherOS interaction and TLAPS.tla paths not configured')
    tc, errors = discover_toolchain()
    if tc is None:
        if os.environ.get('TLA_MCP_REQUIRE_TOOLCHAIN') == '1':
            pytest.fail('; '.join(errors))
        pytest.skip('; '.join(errors))
    suite, tlaps = Path(suite_var), Path(tlaps_var)
    manifest = ''.join(f'{p.name} {hashlib.sha256(p.read_bytes()).hexdigest()}\n' for p in sorted(suite.glob('*.tla')))
    assert hashlib.sha256(manifest.encode()).hexdigest() == '9257fee4515ebaf0e556486094f57e6ed3ac7f131902269bd78de0b59945ee3b'
    assert hashlib.sha256(tlaps.read_bytes()).hexdigest() == '9afe54984062748a0568966434cc0945d682f8cd89fdbc38f73b5579751b0c55'
    (tmp_path / 'src').mkdir()
    (tmp_path / 'lib').mkdir()
    (tmp_path / '.tla-mcp.toml').write_text('source_roots = ["src"]\nmodule_search_paths = ["lib"]\n')
    shutil.copyfile(suite / 'ReceiveSafety.tla', tmp_path / 'src/ReceiveSafety.tla')
    for path in suite.glob('*.tla'):
        if path.name != 'ReceiveSafety.tla':
            shutil.copyfile(path, tmp_path / 'lib' / path.name)
    shutil.copyfile(tlaps, tmp_path / 'lib/TLAPS.tla')
    launch = ['-m', 'tla_mcp.main', '--workspace', str(tmp_path), '--java',
              str(Path(shutil.which(tc.java) or tc.java).resolve()), '--tla2tools-jar', str(tc.jar), '--enable-execution']
    if sany_helper:
        launch.extend(['--sany-helper', str(sany_helper)])
    executable = Path(sys.executable).with_name('tla-mcp')
    process = subprocess.run([str(executable), *launch[2:], 'index'], capture_output=True, text=True, check=False)
    assert process.returncode == 0, process.stderr
    indexed = json.loads(process.stdout)
    assert indexed['snapshot_id'] and indexed['completeness'] != 'unavailable'

    async def exercise():
        async with Client(StdioServerParameters(command=str(executable), args=[*launch[2:], 'serve']), mode='legacy',
                          read_timeout_seconds=60) as client:
            target = 'ReceiveChronologyProof!PreserveChronology'
            definition = await client.call_tool('get_definition', {'selector': target})
            assert not definition.is_error
            assert definition.structured_content == cli(launch, 'definition', target)
            theorem, = definition.structured_content['items']
            assert theorem['span']['path'] == 'lib/ReceiveChronologyProof.tla'
            dependencies = await client.call_tool('get_dependencies', {'selector': target, 'depth': 1, 'limit': 200})
            assert not dependencies.is_error
            assert dependencies.structured_content == cli(launch, 'dependencies', target, '--depth', '1', '--limit', '200')
            assert any(i['edge']['kind'] == 'cites' and i['target']['name'] == 'CancelChronology'
                       for i in dependencies.structured_content['items'])
            impact = await client.call_tool('analyse_impact', {'selector': theorem['id'], 'depth': 2, 'limit': 200})
            assert not impact.is_error
            assert any(i['source']['qualified_name'] == 'ReceiveSafety!InvariantPreservation'
                       and i['target']['id'] == theorem['id'] and i['edge']['kind'] == 'cites'
                       for i in impact.structured_content['items'])

    asyncio.run(exercise())


def test_live_search_refreshes_once_and_pinned_search_stays_fixed(launch, tmp_path):
    async def exercise(log):
        params = StdioServerParameters(command=sys.executable, args=[*launch, 'serve'])
        async with Client(stdio_client(params, errlog=log), mode='legacy', read_timeout_seconds=30) as client:
            async def call(name, **arguments):
                result = await client.call_tool(name, arguments)
                assert not result.is_error, result.content
                return result.structured_content

            first = await call('refresh_index')
            old = first['snapshot_id']
            (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nTHEOREM NewClaim == TRUE\n====\n')
            pinned = await call('search_symbols', text='Claim', snapshot_id=old)
            assert pinned['items'][0]['name'] == 'Claim'
            assert pinned['items'][0]['snapshot_id'] == old
            assert (await call('workspace_status'))['snapshot_id'] == old
            assert not pinned['refresh_state']

            missing = await call('search_symbols', text='NewClaim', concise=True)
            assert missing['absence'] == 'unknown'
            assert any(m['path'] == 'Tiny.tla' and m['status'] == 'stale' for m in missing['module_freshness'])
            await call('search_symbols', text='NewClaim')
            async with asyncio.timeout(15):
                while True:
                    status = await call('workspace_status')
                    assert status['refresh_state'] != 'failed', status
                    if not status['stale']:
                        break
                    await asyncio.sleep(0.05)
            fresh = await call('search_symbols', text='NewClaim')
            assert fresh['items'][0]['snapshot_id'] == status['snapshot_id'] != old
            assert not fresh['items'][0]['stale']
            assert not (await call('search_symbols', text='NewClaim', snapshot_id=old))['items']
            (tmp_path / 'Other.tla').write_text('---- MODULE Other ----\nY == FALSE\n====\n')
            updated = await call('refresh_index', module='Other.tla')
            assert updated['snapshot_id'] == cli(launch, 'index', '--module', 'Other.tla')['snapshot_id']

    with TemporaryFile(mode='w+') as log:
        asyncio.run(exercise(log))
