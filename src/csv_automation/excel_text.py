"""Excelのセル文字列長の共通判定。"""

MAX_CELL_TEXT = 32_767


def exceeds_cell_text_limit(value: str) -> bool:
    # Count surrogates here so the caller can report them as forbidden characters.
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2 > MAX_CELL_TEXT
