#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
#
# Copyright (C) 2011-2014 Star2Billing S.L.
#
# The Initial Developer of the Original Code is
# Arezqui Belaid <info@star2billing.com>
#
import datetime
import enum
import hashlib
import logging
import zoneinfo
from collections import OrderedDict
from typing import Dict, List, Literal, Mapping, Optional, Tuple, Union, cast

from datetime_truncate import truncate
from dateutil.relativedelta import relativedelta
from dateutil.rrule import DAILY, HOURLY, MONTHLY, WEEKLY, YEARLY, rrule
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.cache import caches
from django.core.exceptions import FieldError, ValidationError
from django.core.validators import RegexValidator
from django.db import DatabaseError, models
from django.db.models import ExpressionWrapper, JSONField, Q
from django.db.models.aggregates import Avg, Count, Max, Min, StdDev, Sum, Variance
from django.db.models.fields import DateField, DateTimeField
from django.db.models.functions import Trunc
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from multiselectfield import MultiSelectField

from .aggregates import Median


def get_charts_cache():
    """The cache holding the dynamic criteria choices, ``ADMIN_CHARTS_CACHE`` alias."""
    return caches[getattr(settings, "ADMIN_CHARTS_CACHE", "default")]


def get_charts_timezone():
    timezn = getattr(settings, "ADMIN_CHARTS_TIMEZONE", None)
    if timezn:
        if isinstance(timezn, str):
            return zoneinfo.ZoneInfo(key=timezn)
        return timezn
    if settings.USE_TZ:
        return timezone.get_current_timezone()
    return None


def has_full_chart_access(user: Union[User, AnonymousUser]) -> bool:
    """Chart staff: every chart, everyone's rows, error details, cache reloads."""
    return user.has_perm("admin_tools_stats.view_dashboardstats")


logger = logging.getLogger(__name__)

# queryset methods that write or take raw SQL; the modifiers run on every chart view
FORBIDDEN_QUERYSET_MODIFIERS = frozenset(
    {
        "bulk_create",
        "bulk_update",
        "create",
        "delete",
        "extra",
        "get_or_create",
        "raw",
        "select_for_update",
        "update",
        "update_or_create",
    }
)


def check_queryset_modifier(method_name: str) -> None:
    if method_name.startswith("_") or method_name in FORBIDDEN_QUERYSET_MODIFIERS:
        raise ValueError(f"Queryset modifier {method_name!r} is not allowed.")


operation = (
    ("Count", "Count"),
    ("Sum", "Sum"),
    ("Avg", "Avgerage"),
    ("Median", "Median"),
    ("AvgCountPerInstance", "Avgerage count per active model instance"),
    ("Max", "Max"),
    ("Min", "Min"),
    ("StdDev", "StdDev"),
    ("Variance", "Variance"),
)

chart_types = (
    ("discreteBarChart", "Bar"),
    ("lineChart", "Line"),
    ("multiBarChart", "Multi Bar"),
    ("pieChart", "Pie"),
    ("stackedAreaChart", "Stacked Area"),
    ("multiBarHorizontalChart", "Multi Bar Horizontal"),
    ("linePlusBarChart", "Line Plus Bar"),
    ("scatterChart", "Scatter"),
    ("cumulativeLineChart", "Cumulative Line"),
    ("lineWithFocusChart", "Line With Focus"),
)
time_scales = (
    ("hours", "Hours"),
    ("days", "Days"),
    ("weeks", "Weeks"),
    ("months", "Months"),
    ("quarters", "Quarters"),
    ("years", "Years"),
)


class Interval(enum.Enum):
    hours = "hours"
    days = "days"
    weeks = "weeks"
    months = "months"
    quarters = "quarters"
    years = "years"

    def val(self):
        return self.value[:-1]


def rrule_list(
    interval: Interval, start: datetime.datetime, end: datetime.datetime
) -> List[datetime.datetime]:
    rrule_freqs = {
        "years": {"freq": YEARLY},
        "quarters": {"freq": MONTHLY, "interval": 3},
        "months": {"freq": MONTHLY},
        "weeks": {"freq": WEEKLY},
        "days": {"freq": DAILY},
        "hours": {"freq": HOURLY},
    }
    freq = cast(Literal[0, 1, 2, 3, 4, 5, 6], rrule_freqs[interval.value]["freq"])
    rrule_interval = rrule_freqs[interval.value].get("interval", None)
    if rrule_interval:
        return list(rrule(freq=freq, interval=rrule_interval, dtstart=start, until=end))
    else:
        return list(rrule(freq=freq, dtstart=start, until=end))


def truncate_ceiling(dt: datetime.datetime, interval: Interval) -> datetime.datetime:
    """Truncate to the last moment before next interval"""
    if interval == "quarter":
        add_delta = relativedelta(months=3)
    else:
        add_delta = relativedelta(**{f"{interval}s": 1})  # type: ignore
    return truncate(dt + add_delta, interval) - datetime.timedelta(microseconds=1)


def transform_cached_values(values, choices_based_on_time_range: bool):
    all_filtered_values = None
    if choices_based_on_time_range:
        all_filtered_values = {}
        for v in values:
            if v["value"] != 0:
                all_filtered_values[v["filtered_value"]] = 0
    else:
        all_filtered_values = {v["filtered_value"]: 0 for v in values}

    ret_dict = {}
    chart_tz = get_charts_timezone()
    for v in values:
        date = v["date"]
        if date.tzinfo is not None:
            date = date.astimezone(chart_tz)
        if date not in ret_dict:
            ret_dict[date] = all_filtered_values.copy()
        if v["filtered_value"] in all_filtered_values:
            ret_dict[date][v["filtered_value"]] = v["value"]
    return ret_dict


