//! The windows around the workbench, one for each project, a tray icon and a few questions. What to do is decided by
//! `python -m ma_core.desktop`, which answers every call with one line of JSON; nothing is decided here.
//!
//! A window is told by its label only here. Which project it shows stands in its address (`?project=`), which the page
//! keeps right when it changes the project; it is read when it is needed and never noted down.
#![windows_subsystem = "windows"]

#[cfg(windows)]
mod buttons;
#[cfg(windows)]
mod notify;

use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::{NewWindowResponse, PageLoadEvent};
use tauri::{AppHandle, DragDropEvent, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent, Wry};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind, MessageDialogResult};
use tauri_plugin_opener::OpenerExt;

const WATCH: Duration = Duration::from_secs(3);
const DAY: Duration = Duration::from_secs(24 * 60 * 60);

struct Shell {
    words: Value,
    /// Where the workbench is, once the server runs.
    page: Mutex<Option<(Url, Url)>>,
    /// The windows that show the workbench, loaded.
    loaded: Mutex<HashSet<String>>,
    /// What was dropped on a window or chosen in Explorer, until the workbench in it can take it.
    arrived: Mutex<HashMap<String, Vec<String>>>,
    /// The window used last: what comes without a window of its own goes there.
    front: Mutex<String>,
    /// What a window was made for, until its address says it.
    made_for: Mutex<HashMap<String, String>>,
    count: AtomicUsize,
    /// Held while a window is looked for and made, so that two clicks do not make two. Never on the main thread, which the
    /// one who holds it waits for.
    making: Mutex<()>,
    starting: AtomicBool,
    waiting: AtomicBool,
    /// The program is ending: nothing is told any more, and nothing is started again.
    ending: AtomicBool,
    /// The input of the process that waits for news. It ends when this is closed.
    watch: Mutex<Option<ChildStdin>>,
    update: Mutex<Option<(String, String)>>,
    sign_in: CheckMenuItem<Wry>,
    check: MenuItem<Wry>,
    quit: MenuItem<Wry>,
}

impl Shell {
    fn say(&self, key: &str) -> String {
        self.words["words"][key].as_str().unwrap_or(key).to_string()
    }
}

fn program_dir() -> PathBuf {
    std::env::current_exe().ok().and_then(|exe| exe.parent().map(PathBuf::from)).unwrap_or_default()
}

fn python(action: &str) -> Command {
    let mut command = Command::new(program_dir().join("python").join("python.exe"));
    command.args(["-P", "-m", "ma_core.desktop", action]).current_dir(program_dir());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    command
}

/// One call to the Python part. Takes a while: never on the main thread.
fn ask(action: &str, value: Option<&str>) -> Value {
    match python(action).args(value).output() {
        Ok(out) => String::from_utf8_lossy(&out.stdout)
            .lines()
            .last()
            .and_then(|line| serde_json::from_str(line).ok())
            .unwrap_or_else(|| json!({"ok": false, "message": String::from_utf8_lossy(&out.stderr).trim()})),
        Err(error) => json!({"ok": false, "message": error.to_string()}),
    }
}

fn text(answer: &Value, key: &str) -> String {
    answer[key].as_str().unwrap_or_default().to_string()
}

/// A question with its answers; the number of the one chosen, the last one when it is closed. Not on the main thread.
fn choose(app: &AppHandle, title: String, message: String, answers: &[String]) -> usize {
    let buttons = match answers {
        [one] => MessageDialogButtons::OkCustom(one.clone()),
        [one, two] => MessageDialogButtons::OkCancelCustom(one.clone(), two.clone()),
        [one, two, three, ..] => MessageDialogButtons::YesNoCancelCustom(one.clone(), two.clone(), three.clone()),
        [] => MessageDialogButtons::Ok,
    };
    let chosen = app.dialog().message(message).title(title).kind(MessageDialogKind::Info).buttons(buttons).blocking_show_with_result();
    let last = answers.len().saturating_sub(1);
    match chosen {
        MessageDialogResult::Custom(label) => answers.iter().position(|a| *a == label).unwrap_or(last),
        MessageDialogResult::Yes | MessageDialogResult::Ok => 0,
        MessageDialogResult::No if answers.len() > 2 => 1,
        _ => last,
    }
}

