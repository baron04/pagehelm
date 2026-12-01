"""Bounded application-owned query controls using existing generic page actions.

Source is optional. The application must explicitly offer facets, issue this plan
under the current actor, revalidate it before each input, and attest the successful
applied read. Draft input values alone are never a completion postcondition.

The applied read is attested in one of two ways, chosen by the application: the exact
scalar parameters its page reports (`parameters`), or the digests of the values its
page's own completed list read carried (`read_fields`), for a page that reports only
digests.
"""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class PageFilterField:
    label: str
    value: str
    control: str = "textbox"
    name: str = ""
    option_label: str = ""
    commit: bool = True
    #: Which of several controls answering to this label and name is meant, counted in
    #: page order from 1 (the two ends of a range that share one placeholder); 0 requires
    #: that exactly one answers.
    ordinal: int = 0

    def __post_init__(self):
        if (not isinstance(self.commit, bool) or type(self.ordinal) is not int or not 0 <= self.ordinal <= 4
                or any(not isinstance(v, str) for v in (self.control, self.label, self.value, self.name, self.option_label))
                or self.control not in {"textbox", "combobox", "select"}
                or not self.label or len(self.label) > 120 or len(self.value) > 4000
                or self.control == "select" and not self.option_label
                or self.control == "combobox" and not (self.option_label or self.name)):
            raise ValueError("invalid page filter field")


@dataclass(frozen=True)
class PageFilterDraft:
    route: str
    scope: str
    instance: str
    fields: tuple[PageFilterField, ...]
    button: str
    query_path: str
    parameters: tuple[tuple[str, str], ...] = ()
    #: (query key, the SHA-256 digests its applied values may have) for each condition.
    read_fields: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self):
        if (any(not isinstance(v, str) or not v or len(v) > 500
                for v in (self.route, self.scope, self.instance, self.button, self.query_path))
                or not isinstance(self.fields, tuple) or any(not isinstance(f, PageFilterField) for f in self.fields)
                or not isinstance(self.parameters, tuple) or any(not isinstance(p, tuple) or len(p) != 2
                    or any(not isinstance(v, str) or len(v) > 120 for v in p) for p in self.parameters)
                or not self.route.startswith("/") or self.route.startswith("//")
                or not self.query_path.startswith("/") or self.query_path.startswith("//")
                or not self.scope or not self.instance or not self.button
                or not 1 <= len(self.fields) <= 12
                or len({(f.label, f.name, f.ordinal) for f in self.fields}) != len(self.fields)
                or len(dict(self.parameters)) != len(self.parameters)
                or not isinstance(self.read_fields, tuple) or any(
                    not isinstance(p, tuple) or len(p) != 2 or not isinstance(p[0], str)
                    or not 0 < len(p[0]) <= 120 or not isinstance(p[1], tuple) or not 1 <= len(p[1]) <= 6
                    or any(not isinstance(d, str) or not re.fullmatch(r"[0-9a-f]{64}", d) for d in p[1])
                    for p in self.read_fields)
                or len(dict(self.read_fields)) != len(self.read_fields)
                # Exactly one kind of attestation, never neither and never a choice.
                or bool(self.parameters) == bool(self.read_fields)
                or not 1 <= len(self.parameters) + len(self.read_fields) <= 12):
            raise ValueError("invalid application page filter draft")


