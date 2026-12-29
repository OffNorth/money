import socket

import lancer


def _supervise(codes, args=(), durations=None):
    runs, waits, clock = [], [], [0.0]
    durations = iter(durations or [1] * len(codes))
    codes = iter(codes)

    def run(cmd):
        runs.append(cmd[2:])
        clock[0] += next(durations)
        return next(codes)
    code = lancer.supervise(list(args), run=run, sleep=waits.append, now=lambda: clock[0], out=lambda *a: None)
    return code, runs, waits


def test_restarts_after_a_crash_with_growing_delay_then_stops_normally():
    code, runs, waits = _supervise([1, 1, 1, 0])
    assert code == 0 and len(runs) == 4 and waits == [10, 20, 40]
    assert _supervise([1, 1, 1, 0], durations=[1, 1, 3600, 1])[2] == [10, 20, 10]      # a bien tourné : délai court à nouveau
    assert max(_supervise([1] * 10 + [0])[2]) == lancer.MAX_WAIT


def test_bad_option_is_not_retried():
    assert _supervise([2])[1:] == ([[]], [])


def test_bankroll_is_reset_only_once():
    assert _supervise([1, 0], ["--reset-bankroll", "--days", "2"])[1] == [["--reset-bankroll", "--days", "2"], ["--days", "2"]]


def test_live_mode_is_refused(monkeypatch):
    monkeypatch.setattr(lancer, "supervise", lambda a: (_ for _ in ()).throw(AssertionError("ne doit pas démarrer")))
    assert lancer.main(["--live-poly"]) == 1 and lancer.main(["--live-po"]) == 1


def test_detects_a_bot_already_running():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        assert not lancer.already_running(port)
        s.listen()
        assert lancer.already_running(port)


def test_batch_file_is_plain_ascii_with_windows_line_endings():
    raw = (lancer.SCAN.parent / "lancer.bat").read_bytes()
    assert raw.isascii() and raw.count(b"\n") == raw.count(b"\r\n") > 5
