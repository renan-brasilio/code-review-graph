"""Launch child Python interpreters without the cwd on ``sys.path``.

``python -c ...`` puts ``''`` (the current directory) and ``python -m ...``
puts the cwd at the front of ``sys.path``. When the cwd is an untrusted
repository, a planted module (``tree_sitter_language_pack.py``,
``code_review_graph/``) would be imported instead of the installed package.

We deliberately do not use ``-I``: isolated mode also disables user
site-packages and ``PYTHONUSERBASE``, which breaks ``pip install --user``
installs (see ``test_probe_can_load_language_pack_from_user_site``). Instead:

* Python 3.11+: ``-P`` (safe path) removes the cwd/script-dir entry only.
* Python 3.10: the ``-c`` program strips ``''``/``'.'`` from ``sys.path``
  before importing anything (``sys`` is a builtin and cannot be shadowed).
"""

from __future__ import annotations

import sys

_STRIP_CWD = "import sys\nsys.path[:] = [p for p in sys.path if p not in ('', '.')]\n"


def _safe_path_flags() -> list[str]:
    return ["-P"] if sys.version_info >= (3, 11) else []


def python_c_argv(code: str, *args: str) -> list[str]:
    """Return argv running *code* with ``-c`` and no cwd on ``sys.path``."""
    return [sys.executable, *_safe_path_flags(), "-c", _STRIP_CWD + code, *args]


def python_m_argv(module: str, *args: str) -> list[str]:
    """Return argv running *module* like ``-m`` with no cwd on ``sys.path``."""
    if sys.version_info >= (3, 11):
        return [sys.executable, "-P", "-m", module, *args]
    code = (
        "import runpy\n"
        f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)\n"
    )
    return python_c_argv(code, *args)
