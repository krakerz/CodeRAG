import subprocess
import xml.etree.ElementTree as ET

import pytest

from coderag import service
from coderag.service import schtasks

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
SVC = r"C:\Users\x\AppData\Local\Programs\coderag\coderag-svc.exe"


def cp(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


class Recorder:
    def __init__(self, tasks=None, fail=()):
        self.calls: list[tuple[str, ...]] = []
        self.tasks = tasks if tasks is not None else {}  # short name -> Status column
        self.fail = set(fail)
        self.xml: list[str] = []

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] in self.fail:
            return cp(args, 1, err="Access is denied.")
        if args[0] == "/Create":
            with open(args[args.index("/XML") + 1], encoding="utf-16") as fh:
                self.xml.append(fh.read())
        if args[0] == "/Query":
            short = args[2].rsplit("\\", 1)[1]
            if short not in self.tasks:
                return cp(args, 1, err="ERROR: The system cannot find the file specified.")
            return cp(args, out=f'"\\CodeRAG\\{short}","N/A","{self.tasks[short]}"\r\n')
        return cp(args)


def backend(rec):
    return schtasks.SchtasksBackend(rec, argv=[SVC], user="PC\\me")


def parse(text):
    return ET.fromstring(text.split("?>", 1)[1])


def test_render_task_xml_fields():
    root = parse(schtasks.render_task_xml("watch", SVC, "watch", "PC\\me"))
    g = lambda p: root.find(p, NS)  # noqa: E731
    assert g(".//t:LogonTrigger/t:UserId").text == "PC\\me"
    assert g(".//t:Principal/t:UserId").text == "PC\\me"
    assert g(".//t:Principal/t:LogonType").text == "InteractiveToken"
    assert g(".//t:Principal/t:RunLevel").text == "LeastPrivilege"
    assert g(".//t:MultipleInstancesPolicy").text == "IgnoreNew"
    assert g(".//t:DisallowStartIfOnBatteries").text == "false"
    assert g(".//t:StopIfGoingOnBatteries").text == "false"
    assert g(".//t:ExecutionTimeLimit").text == "PT0S"
    assert g(".//t:Hidden").text == "true"
    assert g(".//t:RestartOnFailure/t:Interval").text == "PT1M"
    assert g(".//t:RestartOnFailure/t:Count").text == "999"
    assert g(".//t:Priority").text == "7"
    assert g(".//t:Exec/t:Command").text == SVC
    assert g(".//t:Exec/t:Arguments").text == "watch"


def test_embed_has_no_priority_and_values_are_escaped():
    text = schtasks.render_task_xml("embed", "C:\\a&b\\<x>.exe", 'a "b" & c', "D\\u<&>")
    root = parse(text)
    assert root.find(".//t:Priority", NS) is None
    assert root.find(".//t:Exec/t:Command", NS).text == "C:\\a&b\\<x>.exe"
    assert root.find(".//t:Exec/t:Arguments", NS).text == 'a "b" & c'
    assert root.find(".//t:LogonTrigger/t:UserId", NS).text == "D\\u<&>"


def test_install_creates_then_runs_each_task():
    rec = Recorder()
    backend(rec).install()
    assert [c[:3] for c in rec.calls if c[0] == "/Create"] == [
        ("/Create", "/TN", "\\CodeRAG\\embed"),
        ("/Create", "/TN", "\\CodeRAG\\watch"),
    ]
    assert all(c[-1] == "/F" for c in rec.calls if c[0] == "/Create")
    assert [c for c in rec.calls if c[0] == "/Run"] == [
        ("/Run", "/TN", "\\CodeRAG\\embed"),
        ("/Run", "/TN", "\\CodeRAG\\watch"),
    ]
    assert [parse(x).find(".//t:Exec/t:Arguments", NS).text for x in rec.xml] == [
        "embed-server",
        "watch",
    ]


def test_install_failure_message():
    with pytest.raises(service.ServiceError, match=r"Task Scheduler refused \(Access is denied"):
        backend(Recorder(fail={"/Create"})).install()


def test_install_warns_without_the_windowless_exe(capsys):
    schtasks.SchtasksBackend(Recorder(), argv=[r"C:\coderag.exe"], user="u").install()
    assert "console window" in capsys.readouterr().err


def test_uninstall_ends_and_deletes_installed_tasks():
    rec = Recorder(tasks={"embed": "Running"})
    backend(rec).uninstall()
    assert [c for c in rec.calls if c[0] in ("/End", "/Delete")] == [
        ("/End", "/TN", "\\CodeRAG\\embed"),
        ("/Delete", "/TN", "\\CodeRAG\\embed", "/F"),
    ]


def test_status_parses_csv():
    states = backend(Recorder(tasks={"embed": "Running", "watch": "Ready"})).status()
    assert [(s.name, s.installed, s.running) for s in states] == [
        ("embed", True, True),
        ("watch", True, False),
    ]
    assert not any(s.installed for s in backend(Recorder()).status())


def test_start_stop_and_stop_running():
    rec = Recorder(tasks={"embed": "Running", "watch": "Ready"})
    be = backend(rec)
    be.start(("embed",))
    be.stop(("watch",))
    assert rec.calls == [("/Run", "/TN", "\\CodeRAG\\embed"), ("/End", "/TN", "\\CodeRAG\\watch")]
    rec.calls.clear()
    assert be.stop_running() == ["embed"]
    assert rec.calls[-1] == ("/End", "/TN", "\\CodeRAG\\embed")


def test_backend_dispatch():
    assert isinstance(service.backend("win32"), schtasks.SchtasksBackend)
