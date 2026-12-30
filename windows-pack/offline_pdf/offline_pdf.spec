# Build from installed packages and the three local OCR models. No fetch step.
from pathlib import Path
from importlib.util import find_spec
from PyInstaller.utils.hooks import collect_data_files

root = Path(SPECPATH).resolve()
app = root.parents[1] / "demo"
models = Path(find_spec("rapidocr").origin).parent / "models"
ocr = ["ch_ppocr_mobile_v2.0_cls_mobile.onnx", "PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx"]
data = [(str(app / "pdf-tools.html"), ".")]
data.extend((str(models / name), "rapidocr/models") for name in ocr)
data.extend(collect_data_files("rapidocr", includes=["*.yaml"]))

analysis = Analysis(
    [str(root / "launcher.py")], pathex=[str(app), str(root)], binaries=[], datas=data,
    hiddenimports=["windows_tray", "rapidocr.main", "rapidocr.inference_engine.onnxruntime", "onnxruntime", "cv2",
                   "uvicorn.lifespan.off", "uvicorn.protocols.http.h11_impl", "uvicorn.loops.asyncio",
                   "python_multipart.multipart", "multipart.multipart"],
    excludes=[
        "backend.llm_gateway", "backend.model_endpoint", "backend.database", "backend.parser",
        "backend.database_maintenance", "backend.storage_errors", "backend.storage_cleanup",
        "openai", "langchain", "langchain_core", "sqlalchemy", "pandas", "scipy", "sklearn",
        "matplotlib", "IPython", "notebook", "jupyter", "tkinter", "PyQt5", "PyQt6", "PySide6",
        "onnx", "torch", "torchvision", "torchaudio", "tensorflow", "transformers", "datasets",
        "rapidocr.inference_engine.pytorch", "rapidocr.inference_engine.openvino",
        "rapidocr.inference_engine.tensorrt", "rapidocr.inference_engine.paddle",
        "rapidocr.inference_engine.mnn", "paddle", "openvino", "cupy", "tensorrt",
        "pytest", "sphinx", "boto3", "botocore", "watchfiles", "websockets",
    ],
    hookspath=[], runtime_hooks=[], noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(pyz, analysis.scripts, analysis.binaries, analysis.datas, [],
          name="本地PDF工具箱", console=False, debug=False, upx=False)
