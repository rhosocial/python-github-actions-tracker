# tests/test_no_hardcoded_deployment_values.py
"""Deployment values must be configuration, never source literals.

Defaults are allowed, but only in the modules that read the environment
(settings / config / serve / session / auth / credentials). Everything else
must consume the parsed setting. Docstrings are prose and are ignored; string
constants in code are scanned through the AST, and a cookie name counts only
where the surrounding line is about cookies (a template variable called
``csrf_token`` is not a cookie).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

#: A hostname that belongs to one deployment, not to the project.
DEPLOYMENT_MARKERS = (".rho.im",)

#: Browser cookie names shared across the identity plane.
COOKIE_NAMES = ("RHOSOCIAL_SESSION", "RHOSOCIAL_ACCESS", "csrf_token")

#: Where a default may be defined (the single readers of the environment).
DEFAULT_HOMES = ("config", "settings", "serve", "session", "auth", "credentials")

#: XML/protocol namespaces are network-free identifiers, not endpoints.
PLAIN_HTTP = re.compile(r"http://[A-Za-z0-9.-]+")
PROTOCOL_HTTP = ("w3.org", "purl.org", "sitemaps.org", "schemas.", "xmlns.")


class Constant:
    """One string constant with the source line it sits on."""

    def __init__(self, module: Path, value: str, line: str) -> None:
        self.module = module
        self.value = value
        self.line = line

    def mentions_cookie(self, name: str) -> bool:
        """Whether this constant looks like a cookie name, not a template key."""
        if not (
            self.value == name
            or self.value.startswith(f"{name}=")
            or f"={name}" in self.value
        ):
            return False
        return "cookie" in self.line.lower()


class SourceScan:
    """String constants of every module under `src`, minus docstrings."""

    def __init__(self, path: Path = SRC) -> None:
        self._path = path

    def modules(self) -> list[Path]:
        return [
            item
            for item in self._path.rglob("*.py")
            if "__pycache__" not in item.parts
        ]

    def constants(self) -> list[Constant]:
        found: list[Constant] = []
        for module in self.modules():
            text = module.read_text(encoding="utf-8-sig")
            tree = ast.parse(text)
            lines = text.splitlines()
            docstrings = self._docstrings(tree)
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in docstrings
                ):
                    continue
                index = node.lineno - 1
                line = lines[index] if 0 <= index < len(lines) else ""
                found.append(Constant(module, node.value, line))
        return found

    def _docstrings(self, tree: ast.AST) -> set[int]:
        owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ids: set[int] = set()
        for node in ast.walk(tree):
            body = getattr(node, "body", None)
            if not isinstance(node, owners) or not body:
                continue
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
        return ids


class TestDeploymentValuesAreConfigurable:
    def test_no_deployment_hostname_is_compiled_in(self) -> None:
        offenders = [
            (constant.module, constant.value)
            for constant in SourceScan().constants()
            if any(marker in constant.value for marker in DEPLOYMENT_MARKERS)
        ]

        assert offenders == [], f"deployment hostname in source: {offenders}"

    @staticmethod
    def home(module) -> bool:
        """Whether this module is one of the environment readers."""
        if any(module.stem.startswith(token) for token in DEFAULT_HOMES):
            return True
        return any(part in DEFAULT_HOMES for part in module.parts)

    def test_a_cookie_name_only_lives_in_settings_modules(self) -> None:
        constants = SourceScan().constants()
        for name in COOKIE_NAMES:
            strays = [
                constant.module
                for constant in constants
                if constant.mentions_cookie(name)
                and not self.home(constant.module)
            ]
            assert (
                strays == []
            ), f"{name} is hardcoded outside a settings module: {strays}"

    def test_no_absolute_unencrypted_url_is_compiled_in(self) -> None:
        offenders = [
            (constant.module, constant.value)
            for constant in SourceScan().constants()
            if PLAIN_HTTP.search(constant.value)
            and not any(namespace in constant.value for namespace in PROTOCOL_HTTP)
            and "localhost" not in constant.value
            and "127.0.0.1" not in constant.value
        ]

        assert offenders == [], f"plain-http URL in source: {offenders}"