def get_dynamic_choices_array(configuration):
    array = []
    for k, v in configuration.items():
        if k.startswith("select_box_dynamic_"):
            array += [(k, v)]
    array.sort()
    return array


class DashboardStatsCriteria(models.Model):
    """
    To configure criteria for dashboard graphs

    **Attributes**:

        * ``criteria_name`` - Unique word .
        * ``criteria_fix_mapping`` - JSON data key-value pairs.
        * ``dynamic_criteria_field_name`` - Dynamic criteria field.
        * ``criteria_dynamic_mapping`` - JSON data key-value pairs.
        * ``created_date`` - record created date.
        * ``updated_date`` - record updated date.

    **Name of DB table**: dash_stats_criteria
    """

    criteria_name = models.CharField(
        max_length=90,
        db_index=True,
        verbose_name=_("criteria name"),
        help_text=_("it needs to be one word unique. Ex. status, yesno"),
    )
    criteria_fix_mapping = JSONField(
        null=True,
        blank=True,
        verbose_name=_("fixed criteria / value"),
        help_text=_(
            "DEPRECATED.<br>Use queryset modifiers instead<br>"
            "A JSON dictionary of key-value pairs that will be used for the criteria"
        ),
    )
    dynamic_criteria_field_name = models.CharField(
        max_length=90,
        blank=True,
        null=True,
        verbose_name=_("dynamic criteria field name"),
        help_text=_("ex. for call records - disposition"),
    )
    criteria_dynamic_mapping = JSONField(
        null=True,
        blank=True,
        verbose_name=_("dynamic criteria / value"),
        help_text=_(
            mark_safe(
                "a JSON dictionary with records in two following possible formats:"
                '<br/>"key_value": "name"'
                '<br/>"key": [value, "name"]'
                "<br/>use blank key for no filter"
                "<br/>Example:"
                "<br/><pre>{"
                '<br/>  "": [null, "All"],'
                '<br/>  "True": [true, "True"],'
                '<br/>  "False": [false, "False"]'
                "<br/>}</pre>"
                "<br/>Left blank to exploit all choices of CharField with choices",
            ),
        ),
    )
    created_date = models.DateTimeField(auto_now_add=True, verbose_name=_("date"))
    updated_date = models.DateTimeField(auto_now=True)

    def criteria_dynamic_mapping_preview(self):
        if self.criteria_dynamic_mapping:
            return str(self.criteria_dynamic_mapping)[0:100] + (
                "..." if len(str(self.criteria_dynamic_mapping)) > 100 else ""
            )
        return ""

    class Meta:
        app_label = "admin_tools_stats"
        db_table = "dash_stats_criteria"
        verbose_name = _("dashboard stats criteria")
        verbose_name_plural = _("dashboard stats criteria")

    def __str__(self):
        return "%s" % self.criteria_name