/// What follows `--open`, as Explorer's menu starts us. A drive comes as `"D:\"`, which Windows' rules read as `D:"`: the
/// backslash belongs to the quote. No path has a quote in it.
fn to_open(args: impl Iterator<Item = String>) -> Vec<String> {
    let given = args.skip_while(|arg| arg != "--open").nth(1).filter(|path| !path.is_empty());
    given.map(|path| path.strip_suffix('"').map(|drive| format!("{drive}\\")).unwrap_or(path)).into_iter().collect()
}

/// Show a window, the one they were dropped on or else the one used last, and give its page these files and folders. The page
/// says what they are and asks; nothing is opened here.
fn arrive(app: &AppHandle, onto: Option<&str>, paths: Vec<String>) {
    let (handle, onto) = (app.clone(), onto.map(String::from));
    // A window that is made in an event of another one waits for itself for ever: always from a thread of its own.
    std::thread::spawn(move || {
        let label = bring(&handle, onto);
        if !paths.is_empty() {
            handle.state::<Shell>().arrived.lock().unwrap().insert(label.clone(), paths);
        }
        hand_over(&handle, &label);
    });
    // Looking at the page while it waits to quit does not take the quit back.
    if !app.state::<Shell>().waiting.load(Ordering::SeqCst) {
        start(app.clone());
    }
}

/// Bring a window to the front: this one, else the one used last, else any there is, else a new one. Not on the main thread.
fn bring(app: &AppHandle, label: Option<String>) -> String {
    let shell = app.state::<Shell>();
    let _making = shell.making.lock().unwrap();
    let last = shell.front.lock().unwrap().clone();
    let found = label.and_then(|label| app.get_webview_window(&label)).or_else(|| app.get_webview_window(&last)).or_else(|| app.webview_windows().into_values().next());
    if let Some(window) = found {
        to_front(&window);
        return window.label().into();
    }
    let page = shell.page.lock().unwrap().clone();
    make(app, page.map_or(WebviewUrl::default(), |(url, _)| WebviewUrl::External(url)), None)
}

fn to_front(window: &WebviewWindow) {
    let _ = window.show();
    let _ = window.unminimize();
    let _ = window.set_focus();
}

/// The project in this address, if it is one of the workbench.
fn project_in(app: &AppHandle, url: &Url) -> Option<String> {
    let (page, _) = app.state::<Shell>().page.lock().unwrap().clone()?;
    if url.origin() != page.origin() || url.path() != page.path() {
        return None;
    }
    url.query_pairs().find(|(key, value)| key == "project" && !value.is_empty()).map(|(_, value)| value.into_owned())
}

/// The project a window shows. Its address is empty until its page begins to load.
fn project_of(app: &AppHandle, window: &WebviewWindow) -> Option<String> {
    match window.url() {
        Ok(url) if url.scheme() != "about" => project_in(app, &url),
        _ => app.state::<Shell>().made_for.lock().unwrap().get(window.label()).cloned(),
    }
}

/// To the window of this project; one is made when it has none. The page that asks knows whether the one there is still
/// `alive`: a page that crashed is loaded again.
fn to_project(app: &AppHandle, project: String, alive: bool) {
    let app = app.clone();
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        let _making = shell.making.lock().unwrap();
        let Some((mut page, _)) = shell.page.lock().unwrap().clone() else { return };
        page.query_pairs_mut().append_pair("project", &project);
        if let Some(window) = app.webview_windows().into_values().find(|window| project_of(&app, window).as_ref() == Some(&project)) {
            if !alive {
                let _ = window.navigate(page);
            }
            return to_front(&window);
        }
        make(&app, WebviewUrl::External(page), Some(project));
    });
}

