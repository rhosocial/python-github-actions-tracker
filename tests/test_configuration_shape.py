# tests/test_configuration_shape.py
"""Deployment values are configuration by SHAPE, not by value.

Three structural invariants (see deploy/CONFIGURATION-POLICY.md):

1. One reader: `os.environ` / `os.getenv` appears only in the modules that own
   configuration (settings / config / serve / cli).
2. No default outside settings: a parameter that carries a deployment value
   (cookie, issuer, audience, resource, login/public URL, domain, bind
   host/port, schema, secret, certificate path) may not have a default unless
   it is declared in a settings module.
3. Names are owned by the platform: every variable a settings module reads is
   `<BRAND>_GHAT_<FIELD>`, composed from the one bootstrap name `APP_BRAND`
   (default `RHOSOCIAL`). A literal may only be spelled directly when it is
   the bootstrap name or already starts with the default brand; an old-style
   literal (`GHAT_DB_HOST`) describes a deployment that cannot exist under
   another brand, so it fails wherever it appears.

All three are independent of the literal, so a future hardcoded value fails the
guard wherever it appears, whatever it says.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"

#: Modules allowed to read the environment (rule 1).
ENV_READERS = ("config", "settings", "serve", "cli")

#: Modules whose variable names rule 3 owns.
SETTINGS_MODULES = ("config", "settings")

#: The one bootstrap variable a settings module is allowed to spell itself.
BRAND_ENV = "APP_BRAND"

#: What an unset `APP_BRAND` means: the namespace of every default, and the
#: only prefix a literal may carry without being composed.
DEFAULT_BRAND = "RHOSOCIAL"

#: The application segment the platform assigns to this service. A name of
#: this family contains it; a *field* (the part after it) does not.
APP = "GHAT"

#: Calls whose first argument is a variable name or a field. A literal there is
#: the only way a name enters code, so it is the only thing worth scanning.
NAME_ARGUMENTS = ("getenv", "first", "text", "integer", "number", "flag", "items")

#: Parameter names that carry a deployment value (rule 2).
VALUE_NAME_PARTS = (
    "cookie",
    "issuer",
    "audience",
    "resource",
    "jwks",
    "login_url",
    "public_url",
    "domain",
    "bind_host",
    "bind_port",
    "schema",
    "secret",
    "cert",
    "samesite",
)


class Module:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8-sig")
        self.tree = ast.parse(self.text)

    @property
    def is_env_reader(self) -> bool:
        return self.path.stem in ENV_READERS

    @property
    def is_settings_module(self) -> bool:
        return self.path.stem in SETTINGS_MODULES

    def environment_reads(self) -> list[int]:
        accesses: list[int] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv"):
                if isinstance(node.value, ast.Name) and node.value.id == "os":
                    accesses.append(node.lineno)
            elif isinstance(node, ast.Name) and node.id == "environ":
                accesses.append(node.lineno)
        return accesses

    def name_arguments(self) -> list[tuple[str, int]]:
        """The literal names handed to an environment reader or a composer."""
        names: list[tuple[str, int]] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                names.extend(self._call_arguments(node))
            elif isinstance(node, ast.Subscript) and self._reads_environ(node.value):
                key = node.slice
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    names.append((key.value, node.lineno))
        return names

    def _call_arguments(self, node: ast.Call) -> list[tuple[str, int]]:
        """The literal strings among the arguments of a name-taking call."""
        function = node.func
        called = (
            function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        )
        reads_environment = (
            called == "get"
            and isinstance(function, ast.Attribute)
            and self._reads_environ(function.value)
        )
        if called not in NAME_ARGUMENTS and not reads_environment:
            return []
        arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
        return [
            (argument.value, argument.lineno)
            for argument in arguments
            if isinstance(argument, ast.Constant) and isinstance(argument.value, str)
        ]

    @staticmethod
    def _reads_environ(node: ast.expr) -> bool:
        """Whether *node* names the process environment (``os.environ``)."""
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return node.attr == "environ" and node.value.id == "os"
        return isinstance(node, ast.Name) and node.id == "environ"

    def unbranded_names(self) -> list[tuple[str, int]]:
        """Literals that name a variable of this family without the brand.

        A field (``DB_HOST``) carries no application segment and is composed
        into ``<BRAND>_GHAT_DB_HOST`` by the reader, so it is not a name here.
        Anything else that contains the application segment is a whole name,
        and a whole name must start with the default brand -- otherwise it
        silently answers only for ``RHOSOCIAL``.
        """
        unbranded: list[tuple[str, int]] = []
        for name, line in self.name_arguments():
            if name == BRAND_ENV or APP not in name:
                continue
            if name.startswith(DEFAULT_BRAND + "_"):
                continue
            unbranded.append((name, line))
        return unbranded

    def literal_lines(self, value: str) -> list[int]:
        """Lines holding a string constant exactly equal to *value*."""
        return [
            node.lineno
            for node in ast.walk(self.tree)
            if isinstance(node, ast.Constant) and node.value == value
        ]

    def defaulted_deployment_parameters(self) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        for node in ast.walk(self.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            arguments = node.args
            positional = list(arguments.posonlyargs) + list(arguments.args)
            defaults = [None] * (len(positional) - len(arguments.defaults))
            defaults += list(arguments.defaults)
            for parameter, default in zip(positional, defaults, strict=False):
                if self._carries_a_value(default) and self._is_deployment_value(parameter.arg):
                    found.append((parameter.arg, parameter.lineno))
            for parameter, default in zip(
                arguments.kwonlyargs, arguments.kw_defaults, strict=False
            ):
                if self._carries_a_value(default) and self._is_deployment_value(parameter.arg):
                    found.append((parameter.arg, parameter.lineno))
        return found

    @staticmethod
    def _carries_a_value(default) -> bool:
        """A default counts when it is a real value, not "unset"."""
        if isinstance(default, ast.Constant):
            return default.value not in (None, "", Ellipsis)
        return default is not None

    @staticmethod
    def _is_deployment_value(name: str) -> bool:
        return any(part in name for part in VALUE_NAME_PARTS)


class SourceScan:
    def __init__(self, path: Path = SRC) -> None:
        self._path = path

    def modules(self) -> list[Module]:
        return [
            Module(item) for item in self._path.rglob("*.py") if "__pycache__" not in item.parts
        ]


class TestConfigurationShape:
    def test_only_a_settings_module_reads_the_environment(self) -> None:
        offenders = [
            (module.path, module.environment_reads())
            for module in SourceScan().modules()
            if not module.is_env_reader and module.environment_reads()
        ]

        assert offenders == [], f"environment read outside a settings module: {offenders}"

    def test_no_deployment_parameter_has_a_default_outside_settings(self) -> None:
        offenders = [
            (module.path, name, line)
            for module in SourceScan().modules()
            if not module.is_env_reader
            for name, line in module.defaulted_deployment_parameters()
        ]

        assert offenders == [], f"defaulted deployment parameter: {offenders}"

    def test_rule_5_environment_names_are_composed_from_the_brand(self) -> None:
        offenders = [
            (module.path, name, line)
            for module in SourceScan().modules()
            if module.is_settings_module
            for name, line in module.unbranded_names()
        ]

        assert offenders == [], (
            "an environment name is spelled without the brand, so it answers "
            f"only under the default brand (rule 5: <BRAND>_{APP}_<FIELD>): "
            f"{offenders}"
        )

    def test_rule_5_the_brand_is_read_exactly_once(self) -> None:
        """One bootstrap read: composition happens from it, not beside it."""
        found = [
            (module.path, line)
            for module in SourceScan().modules()
            if module.is_settings_module
            for line in module.literal_lines(BRAND_ENV)
        ]

        assert len(found) == 1, f"{BRAND_ENV} must be read once, in one settings module: {found}"

    def test_rule_5_an_old_style_literal_is_reported(self, tmp_path: Path) -> None:
        """The guard is about shape: a bare ``GHAT_...`` literal fails it."""
        sample = tmp_path / "config.py"
        sample.write_text(
            "# tmp/config.py\n"
            "import os\n"
            "\n"
            "\n"
            "def read():\n"
            '    host = os.getenv("GHAT_DB_HOST", "localhost")\n'
            '    port = os.environ.get("GHAT_DB_PORT", 5432)\n'
            '    name = os.environ["GHAT_DB_NAME"]\n'
            '    return f"{host}:{port}/{name}"\n',
            encoding="utf-8",
        )

        module = Module(sample)

        assert [name for name, _ in module.unbranded_names()] == [
            "GHAT_DB_HOST",
            "GHAT_DB_PORT",
            "GHAT_DB_NAME",
        ]
        assert module.literal_lines(BRAND_ENV) == []
