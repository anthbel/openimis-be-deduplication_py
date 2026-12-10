import copy
import logging
import uuid
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, List, Optional, Union, Tuple, Type
from datetime import datetime
import json

import jsonschema
from django.apps import apps
from django.contrib.postgres.aggregates import ArrayAgg
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Count, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.db import transaction

from core.datetimes.ad_datetime import AdDate
from core.models import ExtendableModel, HistoryModel, User, HistoryBusinessModel
from core.mutation_log_secrets import MASK
from core.rights_scope import field_path_refusal, field_path_relations
from core.services.utils import model_representation, output_exception
from core.signals import register_service_signal
from core.utils import to_json_safe_value
from deduplication.apps import DeduplicationConfig
from deduplication.column_resolution import resolve_columns, is_model_column
from deduplication.masking import mask_review_task_data, mask_summary_values
from deduplication.models import DuplicateCandidate, ScanState
from deduplication.optional_apps import require_beneficiary_deduplication, require_payment_deduplication
from deduplication.sources import Candidate, MergePlan, MergeRefusal, Watermark, merge_preparers, order_pair, \
    sources as registered_sources, without_left_out
from deduplication.validations import CreateDeduplicationReviewTasksValidation, \
    CreateDeduplicationPaymentReviewTasksValidation
from deduplication.sources.snapshot import ReadSnapshot
from individual.data_masking import may_see_masked
from individual.models import Individual
from tasks_management.apps import TasksManagementConfig
from tasks_management.models import Task
from tasks_management.services import TaskService, _fail_completed_task

logger = logging.getLogger(__name__)


# Key of a beneficiary review task's data holding, per beneficiary id, the status and version the row had when
# the task was created.
MERGE_STATE_KEY = "current_state"


def _beneficiaries_state(beneficiary_ids):
    from social_protection.models import Beneficiary

    return {
        str(row_id): {"status": status, "version": version}
        for row_id, status, version in Beneficiary.objects.filter(id__in=beneficiary_ids).values_list(
            "id", "status", "version")
    }


def _may_see_masked(user):
    """Whether ``user``, the reader of a review task's business data, may see masked data; no user may not."""
    return user is not None and not getattr(user, "is_anonymous", True) and may_see_masked(user)


class CreateDeduplicationReviewTasksService:
    def __init__(self, user, validation_class=CreateDeduplicationReviewTasksValidation):
        self.user = user
        self.validation_class = validation_class

    def create_beneficiary_duplication_tasks(self, summary):
        try:
            require_beneficiary_deduplication()
            task_service = TaskService(self.user)
            tasks = []

            for task_data in summary:
                # A row naming a beneficiary out of the user's locations is left out, as the summary leaves it out.
                if _beneficiaries_out_of_scope(task_data.get('ids') or [], self.user):
                    continue
                self.validation_class.validate_create_deduplication_task(task_data, self.get_class_name())
                task_data = {**task_data, MERGE_STATE_KEY: _beneficiaries_state(task_data['ids'])}
                create_task_data = {
                    'source': self.get_class_name(),
                    'executor_action_event': TasksManagementConfig.default_executor_event,
                    'business_data_serializer': (
                        'deduplication.services.CreateDeduplicationReviewTasksService'
                        '.create_beneficiary_duplication_task_serializer'
                    ),
                    'business_event': '',
                    'data': task_data,
                }
                tasks.append(task_service.create(create_task_data))

            return {
                "success": True, "message": "Ok", "detail": "", "data": tasks,
            }
        except Exception as exc:
            return output_exception(model_name='', method="create_beneficiary_duplication_tasks", exception=exc)

    def create_beneficiary_duplication_task_serializer(self, data):
        require_beneficiary_deduplication()
        from social_protection.models import Beneficiary, BenefitPlan

        def serialize_individual(value):
            excluded_fields = self._get_excluded_model_fields()
            individual = Individual.objects.filter(id=value).first()
            individual_dict = model_representation(individual)

            exclude_fields_from_dict(individual_dict, excluded_fields)

            for k, v in individual_dict.items():
                individual_dict[k] = to_json_safe_value(v)

            return individual_dict

        def serialize_benefit_plan(value):
            benefit_plan = BenefitPlan.objects.filter(id=value).first()
            return benefit_plan.__str__()

        def exclude_fields_from_dict(dictionary, fields_to_exclude):
            for field in fields_to_exclude:
                dictionary.pop(field, None)

        def beneficiary_serializer(data):
            for key, value in data.items():
                if key == 'individual':
                    data[key] = serialize_individual(value)
                elif key == 'benefit_plan':
                    data[key] = serialize_benefit_plan(value)
                else:
                    data[key] = to_json_safe_value(value)
            return data

        def get_headers(benefit_plan):
            individual_fields = [field.name for field in Individual._meta.fields]
            beneficiary_fields = [field.name for field in Beneficiary._meta.fields]
            beneficiary_data_schema_fields = list(benefit_plan.beneficiary_data_schema.get('properties', {}).keys())

            excluded_fields = self._get_excluded_model_fields()
            excluded_fields.add('benefit_plan')
            headers = [field for field in individual_fields + beneficiary_fields + beneficiary_data_schema_fields if
                       field not in excluded_fields]

            return headers

        def serializer(key, value):
            excluded_fields = self._get_excluded_model_fields(exclude_json_ext=False)
            excluded_fields.discard("date_created")
            excluded_fields.discard("is_deleted")
            if key == 'ids':
                beneficiary_list = []
                beneficiaries = Beneficiary.objects.filter(id__in=value)

                for beneficiary in beneficiaries:
                    beneficiary_dict = model_representation(beneficiary)
                    exclude_fields_from_dict(beneficiary_dict, excluded_fields)

                    beneficiary_dict = beneficiary_serializer(beneficiary_dict)
                    beneficiary_list.append(beneficiary_dict)

                return beneficiary_list
            else:
                return to_json_safe_value(value)

        serialized_data = copy.deepcopy(data)
        beneficiary_id = serialized_data['ids'][0]
        benefit_plan = BenefitPlan.objects.filter(beneficiary__id=beneficiary_id).first()
        for key, value in data.items():
            serialized_data[key] = serializer(key, value)

        serialized_data['headers'] = get_headers(benefit_plan)
        if not _may_see_masked(self.user):
            mask_review_task_data(Beneficiary, serialized_data)

        return serialized_data

    @classmethod
    def get_class_name(cls):
        return cls.__name__

    @lru_cache(maxsize=None)
    def _get_excluded_model_fields(self, exclude_json_ext=True):
        fields_to_exclude = set(field.name for field in HistoryBusinessModel._meta.fields)
        if not exclude_json_ext:
            fields_to_exclude.discard('json_ext')

        return fields_to_exclude


