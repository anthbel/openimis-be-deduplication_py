"""The checks a GraphQL resolver or mutation makes on its caller, in this order: signed in, then the right."""
from core.gql_errors import AuthenticationRequired


def check_signed_in(user):
    """Refuses a caller who is not signed in as core does, with ``AuthenticationRequired``: the GraphQL view
    answers it with HTTP 401 and the code UNAUTHENTICATED, which fe-core reads as an ended session."""
    if user is None or getattr(user, "is_anonymous", True) or not getattr(user, "id", None):
        raise AuthenticationRequired()
