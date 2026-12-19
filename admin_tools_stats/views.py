import calendar
import csv
import logging
from collections import OrderedDict
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

from datetime_truncate import truncate
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404
from django.template.loader import render_to_string
from django.utils.html import escape, format_html
from django.views.generic import TemplateView, View

from .models import (
    DashboardStats,
    Interval,
    get_charts_timezone,
    has_full_chart_access,
    truncate_ceiling,
)


logger = logging.getLogger(__name__)

GENERIC_CHART_ERROR = "This chart could not be calculated. The error has been logged."

CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# chart staff are not limited; a month of hours is ~720 points, 27 years of days ~10000
MAX_USER_CHART_POINTS = 10000

APPROXIMATE_INTERVAL_SECONDS = {
    Interval.hours: 3600,
    Interval.days: 86400,
    Interval.weeks: 7 * 86400,
    Interval.months: 30 * 86400,
    Interval.quarters: 91 * 86400,
    Interval.years: 365 * 86400,
}


class InvalidChartParameter(ValueError):
    """A chart-data request carries a parameter the chart cannot accept.

    The CSV view answers it with a ``400``, the chart data view shows it in
    the chart. Most cases are malformed input; one is a guard: the data views
    aggregate ``select_box_operation_field`` straight from the query string, so
    without the check any viewer of a ``show_to_users`` chart - including a
    non-staff user - could point the aggregate at an arbitrary field
    (``select_box_operation=Max&select_box_operation_field=<related>__email``)
    and read values out of rows the chart is only meant to count.
    """


def pop_chart_date(configuration: Dict[str, Union[str, List[str]]], name: str) -> datetime:
    value = configuration.pop(name, None)
    try:
        return datetime.strptime(str(value), "%Y-%m-%d")
    except ValueError as e:
        raise InvalidChartParameter(f"{name} {value!r} is not a YYYY-MM-DD date.") from e


class AdminChartsView(TemplateView):
    template_name = "admin_tools_stats/admin_charts.js"


interval_dateformat_map_bar_chart = {
    "years": ("%Y", "%Y"),
    "quarters": ("%b %Y", "%b"),
    "months": ("%b %Y", "%b"),
    "weeks": ("%a %d %b %Y", "%W"),
    "days": ("%a %d %b %Y", "%a"),
    "hours": ("%a %d %b %Y %H:%S", "%H"),
}

interval_dateformat_map = {
    "years": ("%Y", "%Y"),
    "quarters": ("%b %Y", "%b %Y"),
    "months": ("%b %Y", "%b %Y"),
    "weeks": ("%W (%d %b %Y)", "%W"),
    "days": ("%a %d %b %Y", "%d %b %Y"),
    "hours": ("%a %d %b %Y %H:%S", "%H"),
}


def get_dateformat(interval: Interval, chart_type):
    if chart_type == "discreteBarChart":
        return interval_dateformat_map_bar_chart[interval.value]
    return interval_dateformat_map[interval.value]


def remove_multiple_keys(in_dict, entries_to_remove):
    for k in entries_to_remove:
        in_dict.pop(k, None)


def escape_csv_formula(cell):
    """Keep a spreadsheet from running a CSV cell as a formula (CSV injection).

    The CSV echoes query-string parameters and series labels from the data;
    Excel, LibreOffice and Google Sheets evaluate a cell starting with one of
    ``CSV_FORMULA_PREFIXES``. The leading apostrophe (OWASP's advice) shows it
    as text. Only strings are touched: numbers, negative ones included, stay numbers.
    """
    if isinstance(cell, str) and cell.startswith(CSV_FORMULA_PREFIXES):
        return "'" + cell
    return cell


def json_serializable_value(value):
    """Make a single aggregated y value safe for the chart's JSON serialization.

    ``Sum``/``Avg`` over a ``DecimalField`` return ``Decimal``, which
    ``python-nvd3`` cannot serialize: it does a plain ``json.dumps()`` on the
    series, and the stdlib encoder has no rule for ``Decimal``. The failure
    happens while the template renders, i.e. outside the ``try`` block that
    turns data errors into a readable chart error, so it surfaces as a 500.
    """
    if not value:
        return 0
    if isinstance(value, Decimal):
        return float(value)
    return value


