"""Render the OpenAPI Jinja2 template with language translations and feature flags."""

import csv
from pathlib import Path

import jinja2
from environs import Env

OPENAPI_DIR = Path(__file__).resolve().parent
TEMPLATE_FILE = OPENAPI_DIR / "v2-notifications-api.yaml.j2"
TRANSLATIONS_DIR = OPENAPI_DIR / "translations"


def load_translations(lang: str) -> dict[str, str]:
    """Load a <lang>.csv translation table and return a dict of {english: translated}."""
    csv_path = TRANSLATIONS_DIR / f"{lang}.csv"
    if not csv_path.exists():
        raise FileNotFoundError(
            f"No translation file found for language '{lang}': {csv_path}\n"
            f"Create {csv_path} with columns 'english,french' to add this language."
        )
    table: dict[str, str] = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        next(reader)  # skip header row (english,french)
        for row in reader:
            if len(row) >= 2:
                table[row[0]] = row[1]
    return table


def render(
    lang: str,
    *,
    enable_inline_images: bool | None = None,
    enable_data_rates_notice: bool | None = None,
) -> str:
    """Render the Jinja2 template for *lang* and return the YAML text."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(OPENAPI_DIR)),
        keep_trailing_newline=True,
        trim_blocks=True,
        autoescape=jinja2.select_autoescape(
            enabled_extensions=("html", "xml"),
            default=False,
        ),
        undefined=jinja2.StrictUndefined,
    )

    if lang == "en":
        # English is the base language — t() is a pass-through.
        table: dict[str, str] = {}
    else:
        table = load_translations(lang)

    # t(key) returns the translated string if one exists, otherwise the key
    # itself (graceful fallback: untranslated strings stay in English).
    env.globals["t"] = lambda key: table.get(key, key)

    if enable_inline_images is None:
        enable_inline_images = Env().bool("FF_ENABLE_INLINE_IMAGES", False)
    if enable_data_rates_notice is None:
        enable_data_rates_notice = Env().bool("FF_DATA_RATES_NOTICE", False)

    template = env.get_template(TEMPLATE_FILE.name)
    return template.render(
        enable_inline_images=enable_inline_images,
        enable_data_rates_notice=enable_data_rates_notice,
    )