class DashboardStats(models.Model):
    """To configure graphs for dashboard

    **Attributes**:

        * ``graph_key`` - unique graph name.
        * ``graph_title`` - graph title.
        * ``model_app_name`` - App name of model.
        * ``model_name`` - model name.
        * ``date_field_name`` - Date field of model_name.
        * ``criteria`` - many-to-many relationship.
        * ``is_visible`` - enable/disable.
        * ``created_date`` - record created date.
        * ``updated_date`` - record updated date.

    **Name of DB table**: dashboard_stats
    """

    graph_key = models.CharField(
        unique=True,
        max_length=90,
        verbose_name=_("graph identifier"),
        validators=[
            RegexValidator(
                "^[a-z0-9_]+$", _("Only small alphanumeric characters and underscore allowed.")
            ),
        ],
        help_text=_("it needs to be one word unique. ex. auth, mygraph"),
    )
    graph_title = models.CharField(
        max_length=90,
        db_index=True,
        verbose_name=_("graph title"),
        help_text=_("heading title of graph box"),
    )
    model_app_name = models.CharField(
        max_length=90,
        verbose_name=_("app name"),
        help_text=_("ex. <i>auth</i>, <i>dialer_cdr</i>"),
    )
    model_name = models.CharField(
        max_length=90,
        verbose_name=_("model name"),
        help_text=_("ex. <i>User</i>"),
    )
    date_field_name = models.CharField(
        max_length=90,
        verbose_name=_("date field name"),
        help_text=_("ex. <i>date_joined</i>, <i>invitation__invitation_date</i>"),
    )
    user_field_name = models.CharField(
        max_length=90,
        verbose_name=_("user field name"),
        null=True,
        blank=True,
        help_text=_(
            "User field that will limit chart data only for currently logged user (if not superuser)<br/>"
            "ex. owner, <i>invitation__owner</i>",
        ),
    )
    show_to_users = models.BooleanField(
        verbose_name=_("show to ordinary users"),
        null=False,
        blank=False,
        default=False,
        help_text=_("Be carefull and test if it still doesn't expose sensitive data"),
    )
    operation_field_name = models.CharField(
        max_length=90,
        verbose_name=_("Operate field name"),
        null=True,
        blank=True,
        help_text=_(
            "The field you want to aggregate, ex. <i>amount</i>, <i>salaries__total_income</i>.<br/>"
            "Can contain multiple fields divided by comma.",
        ),
    )
    queryset_modifiers = JSONField(
        verbose_name=_("Queryset modifiers"),
        null=True,
        blank=True,
        help_text=mark_safe(
            "Additional queryset modifiers in JSON format:<br>"
            "<pre>"
            "[<br>"
            '    {"filter": {"status": "active"}},<br>'
            '    {"exclude": {"status": "deleted"}}<br>'
            '    {"my_annotion_function": {}}<br>'
            "]"
            "</pre>"
            "Ensure the format is a valid JSON array of objects."
            "<br>"
            "The format of the dict on each line is:"
            "<br>"
            '{"function_name": {"arg1": "value1", "arg2": "value2"}}'
            "<br>"
            "Where the arg/value pairs are the arguments to the function"
            "that will be called on the queryset in order given by the list."
        ),
    )
    distinct = models.BooleanField(
        default=False,
        null=False,
        blank=True,
        help_text=_(
            "Note: Distinct is supported only for <i>Count</i>, <i>Sum</i>, "
            "<i>Avg</i> and <i>'Avgerage count per active model instance'</i>.<br/>"
            "Django>=3.0 is needed for distinct <i>Sum</i> and <i>Avg</i>.",
        ),
    )
    cache_values = models.BooleanField(
        verbose_name=_("cache charts values"),
        default=False,
        null=False,
        blank=False,
        help_text=_(
            "If chart's values are cached, you will always get cached values, "
            "unless you pres reload/reload_all button"
        ),
    )
    type_operation_field_name = models.CharField(
        max_length=90,
        verbose_name=_("Choose Type operation"),
        null=True,
        blank=True,
        choices=operation,
        help_text=_("Choose the type operation what you want to aggregate."),
    )
    allowed_type_operation_field_name = MultiSelectField(
        max_length=1000,
        verbose_name=_("Choose Type operation"),
        null=True,
        blank=True,
        choices=operation,
        help_text=_("More than one selected field will display chooser on the chart."),
    )
    default_chart_type = models.CharField(
        max_length=90,
        verbose_name=_("Default chart type"),
        null=False,
        blank=False,
        choices=chart_types,
        default="discreteBarChart",
    )
    allowed_chart_types = MultiSelectField(
        max_length=1000,
        verbose_name=_("Allowed chart types"),
        null=True,
        blank=True,
        choices=chart_types,
        default=list(zip(*chart_types))[0],
        help_text=_("More than one selected field will display chooser on the chart."),
    )
    default_time_period = models.PositiveIntegerField(
        verbose_name=_("Default period"),
        help_text=_("Number of days"),
        null=False,
        blank=False,
        default=31,
    )
    default_time_scale = models.CharField(
        verbose_name=_("Default time scale"),
        null=False,
        blank=False,
        default="days",
        choices=time_scales,
        max_length=90,
    )
    allowed_time_scales = MultiSelectField(
        max_length=1000,
        verbose_name=_("Allowed time scales"),
        choices=time_scales,
        default=list(zip(*time_scales))[0],
        help_text=_("More than one selected field will display chooser on the chart."),
    )
    y_axis_format = models.CharField(
        max_length=90,
        verbose_name=_("Y axis format"),
        help_text=_(
            "Format of Y axis."
            "<a href='https://github.com/d3/d3-format' target='_blank'>"
            "See description of possible values"
            "</a>.",
        ),
        null=True,
        blank=True,
        default=None,
    )
    criteria: models.ManyToManyField = models.ManyToManyField(
        DashboardStatsCriteria, blank=True, through="CriteriaToStatsM2M"
    )
    default_multiseries_criteria = models.ForeignKey(
        "CriteriaToStatsM2M",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        # TODO: solve this issue and enable: https://code.djangoproject.com/ticket/25306
        # limit_choices_to={'stats__id': Value('id')},
        related_name="default_choices_stats",
    )
    is_visible = models.BooleanField(default=True, verbose_name=_("visible"))
    created_date = models.DateTimeField(auto_now_add=True, verbose_name=_("date"))
    updated_date = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "admin_tools_stats"
        db_table = "dashboard_stats"
        verbose_name = _("dashboard stats")
        verbose_name_plural = _("dashboard stats")

    def allowed_type_operation_field_name_choices(self):
        return (op for op in operation if op[0] in self.allowed_type_operation_field_name)

    def allowed_time_scales_choices(self):
        return (ts for ts in time_scales if ts[0] in self.allowed_time_scales)

    def allowed_chart_types_choices(self):
        return (cht for cht in chart_types if cht[0] in self.allowed_chart_types)

    def get_model(self):
        return apps.get_model(self.model_app_name, self.model_name)

    def get_queryset(self):
        # a queryset, not the manager: manager-only methods like create_user stay out of reach
        qs = self.get_model().objects.all()
        if self.queryset_modifiers:
            for modifier in self.queryset_modifiers:
                method_name = list(modifier.keys())[0]
                check_queryset_modifier(method_name)
                method_args = modifier[method_name]
                if isinstance(method_args, dict):
                    qs = getattr(qs, method_name)(**method_args)
                else:
                    qs = getattr(qs, method_name)(*method_args)
        return qs

    def get_operation_field(self, operation):
        query = self.get_queryset().all().query
        return query.resolve_ref(operation).field

    def get_date_field(self):
        query = self.get_queryset().all().query
        return query.resolve_ref(self.date_field_name).field

    def clean(self, *args, **kwargs):
        errors = {}
        model = None
        try:
            apps.get_app_config(self.model_app_name)
        except LookupError as e:
            errors["model_app_name"] = str(e)

        try:
            model = self.get_model()
        except LookupError as e:
            errors["model_name"] = str(e)

        try:
            for modifier in self.queryset_modifiers or []:
                check_queryset_modifier(list(modifier.keys())[0])
        except ValueError as e:
            errors["queryset_modifiers"] = str(e)
            # the checks below run the modifiers
            raise ValidationError(errors)

        try:
            for operation in self.get_operations_list():
                if model and operation:
                    self.get_operation_field(operation)
        except FieldError as e:
            errors["operation_field_name"] = str(e)

        try:
            if model and self.date_field_name:
                self.get_date_field()
        except FieldError as e:
            errors["date_field_name"] = str(e)

        if errors == {}:
            return super().clean(*args, **kwargs)
        raise ValidationError(errors)

    def is_limited_to_user(self, user: Union[User, AnonymousUser]) -> bool:
        """Whether the chart aggregates only the rows of ``user`` (``user_field_name``)."""
        return bool(self.user_field_name) and not has_full_chart_access(user)

    def get_allowed_operations(self) -> List[str]:
        """The operations a request may choose: the offered ones and the default."""
        return [
            *(self.allowed_type_operation_field_name or []),
            self.type_operation_field_name or "Count",
        ]

    def get_allowed_chart_types(self) -> List[str]:
        """The chart types a request may choose: the offered ones and the default."""
        return [*(self.allowed_chart_types or []), self.default_chart_type]

    def get_operations_list(self):
        if self.operation_field_name:
            return self.operation_field_name.replace(" ", "").split(",")
        return []

    def get_operation(
        self, operation_choice: Optional[str], operation_field_choice: Optional[str], dkwargs=None
    ):
        if not operation_choice:
            operation_choice = self.type_operation_field_name or "Count"
        if not operation_field_choice:
            operations = self.get_operations_list()
            operation_field_choice = operations[0] if operations else "id"
        if not operation_field_choice:
            operation_field_choice = "id"

        operations = {
            "AvgCountPerInstance": lambda field_name, distinct, dkwargs: ExpressionWrapper(
                1.0
                * Count(field_name, distinct=distinct, filter=dkwargs)
                / Count("id", distinct=True, filter=Q(**{field_name + "__isnull": False})),
                output_field=models.FloatField(),
            ),
            "Count": lambda field_name, distinct, dkwargs: Count(
                field_name, distinct=distinct, filter=dkwargs
            ),
            "Sum": lambda field_name, distinct, dkwargs: Sum(
                field_name, distinct=distinct, filter=dkwargs
            ),
            "Avg": lambda field_name, distinct, dkwargs: Avg(
                field_name, distinct=distinct, filter=dkwargs
            ),
            "Median": lambda field_name, distinct, dkwargs: Median(field_name, filter=dkwargs),
            "StdDev": lambda field_name, distinct, dkwargs: StdDev(field_name, filter=dkwargs),
            "Max": lambda field_name, distinct, dkwargs: Max(field_name, filter=dkwargs),
            "Min": lambda field_name, distinct, dkwargs: Min(field_name, filter=dkwargs),
            "Variance": lambda field_name, distinct, dkwargs: Variance(field_name, filter=dkwargs),
        }
        return operations[operation_choice](operation_field_choice, self.distinct, dkwargs)

    def get_series_query_parameters(
        self,
        all_criteria: List["CriteriaToStatsM2M"],
        dynamic_criteria: Mapping[str, Union[str, List[str]]],
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        operation_choice: Optional[str],
        operation_field_choice: Optional[str],
        user: Union[User, AnonymousUser],
    ):
        """Get the query parameters for the series"""
        aggregate_series: List[Optional[Q]] = []
        queryset_filters = {}
        for m2m in all_criteria:
            criteria = m2m.criteria
            # fixed mapping value passed info queryset_filters
            if criteria.criteria_fix_mapping:
                logger.warning("criteria_fix_mapping is deprecated. Use queryset_modifiers instead")
                for key in criteria.criteria_fix_mapping:
                    # value => criteria.criteria_fix_mapping[key]
                    queryset_filters[key] = criteria.criteria_fix_mapping[key]

            # dynamic mapping value passed info queryset_filters
            dynamic_key = "select_box_dynamic_%i" % m2m.id
            if dynamic_key in dynamic_criteria:
                if dynamic_criteria[dynamic_key] != "":
                    dynamic_values = dynamic_criteria[dynamic_key]
                    dynamic_field_name = m2m.get_dynamic_criteria_field_name()
                    criteria_key = "id" if dynamic_field_name == "" else dynamic_field_name
                    if isinstance(dynamic_values, str):
                        dynamic_values = [
                            dynamic_values,
                        ]
                        single_value = True
                    else:
                        single_value = False

                    for dynamic_value in dynamic_values:
                        try:
                            criteria_value = m2m.get_dynamic_choices(
                                operation_choice,
                                operation_field_choice,
                                user,
                            )[dynamic_value]
                        except KeyError:
                            criteria_value = 0
                        if isinstance(criteria_value, (list, tuple)):
                            criteria_value = criteria_value[0]
                        else:
                            criteria_value = dynamic_value
                        criteria_key_string = criteria_key + (
                            "__in" if isinstance(criteria_value, list) else ""
                        )
                        if single_value:
                            queryset_filters[criteria_key_string] = criteria_value
                        else:
                            aggregate_series.append(Q(**{criteria_key_string: criteria_value}))
        return queryset_filters, aggregate_series

    def get_time_series(
        self,
        queryset_filters,
        aggregate_series,
        user: Union[User, AnonymousUser],
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        operation_choice: Optional[str],
        operation_field_choice: Optional[str],
        interval: Interval,
        group_by_field: Optional[str] = None,
    ):
        """Get the stats time series"""
        if self.is_limited_to_user(user):
            queryset_filters[self.user_field_name] = user

        aggregate_dict = {}
        i = 0
        if not aggregate_series:
            aggregate_series = [None]

        operations = self.get_operations_list()
        if group_by_field:
            # one GROUP BY (date, choice) query instead of one filtered
            # aggregate per choice - the aggregate count stays constant no
            # matter how many choices the divide criteria has
            aggregate_dict["agg"] = self.get_operation(operation_choice, operation_field_choice)
        elif operations and len(operations) > 1 and operation_choice == "":
            for operation in operations:
                i += 1
                aggregate_dict["agg_%i" % i] = self.get_operation(operation_choice, operation)
        else:
            for dkwargs in aggregate_series:
                i += 1
                aggregate_dict["agg_%i" % i] = self.get_operation(
                    operation_choice, operation_field_choice, dkwargs
                )

        # TODO: maybe backport values_list support back to django-qsstats-magic and use it again for the query
        time_range = {"%s__range" % self.date_field_name: (time_since, time_until)}
        qs = self.get_queryset()
        qs = qs.filter(**time_range)
        qs = qs.filter(**queryset_filters)
        if isinstance(self.get_date_field(), DateTimeField):
            tzinfo_kwargs = {"tzinfo": get_charts_timezone()}
        else:
            tzinfo_kwargs = {}
        qs = qs.annotate(d=Trunc(self.date_field_name, interval.val(), **tzinfo_kwargs))  # type: ignore
        if group_by_field:
            qs = qs.values_list("d", group_by_field)
        else:
            qs = qs.values_list("d")
        qs = qs.order_by("d")
        qs = qs.annotate(**aggregate_dict)
        return qs

    def get_multi_series_criteria(
        self, request_get: Dict[str, Union[str, List[str]]]
    ) -> Optional["CriteriaToStatsM2M"]:
        try:
            m2m_id = int(str(request_get.get("select_box_multiple_series", "")))
            criteria = self.criteriatostatsm2m_set.get(use_as="multiple_series", pk=m2m_id)
        except (CriteriaToStatsM2M.DoesNotExist, ValueError):
            criteria = None
        return criteria

    def _group_by_divide_field(self, m2m, operations, operation_choice) -> Optional[str]:
        """The divide field when one GROUP BY query can compute all series.

        A choice of a plain dynamic field equals one raw column value, so the
        whole chart is one GROUP BY (date, field) query. Custom mappings and
        __isnull criteria describe arbitrary Q filters and keep the
        one-filtered-aggregate-per-choice path; so does the several-operations
        mode, whose series are not choices at all.
        """
        if not m2m or not m2m.criteria.dynamic_criteria_field_name:
            return None
        if m2m.criteria.criteria_dynamic_mapping:
            return None
        field_name = m2m.get_dynamic_criteria_field_name()
        if not field_name or field_name.endswith("__isnull"):
            return None
        if len(operations) > 1 and operation_choice == "":
            return None
        return field_name

    def _get_multi_time_series_grouped(
        self,
        group_by_field: str,
        choices,
        names,
        choices_filters,
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        interval: Interval,
        operation_choice: Optional[str],
        operation_field_choice: Optional[str],
        user: Union[User, AnonymousUser],
    ):
        """Pivot one GROUP BY (date, choice) query into the series dict."""
        label_by_value: Dict = {}
        for key, choice in choices.items():
            if key == "":
                continue
            # every choice a plain dynamic field produces is a
            # (database value, label) pair; the custom-mapping shapes that
            # are not never qualify for this path
            db_value, label = choice
            if isinstance(db_value, list):
                # the count_limit "other" bucket carries every remaining value
                for value in db_value:
                    label_by_value[value] = label
            else:
                label_by_value[db_value] = label

        series: Dict = {}
        rows = self.get_time_series(
            choices_filters,
            [],
            user,
            time_since,
            time_until,
            operation_choice,
            operation_field_choice,
            interval,
            group_by_field=group_by_field,
        )
        for time, raw_value, value in rows:
            bucket = series.setdefault(time, {})
            if raw_value not in label_by_value:
                continue  # same as the aggregate path: unlisted values count nowhere
            label = label_by_value[raw_value]
            # += merges the many raw values of the "other" bucket into one serie
            bucket[label] = (bucket.get(label) or 0) + (value or 0)

        # the aggregate path yields, on a date that has rows, the aggregate of
        # an empty set for every serie without a match: 0 for Count, NULL for
        # everything else. Reproduce that, and give the buckets a stable order
        # so the legend follows the choices.
        effective_operation = operation_choice or self.type_operation_field_name or "Count"
        empty_value = 0 if effective_operation == "Count" else None
        for time in series:
            bucket = series[time]
            series[time] = {name: bucket.get(name, empty_value) for name in names}

        self._fill_missing_dates(series, names, time_since, time_until, interval)
        return series

    def get_multi_time_series(
        self,
        configuration: Dict[str, Union[str, List[str]]],
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        interval: Interval,
        operation_choice: Optional[str],
        operation_field_choice: Optional[str],
        user: Union[User, AnonymousUser],
    ):
        if time_since > time_until:
            raise ValueError("time_since is greater than time_until")
        dynamic_criteria: Dict[str, Union[str, List[str]]] = configuration.copy()
        series: Dict[str, Dict[str, int]] = {}
        # Outside of get_time_series just for performance reasons
        all_criteria: List[CriteriaToStatsM2M] = list(self.criteriatostatsm2m_set.all())
        m2m = self.get_multi_series_criteria(dynamic_criteria)

        values = []
        names = []
        operations = self.get_operations_list()
        queryset_filters = {}
        aggregate_series = []
        # First we get only filters for non-multiseries choices to filter choices values
        choices_filters, _ = self.get_series_query_parameters(
            all_criteria,
            dynamic_criteria,
            time_since,
            time_until,
            operation_choice,
            operation_field_choice,
            user,
        )
        choices = None
        if m2m and m2m.criteria.dynamic_criteria_field_name:
            choices = m2m.get_dynamic_choices(
                operation_choice,
                operation_field_choice,
                user,
                choices_filters,
            )
            for key, name in choices.items():
                if key != "":
                    if isinstance(name, (list, tuple)):
                        name = name[1]
                    names.append(name)
                    values.append(key)
        elif len(operations) > 1 and operation_choice == "":
            names = operations
        else:
            names = [""]

        group_by_field = self._group_by_divide_field(m2m, operations, operation_choice)
        if group_by_field and choices:
            return self._get_multi_time_series_grouped(
                group_by_field,
                choices,
                names,
                choices_filters,
                time_since,
                time_until,
                interval,
                operation_choice,
                operation_field_choice,
                user,
            )

        # Now we get filters only for multiseries divide
        queryset_filters, aggregate_series = self.get_series_query_parameters(
            all_criteria,
            {f"select_box_dynamic_{str(m2m.id)}": values} if m2m else {},
            time_since,
            time_until,
            operation_choice,
            operation_field_choice,
            user,
        )
        queryset_filters.update(choices_filters)

        serie_map = {}
        serie_map = self.get_time_series(
            queryset_filters,
            aggregate_series,
            user,
            time_since,
            time_until,
            operation_choice,
            operation_field_choice,
            interval,
        )
        for tv in serie_map:
            time = tv[0]
            series[time] = {}
            i = 0
            for name in names:
                i += 1
                series[time][name] = tv[i]

        self._fill_missing_dates(series, names, time_since, time_until, interval)
        return series

    def _fill_missing_dates(self, series, names, time_since, time_until, interval: Interval):
        """Fill with zeros where the records are missing"""
        start = truncate(time_since, interval.val())
        end = time_until
        tz = get_charts_timezone()
        if hasattr(tz, "zone"):  # pytz conversion
            start = start.replace(tzinfo=None)
            end = end.replace(tzinfo=None)
        dates: List[datetime.datetime] = rrule_list(interval, start, end)
        for date_point in dates:
            time: Union[datetime.date, datetime.datetime] = date_point
            if self.get_date_field().__class__ == DateField:
                time = date_point.date()
            elif settings.USE_TZ:
                if hasattr(tz, "zone"):  # pytz conversion
                    time = tz.localize(date_point)
                else:
                    time = date_point.astimezone(tz)
            if time not in series:
                series[time] = {}
            for key in names:
                if key not in series[time]:
                    series[time][key] = 0

    def get_gaps(
        self,
        reload_data: bool,
        reload_all_data: bool,
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        interval: Interval,
        cached_query,
    ):
        if reload_data:
            dates_query = cached_query.filter(is_final=True)
        else:
            dates_query = cached_query
        if dates_query.exists() and not reload_all_data:
            gaps = []
            dates: List[datetime.datetime] = rrule_list(interval, time_since, time_until)
            cached_dates = dates_query.values("date").distinct().values_list("date", flat=True)
            last_time = None
            for time in dates:
                time_m = truncate_ceiling(time, interval.val())
                if time not in cached_dates:
                    if last_time and len(gaps) > 0 and gaps[-1][1] == last_time:
                        gaps[-1][1] = time_m
                    else:
                        gaps.append([time, time_m])
                last_time = time_m
        else:
            gaps = [
                [time_since, time_until],
            ]
        return gaps

    def get_multi_time_series_cached(
        self,
        configuration: Dict[str, Union[str, List[str]]],
        time_since: datetime.datetime,
        time_until: datetime.datetime,
        interval: Interval,
        operation_choice: Optional[str],
        operation_field_choice: Optional[str],
        user: Union[User, AnonymousUser],
    ):
        if self.is_limited_to_user(user):
            # CachedValue rows carry no user, so one viewer's rows must neither
            # be served from the shared cache nor be written into it
            return self.get_multi_time_series(
                configuration,
                time_since,
                time_until,
                interval,
                operation_choice,
                operation_field_choice,
                user,
            )
        configuration = configuration.copy()
        m2m = self.get_multi_series_criteria(configuration)
        reload_data = configuration.pop("reload", None) in ("true", "True")
        reload_all_data = configuration.pop("reload_all", None) in ("true", "True")
        criteria = getattr(m2m, "criteria", None)
        common_options = {
            "stats": self,
            "operation": operation_choice,
            "operation_field_name": operation_field_choice,
            "time_scale": interval.value,
            "multiple_series_choice": criteria,
            "dynamic_choices": get_dynamic_choices_array(configuration),
        }
        cached_query = CachedValue.objects.filter(
            **common_options, date__gte=time_since, date__lte=time_until
        )
        if reload_data or reload_all_data:
            gaps = self.get_gaps(
                reload_data, reload_all_data, time_since, time_until, interval, cached_query
            )
            for gap_since, gap_until in gaps:
                bulk = []
                values = self.get_multi_time_series(
                    configuration,
                    gap_since,
                    gap_until,
                    interval,
                    operation_choice,
                    operation_field_choice,
                    user,
                )
                i = 0
                for date, values_dict in values.items():
                    for filtered_value, value in values_dict.items():
                        current_period = truncate(
                            datetime.datetime.now().astimezone(get_charts_timezone()),
                            interval.val(),
                        )
                        if isinstance(date, datetime.date) and not isinstance(
                            date, datetime.datetime
                        ):
                            current_period = current_period.date()
                        is_final = current_period > date
                        bulk += [
                            CachedValue(
                                **common_options,
                                is_final=is_final,
                                date=date,
                                filtered_value=filtered_value,
                                value=value,
                                order=i,
                            ),
                        ]
                        i += 1
                cached_query.filter(date__gte=gap_since, date__lte=gap_until).delete()
                CachedValue.objects.bulk_create(bulk)

        return transform_cached_values(
            cached_query.values("date", "filtered_value", "value"),
            m2m.choices_based_on_time_range if m2m else False,
        )

    def get_control_form_raw(self, user=None):
        from .forms import ChartSettingsForm

        return ChartSettingsForm(self, user, auto_id=False)

    def get_control_form(self, user=None):
        """Get content of the ajax control form"""
        return self.get_control_form_raw(user).as_p()

    def __str__(self):
        return "%s" % self.graph_key

    @classmethod
    def get_active_graph(cls):
        """Returns active graphs"""
        return DashboardStats.objects.filter(is_visible=1).prefetch_related("criteria")