/// Make a window; its label. Not on the main thread, and with `making` held.
fn make(app: &AppHandle, target: WebviewUrl, project: Option<String>) -> String {
    let shell = app.state::<Shell>();
    let label = format!("w{}", shell.count.fetch_add(1, Ordering::SeqCst));
    if let Some(project) = project {
        shell.made_for.lock().unwrap().insert(label.clone(), project);
    }
    let (inside, outside, loading) = (app.clone(), app.clone(), app.clone());
    let mut window = WebviewWindowBuilder::new(app, &label, target)
        .title("BrainSwat")
        .inner_size(1360.0, 860.0)
        .min_inner_size(380.0, 480.0)
        .prevent_overflow_with_margin(tauri::LogicalSize::new(32.0, 32.0))
        // A window shows our own server and nothing else; every other address opens in the browser.
        .on_navigation(move |url| {
            let ours = matches!(url.scheme(), "tauri" | "about" | "blob" | "data")
                || url.host_str() == Some("tauri.localhost")
                || inside.state::<Shell>().page.lock().unwrap().as_ref().is_some_and(|(_, origin)| url.origin() == origin.origin());
            if !ours {
                outside_browser(&inside, url);
            }
            ours
        })
        .on_page_load(move |window, load| {
            let shell = loading.state::<Shell>();
            let page = shell.page.lock().unwrap().clone();
            let ours = page.is_some_and(|(page, _)| load.url().origin() == page.origin() && load.url().path() == page.path());
            if ours && matches!(load.event(), PageLoadEvent::Finished) {
                shell.loaded.lock().unwrap().insert(window.label().into());
            } else {
                shell.loaded.lock().unwrap().remove(window.label());
            }
            #[cfg(windows)]
            if matches!(load.event(), PageLoadEvent::Finished) {
                buttons::page_loaded(&window);
            }
            hand_over(&loading, window.label());
        })
        .on_document_title_changed(|window, title| {
            let _ = window.set_title(&title);
        })
        // The page asks for the window of a project as any page asks for a window. It gets none back: the window is made, or
        // found, after this event is over.
        .on_new_window(move |url, _| {
            match project_in(&outside, &url) {
                Some(project) => to_project(&outside, project, url.fragment() == Some("here")),
                None => outside_browser(&outside, &url),
            }
            NewWindowResponse::Deny
        });
    // Windows puts each window a little lower and further to the right: where there is no room for that, its corner would lie outside.
    let small = app.primary_monitor().ok().flatten().is_some_and(|screen| {
        let room = screen.work_area().size.to_logical::<f64>(screen.scale_factor());
        room.width < 1600.0 || room.height < 1000.0
    });
    if small {
        window = window.center();
    }
    if let Some(folder) = shell.words["webview"].as_str() {
        window = window.data_directory(PathBuf::from(folder));
    }
    #[cfg(windows)]
    {
        window = window.decorations(false).initialization_script(buttons::TOLD_FIRST);
    }
    match window.build() {
        #[cfg(windows)]
        Ok(window) => buttons::attach(&window),
        #[cfg(not(windows))]
        Ok(_) => {}
        Err(error) => eprintln!("window: {error}"),
    }
    label
}

