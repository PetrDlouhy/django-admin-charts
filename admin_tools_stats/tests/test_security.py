from datetime import date, datetime, timezone
from urllib.parse import urlencode

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.templatetags.static import static
from django.test import TestCase
from django.test.utils import override_settings
from django.urls import reverse
from model_bakery import baker

import admin_tools_stats
from admin_tools_stats.models import DashboardStats

from .utils import BaseSuperuserAuthenticatedClient, BaseUserAuthenticatedClient


CHART_QUERY = {
    "time_since": "2010-10-08",
    "time_until": "2010-10-12",
    "select_box_interval": "days",
    "select_box_chart_type": "discreteBarChart",
}


def chart_url(view_name, graph_key="user_graph", **params):
    query = {**CHART_QUERY, **params}
    return reverse(view_name, kwargs={"graph_key": graph_key}) + "?" + urlencode(query)


def make_users_chart(**kwargs):
    return baker.make(
        "DashboardStats",
        graph_title="Users chart",
        date_field_name="date_joined",
        model_name="User",
        model_app_name="auth",
        graph_key="user_graph",
        show_to_users=True,
        **kwargs,
    )


class AnonymousChartDataTests(TestCase):
    """The data views of a ``show_to_users`` chart are for logged-in users, like analytics."""

    probe_email = "anonymous-probe@example.test"

    def setUp(self):
        baker.make(
            "User",
            email=self.probe_email,
            date_joined=datetime(2010, 10, 10, tzinfo=timezone.utc),
        )

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_chart_data_is_refused(self):
        for user_field_name in (None, "id"):
            with self.subTest(user_field_name=user_field_name):
                DashboardStats.objects.all().delete()
                make_users_chart(user_field_name=user_field_name)
                response = self.client.get(chart_url("chart-data"))
                self.assertContains(response, "You have no permission to view this chart.")
                self.assertNotContains(response, '"y": 1')

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_csv_is_refused(self):
        for user_field_name in (None, "id"):
            with self.subTest(user_field_name=user_field_name):
                DashboardStats.objects.all().delete()
                make_users_chart(user_field_name=user_field_name)
                response = self.client.get(chart_url("chart-csv"))
                self.assertEqual(response.status_code, 403)


class ChartTypeGuardTests(BaseUserAuthenticatedClient):
    """The chart type reaches ``eval()`` in django-nvd3's ``load_chart``.

    Any viewer of the chart could otherwise run Python on the server.
    """

    payload = "setattr(__import__('admin_tools_stats'), 'chart_type_probe', 1) or lineChart"

    def setUp(self):
        make_users_chart(
            user_field_name=None,
            default_chart_type="lineChart",
            allowed_chart_types=["discreteBarChart", "pieChart"],
        )
        super().setUp()

    def tearDown(self):
        if hasattr(admin_tools_stats, "chart_type_probe"):
            del admin_tools_stats.chart_type_probe

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_an_expression_is_not_evaluated(self):
        response = self.client.get(chart_url("chart-data", select_box_chart_type=self.payload))
        self.assertFalse(hasattr(admin_tools_stats, "chart_type_probe"))
        self.assertContains(response, "is not offered by this chart")

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_an_unoffered_chart_type_is_400_in_csv(self):
        response = self.client.get(
            chart_url("chart-csv", select_box_chart_type="lineWithFocusChart")
        )
        self.assertEqual(response.status_code, 400)

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_the_offered_and_the_default_types_are_drawn(self):
        for chart_type in ("discreteBarChart", "pieChart", "lineChart"):
            with self.subTest(chart_type):
                response = self.client.get(
                    chart_url("chart-data", select_box_chart_type=chart_type)
                )
                self.assertContains(response, "loadChartScript")


class ChartDataContentTypeTests(BaseSuperuserAuthenticatedClient):
    """The chart data is javascript; served as HTML, a series name with markup runs when opened.

    python-nvd3 strips tags from the series JSON but decodes entities on the way,
    so a database value ``&lt;img onerror=…&gt;`` becomes a live tag.
    """

    def setUp(self):
        super().setUp()
        stats = baker.make(
            "DashboardStats",
            date_field_name="birthday",
            model_name="TestKid",
            model_app_name="demoproject",
            graph_key="kid_graph",
        )
        criteria = baker.make("DashboardStatsCriteria", dynamic_criteria_field_name="name")
        self.divide = baker.make(
            "CriteriaToStatsM2M", stats=stats, criteria=criteria, use_as="multiple_series"
        )
        baker.make(
            "TestKid",
            name="&lt;img src=x onerror=f()&gt;",
            birthday=date(2010, 10, 10),
        )

    def get(self, **params):
        return self.client.get(
            chart_url(
                "chart-data",
                graph_key="kid_graph",
                select_box_multiple_series=self.divide.pk,
                **params,
            )
        )

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_served_as_javascript(self):
        response = self.get()
        self.assertContains(response, "loadChartScript")
        self.assertEqual(response["Content-Type"], "application/javascript; charset=utf-8")

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_debug_page_shows_the_script_as_text(self):
        response = self.get(debug="True")
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        self.assertContains(response, "loadChartScript")
        self.assertNotContains(response, "<img")


