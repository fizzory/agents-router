//! One manual user-folder sync for both webviews. Only opening the popover
//! reads the Python check cache; that read cannot launch a subprocess.
use crate::{
    client::{ClientError, CommandOutcome},
    models::{ShareCheck, ShareSyncReport, Snapshot},
};
use serde::{Deserialize, Serialize};
use std::{
    fs::OpenOptions,
    io::{BufRead, BufReader, Read},
    os::unix::fs::OpenOptionsExt,
    path::Path,
    sync::Mutex,
    time::Duration,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct ShareCounts {
    pub to_sync: u64,
    pub waits: u64,
}

pub fn read_pending(paths: &crate::app_paths::AppPaths) -> Option<ShareCounts> {
    if paths.test {
        crate::app_paths::check_share_cache(&paths.agt_home.path).ok()?;
    }
    read_user_entry(&paths.agt_home.path)
}

fn read_user_entry(home: &Path) -> Option<ShareCounts> {
    #[derive(Deserialize)]
    struct UserEntry {
        #[serde(flatten)]
        counts: ShareCounts,
        started: u64,
    }
    // The producer puts only the user counts before the first newline. Read a
    // bounded prefix even when the rest of the inventory is several megabytes.
    const HEADER_LIMIT: u64 = 256;
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(home.join("cache/share/pending.json"))
        .ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut line = Vec::new();
    BufReader::new(file.take(HEADER_LIMIT))
        .read_until(b'\n', &mut line)
        .ok()?;
    let value = line.strip_prefix(b"{\"user\":")?.strip_suffix(b",\n")?;
    let entry: UserEntry = serde_json::from_slice(value).ok()?;
    match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK)
        .open(home.join("state/share/cache-invalidated"))
    {
        Ok(file) => {
            if !file.metadata().ok()?.is_file() {
                return None;
            }
            let mut stamp = String::new();
            file.take(32).read_to_string(&mut stamp).ok()?;
            if entry.started < stamp.trim().parse::<u64>().ok()? {
                return None;
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(_) => return None,
    }
    Some(entry.counts)
}

#[derive(Clone, Debug, Default, PartialEq, Serialize)]
#[serde(tag = "phase", rename_all = "snake_case")]
pub enum SyncStatus {
    #[default]
    Idle,
    Syncing,
    Background,
    Synced {
        pending: ShareCheck,
    },
    Partial {
        written: usize,
        failed: usize,
        pending: ShareCheck,
    },
    Failed {
        reason: String,
        pending: Option<ShareCheck>,
    },
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct SyncSnapshot {
    run_id: u64,
    #[serde(flatten)]
    pub status: SyncStatus,
}

#[derive(Default)]
pub struct SyncController(Mutex<SyncSnapshot>);

impl SyncController {
    pub fn status(&self) -> SyncSnapshot {
        self.0.lock().expect("sync state").clone()
    }

    pub fn begin(&self, publish: impl FnOnce(&SyncSnapshot)) -> Option<u64> {
        let mut state = self.0.lock().expect("sync state");
        if state.status == SyncStatus::Syncing {
            return None;
        }
        state.run_id += 1;
        state.status = SyncStatus::Syncing;
        publish(&state);
        Some(state.run_id)
    }

    fn update(
        &self,
        run: u64,
        status: SyncStatus,
        publish: impl FnOnce(&SyncSnapshot),
    ) -> SyncSnapshot {
        let mut state = self.0.lock().expect("sync state");
        if state.run_id == run {
            state.status = status;
            publish(&state);
        }
        state.clone()
    }

    /// Reply to the click at completion or the deadline. The same task owns
    /// the sync until it exits, even if the window that asked for it closes.
    pub async fn run(
        &self,
        run: u64,
        sync: impl std::future::Future<Output = Result<CommandOutcome, ClientError>>,
        reply: tokio::sync::oneshot::Sender<SyncSnapshot>,
        publish: impl Fn(&SyncSnapshot),
    ) -> bool {
        tokio::pin!(sync);
        let (result, reply) =
            match tokio::time::timeout(Duration::from_secs(15 * 60), &mut sync).await {
                Ok(result) => (result, Some(reply)),
                Err(_) => {
                    let _ = reply.send(self.update(run, SyncStatus::Background, &publish));
                    (sync.await, None)
                }
            };
        let snapshot = self.update(run, outcome(result), publish);
        let success =
            snapshot.run_id == run && matches!(snapshot.status, SyncStatus::Synced { .. });
        if let Some(reply) = reply {
            let _ = reply.send(snapshot);
        }
        success
    }

    pub fn clear_success(&self, run: u64, publish: impl FnOnce(&SyncSnapshot)) {
        let mut state = self.0.lock().expect("sync state");
        if state.run_id == run && matches!(state.status, SyncStatus::Synced { .. }) {
            state.status = SyncStatus::Idle;
            publish(&state);
        }
    }
}

pub fn outcome(result: Result<CommandOutcome, ClientError>) -> SyncStatus {
    let reason = match result {
        Ok(CommandOutcome::Data(snapshot)) => match *snapshot {
            Snapshot::ShareSync(ShareSyncReport::Run {
                written,
                failed,
                pending,
            }) => {
                if failed.is_empty() {
                    return SyncStatus::Synced { pending };
                }
                if !written.is_empty() {
                    return SyncStatus::Partial {
                        written: written.len(),
                        failed: failed.len(),
                        pending,
                    };
                }
                return SyncStatus::Failed {
                    reason: failed[0].message.clone(),
                    pending: Some(pending),
                };
            }
            Snapshot::ShareSync(ShareSyncReport::Off { message, .. }) => message,
            _ => "Unexpected sync report".into(),
        },
        Ok(CommandOutcome::Refused(error) | CommandOutcome::NeedsUserWords(error)) => error.message,
        Ok(CommandOutcome::NeedsChoice(_)) => "Sharing needs your choice.".into(),
        Err(ClientError::TimedOut) => "agt timed out.".into(),
        Err(ClientError::Exit { stderr, .. }) if !stderr.is_empty() => stderr,
        Err(
            ClientError::Execution(message)
            | ClientError::InvalidResponse(message)
            | ClientError::InvalidRequest(message),
        ) => message,
        Err(error) => error.kind(),
    };
    SyncStatus::Failed {
        reason,
        pending: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::client::{AgtClient, Request};
    use crate::{client::interpret_exit, models::CommandKind, terminal::tests::Scratch};
    use std::{fs, os::unix::fs::PermissionsExt, sync::Arc};
    use tokio::{sync::oneshot, time::timeout};

    #[test]
    fn duplicate_clicks_and_an_old_success_timeout_do_not_replace_a_new_run() {
        let sync = SyncController::default();
        let run = sync.begin(|_| ()).unwrap();
        assert!(sync.begin(|_| panic!("duplicate start")).is_none());
        let success = outcome(interpret_exit(
            CommandKind::ShareSync,
            Some(0),
            include_bytes!("../../../tests/fixtures/app/share-sync-backed.json"),
            b"",
        ));
        assert!(matches!(success, SyncStatus::Synced { .. }));
        sync.update(run, success, |_| ());
        sync.begin(|_| ()).unwrap();
        sync.clear_success(run, |_| panic!("cleared newer run"));
        assert_eq!(sync.status().status, SyncStatus::Syncing);
        let partial = outcome(interpret_exit(
            CommandKind::ShareSync,
            Some(1),
            include_bytes!("../../../tests/fixtures/app/share-sync-partial.json"),
            b"",
        ));
        assert!(matches!(
            partial,
            SyncStatus::Partial {
                written: 1,
                failed: 1,
                ..
            }
        ));
    }

    #[test]
    fn incomplete_sync_keeps_unknown_counts() {
        let status = outcome(interpret_exit(
            CommandKind::ShareSync,
            Some(0),
            include_bytes!("../../../tests/fixtures/app/share-sync-incomplete.json"),
            b"",
        ));
        assert!(matches!(
            status,
            SyncStatus::Synced {
                pending: ShareCheck {
                    check_complete: false,
                    to_sync: None,
                    waits: None,
                    last_checked_at: None
                }
            }
        ));
    }

    #[test]
    fn a_refusal_or_failed_write_preserves_the_reason() {
        for (code, stdout, stderr, reason) in [
            (2, "Worker cannot sync", "", "Worker cannot sync"),
            (1, "", "Folders are busy", "Folders are busy"),
            (
                1,
                include_str!("../../../tests/fixtures/app/share-sync-failed.json"),
                "",
                "couldn't write it (destination is read-only); the next run tries again",
            ),
        ] {
            let status = outcome(interpret_exit(
                CommandKind::ShareSync,
                Some(code),
                stdout.as_bytes(),
                stderr.as_bytes(),
            ));
            assert!(matches!(status, SyncStatus::Failed { reason: text, .. } if text == reason));
        }
    }

    fn release_gate(dir: &Path, name: &str) {
        use std::io::Write;
        // A signalled fake may already have died. Fail immediately if no reader remains.
        OpenOptions::new()
            .write(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(dir.join(name))
            .unwrap()
            .write_all(b"x")
            .unwrap();
    }

    #[tokio::test]
    async fn deadline_detaches_without_signalling_and_publishes_current_late_result() {
        let dir = Scratch::new("background-sync");
        let launcher = dir.0.join("agt");
        fs::write(
            &launcher,
            r#"#!/usr/bin/env -S python3 -I -S
import os, signal, sys
from pathlib import Path

def gate(name):
    os.mkfifo(name)
    return os.open(name, os.O_RDWR)

release = gate('release')
descendant = gate('descendant')
for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, lambda *_: Path('signalled').touch())
if os.fork() == 0:
    signal.alarm(60)
    os.read(descendant, 1)  # keep the output pipes open across the launcher's exit
    os._exit(0)
signal.alarm(60)
sys.stdout.write(' ' * 200000)
sys.stdout.flush()
print('agt-share-progress 1 0', file=sys.stderr, flush=True)
Path('ready').write_text(str(os.getpid()))
os.read(release, 1)
print('{"written":[{}],"failed":[],"check_complete":true,"to_sync":0,"waits":0}')
"#,
        )
        .unwrap();
        fs::set_permissions(&launcher, fs::Permissions::from_mode(0o700)).unwrap();
        let client = AgtClient::new(launcher, Some(dir.0.clone())).unwrap();
        let request = Request::new(CommandKind::ShareSync, Some(dir.0.clone()));
        let sync = Arc::new(SyncController::default());
        let run = sync.begin(|_| ()).unwrap();
        let (reply, response) = oneshot::channel();
        let (published, mut events) = tokio::sync::mpsc::unbounded_channel();
        let controller = sync.clone();
        let task = tokio::spawn(async move {
            controller
                .run(run, client.mutate(request), reply, |event| {
                    published.send(event.clone()).unwrap();
                })
                .await
        });
        let pid = timeout(Duration::from_secs(15), async {
            loop {
                if let Some(pid) = fs::read_to_string(dir.0.join("ready"))
                    .ok()
                    .and_then(|pid| pid.parse::<i32>().ok())
                {
                    break pid;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("fake sync ready");
        assert!(sync.begin(|_| panic!("duplicate sync")).is_none());
        tokio::time::pause();
        tokio::time::advance(Duration::from_secs(15 * 60)).await;
        tokio::time::resume();
        assert_eq!(
            timeout(Duration::from_secs(5), response)
                .await
                .unwrap()
                .unwrap()
                .status,
            SyncStatus::Background
        );
        assert_eq!(events.recv().await.unwrap().status, SyncStatus::Background);
        release_gate(&dir.0, "release");
        let finished = timeout(Duration::from_secs(10), task).await;
        release_gate(&dir.0, "descendant");
        assert!(finished
            .expect("launcher reaped despite inherited pipes")
            .unwrap());
        assert_eq!(unsafe { libc::kill(pid, 0) }, -1);
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ESRCH)
        );
        assert!(!dir.0.join("signalled").exists());
        let final_event = events.recv().await.unwrap();
        assert_eq!(final_event.run_id, run);
        assert!(matches!(final_event.status, SyncStatus::Synced { .. }));
    }

    #[tokio::test(start_paused = true)]
    async fn deadline_ignores_stale_late_result() {
        let sync = SyncController::default();
        let old = sync.begin(|_| ()).unwrap();
        let (reply, response) = oneshot::channel();
        let (release, gate) = oneshot::channel();
        let old_work = async {
            gate.await.unwrap();
            interpret_exit(
                CommandKind::ShareSync,
                Some(0),
                include_bytes!("../../../tests/fixtures/app/share-sync-empty.json"),
                b"",
            )
        };
        let (published_success, new) = tokio::join!(
            sync.run(old, old_work, reply, |event| assert_eq!(
                event.status,
                SyncStatus::Background
            )),
            async {
                assert_eq!(response.await.unwrap().status, SyncStatus::Background);
                let new = sync.begin(|_| ()).unwrap();
                release.send(()).unwrap();
                new
            }
        );
        assert!(!published_success);
        assert_eq!(sync.status().run_id, new);
        assert_eq!(sync.status().status, SyncStatus::Syncing);
    }

    #[tokio::test]
    async fn deadline_retry_and_relaunch_report_busy_and_allow_another_retry() {
        let dir = Scratch::new("locked-sync");
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let pythonpath = std::env::join_paths([repo.join("tests"), repo.join("src")]).unwrap();
        let launcher = dir.0.join("agt");
        fs::write(
            &launcher,
            r#"#!/usr/bin/env python3
import os, sys
from pathlib import Path
app = os.environ.get('AGT_APP_SHARE_SYNC', '')
import helpers  # isolate providers, PATH and launchd for every invocation
from agents_router import cli
from agents_router.settings_write import locked

os.environ.update(AGT_HOME=os.getcwd(), AGT_APP_SHARE_SYNC=app)
with open('calls', 'a') as calls:
    print(' '.join(sys.argv[1:]), file=calls)
if Path('ready').exists():
    sys.exit(cli.main())
import signal
signal.alarm(60)
with locked():
    os.mkfifo('release')
    gate = os.open('release', os.O_RDWR)
    Path('ready').touch()
    os.read(gate, 1)
print('{"written":[],"failed":[],"check_complete":true,"to_sync":0,"waits":0}')
"#,
        )
        .unwrap();
        fs::set_permissions(&launcher, fs::Permissions::from_mode(0o700)).unwrap();
        fs::write(dir.0.join("settings.toml"), "[share]\nenabled = true\n").unwrap();
        let client = AgtClient::with_env(
            launcher,
            vec![("PYTHONPATH", Some(pythonpath))],
            Some(dir.0.clone()),
        )
        .unwrap();
        let request = Request::new(CommandKind::ShareSync, Some(dir.0.clone()));
        let sync = Arc::new(SyncController::default());
        let old = sync.begin(|_| ()).unwrap();
        let (reply, response) = oneshot::channel();
        let (controller, child, first) = (sync.clone(), client.clone(), request.clone());
        let task = tokio::spawn(async move {
            controller
                .run(old, child.mutate(first), reply, |status| {
                    assert_eq!(status.status, SyncStatus::Background)
                })
                .await
        });
        timeout(Duration::from_secs(15), async {
            while !dir.0.join("ready").exists() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("old sync holds settings lock");
        tokio::time::pause();
        tokio::time::advance(Duration::from_secs(15 * 60)).await;
        tokio::time::resume();
        assert_eq!(
            timeout(Duration::from_secs(5), response)
                .await
                .unwrap()
                .unwrap()
                .status,
            SyncStatus::Background
        );
        let relaunched = SyncController::default();
        for controller in [sync.as_ref(), &relaunched] {
            let retry = controller.begin(|_| ()).expect("Retry available");
            let result = timeout(Duration::from_secs(10), client.mutate(request.clone()))
                .await
                .expect("agt returned busy");
            let busy = controller.update(retry, outcome(result), |_| ());
            assert!(
                matches!(busy.status, SyncStatus::Failed { ref reason, .. } if reason.contains("Another") && reason.contains("Try again")),
                "{busy:?}"
            );
        }
        release_gate(&dir.0, "release");
        assert!(!task.await.unwrap());
        let retry = sync
            .begin(|_| ())
            .expect("Retry still available after busy");
        let completed = sync.update(retry, outcome(client.mutate(request).await), |_| ());
        assert!(
            matches!(completed.status, SyncStatus::Synced { .. }),
            "{completed:?}"
        );
        let calls = fs::read_to_string(dir.0.join("calls")).unwrap();
        assert_eq!(
            calls.lines().collect::<Vec<_>>(),
            vec!["share sync --user-only --json"; 4]
        );
    }

    #[tokio::test]
    async fn share_sync_finishes_after_its_spawning_process_exits() {
        async fn wait_for_file(path: &Path) {
            timeout(Duration::from_secs(15), async {
                while !path.exists() {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
            .await
            .unwrap_or_else(|_| panic!("timed out waiting for {}", path.display()));
        }

        const HELPER_DIR: &str = "AGT_APP_SYNC_EXIT_TEST_DIR";
        if let Some(dir) = std::env::var_os(HELPER_DIR) {
            let dir = std::path::PathBuf::from(dir);
            let ready = dir.join("ready");
            let client = AgtClient::new(dir.join("agt"), Some(dir.clone())).unwrap();
            let request = Request::new(CommandKind::ShareSync, Some(dir));
            tokio::select! {
                result = client.mutate(request) => panic!("sync exited before release: {result:?}"),
                _ = wait_for_file(&ready) => {}
            }
            return;
        }

        let dir = Scratch::new("sync-after-exit");
        let launcher = dir.0.join("agt");
        fs::write(
            &launcher,
            r#"#!/usr/bin/env -S python3 -I -S
import os, signal
from pathlib import Path
signal.alarm(60)
os.mkfifo('release')
gate = os.open('release', os.O_RDWR)
Path('pid').write_text(str(os.getpid()))
Path('ready').touch()
os.read(gate, 1)
Path('finished').touch()
"#,
        )
        .unwrap();
        fs::set_permissions(&launcher, fs::Permissions::from_mode(0o700)).unwrap();
        // Give the helper its own group, as launchd does for the app.
        let mut helper = tokio::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "share_sync::tests::share_sync_finishes_after_its_spawning_process_exits",
            ])
            .env(HELPER_DIR, &dir.0)
            .process_group(0)
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let helper_group = helper.id().unwrap() as i32;
        let status = timeout(Duration::from_secs(20), helper.wait())
            .await
            .expect("helper exited")
            .unwrap();
        assert!(status.success(), "helper exited with {status}");
        let pid = fs::read_to_string(dir.0.join("pid"))
            .unwrap()
            .parse::<i32>()
            .unwrap();
        let sync_group = unsafe { libc::getpgid(pid) };
        release_gate(&dir.0, "release");
        wait_for_file(&dir.0.join("finished")).await;
        assert_eq!(sync_group, pid, "ShareSync must lead its own process group");
        assert_ne!(sync_group, helper_group);
    }

    #[test]
    fn oversized_pending_header_is_absent() {
        use std::io::Write;
        let dir = Scratch::new("huge-pending");
        let path = dir.0.join("cache/share/pending.json");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut file = fs::File::create(path).unwrap();
        file.write_all(br#"{"scopes":{"user":{"to_sync":1,"waits":0}}}"#)
            .unwrap();
        file.write_all(&vec![b' '; 4 * 1024 * 1024]).unwrap();
        assert_eq!(read_user_entry(&dir.0), None);
    }

    #[test]
    fn reads_counts_before_a_large_inventory() {
        use std::io::Write;
        let dir = Scratch::new("large-inventory");
        let path = dir.0.join("cache/share/pending.json");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut file = fs::File::create(path).unwrap();
        file.write_all(b"{\"user\":{\"started\":2,\"to_sync\":3,\"waits\":1},\n\"scopes\":{")
            .unwrap();
        file.write_all(&vec![b' '; 5 * 1024 * 1024]).unwrap();
        file.write_all(b"}}").unwrap();
        assert_eq!(
            read_user_entry(&dir.0),
            Some(ShareCounts {
                to_sync: 3,
                waits: 1
            })
        );
    }

    #[test]
    fn fifo_pending_cache_returns_without_a_writer() {
        use std::{sync::mpsc, time::Duration};
        let dir = Scratch::new("fifo-pending");
        let path = dir.0.join("cache/share/pending.json");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        assert!(std::process::Command::new("/usr/bin/mkfifo")
            .arg(&path)
            .status()
            .unwrap()
            .success());
        let home = dir.0.clone();
        let (send, receive) = mpsc::channel();
        let reader = std::thread::spawn(move || send.send(read_user_entry(&home)).unwrap());
        let result = receive.recv_timeout(Duration::from_secs(2));
        if result.is_err() {
            // Release a blocking implementation so a failing test leaves no thread.
            drop(
                fs::OpenOptions::new()
                    .read(true)
                    .write(true)
                    .open(path)
                    .unwrap(),
            );
        }
        reader.join().unwrap();
        assert_eq!(result, Ok(None));
    }

    #[test]
    fn only_a_valid_user_entry_supplies_counts() {
        let scratch = Scratch::new("share-pending");
        let path = scratch.0.join("cache/share/pending.json");
        assert_eq!(read_user_entry(&scratch.0), None);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        for content in [
            "broken",
            r#"{"scopes":{"repo":{"to_sync":4,"waits":3}}}"#,
            "{\"user\":{\"started\":0,\"to_sync\":-1,\"waits\":1},\n\"scopes\":{}}",
        ] {
            fs::write(&path, content).unwrap();
            assert_eq!(read_user_entry(&scratch.0), None);
        }
        fs::write(
            path,
            "{\"user\":{\"started\":0,\"to_sync\":3,\"waits\":2},\n\"scopes\":{}}",
        )
        .unwrap();
        assert_eq!(
            read_user_entry(&scratch.0),
            Some(ShareCounts {
                to_sync: 3,
                waits: 2
            })
        );
        let marker = scratch.0.join("state/share/cache-invalidated");
        fs::create_dir_all(marker.parent().unwrap()).unwrap();
        fs::write(marker, "1").unwrap();
        assert_eq!(read_user_entry(&scratch.0), None);
    }
}
