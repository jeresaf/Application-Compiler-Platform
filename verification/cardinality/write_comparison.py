"""Compare real concurrent generated writes under identical disposable DB profiles."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace

from compiler_contracts import fingerprint
from engineering.cardinality.successor import CardinalityCandidate
from engineering.dependency_resolution.inputs import seed_maven
from engineering.dependency_resolution.qualify import SETTINGS
from engineering.generator_builds.runtime import database
from engineering.performance.measure import summarize
from engineering.recovery.qualify import authenticated_database_ready, request_input
from engineering.traceability.qualification import inputs
from filesystem_artifacts import FilesystemArtifactStore
from phase6_reference_tests import seed_sql
from verification.cardinality.qualify import RuntimeLab, compile_backend, grant_runtime, principal


def seed(lab, domain, coordinated):
    base = seed_sql(domain)
    tail = "VALUES('tenant-one'),('tenant-two')"
    if not base[0].endswith(tail):
        raise ValueError('COMPARISON_TENANT_SEED_ANCESTRY')
    rows = [base[0][:-len(tail)] + "VALUES('tenant-one')", base[1]]
    for i in range(12):
        rows.extend(statement.replace('fixture-resource', f'comparison-{i}') for statement in base[2:])
    entry = "SELECT acp_cardinality_enter(convert_to('tenant-one','UTF8'));" if coordinated else ''
    lab.sql('BEGIN;' + entry + ';'.join(rows) + ';COMMIT;')


def compare_profile(lab, ui, *, coordinated):
    before = lab.query_database_observation()
    initial_events = int(lab.sql('SELECT count(*) FROM acp_outbox'))
    observations = []
    failures = 0
    offered_duration = 0
    for trial in range(3):
        # Reset only the disposable rate fixture between bounded bursts. The
        # normal limits and authorization still apply to every actual request.
        lab.sql('TRUNCATE acp_rate')
        gate = threading.Barrier(4, timeout=15)
        def request(i):
            resource = f'comparison-{trial * 4 + i}'
            body = request_input(resource, f'compare-write-{trial}-{i}', ui)
            gate.wait()
            started = time.monotonic_ns()
            status, value = lab.http(ui['actionPath'], body)
            ended = time.monotonic_ns()
            return {'start': started, 'end': ended, 'milliseconds': (ended-started)/1e6,
                    'payload': body, 'status': status, 'result': value}
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(request, range(4)))
        errors = [row for row in rows if row['status'] != 200]
        failures += len(errors)
        if errors and (coordinated or any(row['status'] != 500 for row in errors)):
            allowed = {'HTTP', 'RATE_LIMIT', 'CLOCK_REVERSED', 'INVOCATION', 'TEMPORARY_UNAVAILABLE',
                       'INTERNAL_ERROR', 'TRANSACTION', 'RESOURCE_NOT_FOUND', 'NOT_FOUND'}
            (lab.logs/'write-failure.json').write_text(json.dumps({
                'trial': trial, 'statuses': [row['status'] for row in rows],
                'classifications': sorted({
                    value for row in errors if isinstance(row['result'], dict)
                    for value in row['result'].values() if isinstance(value, str) and value in allowed
                }),
                'database': lab.query_database_observation(),
            }, sort_keys=True)+'\n')
            raise ValueError('COMPARISON_WRITE_REQUEST_FAILED')
        if max(row['start'] for row in rows) >= min(row['end'] for row in rows):
            raise ValueError('COMPARISON_NO_REQUEST_OVERLAP')
        offered_duration += (max(row['end'] for row in rows)-min(row['start'] for row in rows))/1e6
        observations.extend(row['milliseconds'] for row in rows)
        for row in rows:
            if row['status'] == 200 and lab.http(ui['actionPath'], row['payload']) != (200,row['result']):
                raise ValueError('COMPARISON_REPLAY_CHANGED')
    after = lab.query_database_observation()
    events = int(lab.sql('SELECT count(*) FROM acp_outbox')) - initial_events
    if events != (12-failures) * (1 if lab.domain == 'payment' else 3):
        raise ValueError('COMPARISON_UNEXPECTED_BUSINESS_EFFECT_COUNT')
    deadlocks = after['databaseDeadlocks'] - before['databaseDeadlocks']
    if deadlocks != failures:
        raise ValueError('COMPARISON_DATABASE_DEADLOCK')
    return {'requests': summarize(observations, elapsed_ms=offered_duration, failures=failures),
            'outboxEvents': events, 'explicitReplays': 12-failures, 'before': before, 'after': after,
            'disposition': 'BASELINE_DEADLOCKS_OBSERVED' if failures else 'NO_FAILURES_OBSERVED'}


def run(project, domain, workspace, coordinated):
    project, workspace = project.resolve(), workspace.resolve()
    workspace.mkdir(mode=0o700)
    backend = project/'backend'
    schema = 'acp_compare'
    frontend = (project/'frontend/src/task-ui-model.ts').read_text()
    ui = json.loads(frontend.split('=', 1)[1].rsplit(' as const;', 1)[0])
    with database() as container:
        authenticated_database_ready(container, os.environ['ACP_TEST_DATABASE_PASSWORD'])
        lab = RuntimeLab(container, schema, backend, backend/'src/main/resources/db/migration', workspace, domain)
        try:
            migration = principal(lab, 'compare_migration')
            runtime = principal(lab, 'compare_runtime')
            lab.sql(f'CREATE SCHEMA {schema} AUTHORIZATION compare_migration;')
            lab.env.update(migration)
            lab.migration('migrate')
            grant_runtime(lab, 'compare_runtime', coordinated=coordinated)
            seed(lab, domain, coordinated)
            lab.env.update(runtime, SPRING_FLYWAY_PASSWORD=runtime['ACP_DATABASE_PASSWORD'])
            lab.launch()
            if lab.http(ui['queryPath'], {'QUERY-TEXT': ''})[0] != 200:
                raise ValueError('COMPARISON_SESSION_INITIALIZATION')
            return compare_profile(lab, ui, coordinated=coordinated)
        finally:
            lab.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', required=True, type=Path)
    parser.add_argument('--maven-seed', required=True, type=Path)
    args = parser.parse_args()
    args.workspace = args.workspace.resolve()
    args.workspace.mkdir(mode=0o700)
    lock = json.loads(Path('engineering/dependency_resolution/maven-artifacts.lock.json').read_bytes())
    cache = args.workspace/'verified-m2'
    seed_maven(args.maven_seed, cache, lock, online=False)
    settings = args.workspace/'offline-settings.xml'
    settings.write_bytes(SETTINGS)
    os.environ['MAVEN_ARGS'] = f'-o -s {settings} -gs {settings} -Dmaven.repo.local={cache}'
    results = {}
    report = {'scope':'QUALIFICATION_ONLY',
              'sourceCommit':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
              'profiles':results}
    for domain in ('payment','case-management'):
        parent,snapshot,request,baseline = inputs(domain)
        for coordinated in (False,True):
            candidate = CardinalityCandidate() if coordinated else parent
            current = SimpleNamespace(**(vars(request) | {'generator':candidate.generator}))
            plan = candidate.plan(snapshot,current) if coordinated else baseline
            project = args.workspace/(domain+('-corrected' if coordinated else '-baseline'))
            FilesystemArtifactStore(project).apply(plan)
            candidate.verify_materialized(project,plan,snapshot,current)
            compile_backend(project,domain)
            key = f'{domain}-{coordinated}-same'
            results[key] = {**run(project,domain,args.workspace/key,coordinated),
                            'generator':candidate.generator,'planDigest':fingerprint(plan)}
            (args.workspace/'results.json').write_text(json.dumps(report,sort_keys=True,indent=2)+'\n')
            print(key,results[key]['disposition'],flush=True)


if __name__=='__main__':
    main()
