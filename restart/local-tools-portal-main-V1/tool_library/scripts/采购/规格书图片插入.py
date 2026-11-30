#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

try:
    from openpyxl import load_workbook
    from openpyxl.drawing.image import Image as XLImage
    from openpyxl.drawing.spreadsheet_drawing import (
        AnchorMarker,
        OneCellAnchor,
        XDRPositiveSize2D,
    )
    from openpyxl.utils import get_column_letter, range_boundaries
    from openpyxl.utils.units import pixels_to_EMU, points_to_pixels
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: openpyxl. Install it with `python3 -m pip install openpyxl pillow`."
    ) from exc

try:
    from PIL import Image as PILImage
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: pillow. Install it with `python3 -m pip install openpyxl pillow`."
    ) from exc

try:
    import numpy as np
except ImportError as exc:
    raise SystemExit(
        "Missing dependency: numpy. Install it with `python3 -m pip install numpy`."
    ) from exc

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox
except ImportError:
    tk = None
    filedialog = None
    messagebox = None


SUPPORTED_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp"}
FIXED_IMAGE_SLOTS = {
    "image of product": ("Main Page", "D16", "D16:K16"),
    "image of packaging": ("Main Page", "L16", "L16:V16"),
    "image of product from top view": ("Main Page", "W16", "W16:AI16"),
    "image of product from left view": ("Main Page", "D17", "D17:K17"),
    "image of product right view": ("Main Page", "L17", "L17:V17"),
    "image of product from bottom view": ("Main Page", "W17", "W17:AI17"),
}
VISUAL_PRODUCT_SLOTS = {
    "product": FIXED_IMAGE_SLOTS["image of product"],
    "top_view": FIXED_IMAGE_SLOTS["image of product from top view"],
    "left_view": FIXED_IMAGE_SLOTS["image of product from left view"],
    "right_view": FIXED_IMAGE_SLOTS["image of product right view"],
    "bottom_view": FIXED_IMAGE_SLOTS["image of product from bottom view"],
}


@dataclass
class SelectedInputs:
    workbook_path: Path
    image_paths: list[Path]
    interactive: bool = False


@dataclass
class VisualHole:
    area: int
    center_x: float
    center_y: float
    rel_x: float


@dataclass
class VisualFeatures:
    path: Path
    bbox_ratio: float
    texture: float
    component_area: int
    mid_span_ratio: float
    significant_hole_count: int
    largest_hole_area: int
    largest_hole_area_ratio: float
    largest_hole_rel_x: float | None
    protrusion_balance: float
    side_band_area: int
    side_band_balance: float


def list_workbooks(folder: Path) -> list[Path]:
    return sorted(
        path
        for path in folder.iterdir()
        if path.suffix.lower() == ".xlsx" and not path.name.startswith("~$")
    )


def detect_single_workbook(folder: Path) -> Path:
    workbooks = list_workbooks(folder)
    if not workbooks:
        raise SystemExit(f"No .xlsx workbook found in {folder}")
    if len(workbooks) > 1:
        names = "\n".join(f"  - {path.name}" for path in sorted(workbooks))
        raise SystemExit(
            f"Found multiple workbooks in {folder}. Use --workbook to choose one:\n{names}"
        )
    return workbooks[0]


def supported_images_in_folder(folder: Path) -> list[Path]:
    return sorted(
        path for path in folder.iterdir() if path.suffix.lower() in SUPPORTED_IMAGE_SUFFIXES
    )


