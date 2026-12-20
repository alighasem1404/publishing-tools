from asset_migrator.config import ScanConfig
from asset_migrator.context import place_of
from asset_migrator.models import Document
from asset_migrator.scanner import decode_document, scan_document
from conftest import MJ


def places(name, text):
    doc = Document("d1", name, text.encode())
    found = scan_document(doc, ["cdn.midjourney.com"], ScanConfig()).occurrences
    return [place_of(decode_document(doc.data).text, o) for o in found]


def test_place_in_each_format():
    md = places("a.md", f"# One\n\n## The *Keep*\nOld **stone** walls. ![x]({MJ})\nCold [wind](https://a.b/c).\n")[0]
    assert (md.line, md.heading, md.before, md.after) == (4, "The Keep", "One The Keep Old stone walls.", "Cold wind .")
    html = places("a.html", f'<h2 class="q">Gate</h2><p>Here</p><img src="{MJ}" alt="x"><p>There</p>')[0]
    assert (html.heading, html.before, html.after) == ("Gate", "Gate Here", "There")
    assert places("a.json", f'{{"image": "{MJ}", "name": "Vex"}}')[0].line == 1
    ref = places("a.md", f"Before\n\n![Castle][gate] after\n\nEnd\n\n[gate]: {MJ}\n")[0]
    assert (ref.line, ref.before, ref.after) == (3, "Before", "after End")
