//! The ONLY place the shell differs between operating systems. Everything else is shared.

use std::process::Command;

/// File name of the frozen engine inside the app's resources.
pub fn engine_file_name() -> &'static str {
    if cfg!(windows) {
        "mx5flex-engine.exe"
    } else {
        "mx5flex-engine"
    }
}

/// Keep the engine (and every tool it runs) from opening console windows on Windows.
#[allow(unused_variables)]
pub fn hide_console(cmd: &mut Command) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
}

/// macOS only: replace the standard app menu's Quit.
///
/// The standard Quit item (and so Cmd-Q) asks macOS to terminate the app directly; the app is
/// only told when it is already too late to refuse. Our own Quit item asks the app instead
/// (`AppHandle::exit`), which raises `RunEvent::ExitRequested` — and that is where lib.rs refuses
/// to leave while the MX5 is being written. Windows and Linux have no app menu and keep none.
pub fn install_menu(app: &tauri::App) -> tauri::Result<()> {
    if !cfg!(target_os = "macos") {
        return Ok(());
    }
    use tauri::menu::{Menu, MenuItem, PredefinedMenuItem, Submenu};
    let h = app.handle();
    let quit = MenuItem::with_id(h, QUIT_ID, "Quit MX5-flex", true, Some("CmdOrCtrl+Q"))?;
    let app_menu = Submenu::with_items(
        h,
        "MX5-flex",
        true,
        &[
            &PredefinedMenuItem::about(h, None, None)?,
            &PredefinedMenuItem::separator(h)?,
            &PredefinedMenuItem::hide(h, None)?,
            &PredefinedMenuItem::hide_others(h, None)?,
            &PredefinedMenuItem::show_all(h, None)?,
            &PredefinedMenuItem::separator(h)?,
            &quit,
        ],
    )?;
    let edit = Submenu::with_items(
        h,
        "Edit",
        true,
        &[
            &PredefinedMenuItem::undo(h, None)?,
            &PredefinedMenuItem::redo(h, None)?,
            &PredefinedMenuItem::separator(h)?,
            &PredefinedMenuItem::cut(h, None)?,
            &PredefinedMenuItem::copy(h, None)?,
            &PredefinedMenuItem::paste(h, None)?,
            &PredefinedMenuItem::select_all(h, None)?,
        ],
    )?;
    let window = Submenu::with_items(
        h,
        "Window",
        true,
        &[&PredefinedMenuItem::minimize(h, None)?, &PredefinedMenuItem::close_window(h, None)?],
    )?;
    app.set_menu(Menu::with_items(h, &[&app_menu, &edit, &window])?)?;
    app.on_menu_event(|app, event| {
        if event.id() == QUIT_ID {
            app.exit(0);
        }
    });
    Ok(())
}

const QUIT_ID: &str = "quit";