class CriteriaToStatsM2M(models.Model):
    class Meta:
        ordering = ("order",)

    criteria = models.ForeignKey(
        DashboardStatsCriteria,
        on_delete=models.CASCADE,
    )
    stats = models.ForeignKey(
        DashboardStats,
        on_delete=models.CASCADE,
    )
    order = models.PositiveIntegerField(
        unique=True,
        null=True,
        blank=True,
    )
    prefix = models.CharField(
        max_length=255,
        verbose_name=_("criteria field prefix"),
        default="",
        help_text=_("prefix, that will be added befor all lookup paths of criteria"),
        blank=True,
    )
    use_as = models.CharField(
        max_length=90,
        blank=False,
        null=False,
        verbose_name=_("Use dynamic criteria as"),
        choices=(
            ("chart_filter", "Chart filter"),
            ("multiple_series", "Multiple series"),
        ),
        default="chart_filter",
    )
    recalculate = models.BooleanField(
        "Recalculate by management command (apply only for multiple series)",
        default=False,
    )
    default_option = models.CharField(
        max_length=255,
        verbose_name=_("Default filter criteria option"),
        help_text=_("Works only with Chart filter criteri"),
        default="",
        blank=True,
    )
    choices_based_on_time_range = models.BooleanField(
        verbose_name=_("Calculate by queryset values"),
        help_text=_(
            mark_safe(
                (
                    "If checked:<br>\n"
                    "- divide values will not be cached\n"
                    "- other criteria will filter divide values\n"
                    "\n"
                    "If unchecked:\n"
                    "- values will be cached\n"
                    "- divide values are calculated from related models,"
                    "which can be much quicker for large datasets\n"
                )
            )
        ),
        default=False,
    )
    count_limit = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
    )

    def get_dynamic_criteria_field_name(self):
        if self.prefix:
            return self.prefix + self.criteria.dynamic_criteria_field_name
        return self.criteria.dynamic_criteria_field_name

    def get_dynamic_field(self):
        field_name = self.get_dynamic_criteria_field_name()
        query = self.stats.get_queryset().all().query
        return query.resolve_ref(field_name).field

    def get_related_model_and_field(self, field_name):
        """Traverse the field_name to get the related model and end target field."""
        base_model = self.stats.get_queryset().model
        fields = field_name.split("__")
        for rel in fields[:-1]:  # omit the last segment since it's the field in the target model
            relation = base_model._meta.get_field(rel)
            base_model = relation.related_model
        return base_model, fields[-1]  # returns target model and target field name

    # Cached for a week; invalidated per instance by invalidate_dynamic_choices()
    # (see the post_save handlers below). Replaces the previous
    # @memoize(60 * 60 * 24 * 7) decorator so the package no longer depends on
    # django-memoize - the Django cache framework is enough here.
    _DYN_CHOICES_TTL = 60 * 60 * 24 * 7

    def _dyn_choices_version(self):
        # A per-instance version integer folded into the cache key. Bumping it
        # invalidates every cached argument combination at once, matching the
        # old delete_memoized(self._get_dynamic_choices) semantics.
        return get_charts_cache().get_or_set(
            f"admin_tools_stats:dyn_choices_ver:{self.pk}", 1, None
        )

    def invalidate_dynamic_choices(self):
        key = f"admin_tools_stats:dyn_choices_ver:{self.pk}"
        cache = get_charts_cache()
        try:
            cache.incr(key)
        except ValueError:  # key never set / expired - nothing to invalidate
            cache.set(key, 1, None)

    def _get_dynamic_choices(
        self,
        count_limit: Optional[int] = None,
        operation_choice=None,
        operation_field_choice=None,
        user=None,
        queryset_filter=None,
    ) -> "Optional[OrderedDict[str, Tuple[Union[None, str, bool, List[str]], Optional[str]]]]":
        args_digest = hashlib.md5(
            repr(
                (
                    count_limit,
                    operation_choice,
                    operation_field_choice,
                    getattr(user, "pk", None),
                    queryset_filter,
                )
            ).encode()
        ).hexdigest()
        cache_key = (
            f"admin_tools_stats:dyn_choices:{self.pk}:"
            f"{self._dyn_choices_version()}:{args_digest}"
        )
        missing = object()
        cache = get_charts_cache()
        cached = cache.get(cache_key, missing)
        if cached is not missing:  # cache a None result too, like memoize did
            return cached
        stale_key = cache_key + ":stale"
        try:
            result = self._compute_dynamic_choices(
                count_limit,
                operation_choice,
                operation_field_choice,
                user,
                queryset_filter,
            )
        except DatabaseError:
            # the choices query over a big table can exceed the statement
            # timeout once the cached copy expires; serving the last known
            # choices keeps the whole chart form rendering, instead of one
            # filter's choices failing the chart
            stale = cache.get(stale_key, missing)
            if stale is missing:
                raise
            logger.warning(
                "Dynamic choices query for criteria %s failed; serving stale choices",
                self.pk,
                exc_info=True,
            )
            return stale
        cache.set(cache_key, result, self._DYN_CHOICES_TTL)
        # a never-expiring last resort for exactly the failure above
        cache.set(stale_key, result, None)
        return result

    def _compute_dynamic_choices(
        self,
        count_limit: Optional[int] = None,
        operation_choice=None,
        operation_field_choice=None,
        user=None,
        queryset_filter=None,
    ) -> "Optional[OrderedDict[str, Tuple[Union[None, str, bool, List[str]], Optional[str]]]]":
        field_name = self.get_dynamic_criteria_field_name()
        if self.criteria.criteria_dynamic_mapping:
            return OrderedDict(self.criteria.criteria_dynamic_mapping)
        if field_name:
            if field_name.endswith("__isnull"):
                return OrderedDict(
                    (
                        ("", ("", "All")),
                        ("True", (True, "Blank")),
                        ("False", (False, "Non blank")),
                    )
                )
            field = self.get_dynamic_field()
            if field.__class__ == models.BooleanField:
                return OrderedDict(
                    (
                        ("", ("", "All")),
                        ("True", (True, "True")),
                        ("False", (False, "False")),
                    )
                )
            else:
                choices: OrderedDict[
                    str, Tuple[Union[None, str, bool, List[str]], Optional[str]]
                ] = OrderedDict()
                fchoices: Dict[str, str] = dict(field.choices or [])
                # the name the values are ordered by: the criteria path is
                # relative to the chart's own model, the related model knows
                # only the last segment of it
                order_field_name = field_name
                viewer_field_name = (
                    self.stats.user_field_name
                    if user is not None and self.stats.is_limited_to_user(user)
                    else None
                )
                if self.choices_based_on_time_range:
                    choices_queryset = self.stats.get_queryset()
                    if queryset_filter:
                        choices_queryset = choices_queryset.filter(**queryset_filter)
                    if user and not user.has_perm("admin_tools_stats.view_dashboardstats"):
                        if not self.stats.user_field_name:
                            raise ValueError(
                                "User field must be defined to enable charts for non-superusers"
                            )
                        choices_queryset = choices_queryset.filter(
                            **{self.stats.user_field_name: user}
                        )
                    choices_queryset = choices_queryset.values_list(
                        field_name,
                        flat=True,
                    ).distinct()
                elif viewer_field_name:
                    # the related table holds the values of other users too
                    choices_queryset = (
                        self.stats.get_queryset()
                        .filter(**{viewer_field_name: user})
                        .values_list(field_name, flat=True)
                        .distinct()
                    )
                else:
                    # Obtain the related model and the target field dynamically from the field_name
                    related_model, related_field_name = self.get_related_model_and_field(field_name)
                    order_field_name = related_field_name

                    choices_queryset = related_model.objects.values_list(
                        related_field_name,  # targeting the final field in the related model
                        flat=True,
                    ).distinct()

                if count_limit:
                    choices_queryset = self.stats.get_queryset()
                    if viewer_field_name:
                        choices_queryset = choices_queryset.filter(**{viewer_field_name: user})
                    choices_queryset = choices_queryset.values_list(
                        field_name,
                        flat=True,
                    ).distinct()
                    choices_queryset = choices_queryset.annotate(
                        f_count=self.stats.get_operation(operation_choice, operation_field_choice),
                    ).order_by(
                        "-f_count",
                    )
                    choices_list = list(choices_queryset)
                    other_choices_queryset: List[str] = choices_list[count_limit:]
                    choices_queryset = choices_list[:count_limit]
                else:
                    choices_queryset = choices_queryset.order_by(order_field_name)
                choices.update(
                    ((i, (i, fchoices[i] if i in fchoices else i)) for i in choices_queryset),
                )
                choices.update([("None", (None, None))])
                if count_limit:
                    choices.update(
                        [("other", (other_choices_queryset, "other"))],
                    )
                    choices.move_to_end("other", last=False)
                return choices
        return None

    def __str__(self):
        return f"{self.stats.graph_title} - {self.criteria.criteria_name}"

    def get_dynamic_choices(
        self,
        operation_choice=None,
        operation_field_choice=None,
        user=None,
        queryset_filter=None,
    ):
        if not self.count_limit:  # We don't have to cache different operation choices
            operation_choice = None
        choices = self._get_dynamic_choices(
            self.count_limit,
            operation_choice,
            operation_field_choice,
            user,
            queryset_filter,
        )
        return choices


