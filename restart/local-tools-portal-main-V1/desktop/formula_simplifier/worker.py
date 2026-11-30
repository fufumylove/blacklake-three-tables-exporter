from __future__ import annotations

from pathlib import Path
import sys
import traceback


def write_status(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-16-le")


def main() -> int:
    if len(sys.argv) != 4:
        return 2
    source = Path(sys.argv[1])
    output = Path(sys.argv[2])
    status = Path(sys.argv[3])
    try:
        from formula_simplifier import simplify_formula_workbook

        result = simplify_formula_workbook(source, source_name=source.name)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(result.workbook_bytes)
        write_status(
            status,
            "处理完成。\r\n\r\n"
            f"保留主料行：{result.main_material_rows}\r\n"
            f"删除多余主料行：{result.removed_main_rows}\r\n\r\n"
            f"文件已保存到：\r\n{output}",
        )
        return 0
    except Exception as exc:
        message = str(exc).strip() or "处理 Excel 文件时发生未知错误。"
        write_status(status, "处理失败。\r\n\r\n" + message)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
