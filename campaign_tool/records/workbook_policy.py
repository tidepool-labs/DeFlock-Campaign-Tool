"""Opt-in plain native XLSX qualification; no visual or semantic approval.

The pinned private accounting implementation remains on AgentOrange. Trusted
startup may load that exact read-only source there; records never choose code,
policy or paths. The loader verifies bytes, not owner authorization.
"""
import io
import re
import stat
import sys
import types
import zipfile
from pathlib import Path
from . import extraction_ledger as enrollment
from . import workbook_rows
from .intake import folder
from .stage_timeout import StageTimeout

POLICY = "plain-native-workbook-accounted-v1"
COMPONENT_SHA256 = "f1ed143ba876758047fce2b8db689f6e9b64c74ba68c47ce0887406b9cc15778"  # pragma: allowlist secret - verified source-only component digest
MAX_PART = workbook_rows.MAX_PART
MAX_TOTAL = workbook_rows.MAX_PACKAGE
MAX_SHEETS = workbook_rows.MAX_SHEETS
_TOKEN = object()


def require(value, reason):
    if not value:
        raise enrollment.ExtractionBindingError(reason)


class NativeWorkbookPolicy:
    def __init__(self, token, path, module):
        require(token is _TOKEN, "trusted_workbook_policy_loader_required")
        self._path, self._module = path, module

    @property
    def binding(self):
        require_component(self._path)
        require(enrollment.sha(enrollment.read_file(self._path, 65536)) == COMPONENT_SHA256,
                "workbook_component_changed")
        return {"policy": POLICY, "component_sha256": COMPONENT_SHA256,
                "scope_contract": "plain-workbook-native-rows-v3",
                "accounting_schema": "workbook-native-accounting-v1"}

    def qualify(self, raw, units):
        binding = self.binding
        require(type(raw) is bytes and type(units) is list, "workbook_input_shape")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as package:
                infos = package.infolist()
                require(0 < len(infos) <= MAX_SHEETS + 32 and len({x.filename for x in infos}) == len(infos),
                        "workbook_package_count_or_duplicates")
                require(sum(x.file_size for x in infos) <= MAX_TOTAL, workbook_rows.PACKAGE_BOUND)
                for info in infos:
                    path = Path(info.filename)
                    require(0 <= info.file_size <= workbook_rows.part_limit(info.filename, MAX_PART),
                            workbook_rows.PACKAGE_BOUND)
                    require(not path.is_absolute() and '..' not in path.parts and '\\' not in info.filename
                            and not info.flag_bits & 1 and not stat.S_ISLNK(info.external_attr >> 16)
                            and not info.is_dir(),
                            "workbook_package_member_unqualified")
                    # Bound every XML part before the private qualifier reads it.
                    if info.filename.endswith(('.xml','.rels')):
                        text = package.read(info).decode('utf-8-sig', errors='strict')
                        require('\x00' not in text and not re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b', text, re.I),
                                "workbook_xml_declaration_unqualified")
                inspected = self._module.inspect(package)
                accounted = self._module.account(package)
        except (enrollment.ExtractionBindingError, StageTimeout):
            raise
        except Exception:
            raise enrollment.ExtractionBindingError("workbook_package_or_component_failed") from None
        if isinstance(accounted, dict) and isinstance(accounted.get('denominator'), dict):
            formula_cells = accounted['denominator'].get('formula_cells')
            require(type(formula_cells) is not int or formula_cells == 0, "workbook_denominator_or_formula_hold")
        require(type(inspected) is dict and set(inspected) == {
            'contract','package_parts','scope','gaps','visual_review','semantic_acceptance'}
            and inspected['contract'] == binding['scope_contract']
            and inspected['scope'] == 'all_native_sheet_rows_only'
            and inspected['package_parts'] == len(infos) and inspected['gaps'] == []
            and inspected['semantic_acceptance'] is False and inspected['visual_review'] is False, "workbook_native_qualification_hold")
        require(type(accounted) is dict and set(accounted) == {
            'schema','denominator','sheets','gaps','coverage','sparse_grid_blanks_materialized',
            'formula_execution','visual_review','semantic_acceptance'}
            and accounted['schema'] == binding['accounting_schema'] and accounted['gaps'] == []
            and accounted['coverage'] == 'all_serialized_native_rows_and_cells'
            and accounted['sparse_grid_blanks_materialized'] is False
            and accounted['formula_execution'] is False and accounted['semantic_acceptance'] is False
            and accounted['visual_review'] is False,
            "workbook_accounting_unqualified")
        denominator = accounted['denominator']
        require(type(denominator) is dict and set(denominator) == {
            'declared_sheets','accounted_sheets','serialized_rows','serialized_cells','formula_cells'}
            and all(type(v) is int and v >= 0 for v in denominator.values())
            and 0 < denominator['declared_sheets'] == denominator['accounted_sheets'] <= MAX_SHEETS
            and denominator['serialized_rows'] <= 1048576 and denominator['serialized_cells'] <= 5000000
            and denominator['formula_cells'] == 0, "workbook_denominator_or_formula_hold")
        sheets = accounted['sheets']
        require(type(sheets) is list and len(sheets) == denominator['accounted_sheets'], "workbook_sheet_accounting")
        by_name = {}
        for sheet in sheets:
            require(type(sheet) is dict and type(sheet.get('name')) is str and 0 < len(sheet['name']) <= 31
                    and sheet['name'] not in by_name and sheet.get('state') in ('visible','hidden','veryHidden')
                    and all(type(sheet.get(key)) is int and sheet[key] >= 0 for key in (
                        'serialized_rows','serialized_cells','formula_cells','explicit_blank_cells'))
                    and sheet['formula_cells'] == 0 and sheet['explicit_blank_cells'] <= sheet['serialized_cells'],
                    "workbook_sheet_or_blank_disposition_hold")
            by_name[sheet['name']] = sheet
        require(sum(s['serialized_rows'] for s in sheets) == denominator['serialized_rows']
                and sum(s['serialized_cells'] for s in sheets) == denominator['serialized_cells'],
                "workbook_accounting_totals_mismatch")
        compact = any(isinstance(u, dict) and u.get('kind') == workbook_rows.BLOCK for u in units)
        if compact:
            require(denominator['serialized_rows'] <= workbook_rows.MAX_ROWS, workbook_rows.ROW_BOUND)
        rows, cells, declared = {n:0 for n in by_name}, {n:0 for n in by_name}, set()
        positions = {n:set() for n in by_name}
        empty = {n:0 for n in by_name}
        active_sheet = None
        for unit in units:
            require(type(unit) is dict and type(unit.get('locator')) is dict and type(unit.get('data')) is dict,
                    "workbook_unit_shape")
            name = unit['locator'].get('sheet')
            require(type(name) is str and bool(name) and name in by_name,
                    "workbook_unit_sheet_unbound")
            if unit.get('kind') == 'workbook_sheet':
                require(name not in declared and unit['data'].get('state') == by_name[name]['state'],
                        "workbook_sheet_unit_mismatch")
                declared.add(name)
                active_sheet = name
            elif compact:
                require(unit.get('kind') == workbook_rows.BLOCK and name == active_sheet and not unit['data'],
                        workbook_rows.ROW_MISMATCH)
                try:
                    for row, line in workbook_rows.block_lines(unit['locator'], unit.get('text')):
                        require(row == rows[name] + 1, workbook_rows.ROW_MISMATCH)
                        values = workbook_rows.cells_at(row, line)
                        require(not any(c['type'] == 'f' for c in values), "workbook_denominator_or_formula_hold")
                        rows[name] += 1; cells[name] += len(values); empty[name] += not values
                except ValueError as error:
                    raise enrollment.ExtractionBindingError(str(error)) from None
            else:
                row = unit['locator'].get('row'); values = unit['data'].get('cells')
                require(unit.get('kind') == 'workbook_row' and type(row) is int and row > 0
                        and row not in positions[name] and type(values) is list, "workbook_row_unit_mismatch")
                positions[name].add(row); rows[name] += 1; cells[name] += len(values); empty[name] += not values
                require(unit.get('text') == folder.js(values), "workbook_row_text_mismatch")
                seen = set()
                for cell in values:
                    require(type(cell) is dict and set(cell) == {'cell','value','type'}
                            and type(cell['cell']) is str and cell['cell'] not in seen
                            and cell['value'] is not None and cell['type'] != 'f', "workbook_cell_unqualified")
                    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6})', cell['cell'])
                    require(match is not None and int(match[2]) == row, "workbook_cell_locator_unbound")
                    seen.add(cell['cell'])
        require(not compact or sum(rows.values()) <= workbook_rows.MAX_ROWS, workbook_rows.ROW_BOUND)
        require(declared == set(by_name) and all(_rows_reconciled(by_name[n], rows[n], empty[n],
                    None if compact else positions[n])
                and cells[n] == by_name[n]['serialized_cells'] - by_name[n]['explicit_blank_cells'] for n in by_name),
                "workbook_serialized_denominator_mismatch")
        return {"binding": binding, "native_accounting": accounted,
                "visual_review_pending": True, "semantic_acceptance": False}


