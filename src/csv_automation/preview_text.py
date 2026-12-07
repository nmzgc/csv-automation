"""GUI向けのサンプル値を一定の長さに制限する。"""

PREVIEW_CELL_CHARS = 120


def display_cell(value: str) -> str:
    prefix = value[:PREVIEW_CELL_CHARS]
    text = prefix.replace("\r", "␍").replace("\n", "␊").replace("\t", "⇥")
    return text + "…" if len(value) > PREVIEW_CELL_CHARS else text