class CreateDeduplicationPaymentReviewTasksService:
    def __init__(self, user, validation_class=CreateDeduplicationPaymentReviewTasksValidation):
        self.user = user
        self.validation_class = validation_class

    def create_payment_benefit_duplication_tasks(self, summary, payment_cycle_id):
        try:
            require_payment_deduplication()
            from payment_cycle.models import PaymentCycle

            task_service = TaskService(self.user)
            tasks = []
            payment_cycle = PaymentCycle.objects.get(id=payment_cycle_id)
            for task_data in summary:
                # A row naming a benefit whose person is out of the user's locations is left out, as the summary
                # leaves it out.
                if _benefits_out_of_scope(task_data.get('ids') or [], self.user):
                    continue
                self.validation_class.validate_create_deduplication_task(task_data, self.get_class_name())
                create_task_data = {
                    'source': self.get_class_name(),
                    'executor_action_event': TasksManagementConfig.default_executor_event,
                    'business_data_serializer': (
                        'deduplication.services.CreateDeduplicationPaymentReviewTasksService'
                        '.create_payment_benefit_duplication_task_serializer'
                    ),
                    'business_event': '',
                    'entity': payment_cycle,
                    'data': task_data,
                }
                tasks.append(task_service.create(create_task_data))
                self.flag_duplicated_benefit_payments(task_data)
            return {
                "success": True, "message": "Ok", "detail": "", "data": tasks,
            }
        except Exception as exc:
            return output_exception(model_name='', method="create_payment_benefit_duplication_tasks", exception=exc)

    def flag_duplicated_benefit_payments(self, task_data):
        require_payment_deduplication()
        from payroll.models import BenefitConsumption

        # flag payroll marked as duplicated
        benefits = BenefitConsumption.objects.filter(id__in=task_data['ids'])
        for benefit in benefits:
            json_ext_benefit = benefit.json_ext if benefit.json_ext else {}
            if 'duplicated' not in json_ext_benefit:
                json_ext_benefit['duplicated'] = 'duplicated'
                benefit.json_ext = json_ext_benefit
                benefit.save(user=self.user)

    def create_payment_benefit_duplication_task_serializer(self, data):
        require_payment_deduplication()
        from payroll.models import BenefitConsumption, PayrollBenefitConsumption

        def serialize_individual(value):
            excluded_fields = self._get_excluded_model_fields()
            individual = Individual.objects.filter(id=value).first()
            individual_dict = model_representation(individual)

            exclude_fields_from_dict(individual_dict, excluded_fields)

            for k, v in individual_dict.items():
                individual_dict[k] = to_json_safe_value(v)

            return individual_dict

        def exclude_fields_from_dict(dictionary, fields_to_exclude):
            for field in fields_to_exclude:
                dictionary.pop(field, None)

        def benefit_serializer(data):
            for key, value in data.items():
                if key == 'individual':
                    data[key] = serialize_individual(value)
                else:
                    data[key] = to_json_safe_value(value)
            payroll_benefit = PayrollBenefitConsumption.objects.filter(benefit=data['benefit']).first()
            if payroll_benefit:
                payroll = payroll_benefit.payroll
                data['payroll_name'] = payroll.name if payroll else None
                data['payment_cycle'] = \
                    payroll.payment_cycle.code if payroll and payroll.payment_cycle else None
            else:
                data['payroll_name'] = ""
                data['payment_cycle'] = ""
            return data

        def get_headers():
            individual_fields = [field.name for field in Individual._meta.fields]
            benefit_fields = [field.name for field in BenefitConsumption._meta.fields]

            excluded_fields = self._get_excluded_model_fields()
            headers = [field for field in individual_fields + benefit_fields if
                       field not in excluded_fields]
            headers.insert(0, 'benefit')
            headers.insert(1, 'payroll_name')
            headers.insert(2, 'payment_cycle')
            return headers

        def serializer(key, value):
            excluded_fields = self._get_excluded_model_fields(exclude_json_ext=False)
            excluded_fields.discard("date_created")
            excluded_fields.discard("is_deleted")
            if key == 'ids':
                benefits_list = []
                benefits = BenefitConsumption.objects.filter(id__in=value)

                for benefit in benefits:
                    benefit_dict = model_representation(benefit)
                    exclude_fields_from_dict(benefit_dict, excluded_fields)
                    benefit_dict['benefit'] = benefit.id
                    benefit_dict = benefit_serializer(benefit_dict)
                    benefits_list.append(benefit_dict)

                return benefits_list
            else:
                return to_json_safe_value(value)
        serialized_data = copy.deepcopy(data)
        for key, value in data.items():
            serialized_data[key] = serializer(key, value)
        serialized_data['headers'] = get_headers()
        if not _may_see_masked(self.user):
            mask_review_task_data(BenefitConsumption, serialized_data)
        return serialized_data

    @classmethod
    def get_class_name(cls):
        return cls.__name__

    @lru_cache(maxsize=None)
    def _get_excluded_model_fields(self, exclude_json_ext=True):
        fields_to_exclude = set(field.name for field in HistoryBusinessModel._meta.fields)
        if not exclude_json_ext:
            fields_to_exclude.discard('json_ext')

        return fields_to_exclude


# The Individual columns the benefit summary reads through BenefitConsumption.individual.
BENEFIT_INDIVIDUAL_COLUMNS = ('first_name', 'last_name', 'dob')


def get_beneficiary_duplication_aggregation(columns: List[str] = None, benefit_plan_id: str = None):
    require_beneficiary_deduplication()
    from social_protection.models import Beneficiary

    if not columns:
        raise ValueError("At least one column required")
    if not benefit_plan_id:
        raise ValueError("Benefit Plan not specified")

    db_columns, json_keys = _resolve_columns(Beneficiary, columns)
    filters = [Q(benefit_plan_id=benefit_plan_id), Q(is_deleted=False)]

    return get_duplication_aggregation(Beneficiary, columns=db_columns, json_ext_keys=json_keys, filters=filters)


def _beneficiary_summary_paths(columns):
    """The paths the beneficiary aggregation reads from Beneficiary rows, keyed by output column."""
    from social_protection.models import Beneficiary

    db_columns, json_keys = _resolve_columns(Beneficiary, columns)
    paths = {column: column for column in db_columns}
    paths.update({key: f'json_ext__{key}' for key in json_keys})
    return paths


def get_benefit_consumption_duplication_aggregation(columns: List[str] = None, payment_cycle_id: str = None):
    require_payment_deduplication()
    from payroll.models import BenefitConsumption, BenefitConsumptionStatus, PayrollBenefitConsumption, PayrollStatus

    if not columns:
        raise ValueError("At least one column required")
    if not payment_cycle_id:
        raise ValueError("Payment Cycle not specified")

    db_columns, json_keys = _resolve_columns(Individual, columns)
    _benefit_summary_paths(db_columns, json_keys)
    benefit_consumption_ids = PayrollBenefitConsumption.objects.filter(
        payroll__payment_cycle_id=payment_cycle_id,
        payroll__status=PayrollStatus.PENDING_APPROVAL
    ).values_list('benefit_id', flat=True)

    filters = [
        Q(id__in=benefit_consumption_ids),
        Q(is_deleted=False),
        Q(status=BenefitConsumptionStatus.ACCEPTED)
    ]

    return get_duplication_benefit_aggregation(BenefitConsumption, columns=db_columns, json_ext_keys=json_keys, filters=filters)


def _benefit_summary_paths(db_columns, json_keys):
    """
    The paths the benefit aggregation reads from BenefitConsumption rows, keyed by output column
    (see get_duplication_benefit_aggregation). Raises `core.rights_scope.FieldPathRefused` for a
    path that may not be read from BenefitConsumption whatever the rights.
    """
    from payroll.models import BenefitConsumption

    paths = {}
    for column in db_columns:
        path = f'individual__{column}' if column in BENEFIT_INDIVIDUAL_COLUMNS else column
        paths[path] = path
    paths.update({key: f'individual__json_ext__{key}' for key in json_keys})
    for path in paths.values():
        field_path_relations(BenefitConsumption, path)
    return paths


def beneficiary_duplication_summary(user, columns: List[str], benefit_plan_id) -> List[dict]:
    """Duplicate beneficiaries of a plan, values `user` may not read masked."""
    require_beneficiary_deduplication()
    from social_protection.models import Beneficiary

    paths = _beneficiary_summary_paths(columns)
    aggregation = get_beneficiary_duplication_aggregation(columns=columns, benefit_plan_id=benefit_plan_id)
    return _summary_rows(user, Beneficiary, aggregation, paths)


def benefit_duplication_summary(user, columns: List[str], payment_cycle_id) -> List[dict]:
    """Duplicate benefits of a payment cycle, values `user` may not read masked."""
    require_payment_deduplication()
    from payroll.models import BenefitConsumption

    paths = _benefit_summary_paths(*_resolve_columns(Individual, columns))
    aggregation = get_benefit_consumption_duplication_aggregation(columns=columns, payment_cycle_id=payment_cycle_id)
    return _summary_rows(user, BenefitConsumption, aggregation, paths)


def _summary_rows(user, model, aggregation, paths):
    """
    Rows of `aggregation` as ``{column_values, count, ids}``.

    The aggregation groups on every requested column, readable or not: finding the
    duplicates matters more than hiding a column from the grouping. What leaves the
    backend is masked: the values of a column whose path crosses a relation to a model
    `user` may not read (OP-3353, CVE-2026-82492) get `core.mutation_log_secrets.MASK`;
    for a user without the masked-data right, the values of a column reading a masked
    field get the mask placeholder (`deduplication.masking.mask_summary_values`).
    A column masked for both reasons gets `MASK`.
    """
    masked = {
        column for column, path in paths.items()
        if field_path_refusal(user, model, path) is not None
    }
    if masked:
        logger.info(
            "deduplication summary on %s: values of %s masked for user %s",
            model.__name__, sorted(masked), getattr(user, 'id', None),
        )
    hide_masked_fields = not _may_see_masked(user)
    rows = []
    for row in aggregation:
        count = row.pop('id_count')
        ids = row.pop('ids')
        column_values = {column: str(value) for column, value in row.items()}
        if hide_masked_fields:
            mask_summary_values(model, column_values, person='individual')
        column_values.update({column: MASK for column in column_values if column in masked})
        rows.append({'column_values': column_values, 'count': count, 'ids': ids})
    return rows


