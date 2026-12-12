from __future__ import annotations

from pathlib import Path

import pytest

SAMPLE_JATS = """<?xml version="1.0" encoding="utf-8"?>
<article article-type="research-article" xml:lang="en"
 xmlns:mml="http://www.w3.org/1998/Math/MathML"
 xmlns:xlink="http://www.w3.org/1999/xlink">
 <front><journal-meta><publisher><publisher-name>PLOS</publisher-name></publisher></journal-meta>
 <article-meta><article-id pub-id-type="doi">10.1371/journal.pone.0362515</article-id>
 <title-group><article-title>Time-varying vehicle routing problem</article-title></title-group>
 <contrib-group><contrib contrib-type="author"><name><surname>Wang</surname>
 <given-names>Xiangyue</given-names></name></contrib></contrib-group>
 <counts><fig-count count="1"/><table-count count="2"/></counts></article-meta></front>
 <body><sec id="sec008"><title>3.2. Path flexibility</title>
 <p>Path flexibility preserves prose with <inline-formula id="eq1"><alternatives>
 <mml:math><mml:mi>ε</mml:mi><mml:mo>&lt;</mml:mo><mml:mn>1</mml:mn></mml:math>
 </alternatives></inline-formula> and <xref ref-type="fig" rid="pone.0362515.g003">Fig 3</xref>.</p>
 <fig id="pone.0362515.g003"><label>Fig 3</label><caption><title>Speed and distance.</title></caption>
 <graphic xlink:href="info:doi/10.1371/journal.pone.0362515.g003" mimetype="image"/></fig>
 <table-wrap id="pone.0362515.t001"><label>Table 1</label><caption><title>Parameters and their meaning.</title></caption>
 <table><tbody><tr><td>v</td><td>Average speed.</td></tr></tbody></table></table-wrap>
 <table-wrap id="pone.0362515.t002"><label>Table 2</label><caption><title>Pseudo code for calculating travel time.</title></caption>
 <table><tbody><tr><td>1:</td><td>Compute distance.</td></tr><tr><td>2:</td><td>Return time.</td></tr></tbody></table></table-wrap>
 </sec></body></article>"""


@pytest.fixture
def jats_path(tmp_path: Path) -> Path:
    path = tmp_path / "sample.xml"
    path.write_text(SAMPLE_JATS, encoding="utf-8")
    return path
