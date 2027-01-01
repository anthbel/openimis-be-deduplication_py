"""individual's masks on the person values deduplication gives: the columns of a candidate's evidence and of a
duplication summary. Each column is a field lookup or a json_ext key of the model it is read on, as
``column_resolution.resolve_columns`` splits them; both readings are checked."""
import copy
import logging

from django.apps import apps

from core.data_masking import DataMaskAbs, MaskingClassStorage
from individual.data_masking import MASK_PLACEHOLDER, IndividualMask, may_see_masked, order_lookups, \
    reads_masked_field
from tasks_management.data_masking import unmasked_json_order_by

logger = logging.getLogger(__name__)

JSON_EXT = "json_ext"
JSON_LOOKUP = JSON_EXT + "__"
# The person columns a beneficiary merge selection names by their bare name in its ``values``; any other key is a
# column or json_ext key of the reviewed row (``services.merge_duplicate_beneficiaries``).
MERGE_PERSON_FIELDS = ("first_name", "last_name", "dob")
# The task's json_ext key under which each approver's resolve payload is kept, by user id (tasks_management).
RESOLVE_DATA_KEY = "additional_resolve_data"


class DuplicateCandidateMask(DataMaskAbs):
    """The masked field of a candidate: the reviewer's note. The lists of every module that read the registered
    masks leave out an ordering on it through any relation."""

    masking_model = "DuplicateCandidate"
    anon_fields = ["decision_note"]
    masking_enabled = True

    def anonymize(self, value):
        return masked_decision_note(value)


def reads_masked_column(model, column, person=None):
    """Whether ``column`` of ``model`` reads a field a registered mask masks. ``person`` names the relation to
    the person whose json_ext keys ``model``'s own json_ext may copy: a column reading ``model``'s json_ext
    (``json_ext``, ``json_ext__<key>`` or a bare key) is also checked on the person's json_ext."""
    lookups = [column, JSON_LOOKUP + column]
    if person:
        lookups += [f"{person}__{lookup}" for lookup in lookups
                    if lookup == JSON_EXT or lookup.startswith(JSON_LOOKUP)]
    return any(reads_masked_field(model, lookup) for lookup in lookups)


def masked_evidence(subject_model, evidence):
    """A copy of ``evidence`` whose ``columns`` values read from a masked field of ``subject_model`` (an
    ``app_label.Model`` label) are masked by that model's mask; all of them when the label names no model."""
    columns = evidence.get("columns") if isinstance(evidence, dict) else None
    if not isinstance(columns, dict):
        return evidence
    try:
        model = apps.get_model(subject_model)
    except (LookupError, ValueError):
        model = None
    mask = (MaskingClassStorage.get_masking_class(model.__name__) if model else None) or DataMaskAbs()
    masked = copy.deepcopy(evidence)
    for column, value in columns.items():
        if model is None or reads_masked_column(model, column):
            masked["columns"][column] = mask.anonymize(value)
    return masked


def masked_decision_note(note):
    """A candidate's ``decision_note`` for a reader without the masked-data right: replaced whole by the string
    mask, as ``mask_review_task`` replaces the note in the task; an empty note stays empty."""
    return MASK_PLACEHOLDER if note else note


def mask_review_task(task):
    """Masks in place the candidate evidence a review task copies into its data, as ``masked_evidence`` masks
    it, and the resolve payload of each approver (decision, person kept, note), whole. Registered with
    individual's task mask, which applies it for a reader without the masked-data right."""
    data = getattr(task, "data", None)
    if isinstance(data, dict) and "evidence" in data:
        data["evidence"] = masked_evidence(data.get("subject_model"), data["evidence"])
    _mask_resolve_payloads(task)
    return task


def _mask_resolve_payloads(task):
    """Masks in place each approver's resolve payload in the task's json_ext: every value of a dict, a payload of
    another shape whole. A resolve data that is not a dict of payloads is replaced whole."""
    json_ext = getattr(task, "json_ext", None)
    if not isinstance(json_ext, dict) or json_ext.get(RESOLVE_DATA_KEY) is None:
        return
    payloads = json_ext[RESOLVE_DATA_KEY]
    if not isinstance(payloads, dict):
        json_ext[RESOLVE_DATA_KEY] = MASK_PLACEHOLDER
        return
    for user_id, payload in payloads.items():
        if isinstance(payload, dict):
            _mask_every_value(payload)
        else:
            payloads[user_id] = MASK_PLACEHOLDER


def mask_summary_values(model, column_values, person):
    """Replaces in place the values of ``column_values`` ({column: value as text}, one summary row read on
    ``model``) whose column reads a masked field by the string mask."""
    for column in column_values:
        if reads_masked_column(model, column, person=person):
            column_values[column] = MASK_PLACEHOLDER
    return column_values