def get_duplication_aggregation(model: Union[Type[ExtendableModel], Type[HistoryModel]], columns: List[str] = None,
                                json_ext_keys: List[str] = None, filters: List = None):
    queryset = model.objects.filter(*filters)
    if json_ext_keys:
        json_ext_aggr = {key: Cast(KeyTextTransform(key, 'json_ext'), models.TextField())
                         for key in json_ext_keys}
        queryset = queryset.annotate(**json_ext_aggr)

    values = (columns or list()) + (json_ext_keys or list())

    if not values:
        raise ValueError("At least one column required")
    queryset = queryset.values(*values).annotate(id_count=Count('id'), ids=ArrayAgg('id', distinct=True)).filter(
        id_count__gt=1).order_by()

    return queryset


def get_duplication_benefit_aggregation(
    model: Union[Type[ExtendableModel], Type[HistoryModel]],
    columns: List[str] = None,
    json_ext_keys: List[str] = None, filters: List = None
):
    queryset = model.objects.filter(*filters).select_related('individual')
    if json_ext_keys:
        json_ext_aggr = {key: Cast(KeyTextTransform(key, 'individual__json_ext'), models.TextField())
                         for key in json_ext_keys}
        queryset = queryset.annotate(**json_ext_aggr)

    columns = [f'individual__{column}' if column in BENEFIT_INDIVIDUAL_COLUMNS else column
               for column in columns]
    values = (columns or list()) + (json_ext_keys or list())
    if not values:
        raise ValueError("At least one column required")

    queryset = queryset.values(*values).annotate(id_count=Count('id'), ids=ArrayAgg('id', distinct=True)).filter(
        id_count__gt=1).order_by()
    return queryset


def _resolve_columns(model: Union[Type[ExtendableModel], Type[HistoryModel]], columns: List[str]) -> Tuple[
        List[str], List[str]]:
    """
    Split `columns` into field paths of `model` and keys of its ``json_ext``.

    Every column is validated in full, not only its first segment: a path matching
    `core.mutation_log_secrets.is_secret_key`, a reverse relation, a lookup, or a JSON
    key that is not a plain identifier raises `core.rights_scope.FieldPathRefused`
    (a ValueError) - OP-3353, CVE-2026-82492. Rights are applied when the values leave
    the backend (`_summary_rows`), not here: the grouping uses every column.
    """
    fields, json_fields = resolve_columns(model, columns)
    for column in fields:
        field_path_relations(model, column)
    for key in json_fields:
        field_path_relations(model, f'json_ext__{key}')

    return fields, json_fields


def _is_model_column(model: Union[Type[ExtendableModel], Type[HistoryModel]], column: str) -> bool:
    return is_model_column(model, column)


def _update_instance_if_different_value(instance, instance_kwargs, user):
    is_instance_updated = False
    if instance_kwargs:
        for field, field_value in instance_kwargs.items():
            if field == 'dob':
                date_object = datetime.strptime(field_value, "%Y-%m-%d").date()
                field_value = AdDate(date_object.year, date_object.month, date_object.day)
            if getattr(instance, field) != field_value:
                is_instance_updated = True
                setattr(instance, field, field_value)
        if is_instance_updated:
            instance.save(username=user.username)


def _merged_json_ext(json_ext, json_ext_kwargs):
    """``json_ext`` with each key of ``json_ext_kwargs`` set to its value, or removed when the value is empty; a
    key whose stored value and merge value are both empty is left as it is."""
    merged = dict(json_ext or {})
    for key, value in (json_ext_kwargs or {}).items():
        if not merged.get(key) and not value:
            continue
        if value:
            merged[key] = value
        else:
            merged.pop(key, None)
    return merged


def _update_merged_beneficiary(beneficiary, beneficiary_kwargs, json_ext_kwargs, user):
    """Writes the merged status and json_ext of ``beneficiary`` through ``BeneficiaryService.update``, whose
    enrolment hooks lock the plan, refuse a status the enrolment rules forbid and adjust the json_ext. Only the
    fields the merge changes are sent; a refusal raises ValidationError."""
    from social_protection.services import BeneficiaryService

    beneficiary.refresh_from_db()
    obj_data = {}
    if 'status' in beneficiary_kwargs and beneficiary_kwargs['status'] != beneficiary.status:
        obj_data['status'] = beneficiary_kwargs['status']
    json_ext = _merged_json_ext(beneficiary.json_ext, json_ext_kwargs)
    if json_ext != (beneficiary.json_ext or {}):
        _require_json_ext_in_plan_schema(beneficiary, json_ext)
        obj_data['json_ext'] = json_ext
    if not obj_data:
        return
    obj_data.update(id=str(beneficiary.id), benefit_plan_id=str(beneficiary.benefit_plan_id))
    result = BeneficiaryService(user).update(obj_data)
    if not result.get('success'):
        raise ValidationError(f"{result.get('message')}: {result.get('detail')}")


def _schema_violation(error):
    """The property a json_ext schema error bears on and the rule it breaks, without the value, which may be
    masked data."""
    if error.validator in ('required', 'additionalProperties'):
        return error.message
    where = '/'.join(str(part) for part in error.absolute_path) or 'json_ext'
    return f"{where}: {error.validator} {error.validator_value}"


def _require_json_ext_in_plan_schema(beneficiary, json_ext):
    """Raises ValidationError when ``json_ext`` does not satisfy the ``beneficiary_data_schema`` (JSON Schema,
    draft 7) of the benefit plan of ``beneficiary``. A plan without a schema accepts any json_ext."""
    schema = beneficiary.benefit_plan.beneficiary_data_schema
    if isinstance(schema, str):
        schema = json.loads(schema)
    if not schema:
        return
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(json_ext), key=_schema_violation)
    if errors:
        raise ValidationError(
            f"The merged values of beneficiary {beneficiary.id} do not match the beneficiary data schema "
            f"of its benefit plan: {'; '.join(_schema_violation(error) for error in errors)}")


def _beneficiaries_out_of_scope(beneficiary_ids, user):
    """The ids, sorted, of the existing beneficiaries among ``beneficiary_ids`` that ``user`` may not see
    (``Beneficiary.get_queryset``)."""
    from social_protection.models import Beneficiary

    rows = Beneficiary.objects.filter(id__in=beneficiary_ids)
    visible = set(Beneficiary.get_queryset(rows, user).values_list('id', flat=True))
    return sorted(str(row_id) for row_id in rows.values_list('id', flat=True) if row_id not in visible)


def _require_beneficiaries_in_scope(beneficiary_ids, user):
    """Raises ValidationError unless ``user`` may see every one of the beneficiaries (``Beneficiary.get_queryset``)."""
    out_of_scope = _beneficiaries_out_of_scope(beneficiary_ids, user)
    if out_of_scope:
        raise ValidationError(f"Beneficiaries out of the user's locations: {', '.join(out_of_scope)}")


def _benefits_out_of_scope(benefit_ids, user):
    """The ids, sorted, of the existing benefits among ``benefit_ids`` whose person ``user`` may not see
    (``Individual.get_queryset``), the rule of the benefit duplicate summary."""
    from payroll.models import BenefitConsumption

    rows = BenefitConsumption.objects.filter(id__in=benefit_ids)
    visible = set(rows.filter(individual__in=Individual.get_queryset(None, user)).values_list('id', flat=True))
    return sorted(str(row_id) for row_id in rows.values_list('id', flat=True) if row_id not in visible)


def _recorded_selection(task_data, ids_key, action):
    """The selection the approvers recorded on the review task: the entries of ``additional_resolve_data`` (one per
    approver, in the task's json_ext) whose ``ids_key`` is not empty. An approver resolving a task another approver
    already resolved sends an empty selection. Raises ValidationError when no approver recorded one, or when
    several recorded different ones (ids or values); the reason names no value."""
    additional_resolve_data = (task_data.get("json_ext") or {}).get("additional_resolve_data") or {}
    recorded = [entry for entry in additional_resolve_data.values() if isinstance(entry, dict) and entry.get(ids_key)]
    if not recorded:
        raise ValidationError(f"The approvers of the review task recorded no {action}")
    selections = {json.dumps({**entry, ids_key: sorted(str(entry_id) for entry_id in entry[ids_key])},
                             sort_keys=True, default=str) for entry in recorded}
    if len(selections) > 1:
        raise ValidationError(f"The approvers of the review task recorded different {action}s")
    return recorded[0]


