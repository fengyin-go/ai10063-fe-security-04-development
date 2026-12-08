"""pytest 公共配置：把验收库与业务仓库隔离到临时目录，避免污染运行期数据。"""
import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="sa-pytest-"))
os.environ.setdefault("ACCEPTANCE_DB", str(_TMP / "acceptance.sqlite3"))
os.environ.setdefault("WORKBENCH_DB", str(_TMP / "workbench.sqlite3"))
os.environ.setdefault("TRIAGE_DB", str(_TMP / "triage.sqlite3"))
