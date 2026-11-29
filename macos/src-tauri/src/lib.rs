pub mod account_checks;
pub mod app;
pub mod app_paths;
pub mod client;
pub mod codex_probe;
pub mod diag_log;
pub mod glyph;
pub mod install;
mod install_app;
pub mod install_check;
pub mod models;
mod native;
pub mod panes;
pub mod placement;
mod popover_menu;
mod popover_shape;
pub mod roundtrip;
#[cfg(feature = "ci-selftest")]
mod selftest;
pub mod settings;
mod share_sync;
pub mod terminal;
pub mod update;
mod update_app;
pub mod watcher;

pub fn run() {
    #[cfg(debug_assertions)]
    update_app::configure_self_test();
    app::run();
}
