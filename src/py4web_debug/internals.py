import functools
import http.client
import logging
import os
import re
import traceback as tb
import typing

import ombott as bottle
import yatl
from ombott import HTTPResponse
from py4web import HTTP, action, response
from py4web.core import (
    REGEX_APPJSON,
    Template,
    error_logger,
    get_error_snapshot,
    request,
)
from typing_extensions import NotRequired
from yatl import XML

from .dumping import dump
from .types import ErrorSnapshot


class ContextDict(typing.TypedDict):
    code: int
    message: typing.Optional[str]
    button_text: typing.Optional[str]
    href: str
    color: typing.Optional[str]
    traceback: str
    err_type: str
    exception: typing.Optional[Exception | str]

    XML: NotRequired[typing.Type[XML]]


T_Renderer = typing.Callable[[ContextDict], str] | typing.Literal[False]
AnyFunc = typing.Callable[..., typing.Any]


def custom_error_page(
    code: int,
    button_text: str | None = None,
    href: str = "#",
    color: str | None = None,
    message: str | None = None,
    traceback: str = "",
    err_type: str | typing.Type[Exception] | None = None,
    bare_exception: typing.Optional[Exception | str] = None,
    renderer: T_Renderer | None = None,
    json_renderer: T_Renderer | None = None,
) -> str:
    if err_type and not isinstance(err_type, str):
        err_type = err_type.__name__

    # make sure the name is a string (but it probably already is:)
    err_type_name = str(err_type)

    if hasattr(Template, "_on_success"):
        # reset here on error, because on_error might not be called!
        # (getattr/setattr/delattr: `_on_success` is added to py4web's class at runtime by the debug bar)
        setattr(Template, "on_success", getattr(Template, "_on_success"))
        delattr(Template, "_on_success")

    message = http.client.responses[code].upper() if message is None else message
    color = color or {"4": "#F44336", "5": "#607D8B"}.get(str(code)[0], "#2196F3")
    context: ContextDict = dict(
        code=code,
        message=message,
        button_text=button_text,
        href=href,
        color=color,
        traceback=traceback,
        err_type=err_type_name,
        exception=bare_exception,
    )
    # if client accepts 'application/json' - return json
    if re.search(REGEX_APPJSON, request.headers.get("accept", "")):
        response.status = code
        response.headers["Content-Type"] = "application/json"
        if json_renderer:
            return json_renderer(context)

        return dump(context)
    # else - return html error-page

    if renderer:
        return renderer(context)

    templates = {
        "default": "error_default.html",
        "DumpDieError": "dumpdie.html",
        "FancyDumpDieError": "fancy_dumpdie.html",
        "ApiDumpDieError": None,
    }

    _tmpl = templates.get(err_type_name, templates["default"])

    if _tmpl is None:
        # just bare exception
        return str(context["exception"])

    context["XML"] = XML

    fname = os.path.join(os.path.dirname(__file__), "templates", _tmpl)
    with open(fname) as f:
        result = yatl.render(
            stream=f,
            context=context,
            delimiters="[[ ]]",
        )
    return typing.cast(str, result)


def default_error_logger(snapshot: ErrorSnapshot) -> None:
    logging.error(snapshot["traceback"])


T_Logger = typing.Callable[[ErrorSnapshot], None]


class patch_py4:
    # THIS IS ONLY CALLED ONCE, WHEN tools.enable IS CALLED OR py4web_debug.wsgi IS USED!
    renderer: T_Renderer | None = None
    json_renderer: T_Renderer | None = None
    logger: T_Logger | typing.Literal[False] | None = None

    def __init__(
        _,
        renderer: T_Renderer | None = None,
        logger: T_Logger | bool | None = None,
        json_renderer: T_Renderer | None = None,
    ):
        # note: don't use self, use patch_py4 instead
        if logger is True:
            # use default logger:
            logger = None

        def custom_catch_errors(app_name: str, func: AnyFunc) -> typing.Callable[..., str | HTTPResponse]:
            """Catches and logs errors in an action; also sets request.app_name"""

            # ^ THIS METHOD IS CALLED FOR EVERY ACTION DEFIFINED WITH @action

            # v METHOD BELOW IS CALLED ON EVERY ERROR

            @functools.wraps(func)
            def wrapper(*func_args: typing.Any, **func_kwargs: typing.Any) -> str | HTTPResponse:
                try:
                    request.app_name = app_name
                    ret = func(*func_args, **func_kwargs)
                    if isinstance(ret, dict):
                        response.headers["Content-Type"] = "application/json"
                        ret = dump(ret)
                    return ret
                except HTTP as http:
                    response.status = http.status
                    response.headers.update(http.headers)
                    return http.body
                except bottle.HTTPResponse:
                    raise
                except Exception as e:
                    err_code = 500
                    snapshot = get_error_snapshot()
                    if patch_py4.logger is not False:
                        # False - don't log
                        # None - default logger
                        (patch_py4.logger or default_error_logger)(snapshot)

                    ticket_uuid = error_logger.log(request.app_name, snapshot) or "unknown"
                    response.status = err_code

                    raise bottle.HTTPResponse(
                        body=custom_error_page(
                            err_code,
                            button_text=ticket_uuid,
                            href=f"/_dashboard/ticket/{ticket_uuid}",
                            traceback=tb.format_exc(),
                            err_type=type(e),
                            bare_exception=e,
                            renderer=getattr(patch_py4, "renderer", None),
                            json_renderer=getattr(patch_py4, "json_renderer", None),
                        ),
                        status=500,
                    )

            return wrapper

        # prevent duplicate enabling:
        if action.catch_errors.__qualname__ == "action.catch_errors":
            # swapping py4web's method at runtime: setattr, because the checkers pin the attribute to the original
            setattr(action, "catch_errors", custom_catch_errors)

        # allows swapping renderer on the fly with tools.set_renderer():
        patch_py4.renderer = renderer
        patch_py4.json_renderer = json_renderer
        # a function read from the class (patch_py4.logger) is not bound, so it needs no staticmethod
        patch_py4.logger = patch_py4.logger or logger