def connected_components(mask: np.ndarray) -> list[tuple[np.ndarray, np.ndarray, bool]]:
    height, width = mask.shape
    visited = np.zeros_like(mask, dtype=bool)
    components: list[tuple[np.ndarray, np.ndarray, bool]] = []
    neighbors = ((1, 0), (-1, 0), (0, 1), (0, -1))

    for start_y, start_x in zip(*np.where(mask & ~visited)):
        if visited[start_y, start_x]:
            continue

        queue: deque[tuple[int, int]] = deque([(int(start_y), int(start_x))])
        visited[start_y, start_x] = True
        ys: list[int] = []
        xs: list[int] = []
        touches_border = False

        while queue:
            current_y, current_x = queue.popleft()
            ys.append(current_y)
            xs.append(current_x)
            if (
                current_y == 0
                or current_y == height - 1
                or current_x == 0
                or current_x == width - 1
            ):
                touches_border = True

            for delta_y, delta_x in neighbors:
                next_y = current_y + delta_y
                next_x = current_x + delta_x
                if not (0 <= next_y < height and 0 <= next_x < width):
                    continue
                if visited[next_y, next_x] or not mask[next_y, next_x]:
                    continue
                visited[next_y, next_x] = True
                queue.append((next_y, next_x))

        components.append((np.asarray(ys), np.asarray(xs), touches_border))

    return components


def fit_background_plane(arr: np.ndarray, border: int) -> tuple[np.ndarray, np.ndarray]:
    height, width, _ = arr.shape
    y_coords, x_coords = np.mgrid[0:height, 0:width]
    edge_mask = np.zeros((height, width), dtype=bool)
    edge_mask[:border, :] = True
    edge_mask[-border:, :] = True
    edge_mask[:, :border] = True
    edge_mask[:, -border:] = True

    edge_design = np.stack(
        [np.ones(edge_mask.sum()), x_coords[edge_mask], y_coords[edge_mask]], axis=1
    )
    full_design = np.stack(
        [np.ones(height * width), x_coords.ravel(), y_coords.ravel()],
        axis=1,
    )
    background = np.zeros_like(arr, dtype=float)

    for channel in range(3):
        coefficients, *_ = np.linalg.lstsq(
            edge_design,
            arr[:, :, channel][edge_mask],
            rcond=None,
        )
        background[:, :, channel] = (full_design @ coefficients).reshape(height, width)

    return background, edge_mask


