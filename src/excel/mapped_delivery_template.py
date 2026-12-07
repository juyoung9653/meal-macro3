"""Placeholder delivery forms: insert repeated rows and retain Excel styles."""
from copy import copy, deepcopy
from dataclasses import dataclass
import re

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.formula import Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils import quote_sheetname
from openpyxl.utils.datetime import to_excel
from openpyxl.worksheet.cell_range import CellRange

TOKEN = re.compile(r"\{([^{}\r\n]+)\}")
KEEP = "__keep_template"
DEFAULTS = {
    "연번": "row_number", "배송순서": "sequence", "학생": "name", "성명": "name", "이름": "name",
    "주소": "full_address", "전체 주소": "full_address", "도로명주소": "road_address",
    "상세주소": "detail_address", "연락처": "mobile_phone", "핸드폰": "mobile_phone",
    "전화번호": "telephone", "비고": "note", "관할동": "jurisdiction",
    "식종 변경 이력": "meal_history", "식종변경 이력": "meal_history",
    "관할동 조인": "jurisdiction_join", "관할동 합치기": "jurisdiction_join",
    "배송일자": "delivery_day", "배송일": "delivery_day", "날짜": "delivery_day",
    "배송담당": "driver_label", "명단제목": "meal_title", "식종": "meal_label",
    "선택식종": "meal_receives", "조식": "receives:breakfast",
    "중식": "receives:lunch", "석식": "receives:dinner",
}


@dataclass(frozen=True)
class DeliveryForm:
    sheet: str
    targets: tuple[str, ...]
    defaults: dict[str, str]
    suggested_row: int
    max_row: int


def read_delivery_form(workbook):
    """Recognize by placeholders; the sheet name and coordinates are free."""
    for ws in workbook:
        targets, counts = {}, {}
        for row in ws:
            count = 0
            for cell in row:
                if cell.data_type == "f" or not isinstance(cell.value, str):
                    continue
                for match in TOKEN.finditer(cell.value):
                    targets.setdefault(match.group(1), None)
                    count += 1
            if count:
                counts[row[0].row] = count
        if targets:
            suggested = max(counts, key=counts.get)  # First row wins ties.
            return DeliveryForm(ws.title, tuple(targets),
                                {key: DEFAULTS.get(key, "") for key in targets}, suggested, ws.max_row)
    return None


def inspect_delivery_form(path):
    workbook = load_workbook(path)
    try:
        return read_delivery_form(workbook)
    finally:
        workbook.close()


def _shift_formula(value, first, delta, sheet):
    """Adjust same-sheet references when inserting rows (including totals)."""
    if not isinstance(value, str) or not value.startswith("=") or not delta:
        return value
    parts = []
    for token in Tokenizer(value).items:
        text = token.value
        if token.type == "OPERAND" and token.subtype == "RANGE":
            prefix, sep, address = text.rpartition("!")
            if not sep or prefix.strip("'").replace("''", "'") == sheet:
                address = address if sep else text
                if ":" in address:
                    left, colon, right = address.rpartition(":")
                    endpoint = re.fullmatch(r"(\$?[A-Z]{1,3}\$?)([1-9][0-9]*)", right)
                    if endpoint and int(endpoint[2]) == first - 1:
                        # Expand a total ending on the sample's last row.
                        right = endpoint[1] + str(int(endpoint[2]) + delta)
                        left = re.sub(r"(\$?[A-Z]{1,3}\$?)([1-9][0-9]*)", lambda m:
                            m[1] + str(int(m[2]) + delta if int(m[2]) >= first else int(m[2])), left)
                        parts.append(prefix + sep + left + colon + right)
                        continue
                address = re.sub(r"(\$?[A-Z]{1,3}\$?)([1-9][0-9]*)", lambda m:
                    m[1] + str(int(m[2]) + delta if int(m[2]) >= first else int(m[2])), address)
                text = prefix + sep + address
        parts.append(text)
    return "=" + "".join(parts)


