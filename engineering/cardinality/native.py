"""Explicit opt-in wrappers for native Case Management compiler targets."""

from dataclasses import replace
import json
from pathlib import Path

from compiler_contracts import Document, fingerprint
from engineering.cardinality.successor import CardinalityCandidate, apply_cardinality, identifier, sha
from engineering.generator_candidates.spring_vue_postgres_0_6.provenance import (
    read_provenance, verify_plan_provenance,
)
from filesystem_artifacts import FilesystemArtifactStore
from target_worker import ProductionTarget

API = 'backend/src/main/java/acp/api/'


def transaction_entries(application):
    tenant = 'jwt.getClaimAsString("tenant")'
    acquire = ('new acp.infrastructure.TenantCoordination(jdbc,'
               + json.dumps(application, ensure_ascii=True) + ').acquire(' + tenant + ');')
    create = 'String id='
    document = 'private void resource(Jwt jwt,String id){'
    return {
        API + 'IntakeController.java': (create, acquire + create),
        API + 'DocumentController.java': (document, document + '\n  ' + acquire),
    }


class NativeCardinalityTarget:
    def __init__(self, parent):
        from engineering.hardening.target import HardeningTarget
        from engineering.operations.target import OperationalTarget

        if type(parent) not in (HardeningTarget, OperationalTarget):
            raise ValueError('CARDINALITY_NATIVE_TARGET_UNREGISTERED')
        self.parent = parent
        self.identity = parent.identity
        self.capabilities = parent.capabilities
        self.profile = parent.profile
        self.targets = {}
        self.base = CardinalityCandidate()
        self.bundle = self._digest()
        self.generator = parent.generator.split('+sha256:', 1)[0] + '-cardinality+sha256:' + self.bundle

    def _digest(self):
        return sha(json.dumps({
            'parent': self.parent.bundle,
            'shared': self.base._cardinality_digest(),
            'native': sha(Path(__file__).read_bytes()),
        }, sort_keys=True).encode())

    def _verify(self):
        self.parent._verify()
        if self._digest() != self.bundle:
            raise ValueError('CARDINALITY_NATIVE_SOURCE_CHANGED')

    def lower(self, realization, request):
        self._verify()
        if request.generator != self.generator:
            raise ValueError('CARDINALITY_NATIVE_REQUEST')
        target = self.parent.lower(realization, replace(request, generator=self.parent.generator))
        model = target.target_model.read()
        model.update(cardinalityApplication=request.application,
                     generator=self.generator.split('+sha256:', 1)[0])
        target = replace(target, target_model=Document.of(model))
        self.targets[(request.snapshot_digest, request.compiler, request.pipeline)] = target
        return target

    def _call(self, operation, payload):
        self._verify()
        if operation != 'plan':
            return self.parent._call(operation, payload)
        original = payload['model']
        model = {**original, 'generator': self.parent.generator.split('+sha256:', 1)[0]}
        parent_payload = {**payload, 'model': model,
                          'build': {**payload['build'], 'bundleDigest': 'sha256:' + self.parent.bundle}}
        rows = self.parent._call(operation, parent_payload)
        by_path = {row['path']: row for row in rows}
        runtime = by_path['backend/src/main/resources/acp-model.json']
        projection = json.loads(runtime['text'])
        projection['generator'] = original['generator']
        runtime['text'] = json.dumps(projection, sort_keys=True, separators=(',', ':')) + '\n'
        pointer = by_path['contracts/target-ir.json']
        binding = json.loads(pointer['text'])
        model_alias = by_path['frontend/src/model.ts']
        if binding['schema'] != 'acp-runtime-target-projection/1' or len(model_alias['text']) >= 256:
            raise ValueError('CARDINALITY_NATIVE_PROJECTION_ANCESTRY')
        binding.update(fullTargetIRDigest=fingerprint(Document.of(original), 'target-model'),
                       sha256=sha(runtime['text'].encode()))
        pointer['text'] = json.dumps(binding, sort_keys=True) + '\n'
        # Both pointers bind the full model through the ArtifactPlan inputs.
        # The runtime model remains the artifact mapped to the semantic nodes.
        decisions = sorted(node['id'] for node in original['nodes'] if node['kind'] == 'Decision')
        if not decisions:
            raise ValueError('CARDINALITY_NATIVE_PROJECTION_ORIGINS')
        pointer['origins'] = model_alias['origins'] = decisions
        sidecar = by_path['acp/provenance.json']
        provenance = json.loads(sidecar['text'])
        for mapping in provenance['artifacts']:
            if mapping['artifact'] in (pointer['path'], model_alias['path']):
                mapping['targetObjects'] = [identifier(origin, 'target') for origin in decisions]
        sidecar['text'] = json.dumps(provenance, sort_keys=True, separators=(',', ':')) + '\n'
        return apply_cardinality(rows, payload, self.generator, self.bundle,
                                 entries=transaction_entries(original['cardinalityApplication']))

    def plan(self, target, request, *, inventory=()):
        return ProductionTarget.plan(self, target, request, inventory=inventory)

    def verify_materialized(self, root, plan, snapshot, request):
        self._verify()
        target = self.targets[(request.snapshot_digest, request.compiler, request.pipeline)]
        document = read_provenance(Path(root) / 'acp/provenance.json')
        return verify_plan_provenance(root, plan, document, target=target, request=request)

    def descriptor(self):
        self._verify()
        return {**self.parent.descriptor(), 'generator': self.generator,
                'bundleDigest': 'sha256:' + self.bundle, 'scope': 'QUALIFICATION_ONLY'}


