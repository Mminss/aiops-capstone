"""say(): stdout + 파일(RCA_LOG_FILE, 기본 data/rca.log) 에 "<UTC ms Z> [rca] <메시지>". 파일 쓰기 실패는 무시."""
import re

from rca import logline

STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z \[rca\] ")


def test_say_writes_stdout_and_file_with_utc_ms_stamp(tmp_path, monkeypatch, capsys):
    path = tmp_path / "logs" / "rca.log"                      # 없는 디렉터리도 만든다
    monkeypatch.setenv("RCA_LOG_FILE", str(path))
    logline.say("INC-1 카드 수신 — 첫 줄")
    logline.say("INC-1 둘째 줄")
    out = capsys.readouterr().out.splitlines()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(out) == len(lines) == 2 and out == lines
    assert all(STAMP.match(l) for l in lines) and lines[0].endswith("[rca] INC-1 카드 수신 — 첫 줄")
    assert STAMP.match(logline.stamp() + " [rca] ")


def test_default_log_file_is_data_rca_log(monkeypatch):
    monkeypatch.delenv("RCA_LOG_FILE", raising=False)
    assert logline.log_file() == logline.DEFAULT_LOG_FILE and logline.DEFAULT_LOG_FILE.parts[-2:] == ("data", "rca.log")
    monkeypatch.setenv("RCA_LOG_FILE", "")
    assert logline.log_file() == logline.DEFAULT_LOG_FILE                 # 빈 값도 기본


def test_file_write_failure_is_ignored(tmp_path, monkeypatch, capsys):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("RCA_LOG_FILE", str(blocker / "rca.log"))        # 파일 밑의 경로 → mkdir 실패
    logline.say("그래도 stdout 에는 찍힌다")
    assert "[rca] 그래도 stdout 에는 찍힌다" in capsys.readouterr().out
