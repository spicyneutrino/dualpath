"""Template registry. Each module in this package registers templates with @template; discovery imports them all.

A template renders one document type for one student: render(doc, student, rng) -> None. It must take every
displayed GT value through Page.value / label_value / choice / table locators / signature / seal so the ground
truth equals the page. Layout variety within a template (density, fonts) may come from rng; the structure is
the template's identity."""

from __future__ import annotations

import importlib
import pkgutil
import random
from dataclasses import dataclass
from typing import Callable

from ..records import Student
from ..render import Doc

FAMILIES = ("transcript", "app_academic", "app_cte", "act_report", "accuplacer_report", "supplemental")


@dataclass(frozen=True)
class TemplateInfo:
    id: str
    family: str
    version: str
    title: str
    page_size: str = "letter"
    landscape: bool = False
    description: str = ""
    inspiration: str = ""


TEMPLATES: dict[str, tuple[TemplateInfo, Callable[[Doc, Student, random.Random], None]]] = {}


def template(**info):
    def deco(fn):
        ti = TemplateInfo(**info)
        assert ti.family in FAMILIES, ti.family
        assert ti.id not in TEMPLATES, f"duplicate template {ti.id}"
        TEMPLATES[ti.id] = (ti, fn)
        return fn
    return deco


def discover() -> dict:
    for m in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{m.name}")
    return TEMPLATES


def render(template_id: str, student: Student, seed: int) -> Doc:
    info, fn = discover()[template_id]
    doc = Doc(f"{info.id}@{info.version}", info.page_size, info.landscape, seed)
    fn(doc, student, random.Random(seed))
    return doc