def _require_in_task(ids, task_data, records):
    """Raises ValidationError when one of ``ids`` is not among the ``ids`` of the review task's data."""
    task_ids = {str(task_id) for task_id in (task_data.get('data') or {}).get('ids') or []}
    not_in_task = sorted({str(record_id) for record_id in ids} - task_ids)
    if not_in_task:
        raise ValidationError(f"{records} not in the review task: {', '.join(not_in_task)}")


def _require_unchanged_since_task(beneficiary, task_state):
    """Raises ValidationError when the kept ``beneficiary``, read now, no longer has the status and version the
    task recorded for it (``MERGE_STATE_KEY``): a write since then, a suspension among others, needs a new
    review. A task without a recorded state is not checked."""
    from social_protection.models import Beneficiary

    recorded = (task_state or {}).get(str(beneficiary.id))
    if not recorded:
        return
    status, version = Beneficiary.objects.filter(id=beneficiary.id).values_list('status', 'version').get()
    if status != recorded.get('status') or version != recorded.get('version'):
        raise ValidationError(
            f"Beneficiary {beneficiary.id} changed since the review task was created "
            f"(status {recorded.get('status')} -> {status})")


@transaction.atomic
def merge_duplicate_beneficiaries(task_data, user_id):
    """Merges the beneficiaries of a completed review task into the oldest one, between the enrolment hooks of
    their benefit plans (``enrolment_hooks.enrolment_write``): the other rows are deleted first, then the merged
    values are written. The beneficiaries and values are those the approvers recorded (``_recorded_selection``),
    the beneficiaries being two or more undeleted ones of the task's own ``ids``. It is refused (ValidationError,
    nothing written) when no approver recorded a merge or several recorded different ones, when it names a
    beneficiary the task does not or fewer than two undeleted ones; when the user may not see one of the
    beneficiaries; when the kept one changed since the task was created; when the merged json_ext breaks the
    plan's ``beneficiary_data_schema``; or when a hook refuses it."""
    require_beneficiary_deduplication()
    from social_protection.enrolment_hooks import enrolment_write
    from social_protection.models import Beneficiary

    individual_fields = {"first_name", "last_name", "dob"}
    beneficiary_fields = {"status"}

    user = User.objects.get(id=user_id)
    merge_data = _recorded_selection(task_data, "beneficiaryIds", "merge")
    field_values = merge_data.get('values') or {}
    beneficiary_ids = [str(beneficiary_id) for beneficiary_id in merge_data["beneficiaryIds"]]
    _require_in_task(beneficiary_ids, task_data, "Beneficiaries")
    # A beneficiary deleted since the task was created, by another merge among others, takes no part.
    live_beneficiaries = Beneficiary.objects.filter(id__in=beneficiary_ids, is_deleted=False)
    beneficiary_ids = [str(beneficiary_id) for beneficiary_id in live_beneficiaries.values_list('id', flat=True)]
    if len(beneficiary_ids) < 2:
        raise ValidationError("The merge names fewer than two beneficiaries of the review task")

    oldest_record_beneficiary = live_beneficiaries.order_by('date_created').first()

    individual_kwargs = {}
    beneficiary_kwargs = {}
    json_kwargs = {}

    for key, value in field_values.items():
        if key in individual_fields:
            individual_kwargs[key] = value
        elif key in beneficiary_fields:
            beneficiary_kwargs[key] = value
        else:
            json_kwargs[key] = value

    _require_beneficiaries_in_scope(beneficiary_ids, user)
    plan_ids = Beneficiary.objects.filter(id__in=beneficiary_ids).values_list('benefit_plan_id', flat=True)
    with enrolment_write(Beneficiary, list(plan_ids)):
        _require_unchanged_since_task(oldest_record_beneficiary, (task_data.get('data') or {}).get(MERGE_STATE_KEY))
        _update_instance_if_different_value(oldest_record_beneficiary.individual, individual_kwargs, user)

        # needs to be done this way because overridden .delete() does not work on qs
        beneficiaries_to_delete = Beneficiary.objects.filter(id__in=beneficiary_ids).exclude(
            id=oldest_record_beneficiary.id)
        for beneficiary_to_delete in beneficiaries_to_delete:
            beneficiary_to_delete.delete(username=user.username)

        _update_merged_beneficiary(oldest_record_beneficiary, beneficiary_kwargs, json_kwargs, user)


def _completion_refusal(task, write, *args):
    """Runs ``write(*args)``, the atomic write of the completed review ``task``: the reason it was refused or
    failed, with nothing written, or None once it is written."""
    try:
        write(*args)
    except ValidationError as exc:
        return "; ".join(exc.messages)
    except Exception as exc:
        logger.error("Error while completing review task %s", task.get('id'), exc_info=exc)
        return str(exc) or exc.__class__.__name__
    return None


def on_deduplication_task_complete_service_handler(**kwargs):
    """After complete_task, merges the beneficiaries of a completed beneficiary review task. A refused or failed
    merge sets the task FAILED with the reason under ``completion_error`` of its json_ext."""
    try:
        result = kwargs.get('result', {})
        task = result['data']['task']
        source = result['data']['task']["source"]
        user_id = result['data']['user']["id"]
        if (result and result['success'] and task['status'] == Task.Status.COMPLETED
                and source == CreateDeduplicationReviewTasksService.get_class_name()):
            user = User.objects.get(id=user_id)
            refusal = _completion_refusal(task, merge_duplicate_beneficiaries, task, user.id)
            if refusal:
                _fail_completed_task(task['id'], user, refusal)
                return [refusal]
    except Exception as e:
        logger.error("Error while executing on_task_complete", exc_info=e)
        return [str(e)]


@transaction.atomic
def remove_duplicate_benefit_payments(task_data, user):
    """Removes the benefits chosen on a completed payment review task, with their attachments, bills and payroll
    links. The benefits are those the approvers recorded (``_recorded_selection``), among the task's own ``ids``.
    It is refused (ValidationError, nothing removed) when no approver recorded a removal or several recorded
    different ones, when it names a benefit the task does not, or when ``user``, who completes the task, may not
    see the person of one of the benefits."""
    require_payment_deduplication()
    from invoice.models import Bill, BillItem
    from payroll.models import BenefitAttachment, BenefitConsumption, PayrollBenefitConsumption

    selection = _recorded_selection(task_data, "benefitIds", "removal")
    benefit_ids = [str(benefit_id) for benefit_id in selection["benefitIds"]]
    _require_in_task(benefit_ids, task_data, "Benefits")
    out_of_scope = _benefits_out_of_scope(benefit_ids, user)
    if out_of_scope:
        raise ValidationError(f"Benefits out of the user's locations: {', '.join(out_of_scope)}")
    benefits_to_delete = BenefitConsumption.objects.filter(id__in=benefit_ids)\
        .values_list('id', 'benefitattachment__bill')
    if len(benefits_to_delete) > 0:
        benefits, related_bills = zip(*benefits_to_delete)

        BenefitAttachment.objects.filter(
            benefit_id__in=benefits
        ).delete()

        BillItem.objects.filter(
            bill__id__in=related_bills
        ).delete()

        Bill.objects.filter(
            id__in=related_bills
        ).delete()

        PayrollBenefitConsumption.objects.filter(benefit__id__in=benefits).delete()

        BenefitConsumption.objects.filter(
            id__in=benefits,
            is_deleted=False
        ).delete()


def on_payment_benefit_deduplication_task_complete_service_handler(**kwargs):
    """After complete_task, removes the benefits chosen on a completed payment review task. A refused or failed
    removal sets the task FAILED with the reason under ``completion_error`` of its json_ext."""
    try:
        result = kwargs.get('result', {})
        task = result['data']['task']
        source = result['data']['task']["source"]
        user_id = result['data']['user']["id"]
        if (result and result['success'] and task['status'] == Task.Status.COMPLETED
                and source == CreateDeduplicationPaymentReviewTasksService.get_class_name()):
            user = User.objects.get(id=user_id)
            refusal = _completion_refusal(task, remove_duplicate_benefit_payments, task, user)
            if refusal:
                _fail_completed_task(task['id'], user, refusal)
                return [refusal]
    except Exception as e:
        logger.error("Error while executing on_task_complete", exc_info=e)
        return [str(e)]


