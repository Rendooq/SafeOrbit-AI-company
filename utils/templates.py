"""Cached, autoescaped server rendering; no frontend build or network dependency."""
import os
from functools import lru_cache
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from utils.request_security import protect_forms

ROOT = Path(__file__).resolve().parents[1]
environment = Environment(
    loader=FileSystemLoader(ROOT / "templates"),
    autoescape=select_autoescape(["html", "xml"]),
    auto_reload=os.getenv("ENVIRONMENT", "").lower() not in {"production", "prod"},
    trim_blocks=True,
    lstrip_blocks=True,
)


BRAND_ICON_URL = "/static/v2/brand.svg"


def with_site_chrome(page: str) -> str:
    """Apply the shared favicon and theme to a complete HTML document."""
    if "</head>" not in page:
        return page
    if 'rel="icon"' not in page:
        page = page.replace("</head>", f'<link rel="icon" href="{BRAND_ICON_URL}" type="image/svg+xml"></head>', 1)
    if "/static/v2/theme-init.js" not in page:
        # Set the theme before paint and load the final colors after feature CSS.
        page = page.replace("<head>", '<head><script src="/static/v2/theme-init.js?v=readability-2"></script>', 1)
        page = page.replace(
            "</head>",
            '<link rel="stylesheet" href="/static/v2/theme.css?v=mobile-contrast-1">'
            '<script src="/static/v2/theme.js?v=sale-locales2" defer></script></head>',
            1,
        )
    return page


def render_template(name: str, **context) -> str:
    page = environment.get_template(name).render(**context)
    return protect_forms(with_site_chrome(page))


def login_html(**context) -> str:
    return render_template("auth/login.html", **context)
