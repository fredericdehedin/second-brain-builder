"""Step 6: write the blocks as one Markdown text."""

from __future__ import annotations

from second_brain.pdf.core.model import Block
from second_brain.pdf.core.profile import Profile
from second_brain.pdf.render.blocks import join_page_breaks, keep_lists_together


def render_markdown(blocks: list[Block], title: str, profile: Profile, anchors: set[int]) -> str:
    """Join all blocks; mark the first block of pages that are linked to."""
    if not profile.has_slide_titles:  # text never continues on the next slide
        blocks = join_page_breaks(blocks)
    output = [f"# {title}"]
    previous = None
    missing = set(anchors)
    for block in keep_lists_together(blocks):
        text = render_block(block)
        is_slide_title = profile.has_slide_titles and block.kind == "heading"
        if block.page in missing and not is_slide_title:
            missing.remove(block.page)
            separator = "\n\n" if block.kind in ("table", "figure") else " "
            text += f"{separator}^{profile.unit}-{block.page}"
        is_next_item = block.kind == "item" and previous == "item"
        output.append(("\n" if is_next_item else "\n\n") + text)
        previous = block.kind
    return "".join(output).rstrip() + "\n"


def render_block(block: Block) -> str:
    if block.kind == "heading":
        return f"{'#' * block.level} {block.text}"
    if block.kind == "item":
        return f"{'    ' * block.level}{block.marker} {block.text}"
    return block.text
