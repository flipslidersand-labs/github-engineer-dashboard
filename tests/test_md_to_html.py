"""index.html の mdToHtml を node で取り出して検証する(node が無ければ skip)。"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"


def _md_to_html(md: str) -> str:
    src = INDEX.read_text(encoding="utf-8")
    m = re.search(r"^function mdToHtml\(md\) \{.*?^\}", src, re.S | re.M)
    assert m, "mdToHtml not found"
    script = m.group(0) + f"\nprocess.stdout.write(mdToHtml({json.dumps(md)}));"
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    return r.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_two_lists_separated_by_headings_become_two_uls():
    md = "## Findings\n- a\n- b\n\n## Verdict\n- c\n- d\n"
    html = _md_to_html(md)
    assert html.count("<ul>") == 2
    assert html.count("</ul>") == 2
    assert re.search(r"</ul>\s*<h2>Verdict</h2>\s*<ul>", html)
    assert "<p></ul>" not in html
