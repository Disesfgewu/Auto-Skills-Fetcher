"""Verifier-owned pytest plugin that records exact runtest outcomes."""
from __future__ import annotations

import json
import os

_PATH = os.environ.pop("AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES")
_TOKEN = os.environ.pop("AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES_TOKEN")
_PLUGIN_DIR = os.environ.pop("AUTO_SKILLS_FETCHER_PYTEST_OUTCOMES_PLUGIN_DIR", None)
_PLUGINS = os.environ.get("PYTEST_PLUGINS", "").split(",")
_PLUGINS = [name for name in _PLUGINS if name.strip() != __name__]
if _PLUGINS:
    os.environ["PYTEST_PLUGINS"] = ",".join(_PLUGINS)
else:
    os.environ.pop("PYTEST_PLUGINS", None)
if _PLUGIN_DIR:
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    paths = [path for path in paths if path != _PLUGIN_DIR]
    if paths:
        os.environ["PYTHONPATH"] = os.pathsep.join(paths)
    else:
        os.environ.pop("PYTHONPATH", None)


def pytest_runtest_logreport(report):
    context = getattr(report, "context", None)
    record = {"nodeid": report.nodeid, "file": report.location[0], "when": report.when,
              "outcome": report.outcome, "wasxfail": hasattr(report, "wasxfail"),
              "token": _TOKEN, "subtest": context is not None}
    if context is not None:
        record["context"] = str(context)
        record["msg"] = str(getattr(context, "msg", ""))
    with open(_PATH, "a", encoding="utf-8") as out:
        out.write(json.dumps(record, ensure_ascii=True) + "\n")