def _repeat_rows(ws, start, end, count):
    """Duplicate a selected block with its row heights, merges and formulas."""
    height = end - start + 1
    delta = height * (count - 1)
    cells = {(row, col): copy(cell) for (row, col), cell in ws._cells.items()
             if row >= start and not isinstance(cell, MergedCell)}
    dimensions = {row: copy(dim) for row, dim in ws.row_dimensions.items() if row >= start}
    merges = [copy(merged) for merged in ws.merged_cells.ranges if merged.max_row >= start]
    outside_merges = set()
    print_ranges = tuple(ws._print_area.ranges) if ws.print_area else ()
    for merged in merges:
        if merged.min_row < start or merged.min_row <= end < merged.max_row:
            outside = print_ranges and all(merged.min_col > area.max_col or merged.max_col < area.min_col
                                           for area in print_ranges)
            if not outside:
                raise ValueError("복사할 행의 경계에 병합 셀이 걸쳐 있습니다. 병합된 행 전체를 복사 범위로 선택해주세요.")
            outside_merges.add(str(merged))
        ws.unmerge_cells(str(merged))
    for key in list(ws._cells):
        if key[0] >= start:
            del ws._cells[key]
    for row in list(ws.row_dimensions):
        if row >= start:
            del ws.row_dimensions[row]
    for (row, col), source in cells.items():
        destinations = [row + height * index for index in range(count)] if row <= end else [row + delta]
        for destination in destinations:
            target = ws.cell(destination, col)
            value = source.value
            if source.data_type == "f":
                value = (Translator(value, origin=source.coordinate).translate_formula(target.coordinate)
                         if row <= end else _shift_formula(value, end + 1, delta, ws.title))
            target.value, target._style = value, copy(source._style)
            target.data_type = source.data_type
            target.comment = copy(source.comment)
            if source.hyperlink:
                target._hyperlink = copy(source.hyperlink)
                target._hyperlink.ref = target.coordinate
    for row, dimension in dimensions.items():
        destinations = [row + height * index for index in range(count)] if row <= end else [row + delta]
        for destination in destinations:
            ws.row_dimensions[destination] = copy(dimension)
            ws.row_dimensions[destination].index = destination
    for merged in merges:
        if str(merged) in outside_merges:
            merged.max_row += delta
            ws.merge_cells(str(merged))
            continue
        for offset in ([height * index for index in range(count)] if merged.max_row <= end else [delta]):
            shifted = copy(merged)
            shifted.shift(row_shift=offset)
            ws.merge_cells(str(shifted))
    if start > 1:
        for row in ws.iter_rows(max_row=start - 1):
            for cell in row:
                if cell.data_type == "f":
                    cell.value = _shift_formula(cell.value, end + 1, delta, ws.title)
    if ws.print_area:
        areas = []
        for area in ws._print_area.ranges:
            shifted = CellRange(str(area))
            if shifted.min_row > end:
                shifted.min_row += delta
            if shifted.max_row >= start:
                shifted.max_row += delta
            areas.append(str(shifted))
        ws.print_area = areas
    return height


def _trim_blank_tail(ws, body_end):
    """Drop unused template rows, keeping footer content and its merged cells."""
    # Drawing and table layouts need their full anchored range.
    if ws._images or ws._charts or ws.tables:
        return
    last = max([body_end, *(cell.row for cell in ws._cells.values()
                           if cell.value is not None or cell.comment or cell.hyperlink)])
    for merged in ws.merged_cells.ranges:
        anchor = ws.cell(merged.min_row, merged.min_col)
        if anchor.value is not None or anchor.comment or anchor.hyperlink:
            last = max(last, merged.max_row)
    for merged in list(ws.merged_cells.ranges):
        if merged.max_row > last:
            ws.unmerge_cells(str(merged))
            if merged.min_row <= last:
                trimmed = CellRange(str(merged))
                trimmed.max_row = last
                ws.merge_cells(str(trimmed))
    for key in list(ws._cells):
        if key[0] > last:
            del ws._cells[key]
    for row in list(ws.row_dimensions):
        if row > last:
            del ws.row_dimensions[row]
    ws.row_breaks.brk = [item for item in ws.row_breaks.brk if item.id < last]
    if ws.print_area:
        areas = []
        for area in ws._print_area.ranges:
            if area.min_row <= last:
                trimmed = CellRange(str(area))
                trimmed.max_row = min(trimmed.max_row, last)
                areas.append(str(trimmed))
        ws.print_area = areas
    ws._current_row = last


def _write(cell, value, workbook):
    from datetime import date
    if isinstance(value, date):
        # Preserve the template's number format exactly.
        cell.value = to_excel(value, workbook.epoch)
    else:
        cell.value = value if value != "" else None
        if isinstance(value, str) and value:
            cell.data_type = "s"


def region_sheet_name(workbook, region, sheet):
    base = re.sub(r"[\\/\?\*\[\]:\x00-\x1f]", "_", region).strip("'") or "관할동 미지정"
    used = {item.title.casefold() for item in workbook if item is not sheet}
    name = base[:31]
    index = 2
    while name.casefold() in used:
        suffix = f"_{index}"
        name = base[:31 - len(suffix)] + suffix
        index += 1
    return name


def _rename_formula_sheet(ws, original, replacement):
    """Keep explicit references to the form valid after giving each route a sheet."""
    if original == replacement:
        return
    for cell in ws._cells.values():
        if cell.data_type != "f" or not isinstance(cell.value, str) or "!" not in cell.value:
            continue
        tokens = Tokenizer(cell.value).items
        for token in tokens:
            if token.subtype == "RANGE":
                prefix, separator, address = token.value.rpartition("!")
                if separator and prefix.strip("'").replace("''", "'").casefold() == original.casefold():
                    token.value = quote_sheetname(replacement) + "!" + address
        cell.value = "=" + "".join(token.value for token in tokens)


def _table_name(workbook, base):
    index = 2
    while workbook._duplicate_name(f"{base}_{index}"):
        index += 1
    return f"{base}_{index}"


