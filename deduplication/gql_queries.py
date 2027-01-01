import graphene
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _
from graphene_django import DjangoObjectType

from core import ExtendedConnection
from deduplication.access import check_signed_in
from deduplication.apps import DeduplicationConfig
from deduplication.masking import masked_decision_note, masked_evidence
from deduplication.models import DuplicateCandidate
from individual.data_masking import context_may_see_masked


class DeduplicationSummaryRowGQLType(graphene.ObjectType):
    count = graphene.Int()
    ids = graphene.List(graphene.UUID)
    column_values = graphene.JSONString()


class DeduplicationSummaryGQLType(graphene.ObjectType):
    rows = graphene.List(DeduplicationSummaryRowGQLType)


class DuplicateCandidateResolveCheckGQLType(graphene.ObjectType):
    """Whether resolve() would accept a decision; code and message name the refusal when it would not."""

    ok = graphene.Boolean(required=True)
    code = graphene.String(description="deduplication.resolve.<reason> of the refusal; null when ok.")
    message = graphene.String(description="Readable English text of the refusal; null when ok.")


class DuplicateCandidateGQLType(DjangoObjectType):
    class Meta:
        model = DuplicateCandidate
        interfaces = (graphene.relay.Node,)
        # status/kind/subjectId are declared as explicit args on the connection
        # field (Query.duplicate_candidates) and filtered by hand in its
        # resolver, so they are deliberately left out here to avoid graphene
        # raising a duplicate-argument error.
        filter_fields = {
            "id": ["exact"],
            "subject_model": ["exact"],
            "subject_a": ["exact"],
            "subject_b": ["exact"],
            "source": ["exact"],
            "date_created": ["exact", "lt", "lte", "gt", "gte"],
            "date_updated": ["exact", "lt", "lte", "gt", "gte"],
        }
        connection_class = ExtendedConnection

    @classmethod
    def get_queryset(cls, queryset, info):
        """
        The queryset narrowed to the pairs whose two subjects the caller may see
        (DuplicateCandidate.get_queryset), when the caller holds gql_query_duplicates_perms.
        The connection, lookups by relay global id (the root node field) and the reverse
        connection from a task all go through get_queryset.
        """
        user = info.context.user
        check_signed_in(user)
        if not user.has_perms(DeduplicationConfig.gql_query_duplicates_perms):
            raise PermissionDenied(_("unauthorized"))
        return DuplicateCandidate.get_queryset(queryset, user)

    def resolve_evidence(self, info):
        """The evidence with the values of masked subject fields masked, unless the user may see masked data."""
        if context_may_see_masked(info):
            return self.evidence
        return masked_evidence(self.subject_model, self.evidence)

    def resolve_decision_note(self, info):
        """The reviewer's note, masked whole unless the user may see masked data."""
        return self.decision_note if context_may_see_masked(info) else masked_decision_note(self.decision_note)