def mask_representation(model, values, person=None):
    """Replaces in place, by the value individual's masks give, each value of ``values`` (a
    ``model_representation`` of a ``model`` row) whose field reads a masked field; a ``json_ext`` dict is
    masked key by key. ``person`` as in ``reads_masked_column``."""
    mask = IndividualMask()
    for key, value in values.items():
        if key == JSON_EXT and isinstance(value, dict):
            for json_key in value:
                if reads_masked_column(model, JSON_LOOKUP + json_key, person=person):
                    value[json_key] = mask.anonymize(value[json_key])
        elif reads_masked_column(model, key, person=person):
            values[key] = mask.anonymize(value)
    return values


def mask_review_task_data(model, serialized_data):
    """Masks in place the business data of a duplicate review task of ``model`` rows (beneficiaries or
    benefits): each row of ``ids`` with its person, and the summary row ``column_values`` it was made from."""
    from individual.models import Individual

    for row in serialized_data.get("ids") or []:
        if not isinstance(row, dict):
            continue
        if isinstance(row.get("individual"), dict):
            mask_representation(Individual, row["individual"])
        mask_representation(model, row, person="individual")
    column_values = serialized_data.get("column_values")
    if isinstance(column_values, dict):
        mask_summary_values(model, column_values, person="individual")
    return serialized_data


def _mask_approver_values(task, mask_values):
    """Masks in place the ``values`` of each approver's resolve payload in the task's json_ext: a dict by
    ``mask_values``, any other value whole. A resolve data that is not a dict of payloads is replaced whole."""
    json_ext = getattr(task, "json_ext", None)
    if not isinstance(json_ext, dict) or json_ext.get(RESOLVE_DATA_KEY) is None:
        return
    payloads = json_ext[RESOLVE_DATA_KEY]
    if not isinstance(payloads, dict):
        json_ext[RESOLVE_DATA_KEY] = MASK_PLACEHOLDER
        return
    for payload in payloads.values():
        if not isinstance(payload, dict) or payload.get("values") is None:
            continue
        if isinstance(payload["values"], dict):
            mask_values(payload["values"])
        else:
            payload["values"] = MASK_PLACEHOLDER


def summary_review_task_masker(model):
    """A task masker for the review tasks made from a duplication summary row of ``model`` rows (beneficiaries
    or benefits): the stored row's ``column_values`` masked as the summaries mask them, and the merge values the
    approvers recorded, each person column (``MERGE_PERSON_FIELDS``) masked as the person's and any other key as
    a column or json_ext key of ``model``. Registered with individual's task mask, which applies it for a reader
    without the masked-data right."""

    def mask_values(values):
        for key in values:
            column = f"individual__{key}" if key in MERGE_PERSON_FIELDS else key
            if reads_masked_column(model, column, person="individual"):
                values[key] = MASK_PLACEHOLDER

    def mask(task):
        data = getattr(task, "data", None)
        column_values = data.get("column_values") if isinstance(data, dict) else None
        if isinstance(column_values, dict):
            mask_summary_values(model, column_values, person="individual")
        _mask_approver_values(task, mask_values)
        return task

    return mask


def _mask_every_value(values):
    for key in values:
        values[key] = MASK_PLACEHOLDER


def wholly_masked_review_task(task):
    """A task masker for the review tasks made from a duplication summary row of a model whose app is not
    installed: every value of the stored row's ``column_values`` and of the approvers' merge values is replaced
    by the string mask, whatever its column; a ``column_values`` that is not a dict is replaced whole."""
    data = getattr(task, "data", None)
    column_values = data.get("column_values") if isinstance(data, dict) else None
    if isinstance(column_values, dict):
        _mask_every_value(column_values)
    elif column_values is not None:
        data["column_values"] = MASK_PLACEHOLDER
    _mask_approver_values(task, _mask_every_value)
    return task


def unmasked_candidate_order_by(user, model, order_by):
    """``order_by`` as tasks_management's ``unmasked_json_order_by`` leaves it for every user without the
    masked-data right, less the terms that read a masked field through any relation, a candidate's note included:
    a candidate's evidence and note, and the data of its review task, hold person values."""
    if order_by and not may_see_masked(user):
        terms = [order_by] if isinstance(order_by, str) else list(order_by)
        kept = [term for term in terms
                if not any(reads_masked_field(model, lookup) for lookup in order_lookups([term]))]
        if len(kept) < len(terms):
            logger.info("orderBy %s of %s left out for a user without the masked-data right",
                        [term for term in terms if term not in kept], model.__name__)
        order_by = kept or [model._meta.pk.name]
    return unmasked_json_order_by(user, model, order_by)