def require_component(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o400
            and info.st_nlink == 1, "workbook_component_not_readonly")


def _rows_reconciled(sheet, rows, empty, numbers):
    """Reader row units against the helper's serialized row elements.

    Equal counts reconcile directly. The installed reader also emits one empty row unit for every row
    number missing below the sheet's last serialized row; those placeholders reconcile only when the row
    units are exactly rows 1..grid_row_extent and enough of them are empty to cover the missing rows.
    Valued cells are still reconciled one for one by the caller.
    """
    serialized, extent = sheet['serialized_rows'], sheet.get('grid_row_extent')
    if rows == serialized:
        return True
    return (type(extent) is int and serialized < rows == extent
            and (numbers is None or numbers == set(range(1, extent + 1)))
            and empty >= rows - serialized)


def load_native_workbook_policy(path):
    """Trusted startup only, on AgentOrange; no caller callback or record selector.

    Exact helper bytes are compiled locally, not exported or installed globally.
    Separate owner policy authorization remains a deployment gate.
    """
    path = enrollment.checked_path(path)
    require_component(path)
    raw = enrollment.read_file(path,65536)
    require(enrollment.sha(raw) == COMPONENT_SHA256, "workbook_component_pin_mismatch")
    name = 'campaign_tool.records._qualified_workbook_scope'
    module = types.ModuleType(name)
    module.__package__, module.__file__ = 'campaign_tool.records', str(path)
    module.__spec__ = None
    previous = sys.modules.get(name)
    try:
        sys.modules[name] = module
        exec(compile(raw,str(path),'exec'),module.__dict__)
        require(callable(getattr(module,'inspect',None)) and callable(getattr(module,'account',None)),
                "workbook_component_interface")
    except Exception as error:
        if previous is None:sys.modules.pop(name,None)
        else:sys.modules[name]=previous
        if isinstance(error, StageTimeout):
            raise
        raise enrollment.ExtractionBindingError("workbook_component_load_failed") from None
    return NativeWorkbookPolicy(_TOKEN,path,module)