class ChartDataMixin:
    def check_chart_permission(
        self, dashboard_stats: DashboardStats, user: Union[User, AnonymousUser]
    ) -> bool:
        if has_full_chart_access(user):
            return True
        return user.is_authenticated and dashboard_stats.show_to_users

    def check_operation_field(self, request: HttpRequest, dashboard_stats: DashboardStats) -> None:
        """Reject an aggregation field the chart is not configured to expose.

        Only the chart's own operation field(s) - or the empty "divide all"
        choice - may drive the aggregate; anything else would leak data from
        the aggregated rows (see ``InvalidChartParameter``).
        """
        operation_field = request.GET.get("select_box_operation_field")
        if operation_field and operation_field not in dashboard_stats.get_operations_list():
            raise InvalidChartParameter(
                f"Operation field {operation_field!r} is not configured for this chart."
            )

    def check_operation(self, request: HttpRequest, dashboard_stats: DashboardStats) -> None:
        """Reject an operation the chart does not offer, like the operation field."""
        operation = request.GET.get("select_box_operation")
        if operation and operation not in dashboard_stats.get_allowed_operations():
            raise InvalidChartParameter(f"Operation {operation!r} is not offered by this chart.")

    def check_chart_type(self, request: HttpRequest, dashboard_stats: DashboardStats) -> None:
        """Reject a chart type the chart does not offer.

        django-nvd3's ``load_chart`` passes the chart type to ``eval()``, so an
        unchecked value would run as Python on the server.
        """
        chart_type = request.GET.get("select_box_chart_type")
        if chart_type and chart_type not in dashboard_stats.get_allowed_chart_types():
            raise InvalidChartParameter(f"Chart type {chart_type!r} is not offered by this chart.")

    def check_chart_points(
        self,
        request: HttpRequest,
        time_since: datetime,
        time_until: datetime,
        interval: Interval,
    ) -> None:
        """Keep a viewer from making the server build millions of time buckets."""
        if has_full_chart_access(request.user):
            return
        points = (time_until - time_since).total_seconds() / APPROXIMATE_INTERVAL_SECONDS[interval]
        if points > MAX_USER_CHART_POINTS:
            raise InvalidChartParameter(
                f"The chart would have too many points; shorten the time range "
                f"or choose a longer interval than {interval.value}."
            )

    def get_chart_series_data(
        self,
        request: HttpRequest,
        dashboard_stats: DashboardStats,
        interval: Optional[Interval] = None,
    ) -> Dict[str, Any]:
        self.check_operation_field(request, dashboard_stats)
        self.check_operation(request, dashboard_stats)
        self.check_chart_type(request, dashboard_stats)
        configuration: Dict[str, Union[str, List[str]]] = {
            item: request.GET[item] for item in request.GET
        }
        remove_multiple_keys(configuration, ["csrfmiddlewaretoken", "_", "graph_key"])
        if not has_full_chart_access(request.user):
            # the cache is shared and a recalculation runs the full chart query
            remove_multiple_keys(configuration, ["reload", "reload_all"])

        interval_choice = (
            configuration.pop("select_box_interval", interval) or dashboard_stats.default_time_scale
        )
        try:
            selected_interval = Interval(interval_choice)
        except ValueError as e:
            raise InvalidChartParameter(f"Interval {interval_choice!r} is not valid.") from e
        operation = configuration.pop(
            "select_box_operation", dashboard_stats.type_operation_field_name
        )
        if not isinstance(operation, str):
            operation = None
        operation_field = configuration.pop(
            "select_box_operation_field", dashboard_stats.operation_field_name
        )
        if not isinstance(operation_field, str):
            operation_field = None

        chart_type = configuration.pop("select_box_chart_type", dashboard_stats.default_chart_type)

        chart_tz = get_charts_timezone()
        time_since = pop_chart_date(configuration, "time_since")
        time_since = truncate(time_since, selected_interval.val())
        time_since = time_since.astimezone(chart_tz)

        time_until = pop_chart_date(configuration, "time_until")
        time_until = truncate_ceiling(time_until, selected_interval.val())
        time_until = time_until.astimezone(chart_tz)

        if time_since > time_until:
            raise InvalidChartParameter("Time since is greater than time until")
        self.check_chart_points(request, time_since, time_until, selected_interval)

        if dashboard_stats.cache_values:
            get_time_series = dashboard_stats.get_multi_time_series_cached
        else:
            get_time_series = dashboard_stats.get_multi_time_series

        series = get_time_series(
            configuration,
            time_since,
            time_until,
            selected_interval,
            operation,
            operation_field,
            request.user,
        )

        return {
            "series": series,
            "time_since": time_since,
            "time_until": time_until,
            "selected_interval": selected_interval,
            "chart_type": chart_type,
            "configuration": configuration,
        }


