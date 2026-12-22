"""The docs site's Sphinx settings. `make docs` builds it into docs/_build/html.

The pages are plain Markdown, so they read on GitHub as well as on the site.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "_ext"), str(HERE.parent)]  # our extension, and the package, which it asks for the triage labels

from stratum_open import __version__  # noqa: E402

project = "Stratum Open"
author = "Anshul Patil"
copyright = "2026, Anshul Patil"
version = release = __version__

extensions = ["myst_parser", "sphinxcontrib.mermaid", "sphinx_copybutton", "stratum_docs"]
exclude_patterns = ["_build"]

myst_enable_extensions = ["colon_fence"]
myst_heading_anchors = 3  # so `page.md#a-heading` works, as it does on GitHub
myst_fence_as_directive = ["mermaid"]  # a ```mermaid block is a diagram here, as it is on GitHub
mermaid_height = "auto"  # the default squeezes a tall diagram into 500px, too small to read

html_theme = "furo"
html_title = "Stratum Open"
html_static_path = ["_static"]
html_css_files = ["docs.css"]
html_theme_options = {
    "source_repository": "https://github.com/stratum-org/stratum-open/",
    "source_branch": "main",
    "source_directory": "docs/",
}
