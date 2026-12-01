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
      `template_check`: report template variables that the render context does not provide (see below). Defaults to
      `$PY4WEB_TEMPLATE_CHECK`, off when unset.  
      `template_coverage_file`: record which templates were rendered, for the template coverage report (see below).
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

Reports template variables that a render does not provide, e.g. a controller that forgets a key only used in an
`[[else:]]` branch. Every branch of the template (with its `extend`s and `include`s) is checked on each render, against
the real final context, so values from fixtures, `Inject` and Template subclasses count.
Optional reads (`locals().get("x")`, `"x" in locals()`, names under such a guard, `try/except NameError`) are skipped.

```sh
PY4WEB_TEMPLATE_CHECK=1 py4web run apps   # 1 logs a warning per bad render; "raise" shows an error page instead
# render your pages: browser tests, clicking around, ...
py4web-templates report                    # templates never rendered + variables that were missing
```

```
Template missing.html (request /template_demo/missing) reads variables that its render context does not provide:
  - empty_message: missing.html:7
```

`tools.enable()` reads `PY4WEB_TEMPLATE_CHECK` on every call, even with `enabled=False`, so a container can switch the
check on while production leaves it unset. In code, `tools.enable(db, template_check="log")` does the same, but only
when the debug tools are enabled. Try it on the demo app: `PY4WEB_TEMPLATE_CHECK=1 py4web run examples`, then open
http://127.0.0.1:8000/template_demo.

`report` measures the `templates` folders of the apps that rendered something, and clears the recorded data so the
next run starts fresh. A layout or partial counts as covered when a rendered template extends or includes it.

Options for Docker and CI:

- `PY4WEB_TEMPLATE_COVERAGE_FILE`: where renders are recorded (default: a fixed file in the temp folder). Each process
  appends to its own `<file>.<host>.<pid>` straight away, so several processes can record into one run;
- `report --root 'apps/*/templates'`: measure these folders, so an app that rendered nothing shows up too;
- `report --fail-under 80`, `--fail-on-missing`: exit 2 when coverage is too low, or a render lacked a variable;
- `report --json out.json`, `--omit PATTERN`, `--keep` (do not clear the data), and `erase`.

### Static analysis

```sh
py4web-templates analyze apps/myapp/templates [page.html ...]
```

Lists the required and optional variables each template reads, with `file:line`, without running anything.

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
