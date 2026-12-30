#![cfg(test)]

use super::*;
use codex_exec_server::CODEX_EXEC_SERVER_URL_ENV_VAR;
use codex_login::CODEX_ACCESS_TOKEN_ENV_VAR;
use codex_protocol::shell_environment::OPENAI_FEDERATION_RULE_ID_ENV_VAR;
use codex_tui::DaemonUpdateSource;
use predicates::str::contains;
use pretty_assertions::assert_eq;
use std::os::unix::fs::PermissionsExt;

#[tokio::test]
async fn package_update_is_disabled_without_running_the_package_manager() -> anyhow::Result<()> {
    const CHILD: &str = "CODEX_TEST_PACKAGE_UPDATE_CHILD";
    if std::env::var_os(CHILD).is_some() {
        return update_cli_and_daemon(
            UpdateAction::PnpmGlobalLatest,
            &CliConfigOverrides::default(),
        )
        .await;
    }

    let project = tempfile::tempdir()?;
    let bin = tempfile::tempdir()?;
    codex_utils_cargo_bin::write_executable(
        &bin.path().join("pnpm"),
        "#!/bin/sh\npwd -P > \"$0.cwd\"\n",
    )?;
    let mut command = assert_cmd::Command::new(std::env::current_exe()?);
    command
        .args([
            "--exact",
            "daemon_update_tests::package_update_is_disabled_without_running_the_package_manager",
        ])
        .current_dir(project.path())
        .env_clear()
        .env("ZUNO_HOME", project.path().join("missing"))
        .env("TMPDIR", project.path())
        .env("PATH", bin.path())
        .env(CHILD, "1");
    command
        .assert()
        .failure()
        .stdout(contains("Automatic Zuno update is disabled"));

    // A pinned daemon package and the shells that skip the daemon update do not
    // re-enable the inherited package-manager update.
    command.env("ZUNO_HOME", project.path());
    let root = project.path().join("packages/app-server-daemon");
    let release = "1.0.0-aarch64-apple-darwin";
    let selected = root.join("releases").join(release);
    std::fs::create_dir_all(selected.join("bin"))?;
    std::fs::write(selected.join("bin/codex"), "")?;
    std::os::unix::fs::symlink(selected, root.join("current"))?;
    for (key, value) in [
        (CODEX_ACCESS_TOKEN_ENV_VAR, "test"),
        (CODEX_EXEC_SERVER_URL_ENV_VAR, "none"),
        (OPENAI_FEDERATION_RULE_ID_ENV_VAR, "rule-test"),
    ] {
        command
            .env(key, value)
            .assert()
            .failure()
            .stdout(contains("Automatic Zuno update is disabled"));
        command.env_remove(key);
    }
    command
        .assert()
        .failure()
        .stdout(contains("Automatic Zuno update is disabled"));

    assert!(!bin.path().join("pnpm.cwd").exists());
    Ok(())
}

#[test]
fn daemon_handoff_uses_selected_executable_and_propagates_failure() -> anyhow::Result<()> {
    let dir = tempfile::tempdir()?;
    let executable = dir.path().join("launching CLI");
    let receipt = dir.path().join("launching CLI.args");
    codex_utils_cargo_bin::write_executable(
        &executable,
        "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$0.args\"\n",
    )?;
    std::fs::set_permissions(&executable, std::fs::Permissions::from_mode(/*mode*/ 0o700))?;
    for (source, expected) in [
        (
            DaemonUpdateSource::PublicStable,
            "app-server\ndaemon\nupdate\n",
        ),
        (
            DaemonUpdateSource::ThisCli,
            "app-server\ndaemon\nupdate\n--from-cli\n--yes\n",
        ),
    ] {
        run_update_action(UpdateAction::Daemon(source), Some(&executable))?;
        assert_eq!(std::fs::read_to_string(&receipt)?, expected);
    }
    codex_utils_cargo_bin::write_executable(&executable, "#!/bin/sh\nexit 7\n")?;
    let error = run_update_action(
        UpdateAction::Daemon(DaemonUpdateSource::ThisCli),
        Some(&executable),
    )
    .unwrap_err();
    assert!(error.to_string().contains("Daemon update failed"));
    Ok(())
}
