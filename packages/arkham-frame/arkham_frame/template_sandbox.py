"""Shared Jinja sandbox for user-authored templates."""

from jinja2 import Template, nodes
from jinja2.sandbox import ImmutableSandboxedEnvironment, SecurityError

_RESTRICTED = "This template uses a restricted operation."


class TemplateEnvironment(ImmutableSandboxedEnvironment):
    def unsafe_undefined(self, obj, attribute):
        # Report denied attributes even when the result is printed directly.
        raise SecurityError(_RESTRICTED)

    def validate_source(self, content: str) -> Template:
        """Reject explicit private attributes and compile without rendering.

        Dictionary subscripts can legitimately name keys such as "_label".
        The sandbox checks attribute fallbacks and dynamic lookups at runtime.
        """
        tree = self.parse(content)
        for node in tree.find_all(nodes.Getattr):
            if node.attr.startswith("_"):
                raise SecurityError(_RESTRICTED)
        for node in tree.find_all(nodes.Filter):
            if node.name != "attr":
                continue
            names = node.args[:1] + [kw.value for kw in node.kwargs if kw.key == "name"]
            for name in names:
                if (
                    isinstance(name, nodes.Const)
                    and isinstance(name.value, str)
                    and name.value.startswith("_")
                ):
                    raise SecurityError(_RESTRICTED)
        return self.from_string(tree)
