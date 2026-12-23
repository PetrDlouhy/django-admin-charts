Changelog
=========

1.10.0 (2026-12-23)
-------------------

- **new ``ADMIN_CHARTS_CACHE`` setting** picks the cache alias holding the dynamic criteria
  choices (``default`` if unset). On a ``default`` cache that evicts under memory pressure the
  weekly choices, their stale fallback included, were gone within hours, so every chart form
  recomputed its ``DISTINCT`` queries over the whole table.


1.9.1 (2026-12-19)
------------------

Security
~~~~~~~~

* **the chart type no longer runs as Python on the server**: the chart data view
  passed ``select_box_chart_type`` from the query string to django-nvd3, whose
  ``load_chart`` calls ``eval()`` on it, so anyone allowed to see a chart's data -
  any logged-in user for a ``show_to_users`` chart - could execute code on the
  server. The views now accept only the chart's allowed chart types and its
  default type; anything else is the normal in-chart error, or a ``400`` in CSV
* **anonymous users no longer get the data of ``show_to_users`` charts**: the
  chart data and CSV views let anyone through for such a chart, unlike the
  analytics pages, which require login. They now refuse anonymous users (the
  in-chart "no permission" message, ``403`` for CSV). Reported privately by
  Nuryudi BREAKDOWN (bakayaroww)
* **the chart data is served as ``application/javascript``**: as ``text/html``, a
  series name from the database written as ``&lt;img onerror=...&gt;`` (which
  python-nvd3 decodes into a live tag) ran as script for whoever opened the chart
  data URL. ``?debug`` still answers an HTML page, now with the script as text
* **nvd3 tooltips show series names as text**: nvd3 writes tooltip keys with
  ``innerHTML``, so markup in a series name ran in the viewer's browser.
  ``include_nvd3.html`` now loads ``admin_tools_stats/nvd3_tooltip_keys.js``, which
  escapes them; a project overriding that template has to add the script itself
* **queryset modifiers can no longer write or run raw SQL**: the modifiers are
  called on every chart view and when the chart is saved, so ``update``,
  ``delete``, ``create``, ``raw``, ``extra`` and the like (or a manager method
  such as ``create_superuser``) let anyone allowed to edit charts change any data.
  Such methods and names starting with ``_`` are rejected, and the modifiers are
  called on a queryset instead of the manager - a custom method defined only on
  the manager (not on its queryset) no longer works as a modifier
