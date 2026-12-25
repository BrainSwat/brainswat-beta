//! Notifications of Windows. The crate Tauri's own plugin is built on, without the plugin: that puts a script and commands
//! into every window, whose page is a web address and must not be able to call this program.

use serde_json::Value;
use tauri::AppHandle;
use tauri_winrt_notification::Toast;
use windows::core::HSTRING;
use windows::UI::Notifications::ToastNotificationManager;
use windows::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, GetWindowThreadProcessId};

/// One of our windows is what the operator looks at. Windows is asked and not our windows, which hold the page in a window
/// of another program (WebView2); with the screen locked, none is.
pub fn in_front() -> bool {
    let mut process = 0;
    unsafe { GetWindowThreadProcessId(GetForegroundWindow(), Some(&mut process)) };
    process == std::process::id()
}

/// A click goes to the window of the project, or to the one used last when it is about none.
pub fn show(app: &AppHandle, id: &str, news: &Value) {
    let (app, project) = (app.clone(), news["project"].as_str().map(String::from));
    let shown = Toast::new(id)
        .title(&crate::text(news, "title"))
        .text1(&crate::text(news, "text"))
        .on_activated(move |_| {
            match &project {
                Some(project) => crate::to_project(&app, project.clone(), true),
                None => crate::arrive(&app, None, Vec::new()),
            }
            Ok(())
        })
        .show();
    if let Err(error) = shown {
        eprintln!("notification: {error}");
    }
}

/// Take back what still lies in Windows' list: with the program gone, a click there would do nothing.
pub fn clear(id: &str) {
    let _ = ToastNotificationManager::History().and_then(|list| list.ClearWithId(&HSTRING::from(id)));
}
