"""커밋된 CSV로 리포트를 다시 만들면 커밋된 REPORT.md와 같은 숫자와 문장이 나오는지 확인한다."""

import re
import shutil
from pathlib import Path

import pytest

from sllmbench import report

REPORTS = sorted((Path(__file__).parent.parent / "reports").glob("*/REPORT.md"))


@pytest.mark.parametrize("published", REPORTS, ids=lambda p: p.parent.name)
def test_published_report_matches_its_csv(tmp_path, monkeypatch, published):
    text = published.read_text(encoding="utf-8")
    run = Path("results") / published.parent.name
    monkeypatch.chdir(tmp_path)
    shutil.copytree(published.parent, run)
    # 실행 조건은 CSV에 없어 리포트에 적힌 것을 옮겨 쓴다.
    conditions = re.search(r"^## 실행 조건\n.*?(?=^## )", text, re.MULTILINE | re.DOTALL)
    (run / "conditions.md").write_text(conditions[0], encoding="utf-8")
    args = ["--title", text.splitlines()[0].removeprefix("# "), "--out", "out"]
    for name in ["grid", "timeline", "steps", "scale"]:
        if (run / f"{name}.csv").exists():
            args += [f"--{name}", str(run / f"{name}.csv")]
    report.main([*args, "--conditions", str(run / "conditions.md")])

    def body(path: Path) -> str:
        return re.sub(r"^생성: .*$", "", path.read_text(encoding="utf-8"), flags=re.MULTILINE)

    assert body(Path("out/REPORT.md")).strip() == body(published).strip()
    figures = {p.name for p in published.parent.glob("*.png")}
    assert {p.name for p in Path("out").glob("*.png")} == figures


def test_every_published_run_is_checked():
    assert len(REPORTS) == 5