/// The page is a web address, so it gets no way to call this program: one fixed line of script leaves a list of strings in
/// it. An address to open it with would do as well, but any other site could link to that.
fn hand_over(app: &AppHandle, label: &str) {
    let shell = app.state::<Shell>();
    let page = shell.page.lock().unwrap().clone();
    let (Some(window), Some((page, _))) = (app.get_webview_window(label), page) else { return };
    if !shell.arrived.lock().unwrap().contains_key(label) {
        return;
    }
    let loaded = shell.loaded.lock().unwrap().contains(label);
    if loaded {
        let Some(paths) = shell.arrived.lock().unwrap().remove(label) else { return };
        let paths = json!(paths);
        let _ = window.eval(format!("(window.bswatArrived??=[]).push({paths});window.dispatchEvent(new Event('bswat-arrived'))"));
    } else if window.url().is_ok_and(|now| now.origin() == page.origin() && now.path() != page.path()) {
        let _ = window.navigate(page); // the classic view does not know what to do with them
    }
}
fn outside_browser(app: &AppHandle, url: &Url) {
    if matches!(url.scheme(), "http" | "https" | "mailto") {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

/// See that the server runs, then show its page in the windows there are.
fn start(app: AppHandle) {
    if app.state::<Shell>().starting.swap(true, Ordering::SeqCst) {
        return;
    }
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        loop {
            let answer = ask("open", None);
            if let (Ok(url), Ok(origin)) = (text(&answer, "url").parse::<Url>(), text(&answer, "origin").parse::<Url>()) {
                let moved = shell.page.lock().unwrap().replace((url.clone(), origin.clone())).is_none_or(|(_, before)| before != origin);
                let _ = shell.sign_in.set_checked(answer["sign_in"] == true);
                let handle = app.clone();
                let _ = app.run_on_main_thread(move || {
                    for window in handle.webview_windows().into_values() {
                        let now = window.url().ok();
                        if moved || now.as_ref().is_none_or(|now| now.origin() != origin.origin()) {
                            let mut to = url.clone(); // the server may answer at another address now; the project stays
                            if let Some((_, project)) = now.iter().flat_map(|now| now.query_pairs()).find(|(key, _)| key == "project") {
                                to.query_pairs_mut().append_pair("project", &project);
                            }
                            let _ = window.navigate(to);
                        }
                    }
                });
                break;
            }
            let answers = [shell.say("retry"), shell.say("quit")];
            if choose(&app, shell.say("failed"), text(&answer, "message"), &answers) == 1 {
                end(&app);
                break;
            }
        }
        shell.starting.store(false, Ordering::SeqCst);
        set_waiting(&app, false);
    });
}

fn set_waiting(app: &AppHandle, on: bool) {
    let shell = app.state::<Shell>();
    shell.waiting.store(on, Ordering::SeqCst);
    let _ = shell.quit.set_text(shell.say(if on { "stay" } else { "quit" }));
    if let Some(tray) = app.tray_by_id("main") {
        let _ = tray.set_tooltip(Some(if on { format!("BrainSwat: {}", shell.say("waiting")) } else { "BrainSwat".into() }));
    }
}

/// Quit, after asking when work would be cut off. `true` when the program is ending.
fn quit(app: AppHandle) {
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        if shell.waiting.load(Ordering::SeqCst) {
            ask("wind-down", Some("off"));
            set_waiting(&app, false);
            return;
        }
        let question = text(&ask("status", None), "question");
        if !question.is_empty() {
            match choose(&app, shell.say("quit_title"), question, &[shell.say("quit_wait"), shell.say("quit_now"), shell.say("cancel")]) {
                0 => {
                    if ask("wind-down", Some("on"))["ok"] == true {
                        set_waiting(&app, true);
                        wait_and_quit(app.clone());
                    }
                    return;
                }
                1 => {}
                _ => return,
            }
        }
        end(&app);
    });
}

fn wait_and_quit(app: AppHandle) {
    std::thread::spawn(move || loop {
        std::thread::sleep(WATCH);
        if !app.state::<Shell>().waiting.load(Ordering::SeqCst) {
            return;
        }
        let status = ask("status", None);
        if status["winding_down"] == false {
            return set_waiting(&app, false); // taken back in the workbench
        }
        if status["ok"] == true && status["busy"] != true {
            return end(&app);
        }
    });
}

fn end(app: &AppHandle) {
    let shell = app.state::<Shell>();
    shell.ending.store(true, Ordering::SeqCst);
    drop(shell.watch.lock().unwrap().take()); // first, or the server would wait for its open question
    ask("stop", None);
    #[cfg(windows)]
    notify::clear(&text(&shell.words, "app_id"));
    app.exit(0);
}

