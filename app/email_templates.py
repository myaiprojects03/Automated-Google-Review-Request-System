"""Loads the email wording from email_templates.toml and fills in the blanks."""

import html
import re
import string
import tomllib
from dataclasses import dataclass
from pathlib import Path

ALLOWED_PLACEHOLDERS = {"customer_name", "company_name", "review_link", "unsubscribe_link"}
REQUIRED_IN_BODY = {"review_link", "unsubscribe_link"}
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")
_URL = re.compile(r"https?://[^\s<>\"']+")


class TemplateError(Exception):
    """The template file is missing, unreadable or wrongly written."""


@dataclass(frozen=True)
class Template:
    subject: str
    body: str


@dataclass(frozen=True)
class Templates:
    initial: Template
    reminder: Template


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def load_templates(path: Path) -> Templates:
    """Read and check the template file. Raises TemplateError with a plain message."""
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise TemplateError(f"Email template file not found: {path}")
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise TemplateError(f"Email template file could not be read: {exc}")

    return Templates(
        initial=_read_section(data, "initial"),
        reminder=_read_section(data, "reminder"),
    )


def _read_section(data: dict, name: str) -> Template:
    section = data.get(name)
    if not isinstance(section, dict):
        raise TemplateError(f"Email template file has no [{name}] section")
    subject, body = section.get("subject"), section.get("body")
    if not isinstance(subject, str) or not subject.strip():
        raise TemplateError(f"[{name}] needs a subject")
    if not isinstance(body, str) or not body.strip():
        raise TemplateError(f"[{name}] needs a body")

    _check_placeholders(name, "subject", subject)
    used = _check_placeholders(name, "body", body)
    missing = REQUIRED_IN_BODY - used
    if missing:
        names = ", ".join("{" + m + "}" for m in sorted(missing))
        raise TemplateError(f"The [{name}] body must contain {names}")
    return Template(subject=subject.strip(), body=body.strip("\n"))


def _check_placeholders(section: str, field: str, text: str) -> set[str]:
    used: set[str] = set()
    try:
        for _literal, field_name, format_spec, conversion in string.Formatter().parse(text):
            if field_name is None:
                continue
            if format_spec or conversion or field_name not in ALLOWED_PLACEHOLDERS:
                allowed = ", ".join("{" + p + "}" for p in sorted(ALLOWED_PLACEHOLDERS))
                raise TemplateError(
                    f"[{section}] {field} uses an unknown placeholder '{{{field_name}}}'. Allowed: {allowed}"
                )
            used.add(field_name)
    except ValueError:
        raise TemplateError(
            f"[{section}] {field} has a stray curly bracket. Use {{{{ or }}}} for a literal one"
        )
    return used


def _clean(value: str, limit: int) -> str:
    """One line, no control characters (so nothing can break an email header)."""
    return _CONTROL_CHARS.sub(" ", value).strip()[:limit]


def render(
    template: Template,
    *,
    customer_name: str,
    company_name: str,
    review_link: str,
    unsubscribe_link: str,
) -> RenderedEmail:
    values = {
        "customer_name": _clean(customer_name, 100) or "there",
        "company_name": _clean(company_name, 100),
        "review_link": _clean(review_link, 500),
        "unsubscribe_link": _clean(unsubscribe_link, 500),
    }
    subject = _clean(template.subject.format(**values), 200)
    text = template.body.format(**values).strip() + "\n"
    return RenderedEmail(subject=subject, text=text, html=to_html(text))


def to_html(text: str) -> str:
    """A simple HTML version of the plain text: escaped, with links made clickable."""
    safe = html.escape(text, quote=False)
    linked = _URL.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', safe)
    paragraphs = [p.replace("\n", "<br>\n") for p in linked.strip().split("\n\n") if p.strip()]
    body = "\n".join(f"<p>{p}</p>" for p in paragraphs)
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.5;color:#222">'
        f"{body}</div>"
    )