# --- Candidate sources: recording, scanning, resolving, merging (seam §4) ---

DUPLICATE_CANDIDATE_TASK_SOURCE = "deduplication_candidate"
OPEN_TASK_STATUSES = (Task.Status.RECEIVED, Task.Status.ACCEPTED)

# Reviewer-facing text of each refusal code. The mutation journal prints the message as is
# (no translation), next to the code, so the text is plain English.
REFUSAL_MESSAGES = {
    "deduplication.resolve.keep_not_in_pair":
        "The record to keep is not one of the two records of this pair.",
    "deduplication.resolve.subject_deleted":
        "One of the two records is already deleted; they can no longer be merged.",
    "deduplication.resolve.keep_contradicts_merge":
        "This pair was already merged under another detection, keeping the other record. "
        "Keep that record to confirm this detection.",
    "deduplication.resolve.retired_subject_enrolled":
        "The record to retire is still a beneficiary or a group member. "
        "Remove it from its benefit plans and groups first, then merge.",
    "deduplication.resolve.pair_already_merged":
        "This pair was already merged under another detection; it can no longer be dismissed.",
    "deduplication.resolve.pair_changed":
        "One of the two records of this pair was merged into another record while it was decided. "
        "Reload the pair and decide it again.",
    "deduplication.resolve.decision_missing":
        "The approver who completed the task recorded no decision for this pair.",
    "deduplication.resolve.candidate_out_of_scope":
        "One of the two records of this pair is outside the approver's locations.",
}


class ResolveRefusal(ValueError):
    """A resolve refused before any write; str() starts with the code, then optional details."""

    def __init__(self, code: str, details: str = "", message: Optional[str] = None):
        self.code = code
        self._message = message
        super().__init__(f"{code}: {details}" if details else code)

    @property
    def message(self) -> str:
        return self._message or REFUSAL_MESSAGES.get(self.code, self.code)


def _merge_evidence(current: dict, incoming: dict) -> dict:
    """Shallow merge where incoming keys win, except `columns`, which is the union of both."""
    merged = {**current, **incoming}
    current_columns = current.get("columns")
    incoming_columns = incoming.get("columns")
    if isinstance(current_columns, dict) and isinstance(incoming_columns, dict):
        merged["columns"] = {**current_columns, **incoming_columns}
    return merged


def record_candidate(c: Candidate, *, source: str, deferred: Optional[list] = None) -> Tuple[DuplicateCandidate, bool]:
    """Get-or-create a DuplicateCandidate for c's unique key; never reopens a dismissed or confirmed row.

    The score and evidence of an existing row are written by an UPDATE filtered on status OPEN, so a row
    resolved by another transaction since it was read keeps its decision. The UPDATE skips a row another
    transaction holds locked (a resolve), so a scan never waits on a candidate row; the skipped rescoring is
    appended to ``deferred`` as (row id, c); the scan hands them to ``record_deferred`` once its transaction has
    committed (``transaction.on_commit``), when it holds no lock."""
    subject_a, subject_b = order_pair(c.subject_a, c.subject_b)
    obj, created = DuplicateCandidate.objects.get_or_create(
        subject_model=c.subject_model, subject_a=subject_a, subject_b=subject_b, kind=c.kind,
        defaults={'source': source, 'score': c.score, 'evidence': c.evidence or {}},
    )
    if created:
        return obj, True
    if obj.status != DuplicateCandidate.Status.OPEN:
        return obj, False

    changed = False
    if c.score is not None and (obj.score is None or c.score > obj.score):
        obj.score = c.score
        changed = True
    merged_evidence = _merge_evidence(obj.evidence or {}, c.evidence or {})
    if merged_evidence != (obj.evidence or {}):
        obj.evidence = merged_evidence
        changed = True
    if changed:
        with transaction.atomic():
            free = DuplicateCandidate.objects.filter(pk=obj.pk, status=DuplicateCandidate.Status.OPEN) \
                .select_for_update(skip_locked=True).values('pk')
            written = DuplicateCandidate.objects.filter(pk__in=free).update(
                score=obj.score, evidence=obj.evidence, date_updated=datetime.now(),
            )
        if not written and deferred is not None:
            deferred.append((obj.pk, c))
    return obj, False


def record_deferred(deferred) -> int:
    """Writes the rescorings ``record_candidate`` skipped, each in its own transaction that holds no other lock, so
    it waits for the transaction holding the row and is never waited on. A row no longer OPEN, or whose pair a
    merge moved, keeps what it holds. Returns the count written; a failure is logged and the others still run."""
    written = 0
    for pk, c in deferred:
        try:
            with transaction.atomic():
                row = DuplicateCandidate.objects.select_for_update().filter(
                    pk=pk, status=DuplicateCandidate.Status.OPEN).first()
                if row is None or (row.subject_a, row.subject_b) != order_pair(c.subject_a, c.subject_b):
                    continue
                score = c.score if c.score is not None and (row.score is None or c.score > row.score) else row.score
                evidence = _merge_evidence(row.evidence or {}, c.evidence or {})
                if score != row.score or evidence != (row.evidence or {}):
                    DuplicateCandidate.objects.filter(pk=pk).update(
                        score=score, evidence=evidence, date_updated=datetime.now())
                    written += 1
        except Exception as exc:
            scan_error(f"Deferred rescoring of duplicate candidate {pk} failed", exc)
    return written


def _scan_source(source, deferred: list) -> int:
    """Scan one source, record its candidates and advance its watermark; returns the count. The rescorings that
    record_candidate skips go to ``deferred``."""
    # Locked until the source's transaction ends, so a rescan waits instead of being overwritten.
    state, _created = ScanState.objects.select_for_update().get_or_create(kind=source.kind)
    since = None
    if state.updated_at is not None or state.last_id:
        since = Watermark(updated_at=state.updated_at, last_id=state.last_id or None,
                          snapshot=ReadSnapshot.of(state))

    # Taken before scanning: a row committed after its snapshot, whatever its date_updated, is
    # not read by it, so the next scan revisits it; record_candidate makes the revisit harmless.
    new_watermark = source.watermark()
    count = 0
    for candidate in without_left_out(source.scan(since)):
        record_candidate(candidate, source=type(source).__name__, deferred=deferred)
        count += 1

    state.updated_at = new_watermark.updated_at
    state.last_id = new_watermark.last_id or ""
    state.last_scan_at = datetime.now()
    state.summary = {'count': count}
    if new_watermark.snapshot is not None:
        state.summary['snapshot'] = new_watermark.snapshot.as_json()
    state.save()
    return count


def scan_error(what: str, exc: Exception) -> str:
    """Logs ``exc`` with its text under a new error id and returns "<error class> (error id <id>)". The text of a
    scan error can quote a subject's values, so only this summary is returned, printed or stored."""
    error_id = uuid.uuid4().hex
    logger.error("%s (error id %s)", what, error_id, exc_info=exc)
    return f"{type(exc).__name__} (error id {error_id})"


def run_scan(*, kinds: Optional[List[str]] = None, actor) -> Dict[str, Union[int, Dict[str, str]]]:
    """
    Scan registered sources (optionally filtered by kind), record candidates, advance watermarks.

    Returns {kind: count} for the sources that completed. Each source runs in its own
    transaction: a failing source is logged, its candidates and watermark are rolled back,
    and the other sources still run. Failures are returned under "failed" as {kind: "<error class> (error id
    <id>)"}, the error's text being logged under that id only;
    the key is present only when a source failed.
    """
    counts = {}
    failed = {}
    for source in registered_sources():
        if kinds and source.kind not in kinds:
            continue
        try:
            deferred = []
            with transaction.atomic():
                counts[source.kind] = _scan_source(source, deferred)
            if deferred:
                transaction.on_commit(lambda deferred=deferred: record_deferred(deferred))
        except Exception as exc:
            failed[source.kind] = scan_error(f"Duplicate scan of source {source.kind} failed", exc)
            _record_scan_failure(source.kind, exc)
    if failed:
        counts['failed'] = failed
    return counts


def _save_scan_failure(kind: str, exc: Exception):
    state, _created = ScanState.objects.select_for_update().get_or_create(kind=kind)
    state.summary = {**(state.summary or {}), 'last_failure': {
        'at': datetime.now().isoformat(), 'error_class': type(exc).__name__,
    }}
    state.save(update_fields=['summary'])


