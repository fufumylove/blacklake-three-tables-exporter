# -*- coding: utf-8 -*-
"""Small, explicit adapters for Python 3.4 and openpyxl 2.5.14."""
import os
import collections
import collections.abc
from copy import copy
from pathlib import Path as BasePath

# This branch only enables parity tests on a newer build host.
for name in ('Mapping', 'MutableMapping', 'Sequence', 'MutableSequence', 'Iterable', 'Set'):
    if not hasattr(collections, name):
        setattr(collections, name, getattr(collections.abc, name))


class Path(type(BasePath())):
    def mkdir(self, mode=0o777, parents=False, exist_ok=False):
        if parents:
            os.makedirs(str(self), mode=mode, exist_ok=exist_ok)
        else:
            try:
                os.mkdir(str(self), mode)
            except OSError:
                if not exist_ok or not self.is_dir():
                    raise


class MergedCell:
    """2.5 uses empty regular cells for merged interiors; none hold formulas."""
    pass


import openpyxl
from openpyxl.workbook.workbook import Workbook
from openpyxl.worksheet.worksheet import Worksheet
from openpyxl.styles import Border


def preserve_merged_borders(self, merged):
    """Match openpyxl 3.x's merged-edge handling on the 2.5 cell model.

    Border propagation follows openpyxl's MIT-licensed MergedCellRange logic.
    The old 2.5 cleaner discarded the bottom-right cell before reading its edges.
    """
    min_col, min_row, max_col, max_row = merged.bounds
    first = self.cell(row=min_row, column=min_col)
    last = self._cells.get((max_row, max_col))
    if last is not None:
        first.border += Border(right=last.border.right, bottom=last.border.bottom)
    for row in range(min_row, max_row + 1):
        for col in range(min_col, max_col + 1):
            if (row,col) != (min_row,min_col):
                self._cells.pop((row,col),None)
    edges = {
        'top': [(min_row,col) for col in range(min_col,max_col+1)],
        'bottom': [(max_row,col) for col in range(min_col,max_col+1)],
        'left': [(row,min_col) for row in range(min_row,max_row+1)],
        'right': [(row,max_col) for row in range(min_row,max_row+1)],
    }
    for name in ('top','left','right','bottom'):
        side = getattr(first.border,name)
        if side is not None and side.style is None:
            continue
        border = Border(**{name:side})
        for row,col in edges[name]:
            self.cell(row=row,column=col).border += border
    for row in range(min_row,max_row+1):
        for col in range(min_col,max_col+1):
            self.cell(row=row,column=col).protection = copy(first.protection)


Worksheet._clean_merge_range = preserve_merged_borders

original_load_workbook = openpyxl.load_workbook
original_save = Workbook.save


def load_workbook(filename, *args, **kwargs):
    return original_load_workbook(str(filename) if isinstance(filename, BasePath) else filename, *args, **kwargs)


def save_workbook(self, filename):
    return original_save(self, str(filename) if isinstance(filename, BasePath) else filename)


openpyxl.load_workbook = load_workbook
Workbook.save = save_workbook


def writable_cell(worksheet, address):
    # 2.5 has regular Cell instances inside merged ranges; newer versions use
    # MergedCell sentinels. Resolve the same top-left cell in either version.
    for merged_range in worksheet.merged_cells.ranges:
        if address in merged_range:
            return worksheet[str(merged_range).split(':')[0]]
    return worksheet[address]