* **a chart limited to the viewer's rows lists only the viewer's divide values**:
  for a chart with ``user_field_name``, the divide choices came from the whole
  related table (or, with a count limit, from everyone's rows), so the series
  names showed other users' values
* **a viewer without ``view_dashboardstats`` cannot request more than 10,000 time
  buckets**: a range like hours over centuries made the server build and fill
  millions of buckets


1.9.0 (2026-10-16)
------------------

Security
~~~~~~~~

* **a chart no longer aggregates an arbitrary field named in the URL**: the chart
  data and CSV views took ``select_box_operation_field`` from the query string
  and aggregated over it unchecked, so any viewer of a ``show_to_users`` chart -
  a non-staff user included - could request e.g.
  ``select_box_operation=Max&select_box_operation_field=<related>__email`` and
  read values out of the rows the chart only means to count. The views now accept
  only the chart's configured operation field(s), or the empty "divide all"
  choice, and reject anything else - the JSON/HTML view with its normal in-chart
  error, the CSV view with a ``400``
* **a cached chart no longer serves one viewer's rows to another**: a chart with
  both ``cache_values`` and ``user_field_name`` stored its values without the
  user they were filtered for, so a viewer without ``view_dashboardstats`` got
  whatever the last reload stored - another viewer's numbers, or the staff's
  unfiltered totals. Such viewers now always get their values calculated live,
  and never write them into the shared cache. A cache that a viewer may already
  have filled stays wrong until staff press "reload all" on the chart
* **only chart staff (``view_dashboardstats``) can force a cache reload**: any
  viewer could recalculate (and overwrite) a cached chart with ``reload`` or
  ``reload_all``; other viewers' reload parameters are ignored
* **chart error details are shown to chart staff only**: other viewers get a
  generic message instead of the exception text, which can carry the schema or
  SQL, and ``?debug`` no longer re-raises the exception for them. A rejected chart
  parameter keeps its message, which only echoes the viewer's own request
* **the CSV download escapes cells that would start a spreadsheet formula**: every
  extra query parameter (name and value), the requested chart type and operation
  and the series labels taken from the data were written unescaped, so a crafted
  link (``?note==HYPERLINK(...)``) put a live formula into the spreadsheet of
  whoever opened the CSV. A string cell starting with ``=``, ``+``, ``-``, ``@``,
  tab or carriage return now gets a leading ``'``; numbers are unchanged

Fixes
~~~~~

* **an unknown chart is a 404, not a 500**, in the chart data, CSV and analytics
  chart views
* **a malformed chart request is a 400, not a 500**: a missing or malformed
  date, a start after the end, an unknown interval or operation is a ``400`` in
  the CSV view and an in-chart error in the chart data view
* **a chart accepts only the operations it offers**: ``select_box_operation``
  must be one of the chart's allowed operations or its default operation, like
  ``select_box_operation_field`` since the fix above. A URL that asked a chart
  for another aggregate is now refused
* **an unknown divide criteria draws the undivided chart**, like a non-numeric
  one already did; it raised the wrong exception class and failed the request

Compatibility
~~~~~~~~~~~~~

* tested on Django 6.1, and Django 5.2 on Python 3.14


1.8.0 (2026-08-18)
------------------

Backwards incompatible
~~~~~~~~~~~~~~~~~~~~~~

* **the chart form becomes a flat, icon-led toolbar** (chart type with a dynamic icon,
  time scale, date range, operation, field, divide), with the chart filters on their own
  row as removable pill chips behind a "+ Add filter" button - an empty filter starts
  folded away. Projects styling or scripting against the old form markup need to adapt
* **the load-on-change checkbox is gone** - every control change applies immediately;
  the reload buttons stay for forced recalculation
* **chart x values are timezone-independent now**: the epoch sent to the browser is the
  UTC interpretation of the bucket's wall-clock time and the chart script shifts it by
  the browser offset, so every point renders on its intended calendar day everywhere.
  Previously ``time.mktime`` tied the epochs to the *server* timezone and browsers west
  of it plotted the data a day early (#80)
* **chart failures no longer raise blocking** ``alert()`` **dialogs** - every failure
  renders as a note inside the chart's own content area, with a Retry button where
  retrying can help; application errors from the chart data view arrive as a
  ``chartShowServerError()`` call and the view's error context now carries ``graph_key``
* ``AppLabelRenamer`` is removed - ``AppConfig.verbose_name`` has provided the readable
  admin app name since Django 1.7; projects importing the helper must drop the import
* the ``.admin_charts`` wrapper on the admin index lost its large built-in padding; the
  toolbar now sits directly under the module header
* the time-range validation raises ``ValueError`` instead of a bare ``Exception``

Features
~~~~~~~~

* **dashboard charts load lazily**: each chart's data request fires when the module
  scrolls near the viewport instead of all at page load; charts re-render when their
  container width settles after layout, and environments whose ``IntersectionObserver``
  never delivers fall back to loading everything
* **a filter select with 16 or more options opens a searchable panel** - type to
  filter, click or Enter to pick; the native popup stays for short lists (#57)
* **one GROUP BY query computes a plain-field divide**: previously every choice added
  its own filtered aggregate to the SQL, so a 1000-choice divide built a 1000-aggregate
  query; benchmarked ~6x faster on PostgreSQL with 200k rows over a year
* the README gained a "Configuring charts" section - aggregation fields, criteria
  field-path forms, chart filter vs. multiple series, ``count_limit`` and cached
  values (#61, #85)

Fixes
~~~~~

* charts are readable on the admin dark theme (#84): axis and legend text, gridlines,
  the tooltip and the select popup lists follow the admin CSS variables, with the
  original light colors as fallbacks
* **a failed chart request can no longer restyle the whole admin**: an overload page,
  proxy error or login redirect answers with a complete document whose stylesheets used
  to be injected into the page; such responses are refused and reported inside the chart
* **rapid control changes no longer race**: starting a chart load aborts the previous
  in-flight request, so the rendered chart always matches the visible settings
* **the last known filter choices serve when the choices query fails**: the dynamic
  choices query over a big table can exceed the statement timeout once its cached copy
  expires; a never-expiring stale copy keeps the chart form rendering (explicit
  invalidation still discards it)
* the loading indicator no longer loads a gif over plain http from i.stack.imgur.com;
  it is a CSS spinner in theme colors that respects ``prefers-reduced-motion``
* the chart-form fixture comparison no longer fails on any day other than the one the
  fixture was regenerated on
* ``recalculate_charts`` survives a broken chart and reports it at the end instead of
  dying mid-run
* the misspelled ``admin_chanrts_dynamic`` class is deprecated in favor of
  ``admin_charts_dynamic``; the old name stays on the element for now

Development
~~~~~~~~~~~

* codecov enforces the 100% coverage line explicitly (project and patch targets pinned,
  flags carry forward), instead of the silently ratcheting auto targets
* the git-flow ``update_version.sh`` script is gone; zest.releaser is the release
  mechanism

1.7.0 (2026-07-31)
------------------

Backwards incompatible
~~~~~~~~~~~~~~~~~~~~~~

* **support only currently supported versions: Python 3.10 - 3.14, Django 5.2 and 6.0.** Python 3.8/3.9 and Django 4.2/5.0/5.1 have reached end of life upstream

  Note that on Django 6.0 the optional ``django-admin-tools`` dashboard integration needs a
  ``django-admin-tools`` release that no longer imports ``django.utils.itercompat``, which Django
  6.0 removed - 0.9.3 still does. Charts on the plain ``django-admin`` index are unaffected.
* **jQuery is no longer loaded by the admin index and analytics templates.** The chart javascript uses plain DOM APIs now; a project whose own overrides relied on ``$`` being defined by these templates has to load it itself
* ``django-bower`` moves to the ``bower`` extra and is no longer installed by default - the CDN default needs nothing, so install ``django-admin-charts[bower]`` if you use the bower path
* the dead ``admin_tools_stats.charts`` (empty) and ``admin_tools_stats.utils`` (a ``Choice`` helper using Python 2 metaclass syntax, unused since the Python 3 port) modules are gone
* the ``backports.zoneinfo`` fallback and the removed ``dependency_links``/``test_suite`` setup arguments are gone

Features
~~~~~~~~

* add ``Median`` operation, computed by the ``PERCENTILE_CONT`` ordered-set aggregate (PostgreSQL/Oracle; raises ``NotSupportedError`` on MySQL and SQLite)
* ``recalculate_charts`` no longer imports a project-specific model and no longer looks up a hardcoded e-mail address; it takes ``--user`` and otherwise runs as any superuser
* declare ``python_requires``, ``Django>=5.2`` and correct trove classifiers

Fixes
~~~~~

* fix 500 on charts aggregating a ``DecimalField``: ``Decimal`` y values are converted to ``float`` before the series reaches ``python-nvd3``'s ``json.dumps()``
* fix ``FieldError`` when a count-limited multiple-series criteria points to a related model: the limited choices query is built on the chart's own model, so it needs the full criteria path, not the related model's field name
* fix ``TypeError`` when rendering the chart controls of a chart whose ``allowed_type_operation_field_name`` was never set (the field is nullable and has no default)
* fix ``KeyError`` breaking the whole admin index when a dashboard holds a ``DashboardChart`` for a graph key that no longer exists or was hidden; it is reported as an admin message, which is what the module already intended
* ``get_series_query_parameters()`` no longer has a path that leaves ``single_value`` unbound
* fix mypy failure with current django-stubs: ``check_chart_permission()`` accepts the ``AnonymousUser`` it is already called with

Testing and tooling
~~~~~~~~~~~~~~~~~~~

* add a javascript test setup (``npm test``, node's own test runner + jsdom) with behaviour tests for the chart javascript, run in CI
* report coverage with ``source`` instead of ``include``, so modules that no test imports show up as 0% instead of being absent from the report; add the missing ``management``/``commands`` ``__init__.py`` that hid the management command from it
* cover the previously untested paths: the management command, the app label renamer, the chart control form's criteria fields, the admin analytics link and per-chart criteria queryset, ``static_or_path``, the userspace analytics template, the reload-all button and pytz-style ``ADMIN_CHARTS_TIMEZONE``; statement and branch coverage are now at 100%
* fix Codecov uploads: replace the sunset ``codecov`` PyPI uploader (tokenless, rate-limited by the 36-job matrix) with ``codecov/codecov-action@v5``

1.6.0 (2026-02-24)
------------------
* fix cached chart reload for DateField-backed series in timezone-aware mode by normalizing finality comparisons to matching date/datetime types
* add regression tests for DateField cache reload behavior and date-key handling
* fix test compatibility for Python 3.9 by importing ``patch`` from ``unittest.mock`` directly
* expand CI matrix with Django 5.2/6.0 and Python 3.13 (with unsupported combinations excluded)

1.5.0 (2025-04-03)
------------------
* project configuration fixes and updates
* fix none choice in charts
* improve output of recalculate_charts management commands - print process durations
* fix #78: No graph on home page admin only chart header


1.4.0 (2024-08-02)
------------------

* added DashboardStats.queryset_modifiers to allow to modify queryset before it is used in chart, e.g. to add prefetch_related, filters or execute annotation functions. Fixed criteria are now deprecated in favour of queryset_modifiers.
* values in divided chart now are filtered by other criteria choices
* removed support for other JSONFields than Django's native JSONField, removed ADMIN_CHARTS_USE_JSONFIELD setting
* admin charts are loaded by JS including chart controls for quicker admin index load
* --time-until option was added to the `recalculate_charts` management command to recalculate charts only until given date
* CriteriaToStatsM2M.choices_based_on_time_range field changed it's meaning. Now choices are always calculated for whole time range. Value of this choice determines the way how the choices are calculated.

1.3.1 (2024-04-12)
------------------

* fix for Django 5.0 DashboardStats admin add view

1.3.0 (2023-02-10)
------------------

* set BigAutoField as app default
* remove support for Django<=3.1
* fix hardcoded url in admin_charts.js template

1.2.4 (2022-12-01)
------------------

* add recalculate_charts management command
* fix linting
* forbid to insert non-working characters into chart_key

1.2.3 (2022-11-03)
------------------

* add missing migration

1.2.2 (2022-11-03)
------------------

* remove unnecessary (wrongly added) permission and explain which permission to enable in error message

1.2.1 (2022-11-02)
------------------

* add permissions
* add missing migration
* check missing migrations during testing
* remove duplicate black check

1.2.0 (2022-08-21)
------------------
* migrate to django-memoize from unmaintained django-cache-utils
* testing passes in Django 4.1

1.1.0 (2022-08-01)
------------------
* pefrormance fixes
* show info when no dashboard stats are available


1.0.0 (2022-03-17)
------------------
* store chart values in CachedValue table in DB to make charts with more complicated queries faster
* add refresh/refresh all/reload on change controls to the charts
* use unpkg versions of nvd3/d3 libraries as default to simplify initial configuration

  * set ``ADMIN_CHARTS_NVD3_JS_PATH``, ``ADMIN_CHARTS_NVD3_CSS_PATH``, ``ADMIN_CHARTS_D3_JS_PATH`` variables if you want to continue using your internal JS files

0.25.2 (2021-12-30)
-------------------
* fix problem where in queries with count limit the choices could have been shuffled

0.25.1 (2021-12-30)
-------------------
* fix broken admin index page

0.25.0 (2021-12-28)
-------------------
* add support for charts in userspace
  Charts with option `show_for_users` turned on are displayed to users.
  The charts has to have set some `user_field`, this filters data attributed only for the user.
* add support for multiple operation fields (separated by comma)
* improve analytics page - fix loading time, add loading overlay
* fix usage without jsonfield package installed
* Admin charts are now displayed only for users with `view_dashboardstats` permissions set on

0.24.1 (2021-02-23)
-------------------
* add ADMIN_CHARTS_USE_JSONFIELD setting

0.24.0 (2021-02-23)
-------------------
* fixes for MySQL
* add quarter time scale option
* use native Django JSONField if awailable
* tuning of time formats and small fixes

0.23.0 (2020-09-28)
-------------------
* choices can be set to be range dependant and limited by count

0.22.0 (2020-09-15)
-------------------
* fix hourly chart (sorting)
* improve time labels on non-bar charts

0.21.1 (2020-09-11)
-------------------
* add default values for filter and multiple series

0.20.2 (2020-07-05)
------------------
* fix charts not showing on admin index page

0.20.0 (2020-06-20)
------------------
* add analytics page with all charts

0.19.0 (2020-03-05)
------------------
* improvements to the admin interface

0.18.1 (2020-03-04)
------------------
* fix problem with saw-like charts on longer time periods

0.18.0 (2020-03-03)
------------------
* fix problem with saw-like charts arount DST times
* remove dependency on qsstats-magic

0.17.0 (2020-02-20)
------------------
* fixes for DateField and timezones

0.16.0 (2020-02-06)
------------------
* move use_as to the m2m model to make criteria more universal
* add prefix for criteria

0.15.0 (2020-02-04)
------------------
* cleanups and refactoring
* faster queries
* add Django 3.0 support
* invalidate cache on models save
* dropped support of Python 3.5 (in which cache invalidation does not work)
* add AvgCountPerInstance operation type
* allow to set &debug=True GET parameter in chart-data view for easier debugging
* move distinct to separate field

0.14.0 (2020-01-28)
------------------
* fix js cache mismatches

0.13.0 (2020-01-16)
------------------
* add x_axis_format as DashboardStats field
* add interactive guideline to StackedAreaChart

0.12.0 (2020-01-16)
------------------

* fix problem with date as Date field
* report errors as javascript alerts

0.11.0 (2019-11-21)
------------------

* added support to display dynamic criteria as multiple series <Petr Dlouhý>
* chart type switcher was added <Petr Dlouhý>
* default values for charts switches can be configured in DashboardStatsAdmin <Petr Dlouhý>
* fix for USE_TZ=False <Petr Dlouhý>
* fix switches action that was not working in some cases <Petr Dlouhý>
* dynamic criteria values are automatically generated if dynamic criteria mapping not filled in (in some cases) <Petr Dlouhý>
* dynamic criteria JSON can now contain filter value <Petr Dlouhý>
* support for Django<2.0 and Python<3.5 was dropped <Petr Dlouhý>

0.10.1 (2019-10-07)
------------------

* removed remaining forced dependency on django-admin-tools <Petr Dlouhý>

0.10.0 (2019-10-04)
------------------

* charts are now loaded through Ajax with live configuration  <Petr Dlouhý>
* charts can now work only with django-admin, dependency on django-admin-tools was made optional <Petr Dlouhý>
* DistinctCount qualifier added <Petr Dlouhý>
* date/operate fields can now contain related reference <Petr Dlouhý>
* fix loading charts on page load <Petr Dlouhý>

0.9.0 (2018-01-08)
------------------

* Count added <Petr Dlouhý>
* fix Travis configuration and Django versions in it <Petr Dlouhý>
* other fixes for Django 2.0 <Petr Dlouhý>
* use djcacheutils for Python 3 compatibility <Petr Dlouhý>

0.8.0 (2017-01-18)
------------------

* make possible to change dateformat of x axis <Petr Dlouhý>
* add example for dynamic criteria <Petr Dlouhý>
* test also dynamic criteria <Petr Dlouhý>
* use django-qsstats-magic that work with Python 3 in tests <Petr Dlouhý>
* test actual chart generation -> increase test coverage <Petr Dlouhý>
* fix: preserve criteria settings of other chart stats <Petr Dlouhý>
* fix duplicate id of dynamic criteria form <Petr Dlouhý>
* reduce size of generated code by reusing load_charts code in function <Petr Dlouhý>
* fix duplication of % sign in template svg tag <Petr Dlouhý>
* catch also TypeError in registration field <Petr Dlouhý>
* rename "Graph key" to "Graph identifier" to be more clear <Petr Dlouhý>
* use save_as=True in admin to allow easier copying of charts <Petr Dlouhý>
* allow to override day intervalse for graphs <Petr Dlouhý>
* reorganize testing to run coverage <Petr Dlouhý>
* remove old import code <Petr Dlouhý>
* checks of DashboardStats field values, report field errors by Django message framework <Petr Dlouhý>



0.7.1 (2016-08-17)
------------------

* fix travis-ci tests Django & Python version


0.7.0 (2016-08-17)
-------------------

* fixes for newer Django and Python versions
* add Travis configuration file
* allow to override get_registration_charts function
* fix Python 3 compatibility
* python manage.py bower_install creates the folder build for src


0.6.6 (2015-12-13)
-------------------

* remove null=True on ManyToManyField


0.6.5 (2015-12-13)
-------------------

* add migrations


0.6.4 (2015-12-12)
-------------------

* fix bower_install creates a the folder build for src


0.6.3 (2015-12-11)
-------------------

* support for django 1.9 - depreciated get_model


0.6.2 (2015-12-10)
-------------------

* remove python-memcached from requirements


0.6.1 (2014-05-30)
-------------------

* support of Aggregation functions


0.5.5 (2014-02-06)
-------------------

* fix setup with requirement.txt file


0.5.4 (2014-02-06)
-------------------

* get rid of dependencies


0.5.3 (2014-01-03)
-------------------

* Fix js async loading with recent jquery version


0.5.2 (2014-01-01)
-------------------

* Fix requirements to not force old version of jsonfield


0.5.1 (2013-10-11)
-------------------

* Fix some bug on the tabs behavior and tooltip of the charts
* Update documentation


0.5.0 (2013-10-09)
-------------------

* Support for Django-NVD3


0.4.3 (2013-03-26)
------------------

* fix requirements - dep to django-admin-tools>=0.5.0


0.4.2 (2013-03-07)
------------------

* Update trans string


0.4.1 (2012-12-19)
------------------

* Fix requirement for switch2bill-common


0.4 (2012-11-19)
------------------

* Fix for Django 1.4 timezone support by vdboor (Diederik van der Boor)


0.3 (2012-10-03)
------------------

* Improve setup.py and update manifest
* Update README.rst
* Fix PEP8


0.2 (2011-05-22)
----------------

* Import project