def _fill_mapped_sheet(workbook, ws, data, options, mapping, rows, start, end):
    if not any(TOKEN.search(str(cell.value or "")) for row in ws.iter_rows(min_row=start, max_row=end) for cell in row):
        raise ValueError("복사할 행에 플레이스홀더가 없습니다. 대상자 항목이 들어 있는 행을 선택해주세요.")
    height = _repeat_rows(ws, start, end, len(rows))
    _trim_blank_tail(ws, start + height * len(rows) - 1)
    context = {"delivery_day": data.day, "driver_label": rows[0].driver_label,
               "meal_title": data.meal.value + "명단", "meal_label": data.meal.value,
               "jurisdiction": ", ".join(dict.fromkeys(row.values.get("jurisdiction", "") for row in rows
                                                       if row.values.get("jurisdiction")))}
    context["jurisdiction_join"] = ", ".join(dict.fromkeys(
        value.strip() for row in rows
        if (value := row.values.get("jurisdiction", "")) and value.strip()))
    for row in ws:
        for cell in row:
            if cell.data_type == "f" or not isinstance(cell.value, str):
                continue
            matches = list(TOKEN.finditer(cell.value))
            if not matches:
                continue
            in_body = start <= cell.row < start + height * len(rows)
            person = rows[(cell.row - start) // height] if in_body else None
            def resolve(key):
                values = {**context, **dict(person.values)} if person else dict(context)
                values["row_number"] = (cell.row - start) // height + 1 if person else ""
                if person and (data.is_happy_delivery_list or options.sheets_by_jurisdiction):
                    values["row_number"] = int(person.values["row_number"])
                values["jurisdiction_join"] = context["jurisdiction_join"]
                values["delivery_day"] = data.day
                values["meal_label"], values["meal_title"] = data.meal.value, data.meal.value + "명단"
                for source in (mapping.get(key, ""), options.template_fallbacks.get(key, "")):
                    if source == KEEP:
                        return "{" + key + "}"
                    value = values.get(source, "")
                    if value is None or (isinstance(value, str) and not value.strip()):
                        continue
                    if source.startswith("receives:") or source == "meal_receives":
                        return 1
                    return value
                return ""
            if len(matches) == 1 and matches[0].group(0) == cell.value:
                value = resolve(matches[0].group(1))
            else:
                value = TOKEN.sub(lambda match: str(resolve(match.group(1))), cell.value)
            _write(cell, value, workbook)


def build_mapped_delivery_workbook(path, data, options):
    workbook = load_workbook(path)
    try:
        form = read_delivery_form(workbook)
        if form is None:
            workbook.close()
            return None
        mapping = {**form.defaults, **options.template_mapping}
        if (set(mapping) | set(options.template_fallbacks)) - set(form.targets):
            raise ValueError("양식의 플레이스홀더가 바뀌었습니다. 배송목록의 양식 항목 연결을 다시 확인해주세요.")
        from src.domain.delivery_substitute import DELIVERY_SOURCES
        known = {column.key for column in (*data.columns, *DELIVERY_SOURCES)}
        if (set(mapping.values()) | set(options.template_fallbacks.values())) - known - {"", KEEP}:
            raise ValueError("양식에 연결한 항목이 현재 명단에 없습니다. 배송목록의 양식 항목 연결을 다시 선택해주세요.")
        start, end = options.template_rows or (form.suggested_row, form.suggested_row)
        if not 1 <= start <= end <= form.max_row:
            raise ValueError("복사할 행이 양식 범위를 벗어났습니다. 시작 행과 끝 행을 다시 선택해주세요.")
        ws = workbook[form.sheet]
        groups = data.sheet_groups(options)
        sheets = [ws]
        for _ in range(1, len(groups)):
            target = workbook.copy_worksheet(ws)
            target.print_area = [str(area) for area in ws._print_area.ranges]
            target.print_title_rows = ws.print_title_rows
            target.print_title_cols = ws.print_title_cols
            for attr in ("views", "data_validations", "conditional_formatting", "row_breaks",
                         "col_breaks", "auto_filter", "HeaderFooter", "_charts", "_images"):
                setattr(target, attr, deepcopy(getattr(ws, attr)))
            for table in ws.tables.values():
                cloned = deepcopy(table)
                cloned.displayName = _table_name(workbook, table.displayName)
                cloned.name = cloned.displayName
                target.add_table(cloned)
            sheets.append(target)
        for sheet, (region, rows) in zip(sheets, groups.items()):
            if region is not None:
                sheet.title = region_sheet_name(workbook, region, sheet)
                _rename_formula_sheet(sheet, form.sheet, sheet.title)
            _fill_mapped_sheet(workbook, sheet, data, options, mapping, rows, start, end)
        if options.sheets_by_jurisdiction:
            for support in workbook:
                if support not in sheets:
                    _rename_formula_sheet(support, form.sheet, sheets[0].title)
        return workbook
    except Exception:
        workbook.close()
        raise
