"""The documentation: every relative link, anchor and picture exists, and both languages lead to each other."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGES = sorted([*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")])
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)\)|<(?:img|a)\s[^>]*?(?:src|href)=\"([^\"]+)\"")


def text_of(page: Path) -> str:
    """Without code, in which brackets mean something else."""
    return re.sub(r"`[^`\n]*`", "", re.sub(r"^ *```.*?^ *```", "", page.read_text(encoding="utf-8"), flags=re.S | re.M))


def anchors(page: Path) -> set[str]:
    raw = page.read_text(encoding="utf-8")
    found, seen = set(re.findall(r"<a (?:name|id)=\"([^\"]+)\"", raw)), {}
    for title in re.findall(r"^#{1,6} +(.+?)\s*$", re.sub(r"^ *```.*?^ *```", "", raw, flags=re.S | re.M), re.M):
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
        slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")  # as GitHub makes them
        seen[slug] = seen.get(slug, -1) + 1
        found.add(f"{slug}-{seen[slug]}" if seen[slug] else slug)
    return found


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_links_lead_somewhere(page):
    broken = []
    for target in ("".join(pair) for pair in LINK.findall(text_of(page))):
        if re.match(r"[a-z]+:", target):
            continue
        name, _, anchor = target.partition("#")
        there = (page.parent / name).resolve() if name else page
        if not there.is_relative_to(ROOT) or not there.exists() or anchor and anchor not in anchors(there):
            broken.append(target)
    assert not broken


def test_both_languages_lead_to_each_other():
    pairs = [(ROOT / "README.md", ROOT / "README.zh-CN.md")]
    pairs += [(page, page.with_name(page.name.replace(".en.md", ".zh-CN.md"))) for page in PAGES if page.name.endswith(".en.md")]
    assert len(pairs) > 1
    for one, other in pairs:
        top = [page.read_text(encoding="utf-8")[:1500] for page in (one, other)]
        assert f"({other.name})" in top[0] and f"({one.name})" in top[1], one.name
