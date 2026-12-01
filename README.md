# py4web debug tools

Tooling to improve the developer experience when working with py4web.

There are two main tools and some helpers that this package provides.

1. A better error 500 screen, that shows the error + traceback of what happened
2. A debug bar containing the requests's data, queries including duplicate and custom caught data.

## In this package:

- `tools`:
    - `enable(db: DAL, enabled?: bool,
errorpage_enabled?: bool,
errorpage_renderer?: Callable,
debugbar_enabled?: bool,
debugbar_fancy_rendering?: bool,
debugbar_style?: "bootstrap",
debugbar_slow_threshold_ms?: int,
set_env_var?: bool,
template_check?: "log" | "raise" | Callable | False,
template_coverage_file?: str)`:  
      activate or disable the debug tools (add the custom error screen and create the Debug Bar Fixture).  
      The first argument (DAL) is required for the debug bar to collect queries.  
      `enabled` can be used to dynamically turn on/off the debug features.  
      `errorpage_enabled` and `debugbar_enabled` can be used to turn on/off the error page and debug bar respectively.  
      `errorpage_renderer` can be used to override the default error page renderer.   
      `debugbar_fancy_rendering`: This will render the `data` section of the debug bar using `json-browse`, which
      includes `jQuery`. If this clashes with the other JS on a page, this can be set to False to simply show a `<pre>`
      block with data.  
      `debugbar_style`: only bootstrap is supported at this moment.  
      `debugbar_slow_threshold_ms`: amount of milliseconds an SQL query has to take before it is considered a 'slow query' in the
      debug bar.  
      `set_env_var`: set the `PY4WEB_DEBUG` environment variable to `True` when enabling the debug tools.  
      `template_check`: warn or raise when a template reads variables missing from the render context (see below).
      Defaults to `PY4WEB_TEMPLATE_CHECK`, or off when unset.  
      `template_coverage_file`: base path for template coverage data. Defaults to `PY4WEB_TEMPLATE_COVERAGE_FILE`,
      or a file in the system temp folder.
    - `debug_bar`: this Fixture can be used on py4web actions to enable the bar for that page.
- `catch(*)`: Data and a stacktrace of where `catch()` is called can be found in the catch tab of the debug bar.
- `dump(*)`: convert objects to JSON, with a more capable converter than the default json.dumps (e.g. it works better
  with NamedTuples, pyDAL Rows, objects with some variation of `as_dict` and more. See `dumping.py:DDJsonEncoder` for
  specifics)
- `dd(*)`: Show a page with the data passed to this method and halt execution directly.
- `wsgi`: a patched version of py4web's `wsgi` module, that will enable the modified error page.
- `install_template_check(mode)` / `uninstall_template_check()`: turn the template check on or off without
  `tools.enable()`, e.g. in a test suite.

## Template check

Checks each template render for variables missing from the render context, such as a key a controller forgot to return
because it is only used in an `[[else:]]` branch. It inspects every branch of the compiled template, including layouts
and partials pulled in through `extend` and `include`. Because the check runs against the final render context, values
added by fixtures, `Inject`, and `Template` subclasses are included.

Optional lookups like `locals().get("x")`, guarded reads such as `[[if "x" in locals():]][[=x]][[pass]]`, reads
inside `try`/`except NameError`, and reads of a name the template assigns in only some branches are ignored. A
template whose `include` or `extend` filename is computed at render time (`[[include choose_partial()]]`) is not
analysed; the report lists it as one that could not be analysed.

```sh
# Use 1 (or "log") to log warnings, or "raise" to show an error page instead
PY4WEB_TEMPLATE_CHECK=1 py4web run apps

# Exercise your pages (browser tests, manual browsing, etc.), then print the coverage report:
py4web-templates report
```

Example warning output:

```
Template missing.html (request /template_demo/missing) reads variables that its render context does not provide:
  - empty_message: missing.html:7
```

`tools.enable()` always checks `PY4WEB_TEMPLATE_CHECK`, even when `enabled=False`. That lets you enable the check in a
test or staging container while leaving production untouched. You can also turn it on in code with
`tools.enable(db, template_check="log")` (or `"raise"`), which only takes effect when `enabled=True`.

To try it on the bundled demo app, run `PY4WEB_TEMPLATE_CHECK=1 py4web run examples` and open
http://127.0.0.1:8000/template_demo.

### Template coverage

While the template check is active, each process records which templates were rendered (including extended layouts and
included partials) along with any missing variables. Running `py4web-templates report` prints which templates were never
rendered, lists any missing variables, and clears the coverage data for the next run. By default it scans the
`templates` folders of apps that rendered at least one page.

Useful options for Docker and CI:

- `PY4WEB_TEMPLATE_COVERAGE_FILE`: Base path for template coverage data (defaults to a file in the system temp folder).
  Each process writes to its own `<path>.<host>.<pid>.jsonl` file, so multiple worker processes can record into the
  same run. A failed write is logged once and never breaks the page.
- `report --root 'apps/*/templates'`: Scan specific template folders instead of only apps that rendered something, so
  apps that rendered nothing still show up. Repeatable. A root that matches no folder is an error.
- `report --fail-under 80`: Exit with code 2 if template coverage is below 80%.
- `report --fail-on-missing`: Exit with code 2 if any render had missing variables.
- `report --json out.json`: Write the report as JSON to `out.json`.
- `report --omit PATTERN`: Exclude templates matching a glob pattern. Repeatable. `--root` and `--omit` also limit
  which missing variables are reported; each one is listed under the file that reads it.
- `report --keep`: Keep the coverage data instead of clearing it. Use `py4web-templates erase` to clear it manually.

### Static analysis

```sh
py4web-templates analyze apps/myapp/templates [page.html ...]
```

Lists the required and optional variables each template reads, along with `file:line` locations, without running the
app.

## Example:

```python
# controllers.py

from py4web_debug import tools, catch, dump, dd

tools.enable(db, enabled=True)


@action("index")
@action.uses("index.html", db, tools.debug_bar)
def index():
    catch("Catch to Debug Bar")
    return {}


@action("other")
@action.uses("index.html", db)
def page_without_debugbar():
    dd("Stop executing here!")
    return {}


@action("error")
@action.uses("index.html", db)
def page_with_error():
    0 / 0
    return {}
```

## Caveats:

When using uwsgi, the default method (in `__init__`) of changing py4web's `catch_errors` will not work.
This is because the routes are set up before this package can be enabled.
You can modify your `py4web_uwsgi.py` file:

```python
# no: from py4web.core import wsgi
# yes:
from py4web_debug import wsgi

application = wsgi(apps_folder="apps", password_file="password.txt", dashboard_mode="full")
```

After this, you can `tools.enable` as before.
Do note this process will keep py4web patched though, even when `enable(enabled=False)` is passed!