/// Tell the operator what the server says is new, for as long as the program runs. What comes while one of our windows is
/// in front was seen there.
fn tell(app: AppHandle) {
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        let mut rest = Duration::ZERO;
        loop {
            let began = Instant::now();
            if let Ok(mut child) = python("watch").stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn() {
                {
                    let mut watch = shell.watch.lock().unwrap();
                    if shell.ending.load(Ordering::SeqCst) {
                        return; // and its input closes with it
                    }
                    *watch = child.stdin.take();
                }
                for line in child.stdout.take().into_iter().flat_map(|out| BufReader::new(out).lines()).map_while(Result::ok) {
                    let Ok(news) = serde_json::from_str::<Value>(&line) else { continue };
                    #[cfg(windows)]
                    if !shell.ending.load(Ordering::SeqCst) && news["title"].is_string() && !notify::in_front() {
                        notify::show(&app, &text(&shell.words, "app_id"), &news);
                    }
                }
                drop(shell.watch.lock().unwrap().take());
                let _ = child.wait();
            }
            if shell.ending.load(Ordering::SeqCst) {
                return;
            }
            rest = next_rest(rest, began.elapsed());
            std::thread::sleep(rest);
        }
    });
}

/// How long to wait before the watching process is started again: longer each time it ends soon after its start.
fn next_rest(last: Duration, ran: Duration) -> Duration {
    if ran > Duration::from_secs(60) { WATCH } else { (last * 2).clamp(WATCH, Duration::from_secs(300)) }
}

/// Look for a new version. Told only in the menu unless `asked`, so that it never interrupts.
fn check_update(app: &AppHandle, asked: bool) {
    let shell = app.state::<Shell>();
    let answer = ask("check-update", None);
    let message = text(&answer, "message");
    let Some(version) = answer["version"].as_str() else {
        if asked {
            choose(app, "BrainSwat".into(), message, &[shell.say("ok")]);
        }
        return;
    };
    let _ = shell.check.set_text(format!("{} {version}", shell.say("update_title")));
    *shell.update.lock().unwrap() = Some((version.into(), message));
}

fn update(app: AppHandle) {
    std::thread::spawn(move || {
        let shell = app.state::<Shell>();
        if shell.update.lock().unwrap().is_none() {
            check_update(&app, true);
        }
        let Some((version, message)) = shell.update.lock().unwrap().clone() else { return };
        let cut_off = text(&ask("status", None), "cut_off");
        let message = if cut_off.is_empty() { message } else { format!("{message}\n\n{cut_off}") };
        if choose(&app, shell.say("update_title"), message, &[shell.say("update_now"), shell.say("later")]) != 0 {
            return;
        }
        let got = ask("get-update", Some(&version));
        let installer = text(&got, "installer");
        if installer.is_empty() {
            choose(&app, shell.say("update_title"), text(&got, "message"), &[shell.say("ok")]);
            return;
        }
        // It shows its progress only, stops the server, replaces the files and opens the program again.
        if Command::new(installer).arg("/UPDATE").spawn().is_ok() {
            app.exit(0);
        }
    });
}

