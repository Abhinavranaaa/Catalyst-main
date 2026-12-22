"""Depth-first traversal helpers shared by CDF-04 and CDF-05.

These are lenient: they don't validate, they just descend into whatever
nested bodies a block happens to have (table cells, list/sequence items,
statement bodies), skipping anything that isn't shaped the way it should
be rather than raising.
"""


def walk(doc):
    """Yield (path, block) for every block in `doc`, depth-first,
    descending into every nested body."""
    blocks = doc.get("blocks", []) if isinstance(doc, dict) else []
    if not isinstance(blocks, list):
        return
    for i, block in enumerate(blocks):
        yield from _walk_block(block, f"blocks[{i}]")


def _walk_block(block, path):
    if not isinstance(block, dict):
        return
    yield path, block

    t = block.get("t")
    if t in ("list", "sequence"):
        items = block.get("items", [])
        if isinstance(items, list):
            for i, item in enumerate(items):
                if not isinstance(item, list):
                    continue
                item_path = f"{path}.items[{i}]"
                for j, child in enumerate(item):
                    yield from _walk_block(child, f"{item_path}[{j}]")
    elif t == "statements":
        items = block.get("items", [])
        if isinstance(items, list):
            for i, stmt in enumerate(items):
                if not isinstance(stmt, dict):
                    continue
                stmt_path = f"{path}.items[{i}]"
                body = stmt.get("body", [])
                if isinstance(body, list):
                    for j, child in enumerate(body):
                        yield from _walk_block(child, f"{stmt_path}.body[{j}]")
    elif t == "table":
        cells = block.get("cells", [])
        if isinstance(cells, list):
            for i, cell in enumerate(cells):
                if not isinstance(cell, dict):
                    continue
                cell_path = f"{path}.cells[{i}]"
                body = cell.get("body", [])
                if isinstance(body, list):
                    for j, child in enumerate(body):
                        yield from _walk_block(child, f"{cell_path}.body[{j}]")


def _iter_block_text(block):
    if not isinstance(block, dict):
        return
    t = block.get("t")
    if t in ("text", "latex", "code"):
        value = block.get("value")
        if isinstance(value, str):
            yield value
    elif t in ("list", "sequence"):
        items = block.get("items", [])
        if isinstance(items, list):
            for item in items:
                if isinstance(item, list):
                    for child in item:
                        yield from _iter_block_text(child)
    elif t == "statements":
        items = block.get("items", [])
        if isinstance(items, list):
            for stmt in items:
                if not isinstance(stmt, dict):
                    continue
                label = stmt.get("label")
                if isinstance(label, str):
                    yield label
                body = stmt.get("body", [])
                if isinstance(body, list):
                    for child in body:
                        yield from _iter_block_text(child)
    elif t == "table":
        caption = block.get("caption")
        if isinstance(caption, str):
            yield caption
        cells = block.get("cells", [])
        if isinstance(cells, list):
            for cell in cells:
                if not isinstance(cell, dict):
                    continue
                body = cell.get("body", [])
                if isinstance(body, list):
                    for child in body:
                        yield from _iter_block_text(child)


def collect_text(doc):
    """All human-visible text in document order: text.value, latex.value,
    code.value, labels, table captions, cell bodies. Excludes alt and
    fallback."""
    blocks = doc.get("blocks", []) if isinstance(doc, dict) else []
    parts = []
    if isinstance(blocks, list):
        for block in blocks:
            parts.extend(_iter_block_text(block))
    return "\n".join(parts)


def collect_asset_ids(doc):
    """Every image.asset in the document."""
    ids = set()
    for _, block in walk(doc):
        if block.get("t") == "image":
            asset = block.get("asset")
            if isinstance(asset, str):
                ids.add(asset)
    return ids