class ChartDataView(ChartDataMixin, TemplateView):
    template_name = "admin_tools_stats/chart_data.html"
    # served as HTML, series names from the database could inject markup
    content_type = "application/javascript; charset=utf-8"

    def render_to_response(self, context, **response_kwargs):
        if self.request.GET.get("debug"):
            # an HTML page lets django-debug-toolbar attach; the script is shown as text
            script = render_to_string(self.template_name, context, self.request)
            return HttpResponse(
                format_html("<html><body><pre>{}</pre></body></html>", escape(script))
            )
        return super().render_to_response(context, **response_kwargs)

    def get_context_data(
        self, *args, interval: Optional[Interval] = None, graph_key=None, **kwargs
    ):
        dashboard_stats = get_object_or_404(DashboardStats, graph_key=graph_key)
        context = super().get_context_data(*args, **kwargs)

        if not self.check_chart_permission(dashboard_stats, self.request.user):
            context["error"] = (
                "You have no permission to view this chart. "
                "Check if you are logged in and have permission "
                "'admin_tools_stats | dashboard stats | Can view dashboard stats'"
            )
            context["graph_title"] = dashboard_stats.graph_title
            context["graph_key"] = graph_key
            return context

        try:
            chart_data = self.get_chart_series_data(self.request, dashboard_stats, interval)
        except Exception as e:
            show_details = has_full_chart_access(self.request.user)
            if show_details and "debug" in self.request.GET:
                raise
            logger.exception(e)
            # the exception text can carry the schema or SQL; an invalid
            # parameter only echoes the viewer's own request
            if show_details or isinstance(e, InvalidChartParameter):
                context["error"] = str(e)
            else:
                context["error"] = GENERIC_CHART_ERROR
            context["graph_title"] = dashboard_stats.graph_title
            context["graph_key"] = graph_key
            return context

        series = chart_data["series"]
        selected_interval = chart_data["selected_interval"]
        context["chart_type"] = chart_data["chart_type"]

        ydata_serie: Dict[str, List[Union[int, float]]] = {}
        names = {}
        xdata = []
        serie_i_map: Dict[str, int] = OrderedDict()
        for date in sorted(
            series.keys(),
            key=lambda d: datetime(d.year, d.month, d.day, getattr(d, "hour", 0)),
        ):
            # the wall-clock bucket serialized as if it were UTC; the chart
            # template shifts each x by the browser's own offset, so the point
            # renders on the intended calendar day in any browser timezone
            # (previously time.mktime tied this to the *server* timezone)
            xdata.append(int(calendar.timegm(date.timetuple()) * 1000))
            for key, value in series[date].items():
                if key not in serie_i_map:
                    serie_i_map[key] = len(serie_i_map)
                y_key = "y%i" % serie_i_map[key]
                if y_key not in ydata_serie:
                    ydata_serie[y_key] = []
                    names["name%i" % serie_i_map[key]] = str(key)
                ydata_serie[y_key].append(json_serializable_value(value))

        context["extra"] = {
            "x_is_date": True,
            "tag_script_js": False,
        }

        if dashboard_stats.y_axis_format:
            context["extra"]["y_axis_format"] = dashboard_stats.y_axis_format

        if context["chart_type"] == "stackedAreaChart":
            context["extra"]["use_interactive_guideline"] = True

        tooltip_date_format, context["extra"]["x_axis_format"] = get_dateformat(
            selected_interval, context["chart_type"]
        )

        extra_serie = {
            "tooltip": {"y_start": "", "y_end": ""},
            "date_format": tooltip_date_format,
        }

        context["values"] = {
            "x": xdata,
            "name1": selected_interval,
            **ydata_serie,
            **names,
            "extra1": extra_serie,
        }

        context["chart_container"] = "chart_container_" + graph_key
        context["graph_key"] = graph_key
        return context