fn main() {
    let args: Vec<String> = std::env::args_os().map(|arg| arg.to_string_lossy().into_owned()).collect();
    let hidden = args.iter().any(|arg| arg == "--hidden");
    // Explorer starts us in the folder that was clicked, which could not be moved or deleted while we run.
    let _ = std::env::set_current_dir(program_dir());
    let mut context = tauri::generate_context!();
    // A trial beside a real installation is a program of its own: it must not wake the real one, nor the other way round.
    if let Some(name) = std::env::var("BSWAT_APP_NAME").ok().filter(|name| !name.is_empty()) {
        let identifier = &mut context.config_mut().identifier;
        *identifier = format!("{identifier}.{name}");
    }
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_single_instance::init(|app, args, _| arrive(app, None, to_open(args.into_iter()))))
        .setup(move |app| {
            let words = ask("words", None);
            let say = |key: &str| words["words"][key].as_str().unwrap_or(key).to_string();
            let open = MenuItem::with_id(app, "open", say("open"), true, None::<&str>)?;
            let sign_in = CheckMenuItem::with_id(app, "sign-in", say("sign_in"), true, words["sign_in"] == true, None::<&str>)?;
            let check = MenuItem::with_id(app, "check", say("check"), true, None::<&str>)?;
            let quit_item = MenuItem::with_id(app, "quit", say("quit"), true, None::<&str>)?;
            let line = PredefinedMenuItem::separator(app)?;
            let menu = Menu::with_items(app, &[&open, &sign_in, &check, &line, &quit_item])?;
            app.manage(Shell {
                words,
                page: Mutex::new(None),
                loaded: Mutex::default(),
                arrived: Mutex::default(),
                front: Mutex::default(),
                made_for: Mutex::default(),
                count: AtomicUsize::new(0),
                making: Mutex::new(()),
                starting: AtomicBool::new(false),
                waiting: AtomicBool::new(false),
                ending: AtomicBool::new(false),
                watch: Mutex::default(),
                update: Mutex::new(None),
                sign_in,
                check,
                quit: quit_item,
            });
            TrayIconBuilder::with_id("main")
                .icon(app.default_window_icon().unwrap().clone())
                .tooltip("BrainSwat")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                        arrive(tray.app_handle(), None, Vec::new());
                    }
                })
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => arrive(app, None, Vec::new()),
                    "quit" => quit(app.clone()),
                    "check" => update(app.clone()),
                    "sign-in" => {
                        let app = app.clone();
                        std::thread::spawn(move || {
                            let shell = app.state::<Shell>();
                            let on = shell.sign_in.is_checked().unwrap_or(false);
                            let answer = ask("sign-in", Some(if on { "on" } else { "off" }));
                            let _ = shell.sign_in.set_checked(answer["sign_in"] == true);
                        });
                    }
                    _ => {}
                })
                .build(app)?;
            if hidden {
                start(app.handle().clone());
            } else {
                arrive(app.handle(), None, to_open(args.into_iter()));
            }
            tell(app.handle().clone());
            let handle = app.handle().clone();
            std::thread::spawn(move || {
                std::thread::sleep(Duration::from_secs(60));
                loop {
                    check_update(&handle, false);
                    std::thread::sleep(DAY);
                }
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            let (app, label) = (window.app_handle(), window.label());
            let shell = app.state::<Shell>();
            match event {
                // The server goes on in any case. The last window only hides and comes back from the tray; the others close.
                WindowEvent::CloseRequested { api, .. } => {
                    if !app.webview_windows().iter().any(|(other, it)| other != label && it.is_visible().unwrap_or(false)) {
                        let _ = window.hide();
                        api.prevent_close();
                    }
                }
                WindowEvent::Destroyed => {
                    shell.loaded.lock().unwrap().remove(label);
                    shell.arrived.lock().unwrap().remove(label);
                    shell.made_for.lock().unwrap().remove(label);
                }
                WindowEvent::Focused(true) => *shell.front.lock().unwrap() = label.into(),
                WindowEvent::DragDrop(DragDropEvent::Drop { paths, .. }) => {
                    arrive(app, Some(label), paths.iter().map(|path| path.to_string_lossy().into_owned()).collect());
                }
                _ => {}
            }
        })
        .run(context)
        .expect("the window could not be created");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_watch_that_keeps_ending_is_started_less_and_less_often() {
        let mut rest = Duration::ZERO;
        let rests: Vec<u64> = (0..9).map(|_| { rest = next_rest(rest, Duration::from_secs(1)); rest.as_secs() }).collect();
        assert_eq!(rests, [3, 6, 12, 24, 48, 96, 192, 300, 300]);
        assert_eq!(next_rest(rest, Duration::from_secs(3600)), WATCH);
    }

    #[test]
    fn a_drive_from_explorers_menu_keeps_its_backslash() {
        let args = |path: &str| to_open(["BrainSwat.exe", "--open", path].map(String::from).into_iter());
        assert_eq!(args("D:\""), ["D:\\"]);
        assert_eq!(args("C:\\a folder"), ["C:\\a folder"]);
        assert!(args("").is_empty() && to_open(["--hidden".to_string()].into_iter()).is_empty());
    }
}