def best_product_mask(arr: np.ndarray) -> np.ndarray:
    height, width, _ = arr.shape
    border = max(8, min(height, width) // 20)
    background, edge_mask = fit_background_plane(arr, border)
    residual = np.sqrt(((arr - background) ** 2).sum(axis=2))
    threshold = float(np.quantile(residual[edge_mask], 0.985) + 4)
    candidate_mask = residual > threshold

    min_area = height * width * 0.002
    best_mask = np.zeros((height, width), dtype=bool)
    best_score = None

    for ys, xs, _ in connected_components(candidate_mask):
        area = int(len(xs))
        if area < min_area:
            continue
        center_y = float(ys.mean())
        center_x = float(xs.mean())
        score = (
            ((center_y - height / 2) ** 2 + (center_x - width / 2) ** 2) ** 0.5
            - area * 0.01
        )
        if best_score is None or score < best_score:
            best_score = score
            best_mask[:] = False
            best_mask[ys, xs] = True

    if not best_mask.any():
        raise SystemExit("未能从图片中识别出产品主体，请换更清晰的图片再试。")

    return best_mask


def residual_foreground_mask(arr: np.ndarray) -> np.ndarray:
    height, width, _ = arr.shape
    border = max(8, min(height, width) // 20)
    background, edge_mask = fit_background_plane(arr, border)
    residual = np.sqrt(((arr - background) ** 2).sum(axis=2))
    threshold = float(np.quantile(residual[edge_mask], 0.985) + 4)
    return residual > threshold


def row_span(mask: np.ndarray, row_index: int) -> tuple[int, int] | None:
    xs = np.where(mask[row_index])[0]
    if xs.size == 0:
        return None
    return int(xs.min()), int(xs.max())


def extract_visual_features(image_path: Path) -> VisualFeatures:
    with PILImage.open(image_path) as image:
        rgb_image = image.convert("RGB")
        scale = 512 / max(rgb_image.size)
        resized_image = rgb_image.resize(
            (
                max(1, int(rgb_image.size[0] * scale)),
                max(1, int(rgb_image.size[1] * scale)),
            )
        )

    arr = np.asarray(resized_image).astype(float)
    residual_mask = residual_foreground_mask(arr)
    mask = best_product_mask(arr)
    ys, xs = np.where(mask)
    min_y, max_y = int(ys.min()), int(ys.max())
    min_x, max_x = int(xs.min()), int(xs.max())
    bbox_height = max_y - min_y + 1
    bbox_width = max_x - min_x + 1
    component_area = int(mask.sum())
    bbox_center_x = (min_x + max_x) / 2

    gray = arr.mean(axis=2)
    gradient_y = np.abs(np.diff(gray, axis=0))[:, :-1]
    gradient_x = np.abs(np.diff(gray, axis=1))[:-1, :]
    texture_map = gradient_y + gradient_x
    texture_mask = mask[:-1, :-1]
    texture = float(texture_map[texture_mask].mean()) if texture_mask.any() else 0.0

    crop = mask[min_y : max_y + 1, min_x : max_x + 1]
    inverted_crop = ~crop
    hole_candidates: list[VisualHole] = []
    for hole_ys, hole_xs, touches_border in connected_components(inverted_crop):
        area = int(len(hole_xs))
        if touches_border or area <= component_area * 0.005:
            continue
        center_x = float(hole_xs.mean() + min_x)
        center_y = float(hole_ys.mean() + min_y)
        hole_candidates.append(
            VisualHole(
                area=area,
                center_x=center_x,
                center_y=center_y,
                rel_x=(center_x - bbox_center_x) / max(bbox_width, 1),
            )
        )

    significant_holes = [hole for hole in hole_candidates if hole.area > component_area * 0.02]
    largest_hole = max(significant_holes, key=lambda hole: hole.area, default=None)

    middle_row = min(mask.shape[0] - 1, int(min_y + bbox_height * 0.45))
    middle_span = row_span(mask, middle_row)
    mid_span_ratio = (
        (middle_span[1] - middle_span[0] + 1) / max(bbox_width, 1)
        if middle_span is not None
        else 0.0
    )

    upper_row = min(mask.shape[0] - 1, int(min_y + bbox_height * 0.45))
    body_row = min(mask.shape[0] - 1, int(min_y + bbox_height * 0.72))
    upper_span = row_span(mask, upper_row)
    body_span = row_span(mask, body_row)
    protrusion_balance = 0.0
    if upper_span is not None and body_span is not None:
        left_extension = max(0, body_span[0] - upper_span[0])
        right_extension = max(0, upper_span[1] - body_span[1])
        protrusion_balance = float(right_extension - left_extension)

    image_height, image_width = residual_mask.shape
    y_coords, x_coords = np.mgrid[0:image_height, 0:image_width]
    horizontal_center = image_width / 2
    side_band = (y_coords > image_height * 0.35) & (y_coords < image_height * 0.70)
    left_band = residual_mask & side_band & (x_coords < horizontal_center)
    right_band = residual_mask & side_band & (x_coords > horizontal_center)
    side_band_area = int((residual_mask & side_band).sum())
    side_band_balance = float(
        ((x_coords - horizontal_center) * right_band).sum()
        - ((horizontal_center - x_coords) * left_band).sum()
    )

    return VisualFeatures(
        path=image_path,
        bbox_ratio=bbox_width / max(bbox_height, 1),
        texture=texture,
        component_area=component_area,
        mid_span_ratio=mid_span_ratio,
        significant_hole_count=len(significant_holes),
        largest_hole_area=largest_hole.area if largest_hole else 0,
        largest_hole_area_ratio=(
            largest_hole.area / component_area if largest_hole else 0.0
        ),
        largest_hole_rel_x=largest_hole.rel_x if largest_hole else None,
        protrusion_balance=protrusion_balance,
        side_band_area=side_band_area,
        side_band_balance=side_band_balance,
    )


def classify_images_visually(image_paths: list[Path]) -> tuple[dict[str, Path], list[VisualFeatures]]:
    if len(image_paths) != 5:
        raise SystemExit(
            f"纯视觉识别模式当前需要正好 5 张产品图，你这次选择了 {len(image_paths)} 张。"
        )

    features = [extract_visual_features(path.resolve()) for path in image_paths]
    flat_candidates = sorted(features, key=lambda item: item.bbox_ratio)[:2]
    top_feature = max(
        flat_candidates,
        key=lambda item: (
            item.texture + item.largest_hole_area_ratio * 100 + item.significant_hole_count * 2
        ),
    )
    bottom_feature = next(item for item in flat_candidates if item.path != top_feature.path)

    side_candidates = [item for item in features if item.path not in {top_feature.path, bottom_feature.path}]
    front_feature = min(side_candidates, key=lambda item: item.side_band_area)
    handle_side_features = [item for item in side_candidates if item.path != front_feature.path]

    left_feature = min(handle_side_features, key=lambda item: item.side_band_balance)
    right_feature = max(handle_side_features, key=lambda item: item.side_band_balance)

    assignments = {
        "product": front_feature.path,
        "top_view": top_feature.path,
        "left_view": left_feature.path,
        "right_view": right_feature.path,
        "bottom_view": bottom_feature.path,
    }
    return assignments, features


def column_width_to_pixels(width: float | None) -> int:
    width = 8.43 if width is None else width
    if width < 1:
        return int(width * 12 + 0.5)
    return int(width * 7 + 5)


def merged_bounds_for_cell(ws, cell) -> tuple[int, int, int, int]:
    for merged_range in ws.merged_cells.ranges:
        if cell.coordinate in merged_range:
            return range_boundaries(str(merged_range))
    return cell.column, cell.row, cell.column, cell.row


def region_size_pixels(ws, min_col: int, min_row: int, max_col: int, max_row: int) -> tuple[int, int]:
    width = 0
    for col_idx in range(min_col, max_col + 1):
        column_letter = get_column_letter(col_idx)
        width += column_width_to_pixels(ws.column_dimensions[column_letter].width)

    height = 0
    for row_idx in range(min_row, max_row + 1):
        row_height = ws.row_dimensions[row_idx].height or 15
        height += int(points_to_pixels(row_height))

    return width, height


def marker_from_region_offset(
    ws,
    min_col: int,
    min_row: int,
    max_col: int,
    max_row: int,
    offset_x_px: int,
    offset_y_px: int,
) -> AnchorMarker:
    col_idx = min_col
    remaining_x = offset_x_px
    while col_idx <= max_col:
        current_col_width_px = column_width_to_pixels(
            ws.column_dimensions[get_column_letter(col_idx)].width
        )
        if remaining_x < current_col_width_px:
            break
        remaining_x -= current_col_width_px
        col_idx += 1

    if col_idx > max_col:
        col_idx = max_col
        remaining_x = column_width_to_pixels(ws.column_dimensions[get_column_letter(col_idx)].width)

    row_idx = min_row
    remaining_y = offset_y_px
    while row_idx <= max_row:
        current_row_height_px = int(points_to_pixels(ws.row_dimensions[row_idx].height or 15))
        if remaining_y < current_row_height_px:
            break
        remaining_y -= current_row_height_px
        row_idx += 1

    if row_idx > max_row:
        row_idx = max_row
        remaining_y = int(points_to_pixels(ws.row_dimensions[row_idx].height or 15))

    return AnchorMarker(
        col=col_idx - 1,
        colOff=pixels_to_EMU(remaining_x),
        row=row_idx - 1,
        rowOff=pixels_to_EMU(remaining_y),
    )


def add_centered_image(
    ws,
    cell_ref: str,
    image_path: Path,
    region_ref: str | None = None,
) -> tuple[int, int]:
    cell = ws[cell_ref]
    if region_ref is None:
        min_col, min_row, max_col, max_row = merged_bounds_for_cell(ws, cell)
    else:
        min_col, min_row, max_col, max_row = range_boundaries(region_ref)
    region_width_px, region_height_px = region_size_pixels(ws, min_col, min_row, max_col, max_row)

    with PILImage.open(image_path) as source_image:
        original_width_px, original_height_px = source_image.size

    scale = min(region_width_px / original_width_px, region_height_px / original_height_px)
    target_width_px = max(1, int(original_width_px * scale))
    target_height_px = max(1, int(original_height_px * scale))

    offset_x_px = max(0, (region_width_px - target_width_px) // 2)
    offset_y_px = max(0, (region_height_px - target_height_px) // 2)

    excel_image = XLImage(str(image_path))
    excel_image.width = target_width_px
    excel_image.height = target_height_px
    excel_image.anchor = OneCellAnchor(
        _from=marker_from_region_offset(
            ws,
            min_col=min_col,
            min_row=min_row,
            max_col=max_col,
            max_row=max_row,
            offset_x_px=offset_x_px,
            offset_y_px=offset_y_px,
        ),
        ext=XDRPositiveSize2D(
            cx=pixels_to_EMU(target_width_px),
            cy=pixels_to_EMU(target_height_px),
        ),
    )
    ws.add_image(excel_image)

    cell.value = None
    return target_width_px, target_height_px


def default_output_path(workbook_path: Path) -> Path:
    return workbook_path.with_name(f"{workbook_path.stem}_with_images{workbook_path.suffix}")


def create_tk_root():
    if tk is None:
        raise SystemExit(
            "当前 Python 环境缺少 tkinter，无法弹出选择框。你可以改用命令行参数运行。"
        )

    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    return root


def choose_workbook_from_folder(folder: Path, root) -> Path:
    workbooks = list_workbooks(folder)
    if not workbooks:
        raise SystemExit(f"所选文件夹中没有 Excel 文件：{folder}")
    if len(workbooks) == 1:
        return workbooks[0]

    selected = filedialog.askopenfilename(
        parent=root,
        title="请选择要处理的 Excel 文件",
        initialdir=str(folder),
        filetypes=[("Excel Workbook", "*.xlsx")],
    )
    if not selected:
        raise SystemExit("没有选择 Excel 文件，已取消。")
    return Path(selected).expanduser().resolve()


def choose_inputs_interactively(initialdir: Path) -> SelectedInputs:
    root = create_tk_root()
    try:
        mode = messagebox.askyesnocancel(
            title="选择导入方式",
            message=(
                "点“是”：选择一个包含 Excel 和图片的文件夹。\n"
                "点“否”：先选择一个 Excel，再选择多张图片。\n"
                "点“取消”：退出。"
            ),
            parent=root,
        )

        if mode is None:
            raise SystemExit("已取消。")

        if mode is True:
            folder = filedialog.askdirectory(
                parent=root,
                title="请选择包含 Excel 和图片的文件夹",
                initialdir=str(initialdir),
            )
            if not folder:
                raise SystemExit("没有选择文件夹，已取消。")

            folder_path = Path(folder).expanduser().resolve()
            workbook_path = choose_workbook_from_folder(folder_path, root)
            image_paths = supported_images_in_folder(folder_path)
            return SelectedInputs(
                workbook_path=workbook_path,
                image_paths=image_paths,
                interactive=True,
            )

        workbook = filedialog.askopenfilename(
            parent=root,
            title="请选择 Excel 文件",
            initialdir=str(initialdir),
            filetypes=[("Excel Workbook", "*.xlsx")],
        )
        if not workbook:
            raise SystemExit("没有选择 Excel 文件，已取消。")

        image_paths = filedialog.askopenfilenames(
            parent=root,
            title="请选择要插入的图片",
            initialdir=str(Path(workbook).expanduser().resolve().parent),
            filetypes=[
                ("Image Files", "*.jpg *.jpeg *.png *.bmp"),
                ("JPEG", "*.jpg *.jpeg"),
                ("PNG", "*.png"),
                ("Bitmap", "*.bmp"),
            ],
        )
        if not image_paths:
            raise SystemExit("没有选择图片文件，已取消。")

        return SelectedInputs(
            workbook_path=Path(workbook).expanduser().resolve(),
            image_paths=[Path(path).expanduser().resolve() for path in image_paths],
            interactive=True,
        )
    finally:
        root.destroy()


def resolve_inputs(args: argparse.Namespace) -> SelectedInputs:
    if args.interactive or not any([args.folder, args.workbook, args.images]):
        return choose_inputs_interactively(Path(__file__).resolve().parent)

    if args.folder:
        folder = args.folder.expanduser().resolve()
        workbook_path = (
            args.workbook.expanduser().resolve() if args.workbook else detect_single_workbook(folder)
        )
        image_paths = (
            [path.expanduser().resolve() for path in args.images]
            if args.images
            else supported_images_in_folder(folder)
        )
        return SelectedInputs(workbook_path=workbook_path, image_paths=image_paths)

    if args.images and not args.workbook:
        raise SystemExit("使用 --images 时，请同时提供 --workbook，或者改用 --interactive。")

    workbook_path = args.workbook.expanduser().resolve()
    image_paths = (
        [path.expanduser().resolve() for path in args.images]
        if args.images
        else supported_images_in_folder(workbook_path.parent)
    )
    return SelectedInputs(workbook_path=workbook_path, image_paths=image_paths)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Insert images into matching Excel cells, centered and scaled to fit."
    )
    parser.add_argument(
        "--folder",
        type=Path,
        help="Folder that contains the workbook and image files.",
    )
    parser.add_argument(
        "--workbook",
        type=Path,
        help="Workbook to update.",
    )
    parser.add_argument(
        "--images",
        nargs="+",
        type=Path,
        help="Image files to insert. If omitted, images are collected from the selected folder or workbook folder.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Output workbook path. Defaults to '<original>_with_images.xlsx'.",
    )
    parser.add_argument(
        "--in-place",
        action="store_true",
        help="Overwrite the original workbook instead of writing a new file.",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Open file pickers to choose a folder, or choose one workbook plus multiple images.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    selected = resolve_inputs(args)
    workbook_path = selected.workbook_path
    image_paths = [path.resolve() for path in selected.image_paths]

    if not image_paths:
        print("没有找到可用图片，请检查你选择的文件夹或图片文件。", file=sys.stderr)
        return 1

    if args.in_place:
        output_path = workbook_path
    else:
        output_path = args.output.expanduser().resolve() if args.output else default_output_path(workbook_path)

    assignments, features = classify_images_visually(image_paths)
    workbook = load_workbook(workbook_path)
    placed = []
    seen_paths: set[Path] = set()

    for visual_label, image_path in assignments.items():
        sheet_name, cell_ref, region_ref = VISUAL_PRODUCT_SLOTS[visual_label]
        if sheet_name not in workbook.sheetnames:
            print(f"Worksheet not found: {sheet_name}", file=sys.stderr)
            return 1

        worksheet = workbook[sheet_name]
        size = add_centered_image(
            worksheet,
            cell_ref=cell_ref,
            image_path=image_path,
            region_ref=region_ref,
        )
        placed.append((sheet_name, cell_ref, image_path.name, size))
        seen_paths.add(image_path)

    if not placed:
        print("未能根据图片内容识别出可放置的视角。", file=sys.stderr)
        return 1

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)

    unused_images = sorted(path.name for path in image_paths if path not in seen_paths)

    print(f"Workbook: {workbook_path}")
    print(f"Saved:    {output_path}")
    print(f"Placed:   {len(placed)} image(s)")
    print("Visual classification:")
    for visual_label in ("product", "top_view", "left_view", "right_view", "bottom_view"):
        feature = next(item for item in features if item.path == assignments[visual_label])
        print(
            f"  - {visual_label}: {assignments[visual_label].name} "
            f"(ratio={feature.bbox_ratio:.3f}, texture={feature.texture:.2f}, "
            f"holes={feature.significant_hole_count}, hole_rel_x={feature.largest_hole_rel_x})"
        )
    for sheet_name, cell_ref, image_name, (width_px, height_px) in placed:
        print(f"  - {sheet_name}!{cell_ref} <- {image_name} ({width_px}x{height_px}px)")

    if unused_images:
        print("Images without a matching cell:")
        for image_name in unused_images:
            print(f"  - {image_name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