class CachedValue(models.Model):
    stats = models.ForeignKey(
        "DashboardStats",
        on_delete=models.CASCADE,
    )
    date = models.DateTimeField()
    time_scale = models.CharField(
        verbose_name=_("Time scale"),
        null=False,
        blank=False,
        default="days",
        choices=time_scales,
        max_length=90,
    )
    operation = models.CharField(
        max_length=90,
        null=True,
        blank=True,
        choices=operation,
    )
    multiple_series_choice = models.ForeignKey(
        "DashboardStatsCriteria",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    operation_field_name = models.CharField(
        max_length=90,
        null=True,
        blank=True,
    )
    filtered_value = models.CharField(
        max_length=512,
        null=True,
        blank=True,
    )
    value = models.FloatField(
        default=None,
        null=True,
        blank=True,
    )
    dynamic_choices = JSONField(
        default=dict,
    )
    is_final = models.BooleanField(
        default=True,
    )
    order = models.IntegerField(
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ("order",)


@receiver(post_save, sender=DashboardStatsCriteria)
def clear_caches_criteria(sender, instance, **kwargs):
    for m2m in instance.criteriatostatsm2m_set.all():
        m2m.invalidate_dynamic_choices()


@receiver(post_save, sender=DashboardStats)
def clear_caches_stats(sender, instance, **kwargs):
    for m2m in instance.criteriatostatsm2m_set.all():
        m2m.invalidate_dynamic_choices()


@receiver(post_save, sender=CriteriaToStatsM2M)
def clear_caches_stats_m2m(sender, instance, **kwargs):
    instance.invalidate_dynamic_choices()
