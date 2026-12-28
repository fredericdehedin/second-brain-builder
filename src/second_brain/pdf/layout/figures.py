"""Find pictures and diagrams, including the labels that belong to them."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from itertools import combinations

from second_brain.pdf.core.geometry import bounds, contains_center, overlaps
from second_brain.pdf.core.model import Drawing, Figure, Line, Page, Rect
from second_brain.pdf.core.profile import Profile

BACKGROUND_SHARE = 0.85  # larger shapes are the background of the page
RULER_SHARE = 0.8  # wider horizontal lines are rulers
FLAT = 3  # lower shapes are lines
WHITE = 0.97
MIN_IMAGE_SIDE = 12
MIN_PICTURE_SIDE = 16
MIN_DRAWING_WIDTH, MIN_DRAWING_HEIGHT = 30, 20
NEIGHBOUR_GAP = 30  # parts of one diagram can be this far apart
MAX_LABEL_WIDTH = 0.25  # share of the page width
LABEL_ROUNDS = 3  # every label can bring further labels within reach

CAPTION = re.compile(r"(Fig|Abb|Tab)")


@dataclass(eq=False)
class Shape:
    rect: Rect
    image: bool = False
    simple: bool = False  # plain box or straight line
    solid: bool = False  # box or picture that can hold text


@dataclass(eq=False)
class ShapeGroup:
    """Shapes that form one figure."""

    rect: Rect
    shapes: list[Shape]
    whole: bool = False  # a rebuilt diagram, which owns all text inside

    @property
    def drawn(self) -> bool:
        return any(not shape.image for shape in self.shapes)


def find_figures(
    page: Page, drawings: list[Drawing], title: list[Line], profile: Profile, body_size: float
) -> tuple[list[Figure], list[Line]]:
    """Return the figures and the lines of the page that are not part of them."""
    shapes = image_shapes(page) + drawing_shapes(page, drawings)
    groups, loose = classify([make_group(g) for g in cluster(shapes, profile.cluster_gap)])
    if profile.joins_loose_shapes:
        groups = join_loose(groups, loose, page)
    groups = join_neighbours(groups, page, title)

    free = [line for line in page.lines if line not in title]
    figures = []
    for group in groups:
        figure, free = absorb_labels(group, free, page, profile, body_size)
        figures.append(figure)
    figures = [trim(figure, page, title) for figure in merge_overlapping(figures)]

    remaining = {*title, *free}
    return figures, [line for line in page.lines if line in remaining]


# --- shapes -------------------------------------------------------------------


def image_shapes(page: Page) -> list[Shape]:
    shapes = []
    for image in page.images:
        rect = image.rect & page.rect
        if rect.is_empty or min(rect.width, rect.height) < MIN_IMAGE_SIDE:
            continue
        if rect.get_area() > BACKGROUND_SHARE * page.rect.get_area() and len(page.lines) > 5:
            continue  # background picture
        shapes.append(Shape(rect, image=True, solid=True))
    return shapes


def drawing_shapes(page: Page, drawings: list[Drawing]) -> list[Shape]:
    shapes = []
    for drawing in drawings:
        rect = clip_to_page(drawing["rect"], page.rect)
        if not is_visible(drawing) or rect is None or is_decoration(rect, page):
            continue
        flat = rect.height < FLAT
        kinds = [item[0] for item in drawing["items"]]
        box = kinds in (["re"], ["qu"]) or (set(kinds) == {"l"} and len(kinds) <= 5)
        closed = box and kinds != ["l"] and rect.width > 8 and rect.height > 8
        filled = drawing.get("fill") is not None
        shapes.append(Shape(rect, simple=box, solid=closed or (filled and not flat)))
    return shapes


def is_white(color: tuple[float, ...] | None) -> bool:
    return color is None or min(color) > WHITE


def is_visible(drawing: Drawing) -> bool:
    stroked = drawing.get("color") is not None and "s" in drawing["type"]
    return not is_white(drawing.get("fill")) or (stroked and not is_white(drawing["color"]))


def clip_to_page(rect: Rect, page: Rect) -> Rect | None:
    """Unlike `Rect.__and__`, this keeps lines without width or height."""
    clipped = Rect(
        max(rect.x0, 0), max(rect.y0, 0), min(rect.x1, page.width), min(rect.y1, page.height)
    )
    return None if clipped.x1 < clipped.x0 or clipped.y1 < clipped.y0 else clipped


def is_decoration(rect: Rect, page: Page) -> bool:
    """True for backgrounds, rulers across the page and underlines."""
    if rect.get_area() > BACKGROUND_SHARE * page.rect.get_area():
        return True
    if rect.height >= FLAT:
        return False
    return rect.width > RULER_SHARE * page.rect.width or any(
        underlines(rect, line.rect) for line in page.lines
    )


def underlines(rect: Rect, text: Rect) -> bool:
    return bool(
        text.x0 - 3 <= rect.x0
        and rect.x1 <= text.x1 + 3
        and text.y0 + text.height / 2 < rect.y0 < text.y1 + 3
    )


# --- groups of shapes ---------------------------------------------------------


def make_group(shapes: list[Shape], whole: bool = False) -> ShapeGroup:
    return ShapeGroup(bounds(shape.rect for shape in shapes), shapes, whole)


def cluster(shapes: list[Shape], gap: float) -> list[list[Shape]]:
    """Group shapes that touch or are less than `gap` apart."""
    groups: list[tuple[Rect, list[Shape]]] = []
    for shape in shapes:
        rect, members = Rect(shape.rect), [shape]
        merged = True
        while merged:
            merged = False
            rest = []
            for other_rect, other in groups:
                if overlaps(rect, other_rect, gap):
                    rect = bounds([rect, other_rect])
                    members += other
                    merged = True
                else:
                    rest.append((other_rect, other))
            groups = rest
        groups.append((rect, members))
    return [members for _, members in groups]


def classify(groups: list[ShapeGroup]) -> tuple[list[ShapeGroup], list[ShapeGroup]]:
    """Separate figures from loose parts such as single arrows and boxes."""
    figures, loose = [], []
    for group in groups:
        width, height = group.rect.width, group.rect.height
        if any(shape.image for shape in group.shapes):
            if min(width, height) >= MIN_PICTURE_SIDE:
                figures.append(group)
        elif is_text_box(group) or width < MIN_DRAWING_WIDTH or height < MIN_DRAWING_HEIGHT:
            loose.append(group)
        else:
            figures.append(group)
    return figures, loose


def is_text_box(group: ShapeGroup) -> bool:
    """True for a frame, a rule or a highlighted passage."""
    distinct = {
        tuple(round(value / 3) for value in (s.rect.x0, s.rect.y0, s.rect.x1, s.rect.y1))
        for s in group.shapes
    }
    return all(shape.simple for shape in group.shapes) and len(distinct) <= 3


def join_loose(figures: list[ShapeGroup], loose: list[ShapeGroup], page: Page) -> list[ShapeGroup]:
    """Rebuild diagrams whose parts are only connected by arrows or labels."""
    figures = list(figures)
    items = [line for line in page.lines if line.marker]
    loose = [
        part for part in loose if not any(contains_center(part.rect, item.rect) for item in items)
    ]
    changed = True
    while changed:
        changed = False
        for part in loose:
            near = [
                figure
                for figure in figures
                if figure.drawn and overlaps(figure.rect, part.rect, NEIGHBOUR_GAP)
            ]
            if near:
                shapes = [shape for figure in near for shape in figure.shapes] + part.shapes
                figures = [figure for figure in figures if figure not in near]
                figures.append(make_group(shapes, whole=True))
                loose.remove(part)
                changed = True
                break
    return figures


def join_neighbours(groups: list[ShapeGroup], page: Page, title: list[Line]) -> list[ShapeGroup]:
    """Merge drawings that stand close together with no body text between."""
    groups = list(groups)
    while pair := next(
        ((a, b) for a, b in combinations(groups, 2) if are_neighbours(a, b, page, title)), None
    ):
        a, b = pair
        groups = [group for group in groups if group not in pair]
        groups.append(make_group(a.shapes + b.shapes, whole=a.whole or b.whole))
    return groups


def are_neighbours(a: ShapeGroup, b: ShapeGroup, page: Page, title: list[Line]) -> bool:
    if not overlaps(a.rect, b.rect, NEIGHBOUR_GAP) or not (a.drawn or b.drawn):
        return False
    both = bounds([a.rect, b.rect])
    between = [
        line
        for line in page.lines
        if overlaps(both, line.rect)
        and not contains_center(a.rect, line.rect)
        and not contains_center(b.rect, line.rect)
    ]
    return not any(
        line.rect.width > 0.3 * page.rect.width
        or line.marker
        or line in title
        or CAPTION.match(line.text)
        for line in between
    )


# --- text in figures ----------------------------------------------------------


def absorb_labels(
    group: ShapeGroup, free: list[Line], page: Page, profile: Profile, body_size: float
) -> tuple[Figure, list[Line]]:
    """Move the text that belongs to a figure from the page to the figure."""
    solids = [shape.rect for shape in group.shapes if shape.solid]
    page_width = page.rect.width

    def is_near(line: Line, rect: Rect) -> bool:
        return (
            group.drawn
            and overlaps(rect, line.rect, profile.label_reach)
            and line.rect.width < MAX_LABEL_WIDTH * page_width
            and line.size < profile.max_label_size * body_size
            and not CAPTION.match(line.text)
        )

    def is_caption(line: Line, rect: Rect) -> bool:
        center_offset = line.rect.x0 + line.rect.x1 - group.rect.x0 - group.rect.x1
        return (
            profile.has_picture_captions
            and not group.drawn
            and not line.marker
            and line.rect.width < 0.2 * page_width
            and abs(center_offset) < 40
            and -8 < line.rect.y0 - rect.y1 < 20
        )

    def belongs(line: Line, rect: Rect) -> bool:
        if is_caption(line, rect) or any(contains_center(solid, line.rect) for solid in solids):
            return True
        inside = contains_center(rect, line.rect)
        if inside and group.whole:
            return True
        is_list_item = line.marker and line.horizontal
        return not is_list_item and (inside or is_near(line, rect))

    figure = Figure(group.rect)
    for _ in range(LABEL_ROUNDS):
        labels = [line for line in free if belongs(line, figure.rect)]
        if not labels:
            break
        absorbed = set(labels)
        free = [line for line in free if line not in absorbed]
        rect = bounds([figure.rect, *(line.rect for line in labels)])
        figure = Figure(rect, figure.lines + labels)
    return figure, free


def merge_overlapping(figures: list[Figure]) -> list[Figure]:
    """Labels may have made figures grow into each other."""
    figures = list(figures)
    while pair := next(
        ((a, b) for a, b in combinations(figures, 2) if overlaps(a.rect, b.rect)), None
    ):
        a, b = pair
        figures[figures.index(a)] = Figure(bounds([a.rect, b.rect]), a.lines + b.lines)
        figures.remove(b)
    return figures


def trim(figure: Figure, page: Page, title: list[Line]) -> Figure:
    """Cut off the slide title and the footer."""
    top, bottom = figure.rect.y0, figure.rect.y1
    if title:
        title_bottom = max(line.rect.y1 for line in title)
        touches_title = any(overlaps(figure.rect, line.rect) for line in title)
        has_text_beside = any(line.rect.y0 < title_bottom for line in figure.lines)
        if top < title_bottom < bottom - 20 and touches_title and not has_text_beside:
            top = title_bottom
    if page.footer_top and top < page.footer_top - 20 < bottom - 20:
        bottom = page.footer_top - 3
    return replace(figure, rect=Rect(figure.rect.x0, top, figure.rect.x1, bottom))