def _record_scan_failure(kind: str, exc: Exception):
    """Records the class of a failed scan's error on the source's ScanState summary, in its own transaction, the
    cursor and last_scan_at left as they were. The error's text, which can quote a subject's value, is not
    stored. A failure to record is logged and does not stop the scan of the other sources."""
    try:
        with transaction.atomic():
            _save_scan_failure(kind, exc)
    except Exception as record_exc:
        logger.error("Failure of duplicate scan source %s not recorded", kind, exc_info=record_exc)


def scan_subject(subject_model: str, subject_id: str) -> List[DuplicateCandidate]:
    """On-demand full scan across all sources, recording only pairs touching subject_id."""
    subject_id = str(subject_id)
    results, deferred = [], []
    for source in registered_sources():
        touching = (
            candidate for candidate in source.scan(None)
            if candidate.subject_model == subject_model and subject_id in (candidate.subject_a, candidate.subject_b)
        )
        for candidate in without_left_out(touching):
            obj, _created = record_candidate(candidate, source=type(source).__name__, deferred=deferred)
            results.append(obj)
    if deferred:
        transaction.on_commit(lambda: record_deferred(deferred))
    return results


class _MergeSignalEmitter:
    """Wraps the signal-carrying call so `deduplication.subject_merged` fires with a clean payload."""

    @classmethod
    @register_service_signal('deduplication.subject_merged')
    def emit(cls, *, subject_model, kept_id, retired_id, actor, policy):
        return {
            'subject_model': subject_model,
            'kept_id': kept_id,
            'retired_id': retired_id,
            'actor': actor,
            'policy': policy,
        }


_SUBJECT_AUDIT_FIELD_NAMES = (
    {f.name for f in HistoryModel._meta.fields}
    | {f.name for f in HistoryBusinessModel._meta.fields}
    | {'json_ext'}
)


def _is_empty(value) -> bool:
    return value is None or value == ""


def _mergeable_fields(model):
    return [f for f in model._meta.fields if f.name not in _SUBJECT_AUDIT_FIELD_NAMES]


def _merge_differences(kept, retired):
    """(fills, conflicts) of a merge of retired into kept: fills are (name, retired value, is a model field) for
    the fields kept leaves empty and retired holds; conflicts are (name, kept value, retired value) for the fields
    both hold with different values. Model fields come first, then the json_ext keys."""
    fills, conflicts = [], []
    for f in _mergeable_fields(type(kept)):
        kept_value = getattr(kept, f.attname)
        retired_value = getattr(retired, f.attname)
        if _is_empty(kept_value) and not _is_empty(retired_value):
            fills.append((f.attname, retired_value, True))
        elif not _is_empty(kept_value) and not _is_empty(retired_value) and kept_value != retired_value:
            conflicts.append((f.name, kept_value, retired_value))

    kept_ext = kept.json_ext or {}
    for key, retired_value in (retired.json_ext or {}).items():
        if key == 'merge_conflicts':
            continue
        kept_value = kept_ext.get(key)
        if _is_empty(kept_value) and not _is_empty(retired_value):
            fills.append((key, retired_value, False))
        elif not _is_empty(kept_value) and not _is_empty(retired_value) and kept_value != retired_value:
            conflicts.append((key, kept_value, retired_value))
    return fills, conflicts


def merge_field_names(kept, retired) -> List[str]:
    """The names of the fields a merge of retired into kept would fill or journal as a conflict."""
    fills, conflicts = _merge_differences(kept, retired)
    names = [kept._meta.get_field(name).name if is_column else name for name, _value, is_column in fills]
    return names + [name for name, _kept, _retired in conflicts]


def _merge_field_values(kept, retired, actor) -> bool:
    """Fill empty fields on kept from retired; journal differing non-empty values, never overwrite."""
    fills, differing = _merge_differences(kept, retired)
    now = datetime.now()
    kept_ext = dict(kept.json_ext or {})
    for name, retired_value, is_column in fills:
        if is_column:
            setattr(kept, name, retired_value)
        else:
            kept_ext[name] = retired_value
    conflicts = [{
        'field': name,
        'kept': to_json_safe_value(kept_value),
        'retired': to_json_safe_value(retired_value),
        'retired_id': str(retired.id),
        'at': now.isoformat(),
        'actor': actor.username,
    } for name, kept_value, retired_value in differing]
    if conflicts:
        kept_ext['merge_conflicts'] = kept_ext.get('merge_conflicts', []) + conflicts

    kept.json_ext = kept_ext
    return bool(fills or conflicts)


def _live_rows(app_label: str, model_name: str):
    """Non-deleted rows of an optional model, or None when its app is not installed."""
    try:
        return apps.get_model(app_label, model_name).objects.filter(is_deleted=False)
    except LookupError:
        return None


def _enrolment_blockers(retired, released_group_ids=()) -> Dict[str, int]:
    """
    Live enrolment rows that keep a retired individual enrolled and payable, by kind:
    its own Beneficiary rows, its GroupIndividual memberships, and the GroupBeneficiary
    rows of the groups it belongs to. Other subject models hold none. The memberships of
    ``released_group_ids``, which a merge preparer ends, are not counted.
    """
    if type(retired)._meta.label != 'individual.Individual':
        return {}

    blockers = {}
    beneficiaries = _live_rows('social_protection', 'Beneficiary')
    if beneficiaries is not None:
        blockers['beneficiary'] = beneficiaries.filter(individual_id=retired.id).count()

    memberships = _live_rows('individual', 'GroupIndividual')
    group_ids = []
    if memberships is not None:
        memberships = memberships.filter(individual_id=retired.id).exclude(group_id__in=list(released_group_ids))
        blockers['group_individual'] = memberships.count()
        group_ids = list(memberships.values_list('group_id', flat=True))

    group_beneficiaries = _live_rows('social_protection', 'GroupBeneficiary')
    if group_beneficiaries is not None and group_ids:
        blockers['group_beneficiary'] = group_beneficiaries.filter(group_id__in=group_ids).count()

    return {kind: count for kind, count in blockers.items() if count}


def _require_retired_not_enrolled(retired, released_group_ids=()):
    """ResolveRefusal("deduplication.resolve.retired_subject_enrolled") while retired holds live enrolment rows."""
    blockers = _enrolment_blockers(retired, released_group_ids)
    if blockers:
        rows = ", ".join(f"{kind}={count}" for kind, count in blockers.items())
        raise ResolveRefusal(
            "deduplication.resolve.retired_subject_enrolled",
            f"subject {retired.id} still holds live rows ({rows})",
        )


@transaction.atomic
def merge_subjects(kept, retired, actor, *, policy: Optional[str] = None, fill: bool = True):
    """
    Merge retired into kept: fill-empty + conflict journal on both policies, then
    soft-delete retired ("delete") or mark it retired_into kept before soft-deleting ("retire").
    With ``fill`` False, kept is left as it is: no fill and no journal.
    Emits deduplication.subject_merged after the transaction commits.

    Raises ResolveRefusal("deduplication.resolve.retired_subject_enrolled: ...") before any write
    while retired still holds a live Beneficiary, GroupIndividual or GroupBeneficiary row.
    """
    policy = policy or DeduplicationConfig.merge_policy
    if policy not in ('delete', 'retire'):
        raise ValueError(f"unknown merge policy {policy!r}")

    _require_retired_not_enrolled(retired)

    if fill and _merge_field_values(kept, retired, actor):
        kept.save(user=actor)

    subject_model_label = type(kept)._meta.label
    kept_id = str(kept.id)
    retired_id = str(retired.id)

    if policy == 'retire':
        retired_ext = dict(retired.json_ext or {})
        retired_ext['retired_into'] = kept_id
        retired.json_ext = retired_ext
        retired.save(user=actor)
    retired.delete(user=actor)

    transaction.on_commit(lambda: _MergeSignalEmitter.emit(
        subject_model=subject_model_label, kept_id=kept_id, retired_id=retired_id,
        actor=actor.username, policy=policy,
    ))
    return kept


def _pair_candidates(candidate: DuplicateCandidate):
    """Every candidate on the same unordered pair, whatever its kind, the given one excluded."""
    return DuplicateCandidate.objects.filter(
        subject_model=candidate.subject_model, subject_a=candidate.subject_a, subject_b=candidate.subject_b,
    ).exclude(pk=candidate.pk)


