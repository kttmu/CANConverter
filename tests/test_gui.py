"""画面の動作 (GUI, ERR.1)。"""
import os
import time

import pytest

tkinterdnd2 = pytest.importorskip("tkinterdnd2")
from gui import App, app as app_module  # noqa: E402


@pytest.fixture(scope="module")
def root():
    # Tk を何度も作り直すと Windows で初期化に失敗することがあるため、1 つを使い回す
    root = tkinterdnd2.TkinterDnD.Tk()
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def app(root, monkeypatch):
    shown = []
    for name in ("showinfo", "showwarning", "showerror"):
        monkeypatch.setattr(app_module.messagebox, name, lambda *a, _n=name, **k: shown.append((_n, *a)))
    a = App(root)
    a.shown = shown
    yield a
    root.after_cancel(a.timer)
    for child in root.winfo_children():
        child.destroy()


def wait(app, seconds=30):
    """変換が終わるまで画面を動かし、応答が止まった最長時間を返す。"""
    end, slowest = time.monotonic() + seconds, 0
    while app.worker.busy or not app.worker.events.empty():
        assert time.monotonic() < end, "終わらない"
        began = time.monotonic()
        app.root.update()
        slowest = max(slowest, time.monotonic() - began)
        time.sleep(0.01)
    return slowest


def state(app):
    return str(app.start_button["state"])


def test_button_explains_what_is_missing(app, log, dbc):
    assert state(app) == "disabled" and "CAN ログ" in app.state_text.get()
    app.inputs.add([log])
    assert state(app) == "disabled" and "DBC" in app.state_text.get()
    app.output.format.set("asc")
    app.refresh()
    assert state(app) == "normal"  # ログ形式どうしなら DBC は不要
    app.output.format.set("csv")
    app.dbcs.add([dbc])
    assert state(app) == "normal"
    app.output.period.set("abc")
    assert state(app) == "disabled" and "周期" in app.state_text.get()


def test_unsupported_files_are_rejected(app, tmp_path):
    app.inputs.add([str(tmp_path / "x.mat"), str(tmp_path / "Y.BLF")])
    assert app.inputs.files() == [str(tmp_path / "Y.BLF")]
    assert app.shown[0][0] == "showwarning"


def test_convert_next_to_input(app, log, dbc, tmp_path):
    app.inputs.add([log])
    app.dbcs.add([dbc])
    app.start()
    assert state(app) == "disabled"
    assert wait(app) < 0.5
    assert (tmp_path / "drive.csv").exists() and app.shown[-1][0] == "showinfo"
    assert state(app) == "normal"


def test_failure_does_not_stop_the_rest(app, log, dbc, tmp_path):
    bad = tmp_path / "bad.blf"
    bad.write_bytes(b"x" * 200)
    app.inputs.add([str(bad), log])
    app.dbcs.add([dbc])
    app.start()
    wait(app)
    assert (tmp_path / "drive.csv").exists()
    assert app.shown[-1][0] == "showerror" and "失敗 1 件" in app.shown[-1][2]
    text = app.log.get("1.0", "end")
    assert "bad.blf" in text and "原因" in text and "対処" in text
    assert state(app) == "normal"


@pytest.mark.parametrize("answer", (True, False))
def test_conflict_is_confirmed(app, tmp_path, dbc, other_dbc, monkeypatch, answer):
    from test_tables import two_channels
    asked = []
    monkeypatch.setattr(app_module.messagebox, "askyesno", lambda *a, **k: asked.append(a) or answer)
    app.inputs.add([two_channels(tmp_path)])
    app.dbcs.add([dbc, other_dbc])
    app.start()
    wait(app)
    assert "CH1: main.dbc" in asked[0][1] and "CH2: other.dbc" in asked[0][1]
    assert (tmp_path / "two.csv").exists() is answer


def test_id_list_switch(app, tmp_path):
    app.ids.add([str(tmp_path / "ids.xlsx")])
    assert app.use_ids.get()
    app.use_ids.set(False)
    assert app.ids.files()


def test_cancel(app, tmp_path, dbc):
    from conftest import make_messages, write_blf
    path = write_blf(tmp_path / "long.blf", make_messages(60_000, step=0.001))
    app.inputs.add([path])
    app.dbcs.add([dbc])
    app.output.period.set("1")
    app.start()
    app.root.update()
    app.stop()
    began = time.monotonic()
    wait(app)
    assert time.monotonic() - began < 3 and "中止" in app.shown[-1][1]
    assert sorted(os.listdir(tmp_path)) == ["long.blf", "main.dbc"]


def test_main_opens_the_window(root, monkeypatch):
    """main.py から画面が開く。"""
    import main
    opened = []
    monkeypatch.setattr(app_module.TkinterDnD, "Tk", lambda: root)
    monkeypatch.setattr(App, "run", lambda self: opened.append(self))
    main.main()
    root.after_cancel(opened[0].timer)
    for child in root.winfo_children():
        child.destroy()


def test_assignment_dialog(app, tmp_path, dbc, other_dbc):
    from gui.assignment_dialog import AssignmentDialog
    from test_tables import two_channels
    app.inputs.add([two_channels(tmp_path)])
    app.dbcs.add([dbc, other_dbc])
    app.edit_assignment()
    wait(app)
    dialog = next(w for w in app.root.winfo_children() if isinstance(w, AssignmentDialog))
    dialog.accept()
    assert app.assignment == {1: [dbc], 2: [other_dbc]}
    assert "CH2: other.dbc" in app.assign_text.get()
    app.start()
    wait(app)
    assert (tmp_path / "two.csv").exists()
