"""A caller who is not signed in is answered as unauthenticated before any right is checked, on every query, node
lookup and mutation of the module."""
import json
import uuid

import graphene
from graphene_django import DjangoObjectType

from core.gql_errors import FORBIDDEN, UNAUTHENTICATED
from core.models import MutationLog
from core.models.openimis_graphql_test_case import BaseTestContext, openIMISGraphQLTestCase
from core.test_helpers import create_right_only_user
from deduplication import gql_queries
from deduplication.schema import Mutation, Query

ID = str(uuid.uuid4())
LIST = "{ %s { edges { node { id } } } }"
# A valid request on each field of the module's Query.
QUERIES = {
    "duplicate_candidates": LIST % "duplicateCandidates",
    "duplicate_candidate_resolve_check":
        '{ duplicateCandidateResolveCheck(candidateId: "%s", decision: "same") { ok } }' % ID,
    "beneficiary_deduplication_summary":
        '{ beneficiaryDeduplicationSummary(columns: ["dob"], benefitPlanId: "%s") { rows { count } } }' % ID,
    "benefit_deduplication_summary": '{ benefitDeduplicationSummary(columns: ["dob"]) { rows { count } } }',
}
NODE_TYPES = (
    "DuplicateCandidateGQLType",
)
NODE = "query ($id: ID!) { node(id: $id) { id } }"
MUTATION = "mutation { %s(input: {%s}) { internalId } }"
# Each field of the module's Mutation: its GraphQL name and valid arguments.
MUTATIONS = {
    "create_deduplication_tasks": ("createDeduplicationTasks", "summary: []"),
    "create_deduplication_payment_tasks": ("createDeduplicationPaymentTasks", "summary: []"),
    "run_duplicate_scan": ("runDuplicateScan", ""),
    "resolve_duplicate_candidate": ("resolveDuplicateCandidate", 'id: "%s", decision: "same"' % ID),
    "create_duplicate_review_tasks": ("createDuplicateReviewTasks", "ids: []"),
}


class SignedInFirstTest(openIMISGraphQLTestCase):
    def setUp(self):
        super().setUp()
        self.token = BaseTestContext(user=create_right_only_user("sif_dedup", [])).get_jwt()

    def answer(self, query, variables=None, token=None):
        """(HTTP status, error codes) of a request, by a caller who is not signed in when ``token`` is None."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        response = self.query(query, variables=variables, headers=headers)
        errors = json.loads(response.content).get("errors") or []
        return response.status_code, {(error.get("extensions") or {}).get("code") for error in errors}

    def check(self, requests):
        for name, (query, variables) in requests.items():
            with self.subTest(name):
                self.assertEqual(self.answer(query, variables), (401, {UNAUTHENTICATED}))
                self.assertEqual(self.answer(query, variables, self.token), (200, {FORBIDDEN}))

    def test_every_query_node_type_and_mutation_of_the_module_is_covered(self):
        self.assertEqual(set(QUERIES), set(Query._meta.fields))
        self.assertEqual(set(NODE_TYPES), {
            name for name, value in vars(gql_queries).items()
            if isinstance(value, type) and issubclass(value, DjangoObjectType)
            and value.__module__ == gql_queries.__name__ and graphene.relay.Node in value._meta.interfaces
        })
        self.assertEqual(set(MUTATIONS), set(Mutation._meta.fields))

    def test_the_queries(self):
        self.check({name: (query, None) for name, query in QUERIES.items()})

    def test_the_node_lookups(self):
        self.check({name: (NODE, {"id": graphene.relay.Node.to_global_id(name, ID)}) for name in NODE_TYPES})

    def test_the_mutations_write_no_log_for_a_caller_who_is_not_signed_in(self):
        logs = MutationLog.objects.count()
        for name, (field, arguments) in MUTATIONS.items():
            with self.subTest(name):
                self.assertEqual(self.answer(MUTATION % (field, arguments)), (401, {UNAUTHENTICATED}))
        self.assertEqual(MutationLog.objects.count(), logs)