class Nvd3TooltipKeysTests(BaseSuperuserAuthenticatedClient):
    """Every page that loads nvd3 also loads the script that escapes tooltip keys."""

    script = (
        f'<script src="{static("admin_tools_stats/nvd3_tooltip_keys.js")}" '
        'type="text/javascript"></script>'
    )

    def test_pages_load_the_script(self):
        for url in (reverse("admin:index"), reverse("chart-analytics")):
            with self.subTest(url):
                self.assertContains(self.client.get(url), self.script, html=True)


class UserChartRangeLimitTests(BaseUserAuthenticatedClient):
    """A viewer cannot make the server build and fill millions of buckets."""

    def setUp(self):
        make_users_chart(user_field_name=None)
        super().setUp()

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_a_huge_range_is_refused(self):
        params = {
            "time_since": "1000-01-01",
            "time_until": "9000-12-31",
            "select_box_interval": "hours",
        }
        self.assertContains(self.client.get(chart_url("chart-data", **params)), "too many points")
        self.assertEqual(self.client.get(chart_url("chart-csv", **params)).status_code, 400)

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_a_long_range_in_years_is_drawn(self):
        params = {
            "time_since": "1900-01-01",
            "time_until": "2100-12-31",
            "select_box_interval": "years",
        }
        self.assertEqual(self.client.get(chart_url("chart-csv", **params)).status_code, 200)


class StaffChartRangeTests(BaseSuperuserAuthenticatedClient):
    def setUp(self):
        super().setUp()
        make_users_chart(user_field_name=None)

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_chart_staff_are_not_limited(self):
        params = {
            "time_since": "2009-01-01",
            "time_until": "2010-12-31",
            "select_box_interval": "hours",
        }
        self.assertEqual(self.client.get(chart_url("chart-csv", **params)).status_code, 200)


class QuerysetModifierTests(TestCase):
    """Queryset modifiers run on every chart view; they must not write or run raw SQL."""

    def setUp(self):
        self.user = baker.make("User", first_name="Original")

    def make_stats(self, modifier):
        return DashboardStats(
            graph_key="modifier_graph",
            graph_title="Modifier graph",
            model_app_name="auth",
            model_name="User",
            date_field_name="date_joined",
            queryset_modifiers=[modifier],
        )

    def test_writing_and_raw_sql_methods_are_refused(self):
        for modifier in (
            {"update": {"first_name": "Changed"}},
            {"delete": []},
            {"extra": {"where": ["1=1"]}},
            {"raw": ["SELECT 1"]},
            {"_clone": []},
        ):
            with self.subTest(modifier):
                stats = self.make_stats(modifier)
                with self.assertRaises(ValueError):
                    stats.get_queryset()
                with self.assertRaises(ValidationError) as error:
                    stats.clean()
                self.assertIn("queryset_modifiers", error.exception.message_dict)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Original")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_filters_still_apply(self):
        stats = self.make_stats({"filter": {"first_name": "Original"}})
        stats.clean()
        self.assertEqual(list(stats.get_queryset()), [self.user])


class LimitedViewerDivideChoicesTests(BaseUserAuthenticatedClient):
    """A chart limited to the viewer's rows names its series after the viewer's values only.

    The divide choices came from the whole related table (or, with a count
    limit, from everyone's rows), so the series names showed other users' values.
    """

    def setUp(self):
        super().setUp()
        self.stats = baker.make(
            "DashboardStats",
            date_field_name="birthday",
            model_name="TestKid",
            model_app_name="demoproject",
            graph_key="kid_graph",
            user_field_name="author",
            show_to_users=True,
        )
        criteria = baker.make("DashboardStatsCriteria", dynamic_criteria_field_name="name")
        self.divide = baker.make(
            "CriteriaToStatsM2M", stats=self.stats, criteria=criteria, use_as="multiple_series"
        )
        baker.make("TestKid", name="mine", author=self.user, birthday=date(2010, 10, 10))
        baker.make(
            "TestKid",
            name="secret-of-other",
            author=baker.make("User"),
            birthday=date(2010, 10, 10),
        )

    def csv_header(self):
        response = self.client.get(
            chart_url("chart-csv", graph_key="kid_graph", select_box_multiple_series=self.divide.pk)
        )
        self.assertEqual(response.status_code, 200)
        return response.content.decode().split("\r\n")[2]

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_choices_from_the_related_table(self):
        header = self.csv_header()
        self.assertIn("mine", header)
        self.assertNotIn("secret-of-other", header)

    @override_settings(USE_TZ=True, TIME_ZONE="UTC")
    def test_choices_with_a_count_limit(self):
        self.divide.count_limit = 5
        self.divide.save()
        header = self.csv_header()
        self.assertIn("mine", header)
        self.assertNotIn("secret-of-other", header)