def _confirm_open_siblings(candidate: DuplicateCandidate, rows: dict, *, actor, note: str):
    """Settle the other OPEN kinds of a merged pair, among the locked ``rows``, with the same decision; dismissed
    kinds stay."""
    now = datetime.now()
    siblings = [row for row in rows.values()
                if row.pk != candidate.pk and row.status == DuplicateCandidate.Status.OPEN
                and (row.subject_a, row.subject_b) == (candidate.subject_a, candidate.subject_b)]
    for sibling in siblings:
        sibling.status = DuplicateCandidate.Status.CONFIRMED
        sibling.reviewed_by = actor.username
        sibling.reviewed_at = now
        sibling.decision_note = note
        sibling.save()


def _subjects_gone(subject_model: str, subject_ids) -> set:
    """The ids among ``subject_ids`` whose subject row is soft-deleted or missing."""
    rows = {str(row.pk): row for row in apps.get_model(subject_model)._base_manager.filter(pk__in=list(subject_ids))}
    return {subject_id for subject_id in subject_ids
            if subject_id not in rows or getattr(rows[subject_id], 'is_deleted', False)}


def _other_subject(row: DuplicateCandidate, subject_id: str) -> str:
    return row.subject_b if row.subject_a == subject_id else row.subject_a


def _with_move(evidence, move: dict) -> dict:
    """``evidence`` with ``move`` appended to its ``moved_from`` list."""
    evidence = dict(evidence or {})
    evidence['moved_from'] = list(evidence.get('moved_from') or []) + [move]
    return evidence


def _lock_candidates(candidate: DuplicateCandidate, decision: str, keep: Optional[str]) -> dict:
    """{pk: row}: the candidate, the other candidates of its pair and, for a "same" decision, the OPEN candidates
    naming the subject to retire with the (kept, other) candidates of their kinds, locked in one statement in id
    order. A scan skips the rows a resolve holds (record_candidate), so it never waits on them."""
    ids, model = [candidate.pk], candidate.subject_model
    keep_id = str(keep) if keep else candidate.subject_a
    if decision == 'same' and keep_id in (candidate.subject_a, candidate.subject_b):
        retired_id = candidate.subject_b if keep_id == candidate.subject_a else candidate.subject_a
        stale = list(DuplicateCandidate.objects.filter(subject_model=model, status=DuplicateCandidate.Status.OPEN)
                     .filter(Q(subject_a=retired_id) | Q(subject_b=retired_id))
                     .exclude(subject_a=candidate.subject_a, subject_b=candidate.subject_b)
                     .values_list('pk', 'subject_a', 'subject_b', 'kind'))
        targets = Q(pk__in=[])
        for pk, subject_a, subject_b, kind in stale:
            low, high = order_pair(keep_id, subject_b if subject_a == retired_id else subject_a)
            targets |= Q(subject_a=low, subject_b=high, kind=kind)
            ids.append(pk)
        if stale:
            ids += list(DuplicateCandidate.objects.filter(subject_model=model).filter(targets)
                        .values_list('pk', flat=True))
    return {row.pk: row for row in DuplicateCandidate.objects.select_for_update().filter(
        Q(pk__in=ids) | Q(subject_model=model, subject_a=candidate.subject_a, subject_b=candidate.subject_b),
    ).order_by('pk')}


def _move_open_pairs(candidate: DuplicateCandidate, kept, retired, rows: dict, *, actor):
    """
    After a merge of retired into kept, moves each other OPEN candidate (retired, other) among the locked ``rows``
    onto kept, so that no OPEN pair names a subject the merge deleted:

    - other deleted or missing: left as it is, both its subjects being gone;
    - no (kept, other) candidate of its kind: it becomes (kept, other), its evidence naming the merge under
      ``moved_from``;
    - an OPEN (kept, other) of its kind: that candidate names it under ``moved_from`` and it is deleted;
    - a DISMISSED (kept, other) of its kind: it is DISMISSED too, kept and retired being one subject.

    A candidate on retired recorded after ``_lock_candidates`` read them is not among ``rows`` and is left.
    """
    kept_id, retired_id = str(kept.id), str(retired.id)
    moving = [row for row in rows.values() if row.status == DuplicateCandidate.Status.OPEN
              and retired_id in (row.subject_a, row.subject_b)
              and (row.subject_a, row.subject_b) != (candidate.subject_a, candidate.subject_b)]
    if not moving:
        return
    gone = _subjects_gone(candidate.subject_model, {_other_subject(row, retired_id) for row in moving})
    by_pair = {(row.subject_a, row.subject_b, row.kind): row for row in rows.values()}
    now = datetime.now()
    move = {'subject': retired_id, 'kept': kept_id, 'merged_by': str(candidate.pk), 'at': now.isoformat()}
    for row in moving:
        other = _other_subject(row, retired_id)
        if other in gone:
            continue
        low, high = order_pair(kept_id, other)
        target = by_pair.get((low, high, row.kind))
        if target is None:
            row.subject_a, row.subject_b = low, high
            row.evidence = _with_move(row.evidence, move)
            row.save()
        elif target.status == DuplicateCandidate.Status.OPEN:
            target.evidence = _with_move(target.evidence, {**move, 'candidate_id': str(row.pk), 'score': row.score})
            target.save()
            row.delete()
        elif target.status == DuplicateCandidate.Status.DISMISSED:
            row.status = DuplicateCandidate.Status.DISMISSED
            row.reviewed_by = actor.username
            row.reviewed_at = now
            row.decision_note = (f"{retired_id} was merged into {kept_id} (candidate {candidate.pk}), which was "
                                 f"judged different from {other} (candidate {target.pk}).")
            row.save()


def _refused_by_preparer(refusal: MergeRefusal) -> ResolveRefusal:
    return ResolveRefusal(refusal.code, refusal.details, message=refusal.message)


def _lock_for_preparers(candidate: DuplicateCandidate, keep: Optional[str]) -> list:
    """The lock phase of each merge preparer, in order; returns their tokens for prepare."""
    try:
        return [(preparer, preparer.lock(candidate, keep)) for preparer in merge_preparers()]
    except MergeRefusal as refusal:
        raise _refused_by_preparer(refusal)


def _prepare_merge(candidate: DuplicateCandidate, plan: "ResolvePlan", *, actor, check: bool,
                   locked: Optional[list] = None) -> MergePlan:
    """Runs the prepare phase of every merge preparer; fill is False when any preparer says so, and the released
    groups are those of every preparer."""
    tokens = {id(preparer): token for preparer, token in (locked or [])}
    fill, released = True, set()
    merge_fields = merge_field_names(plan.kept, plan.retired)
    try:
        for preparer in merge_preparers():
            answer = preparer.prepare(
                candidate, plan.kept, plan.retired, actor=actor, check=check,
                locked=tokens.get(id(preparer)), merge_fields=list(merge_fields),
            ) or MergePlan()
            fill = fill and answer.fill
            released.update(answer.released_group_ids)
    except MergeRefusal as refusal:
        raise _refused_by_preparer(refusal)
    return MergePlan(fill=fill, released_group_ids=frozenset(released))


def _lock_subjects(subject_model: str, subject_ids):
    """
    Row-lock the subjects one at a time in sorted id order. Every resolve takes these locks
    before its candidate row, so two resolves sharing a subject serialise without deadlock.
    """
    manager = apps.get_model(subject_model)._base_manager
    for subject_id in sorted(set(subject_ids)):
        list(manager.select_for_update().filter(pk=subject_id).values_list('pk', flat=True))


@dataclass(frozen=True)
class ResolvePlan:
    """What an accepted decision does: merge `retired` into `kept`, or nothing to merge."""

    kept: Optional[models.Model] = None
    retired: Optional[models.Model] = None
    merge: bool = False


def _validate_decision(decision: str):
    if decision not in ('same', 'different'):
        raise ValueError(f"unknown decision {decision!r}")


