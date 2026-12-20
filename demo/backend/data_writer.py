from backend.file_storage import history_dir, history_path
from backend.excel_template import write_value
from backend.result_exports import atomic_output
import json

from openpyxl import Workbook


DEFAULT_OUTPUT_DIR = history_dir()


def save_json_to_excel(llm_json_string, output_filename="Extraction_Results.xlsx"):
    """将大模型返回的 JSON 对象保存为单行 Excel，保留原返回协议。"""
    try:
        text = str(llm_json_string or "")
        start_idx = text.find("{")
        end_idx = text.rfind("}") + 1
        if start_idx == -1 or end_idx == 0:
            return None, "No valid JSON data found."

        data_dict = json.loads(text[start_idx:end_idx])
        output_path = history_path(output_filename)
        if not isinstance(data_dict, dict) or output_path.suffix.lower() != ".xlsx" or len(data_dict) > 16384:
            return None, "Excel conversion failed."
        workbook = Workbook()
        try:
            for column, (name, value) in enumerate(data_dict.items(), 1):
                write_value(workbook.active.cell(1, column), name)
                write_value(workbook.active.cell(2, column), str(value) if isinstance(value, (list, dict)) else value)
            with atomic_output(output_path) as stream:
                workbook.save(stream)
        finally:
            workbook.close()
        return str(output_path), "Success"
    except Exception:
        return None, "Excel conversion failed."
