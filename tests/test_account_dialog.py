import os
import subprocess
import sys
import textwrap

import pytest


def test_account_manager_signs_into_separate_codex_profile_and_removal_keeps_login(
    tmp_path,
):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_STATE_HOME=str(tmp_path / "state"),
        CODEX_HOME=str(tmp_path / "original"),
        PATH=os.pathsep.join((str(tmp_path), env["PATH"])),
    )
    codex = tmp_path / "codex"
    codex.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""\
            import os, sys
            from pathlib import Path
            assert sys.argv[1:] == ["-c", 'cli_auth_credentials_store="file"', "login"]
            Path(os.environ["CODEX_HOME"], "synthetic-login").write_text("signed in")
            print("Synthetic login complete")
        """)
    )
    codex.chmod(0o700)
    script = textwrap.dedent("""
        import os, time
        from pathlib import Path
        from PySide6.QtCore import QProcess
        from PySide6.QtWidgets import QApplication
        from agent_quota.accounts import defaults, load_accounts, new_codex_account
        from agent_quota.account_dialog import AccountsDialog
        app = QApplication([])
        dialog = AccountsDialog(defaults())
        account = new_codex_account("Second ChatGPT")
        dialog.add_account(account)
        assert load_accounts()[-1] == account
        dialog.sign_in()
        deadline = time.monotonic()+3
        while dialog.process.state() != QProcess.ProcessState.NotRunning and time.monotonic()<deadline:
            app.processEvents()
            time.sleep(.01)
        app.processEvents()
        assert dialog.process.exitCode() == 0
        assert account.config_dir.joinpath("synthetic-login").is_file()
        assert not Path(os.environ["CODEX_HOME"]).exists()
        dialog.remove_selected()
        assert account not in load_accounts()
        assert account.config_dir.joinpath("synthetic-login").is_file()
        dialog.list.setCurrentRow(2)
        dialog.remove_selected()
        assert all(item.id != "agy" for item in load_accounts())
        dialog.restore_defaults()
        assert any(item.id == "agy" for item in load_accounts())
        dialog.close()
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("close_method", ["close", "reject"])
def test_cancelling_signin_stops_launcher_descendants(tmp_path, close_method):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_STATE_HOME=str(tmp_path / "state"),
        PATH=os.pathsep.join((str(tmp_path), env["PATH"])),
    )
    codex = tmp_path / "codex"
    codex.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""\
            import os, subprocess, sys, time
            from pathlib import Path
            child = "import sys,time; from pathlib import Path; time.sleep(.6); Path(sys.argv[1]).write_text('late login')"
            subprocess.Popen([sys.executable, "-c", child, str(Path(os.environ["CODEX_HOME"], "late-write"))])
            Path(os.environ["CODEX_HOME"], "started").touch()
            time.sleep(5)
        """)
    )
    codex.chmod(0o700)
    script = textwrap.dedent("""
        import sys,time
        from PySide6.QtWidgets import QApplication
        from agent_quota.accounts import defaults,new_codex_account
        from agent_quota.account_dialog import AccountsDialog
        app=QApplication([])
        dialog=AccountsDialog(defaults())
        account=new_codex_account("Cancel test")
        dialog.add_account(account)
        dialog.show()
        dialog.sign_in()
        deadline=time.monotonic()+2
        while not account.config_dir.joinpath("started").exists() and time.monotonic()<deadline:
            app.processEvents()
            time.sleep(.01)
        assert account.config_dir.joinpath("started").exists()
        getattr(dialog,sys.argv[1])()
        deadline=time.monotonic()+1
        while time.monotonic()<deadline:
            app.processEvents()
            time.sleep(.01)
        assert not account.config_dir.joinpath("late-write").exists(), "Cancelled sign-in left a live descendant"
    """)
    result = subprocess.run(
        [sys.executable, "-c", script, close_method],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_account_manager_signs_into_separate_claude_profile_and_removal_keeps_login(
    tmp_path,
):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_STATE_HOME=str(tmp_path / "state"),
        CLAUDE_CONFIG_DIR=str(tmp_path / "original"),
        ANTHROPIC_API_KEY="sk-synthetic-parent",
        PATH=os.pathsep.join((str(tmp_path), env["PATH"])),
    )
    claude = tmp_path / "claude"
    claude.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""\
            import os, sys
            from pathlib import Path
            assert sys.argv[1:] == ["auth", "login", "--claudeai"]
            assert "ANTHROPIC_API_KEY" not in os.environ
            Path(os.environ["CLAUDE_CONFIG_DIR"], "synthetic-login").write_text("signed in")
            print("Synthetic Claude login complete")
        """)
    )
    claude.chmod(0o700)
    script = textwrap.dedent("""
        import os, time
        from pathlib import Path
        from PySide6.QtCore import QProcess
        from PySide6.QtWidgets import QApplication
        from agent_quota.accounts import defaults, load_accounts, new_claude_account
        from agent_quota.account_dialog import AccountsDialog
        app = QApplication([])
        dialog = AccountsDialog(defaults())
        account = new_claude_account("Second Claude")
        dialog.add_account(account)
        assert load_accounts()[-1] == account
        assert "Claude Code" in dialog.login_button.text()
        dialog.sign_in()
        deadline = time.monotonic() + 3
        while dialog.process.state() != QProcess.ProcessState.NotRunning and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.01)
        app.processEvents()
        assert dialog.process.exitCode() == 0
        assert account.config_dir.joinpath("synthetic-login").is_file()
        assert not Path(os.environ["CLAUDE_CONFIG_DIR"]).exists()
        dialog.remove_selected()
        assert account not in load_accounts()
        assert account.config_dir.joinpath("synthetic-login").is_file()
        dialog.close()
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
