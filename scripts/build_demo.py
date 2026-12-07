"""Build the static demo site: the real dashboard plus recorded data, for any static host.

    python scripts/build_demo.py site/

Copies src/localrouter/web unchanged apart from the HTML, whose root-relative links become
relative (so the site works under a sub-path such as GitHub Pages' /localrouter/), and whose
server-side placeholders are filled for the demo. demo/demo.js then answers the API calls.
"""

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "src" / "localrouter" / "web"
DEMO = ROOT / "demo"


def page(text):
    text = (
        text.replace("<!-- auth-label -->", "Public demo · synthetic data")
        .replace(
            "<!-- sign-out -->",
            '<a href="https://github.com/nikhil1231/localrouter" class="sign-out">GitHub</a>',
        )
        .replace(
            "<!-- extra-script -->",
            '<link rel="stylesheet" href="demo.css" />\n    <script src="demo.js"></script>',
        )
        .replace(
            "<!-- touch-icon -->", '<link rel="apple-touch-icon" href="assets/icon-180.png" />'
        )
        .replace('"/assets/', '"assets/')
        .replace('href="/routing"', 'href="routing.html"')
        .replace('href="/#', 'href="index.html#')
        .replace('href="/"', 'href="index.html"')
    )
    left = re.findall(r'(?:href|src)="/[^"]*"', text)
    if left or "<!-- " in text.split("<body")[0].split("<title>")[1]:
        raise SystemExit(f"Unconverted root-relative links or placeholders: {left}")
    return text


def main(out):
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(WEB, out / "assets", ignore=shutil.ignore_patterns("*.html"))
    for name in ("index.html", "routing.html"):
        (out / name).write_text(page((WEB / name).read_text()))
    for name in ("demo.js", "demo.css", "router.mjs"):
        shutil.copy(DEMO / name, out / name)
    shutil.copytree(DEMO / "fixtures", out / "fixtures")
    (out / ".nojekyll").write_text("")
    print(f"Built the demo in {out}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "site")
