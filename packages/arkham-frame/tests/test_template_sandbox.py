"""Sandbox regression tests for the frame's older template service."""

from datetime import datetime

import pytest
from jinja2.sandbox import ImmutableSandboxedEnvironment, SecurityError

from arkham_frame.services.templates import (
    TemplateRenderError,
    TemplateService,
    TemplateSyntaxError,
)


@pytest.fixture
def service():
    return TemplateService(auto_reload=False)


@pytest.mark.parametrize(
    "content",
    [
        "{% if show %}{{ record._internal }}{% endif %}",
        "{{ record|attr('_internal') }}",
        "{{ record|attr(name='_internal') }}",
    ],
)
def test_restricted_registration_does_not_replace_valid_template(service, content):
    service.register("saved", "Original")
    assert service.validate(content) == ["This template uses a restricted operation."]
    with pytest.raises(TemplateSyntaxError, match="restricted operation"):
        service.register("saved", content)
    assert service.get("saved").content == "Original"
    assert service.render("saved").content == "Original"


@pytest.mark.parametrize("named", [True, False])
def test_runtime_restrictions_apply_to_both_render_paths(service, named):
    class Record:
        _internal = "private"

    items = ["one"]
    variables = {"record": Record(), "field": "_internal", "items": items}
    assert isinstance(service._jinja_env, ImmutableSandboxedEnvironment)
    for content in ("{{ record[field] }}", "{{ items.append('two') }}"):
        if named:
            service.register("saved", content)
        with pytest.raises(TemplateRenderError, match="restricted operation") as exc:
            if named:
                service.render("saved", variables)
            else:
                service.render_string(content, variables)
        assert isinstance(exc.value.__cause__, SecurityError)
    assert items == ["one"]


def test_registration_compiles_without_needing_render_context(service):
    content = (
        "{% for item in records %}{{ item['_label']|truncate_words(2) }}{% endfor %}"
        " {{ report.date|datetime('%Y') }}"
    )
    service.register("report.html", content)
    data = {
        "records": [{"_label": "<a> second third"}],
        "report": {"date": datetime(2026, 1, 1)},
    }
    assert service.render("report.html", data).content == "&lt;a&gt; second... 2026"
    assert service.render_string(content, data) == "&lt;a&gt; second... 2026"


def test_includes_only_use_current_validated_sources(service, tmp_path):
    (tmp_path / "entry.j2").write_text("Entry")
    (tmp_path / "invalid.j2").write_text("{{ record._internal }}")
    assert service.load_from_directory(tmp_path) == 1
    assert service.get("invalid") is None
    service.register("report", "{% include 'entry' %}")
    assert service.render("report").content == "Entry"
    service.register("entry", "Updated")
    assert service.render("report").content == "Updated"
    service.delete("entry")
    with pytest.raises(TemplateRenderError):
        service.render("report")