def plan_resolve(candidate: DuplicateCandidate, *, decision: str, keep: Optional[str] = None) -> ResolvePlan:
    """
    The preconditions of a decision on an OPEN candidate that read the pair and its siblings,
    shared by resolve() and check_resolve() so the two cannot drift. Writes nothing.
    Raises ResolveRefusal with keep_not_in_pair, keep_contradicts_merge, subject_deleted or,
    for "different", pair_already_merged. A "same" on a pair another kind already merged,
    keeping the surviving subject, plans no merge.
    """
    _validate_decision(decision)
    if decision == 'different':
        if _pair_candidates(candidate).filter(status=DuplicateCandidate.Status.CONFIRMED).exists():
            raise ResolveRefusal("deduplication.resolve.pair_already_merged")
        return ResolvePlan()

    keep_id = str(keep) if keep else candidate.subject_a
    if keep_id not in (candidate.subject_a, candidate.subject_b):
        raise ResolveRefusal("deduplication.resolve.keep_not_in_pair")
    retired_id = candidate.subject_b if keep_id == candidate.subject_a else candidate.subject_a
    model = apps.get_model(candidate.subject_model)
    kept = model.objects.get(id=keep_id)
    retired = model.objects.get(id=retired_id)
    kept_deleted = getattr(kept, 'is_deleted', False)
    retired_deleted = getattr(retired, 'is_deleted', False)
    pair_merged = _pair_candidates(candidate).filter(status=DuplicateCandidate.Status.CONFIRMED).exists()
    if pair_merged and kept_deleted and not retired_deleted:
        raise ResolveRefusal("deduplication.resolve.keep_contradicts_merge")
    if pair_merged and retired_deleted and not kept_deleted:
        return ResolvePlan(kept=kept, retired=retired)
    if kept_deleted or retired_deleted:
        raise ResolveRefusal("deduplication.resolve.subject_deleted")
    return ResolvePlan(kept=kept, retired=retired, merge=True)


def check_resolve(candidate: DuplicateCandidate, *, decision: str, keep: Optional[str] = None) -> None:
    """
    Read-only twin of resolve(): raises the ResolveRefusal that resolve() would raise for this
    decision, and returns None when resolve() would accept it. Takes no lock and writes nothing,
    so a concurrent resolve can still change the outcome. A candidate that is no longer OPEN
    needs no decision and is never refused.
    """
    _validate_decision(decision)
    if candidate.status != DuplicateCandidate.Status.OPEN:
        return
    plan = plan_resolve(candidate, decision=decision, keep=keep)
    if plan.merge:
        merge_plan = _prepare_merge(candidate, plan, actor=None, check=True)
        _require_retired_not_enrolled(plan.retired, merge_plan.released_group_ids)


def resolve(candidate: DuplicateCandidate, *, decision: str, keep: Optional[str] = None, actor, note: str = ""):
    """different -> DISMISSED. same -> merge_subjects then CONFIRMED.

    For a "same" decision the lock phase of each merge preparer runs first. Both subject
    rows are then locked, in sorted id order, then in one statement in id order the candidate,
    the other candidates of its pair and those a merge may move (_lock_candidates). A merge runs the
    preparers' prepare phase before the enrolment guard, and skips the fill when one of
    them answers fill=False; a MergeRefusal of either phase is raised as a ResolveRefusal.
    Only an OPEN candidate is resolved. The row is re-read under a row lock, and a
    candidate that is already CONFIRMED or DISMISSED is returned unchanged, so a
    stale decision never merges into a retired subject nor flips a merged pair.
    A "same" decision raises ValueError, leaving the candidate OPEN, when keep is
    not one of the pair's two subjects, when either subject is soft-deleted, or when
    the subject to retire still holds enrolment rows (see merge_subjects).

    A merge confirms the pair once: the other OPEN candidates on the same pair are
    CONFIRMED in the same transaction. A "same" on a candidate whose pair already has a
    CONFIRMED sibling is CONFIRMED without a second merge when keep is the surviving
    subject and the other one is deleted; a keep that contradicts the merge is refused
    with deduplication.resolve.keep_contradicts_merge. A "different" on a candidate whose
    pair already has a CONFIRMED sibling is refused with
    deduplication.resolve.pair_already_merged, leaving the candidate OPEN.

    A merge then moves the other OPEN candidates naming the retired subject onto the kept
    subject (_move_open_pairs). A candidate moved or deleted that way after the caller read
    it is refused with deduplication.resolve.pair_changed, its subjects being locked as read.
    """
    _validate_decision(decision)

    with transaction.atomic():
        locked = _lock_for_preparers(candidate, keep) if decision == 'same' else []
        pair = (candidate.subject_a, candidate.subject_b)
        _lock_subjects(candidate.subject_model, pair)
        rows = _lock_candidates(candidate, decision, keep)
        candidate = rows.get(candidate.pk)
        if candidate is None or (candidate.subject_a, candidate.subject_b) != pair:
            raise ResolveRefusal("deduplication.resolve.pair_changed")
        if candidate.status != DuplicateCandidate.Status.OPEN:
            return candidate
        plan = plan_resolve(candidate, decision=decision, keep=keep)
        if plan.merge:
            merge_plan = _prepare_merge(candidate, plan, actor=actor, check=False, locked=locked)
            merge_subjects(plan.kept, plan.retired, actor, fill=merge_plan.fill)
        candidate.status = (
            DuplicateCandidate.Status.CONFIRMED if decision == 'same' else DuplicateCandidate.Status.DISMISSED
        )

        candidate.reviewed_by = actor.username
        candidate.reviewed_at = datetime.now()
        candidate.decision_note = note
        candidate.save()
        if candidate.status == DuplicateCandidate.Status.CONFIRMED:
            _confirm_open_siblings(candidate, rows, actor=actor, note=note)
        if plan.merge:
            _move_open_pairs(candidate, plan.kept, plan.retired, rows, actor=actor)
    return candidate


def create_review_tasks(candidate_ids, actor) -> dict:
    """Create one tasks_management.Task per candidate, source=deduplication_candidate, task FK set.

    Only OPEN candidates without a RECEIVED or ACCEPTED task get a task; the others
    are skipped, so a pair never has two pending decisions.
    """
    try:
        task_service = TaskService(actor)
        tasks = []
        eligible = (
            DuplicateCandidate.get_queryset(None, actor)
            .filter(id__in=candidate_ids, status=DuplicateCandidate.Status.OPEN)
            .exclude(task__status__in=OPEN_TASK_STATUSES)
        )
        for candidate in eligible:
            task_data = {
                'source': DUPLICATE_CANDIDATE_TASK_SOURCE,
                'executor_action_event': TasksManagementConfig.default_executor_event,
                'business_event': '',
                'data': {
                    'id': str(candidate.id),
                    'subject_model': candidate.subject_model,
                    'subject_a': candidate.subject_a,
                    'subject_b': candidate.subject_b,
                    'kind': candidate.kind,
                    'score': candidate.score,
                    'evidence': candidate.evidence,
                },
            }
            result = task_service.create(task_data)
            if result.get('success'):
                candidate.task_id = result['data']['id']
                candidate.save()
            tasks.append(result)
        return {"success": True, "message": "Ok", "detail": "", "data": tasks}
    except Exception as exc:
        return output_exception(model_name='DuplicateCandidate', method="create_review_tasks", exception=exc)


def resolve_candidate_of_completing_task(sender, instance, **kwargs):
    """
    pre_save receiver of tasks_management.Task. When a deduplication_candidate task moves to
    COMPLETED, resolves its OPEN candidate with the decision of the approver whose action
    completes it: json_ext["additional_resolve_data"][<user_updated id>]. It runs inside
    TaskService.complete_task's transaction, so a refusal rolls the completion back and
    complete_task returns the refusal in its detail. A candidate that is no longer OPEN
    needs no decision and the task completes.
    """
    if instance.source != DUPLICATE_CANDIDATE_TASK_SOURCE or instance.status != Task.Status.COMPLETED:
        return
    if instance.get_dirty_fields().get('status', instance.status) == Task.Status.COMPLETED:
        return

    candidate_id = (instance.data or {}).get('id')
    if not candidate_id:
        return
    candidate = DuplicateCandidate.objects.filter(id=candidate_id).first()
    if candidate is None or candidate.status != DuplicateCandidate.Status.OPEN:
        return

    try:
        if not DuplicateCandidate.get_queryset(
                DuplicateCandidate.objects.filter(id=candidate.id), instance.user_updated).exists():
            raise ResolveRefusal("deduplication.resolve.candidate_out_of_scope")
        additional_resolve_data = (instance.json_ext or {}).get('additional_resolve_data') or {}
        resolve_data = additional_resolve_data.get(str(instance.user_updated_id))
        if not isinstance(resolve_data, dict) or not resolve_data.get('decision'):
            raise ResolveRefusal("deduplication.resolve.decision_missing")
        resolve(
            candidate,
            decision=resolve_data.get('decision'),
            keep=resolve_data.get('keep'),
            actor=instance.user_updated,
            note=resolve_data.get('note', ''),
        )
    except Exception as exc:
        logger.error(
            "Task %s not completed: duplicate candidate %s was not resolved (%s)",
            instance.id, candidate_id, exc,
        )
        raise
