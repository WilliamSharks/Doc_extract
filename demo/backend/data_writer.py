from backend.file_storage import history_dir, history_path
import json

import pandas as pd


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
        df = pd.DataFrame([data_dict])

        output_path = history_path(output_filename)
        df.to_excel(output_path, index=False)
        return str(output_path), "Success"
    except Exception as exc:
        return None, f"Excel conversion failed: {exc}"
