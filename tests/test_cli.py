"""The rocky command line (python -m app.cli)."""

from app import cli

from .test_rocky_console import env  # noqa: F401  (fixture: fake servers + fake model)


def test_check_is_deterministic_and_needs_no_model(client, env, capsys):  # noqa: F811
    servers, _ = env
    assert cli.main(["check", "server-health"]) == 0
    out = capsys.readouterr().out
    assert "[GLaDOS]" in out and "[Wheatley]" in out and "Server looks healthy." in out
    assert cli.main(["check", "container", "SONARR", "--server", "GLaDOS"]) == 0
    assert ("GLaDOS", "container-status", ("sonarr",)) in servers.calls  # name matched case-insensitively
    assert cli.main(["check", "nonsense"]) == 2


def test_ask_proposes_and_only_acts_with_yes(client, env, capsys):  # noqa: F811
    servers, planner = env
    planner.next = {"action": "container-restart", "server": "GLaDOS", "container": "sonarr", "site": "none",
                    "find": "", "replace": "", "query": "", "reply": "Ok."}
    assert cli.main(["ask", "restart", "sonarr", "on", "glados"]) == 3
    assert "re-run with --yes" in capsys.readouterr().out
    assert not any(v == "container-restart" for _, v, _ in servers.calls)
    assert cli.main(["ask", "restart sonarr on glados", "--yes"]) == 0
    assert ("GLaDOS", "container-restart", ("sonarr",)) in servers.calls
    entry = servers.changelog()[0]
    assert entry["by"] == "Claude for Ryan" and entry["via"] == "rocky" and entry["container"] == "sonarr"
    assert "sonarr restarted" in capsys.readouterr().out


def test_ask_check_prints_summary_and_facts(client, env, capsys):  # noqa: F811
    servers, planner = env
    planner.next = {"action": "server-health", "server": "both", "container": "", "site": "none", "find": "",
                    "replace": "", "query": "", "reply": "Checking."}
    assert cli.main(["ask", "how are the disks?"]) == 0
    out = capsys.readouterr().out
    assert "All good: nothing needs attention." in out and "Server looks healthy." in out