class ChartDataCSVView(ChartDataMixin, View):
    def get(self, request, graph_key=None):
        dashboard_stats = get_object_or_404(DashboardStats, graph_key=graph_key)

        if not self.check_chart_permission(dashboard_stats, request.user):
            return HttpResponse("Permission denied", status=403)

        try:
            chart_data = self.get_chart_series_data(request, dashboard_stats)
        except InvalidChartParameter as e:
            return HttpResponse(str(e), status=400, content_type="text/plain")
        series = chart_data["series"]
        time_since = chart_data["time_since"]
        time_until = chart_data["time_until"]
        selected_interval = chart_data["selected_interval"]
        chart_type = chart_data["chart_type"]
        configuration = chart_data["configuration"]

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="{graph_key}_{time_since.strftime("%Y%m%d")}_'
            f'{time_until.strftime("%Y%m%d")}.csv"'
        )

        csv_writer = csv.writer(response)

        def writerow(row):
            csv_writer.writerow([escape_csv_formula(cell) for cell in row])

        settings_labels = [
            "Graph Key",
            "Graph Title",
            "Model",
            "Date Field",
            "Time Since",
            "Time Until",
            "Interval",
            "Chart Type",
            "Operation",
            "Operation Field",
        ]
        settings_values = [
            dashboard_stats.graph_key,
            dashboard_stats.graph_title,
            f"{dashboard_stats.model_app_name}.{dashboard_stats.model_name}",
            dashboard_stats.date_field_name,
            time_since.strftime("%Y-%m-%d %H:%M:%S"),
            time_until.strftime("%Y-%m-%d %H:%M:%S"),
            selected_interval.value,
            chart_type,
            request.GET.get(
                "select_box_operation", dashboard_stats.type_operation_field_name or ""
            ),
            request.GET.get(
                "select_box_operation_field", dashboard_stats.operation_field_name or ""
            ),
        ]

        for key, value in configuration.items():
            settings_labels.append(key)
            settings_values.append(str(value) if value else "")

        writerow(settings_labels)
        writerow(settings_values)

        serie_keys = set()
        for date_data in series.values():
            serie_keys.update(date_data.keys())
        serie_keys = [key for key in serie_keys if key is not None]
        serie_keys = sorted(serie_keys, key=str)

        header = ["Date"] + [str(key) for key in serie_keys]
        writerow(header)

        for date in sorted(
            series.keys(),
            key=lambda d: datetime(d.year, d.month, d.day, getattr(d, "hour", 0)),
        ):
            date_str = date.strftime("%Y-%m-%d %H:%M:%S")
            row = [date_str]
            for key in serie_keys:
                value = series[date].get(key, 0)
                row.append(value if value else 0)
            writerow(row)

        return response


class ChartsMixin:
    def get_charts_query(self):
        query = DashboardStats.objects.order_by("graph_title").all()
        if not self.request.user.has_perm("admin_tools_stats.view_dashboardstats"):
            query = query.filter(show_to_users=True)
        return query


class AnalyticsView(LoginRequiredMixin, ChartsMixin, TemplateView):
    def get_template_names(self):
        if self.request.user.has_perm("admin_tools_stats.view_dashboardstats"):
            return "admin_tools_stats/analytics.html"
        return "admin_tools_stats/analytics_user.html"

    def get_context_data(self, *args, **kwargs):
        context_data = super().get_context_data(*args, **kwargs)
        context_data["nonuser_charts"] = self.get_charts_query().filter(show_to_users=False)
        context_data["charts"] = self.get_charts_query()
        return context_data


class AnalyticsChartView(LoginRequiredMixin, ChartsMixin, TemplateView):
    template_name = "admin_tools_stats/analytics_chart.html"

    def get_context_data(self, *args, graph_key=None, **kwargs):
        context_data = super().get_context_data(*args, **kwargs)
        context_data["chart"] = get_object_or_404(self.get_charts_query(), graph_key=graph_key)
        return context_data