def application(*, operational=False):
    from engineering.hardening.application import HardeningApplication
    from engineering.hardening.target import HardeningTarget
    from engineering.jobs.compiler import fixture_context
    from engineering.jobs.reference import proposal
    from engineering.operations.target import OperationalTarget

    class Application(HardeningApplication):
        def __init__(self):
            self.native = NativeCardinalityTarget(OperationalTarget() if operational else HardeningTarget())
            self.source, self.context = fixture_context(proposal(), self.native)
            self.generator, self.bundle = self.native.generator, self.native.bundle
            self.targets, self.audit = self.native.targets, None

    return Application()


def materialize(root, *, operational=False):
    candidate = application(operational=operational)
    request = candidate.context.request
    snapshot = candidate.context.snapshots.read_exact(request.application, request.snapshot_digest)
    plan = candidate.plan(snapshot, request)
    FilesystemArtifactStore(Path(root)).apply(plan)
    candidate.verify_materialized(root, plan, snapshot, request)
    return candidate, snapshot, request, plan


def seed_adapter(source):
    """Enroll exact laboratory seed writes separately for each tenant."""
    from phase6_reference_tests import seed_sql

    marker = 'new org.springframework.transaction.support.TransactionTemplate(manager).execute(status->{'
    if source.count(marker) != 1:
        raise ValueError('CARDINALITY_NATIVE_SEED_ANCESTRY')
    def enter(tenant):
        return f"""jdbc.execute("SELECT acp_cardinality_enter(convert_to('{tenant}','UTF8'))");"""

    seed = seed_sql('case-management')
    second_tenant = seed[1].replace('tenant-one', 'tenant-two').replace('fixture:operator', 'fixture:reporter-two')
    first_tenant = [seed[1].replace('fixture:operator', 'other-owner'),
                    seed[2].replace('fixture-resource', 'hidden-owned').replace('fixture:operator', 'other-owner')]
    def statements(rows):
        return ''.join('jdbc.execute(' + json.dumps(row) + ');' for row in rows)

    def tenant_seed(tenant, rows):
        return marker + enter(tenant) + statements(rows) + 'return null;});'

    negative = '@PostMapping("/__test/report-negative") Map<String,Object> reportNegative(){'
    before = negative + statements([second_tenant, *first_tenant])
    if source.count(before) != 1:
        raise ValueError('CARDINALITY_NATIVE_REPORT_SEED_ANCESTRY')
    source = source.replace(marker, marker + enter('tenant-one'), 1)
    return source.replace(before, negative + tenant_seed('tenant-two', [second_tenant]) +
                          tenant_seed('tenant-one', first_tenant), 1)
