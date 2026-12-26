//! The window's own buttons on Windows. It has no title bar: the page draws the three buttons in its top right corner, and
//! a child window of ours that shows nothing lies over them and answers for them. Only so does Windows 11 offer its snap
//! menu over the middle one, and the page needs no way to call this program: it is told what to draw, as in `hand_over`.
//!
//! A page that draws them says so with `data-shell` at its root (app/src/frame.ts). Every other one (the classic view, an error page
//! of the browser) gets the title bar of Windows.

use std::cell::{Cell, RefCell};

use tauri::WebviewWindow;
use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::HiDpi::{GetDpiForWindow, GetSystemMetricsForDpi};
use windows::Win32::UI::Input::KeyboardAndMouse::{TrackMouseEvent, TME_LEAVE, TME_NONCLIENT, TRACKMOUSEEVENT};
use windows::Win32::UI::Shell::{DefSubclassProc, SetWindowSubclass};
use windows::Win32::UI::WindowsAndMessaging::*;

/// One button in the page's own pixels, as app/src/window.css draws it.
const WIDTH: f64 = 46.0;
const HEIGHT: f64 = 48.0;
/// Said before a page begins to load: it is in this program, and draws the buttons if it can.
pub const TOLD_FIRST: &str = "window.bswatWindow='windows'";
/// How many pixels of the screen one of the page is, or nothing where the page draws no buttons.
const ASK: &str = "document.documentElement.hasAttribute('data-shell')?devicePixelRatio:0";
const TELL: u32 = WM_APP + 1;

struct Buttons {
    window: WebviewWindow,
    parent: HWND,
    drawn: Cell<bool>,
    /// The page's pixels against those of the monitor: more than 1 with larger text set in Windows.
    text: Cell<f64>,
    active: Cell<bool>,
    hot: Cell<u32>,
    down: Cell<u32>,
    tracking: Cell<bool>,
    /// What this page was told last.
    told: RefCell<Option<String>>,
}

/// Lay them over the page of a window that was made without a title bar.
pub fn attach(window: &WebviewWindow) {
    let it = window.clone();
    let _ = window.run_on_main_thread(move || {
        let Ok(parent) = it.hwnd() else { return };
        unsafe {
            let instance = GetModuleHandleW(None).ok().map(|module| HINSTANCE(module.0));
            let class = WNDCLASSW { lpfnWndProc: Some(answer), hInstance: instance.unwrap_or_default(), lpszClassName: CLASS, ..Default::default() };
            RegisterClassW(&class); // fails for the second window, whose class is there
            let active = GetForegroundWindow() == parent;
            let buttons = Box::new(Buttons {
                window: it, parent, active: Cell::new(active), drawn: Cell::new(true), text: Cell::new(1.0), hot: Cell::new(0), down: Cell::new(0),
                tracking: Cell::new(false), told: RefCell::default(),
            });
            let Ok(child) = CreateWindowExW(WINDOW_EX_STYLE(0), CLASS, PCWSTR::null(), WS_CHILD | WS_CLIPSIBLINGS, 0, 0, 0, 0, Some(parent), None, instance, None) else { return };
            SetWindowLongPtrW(child, GWLP_USERDATA, Box::into_raw(buttons) as isize);
            let _ = SetWindowSubclass(parent, Some(beside), 1, child.0 as usize);
            place(child);
        }
    });
}

/// A page has loaded: does it draw the buttons?
pub fn page_loaded(window: &WebviewWindow) {
    let it = window.clone();
    let _ = window.eval_with_callback(ASK, move |ratio| {
        let ratio: f64 = ratio.parse().unwrap_or(0.0);
        let Some((child, buttons)) = of_window(&it) else { return };
        let drawn = ratio > 0.0;
        if drawn {
            buttons.text.set(ratio / (unsafe { GetDpiForWindow(buttons.parent) } as f64 / 96.0));
        }
        if buttons.drawn.replace(drawn) != drawn {
            let _ = it.set_decorations(!drawn);
        }
        buttons.told.replace(None);
        place(child);
    });
}

const CLASS: PCWSTR = w!("BRAINSWAT_WINDOW_BUTTONS");

fn of_window(window: &WebviewWindow) -> Option<(HWND, &'static Buttons)> {
    let child = unsafe { FindWindowExW(Some(window.hwnd().ok()?), None, CLASS, PCWSTR::null()) }.ok()?;
    Some((child, of(child)?))
}

/// Used within one message only: it lives as long as its child window.
fn of(child: HWND) -> Option<&'static Buttons> {
    unsafe { (GetWindowLongPtrW(child, GWLP_USERDATA) as *const Buttons).as_ref() }
}

/// Over the buttons again, after the window changed. With a video over the whole screen there are none.
fn place(child: HWND) {
    let Some(buttons) = of(child) else { return };
    unsafe {
        let mut inside = RECT::default();
        let _ = GetClientRect(buttons.parent, &mut inside);
        let framed = GetWindowLongPtrW(buttons.parent, GWL_STYLE) as u32 & WS_CAPTION.0 == WS_CAPTION.0;
        let (width, height) = size(GetDpiForWindow(buttons.parent), buttons.text.get());
        let shown = if buttons.drawn.get() && framed { SWP_SHOWWINDOW } else { SWP_HIDEWINDOW };
        let _ = SetWindowPos(child, Some(HWND_TOP), inside.right - width, 0, width, height, SWP_NOACTIVATE | shown);
        let _ = PostMessageW(Some(child), TELL, WPARAM(0), LPARAM(0));
    }
}

/// All three together, in pixels of the screen.
fn size(dpi: u32, text: f64) -> (i32, i32) {
    let scale = dpi as f64 / 96.0 * text;
    ((3.0 * WIDTH * scale).round() as i32, (HEIGHT * scale).round() as i32)
}

/// What lies here. Along the top edge a window that is not maximised is pulled larger, as over any other title bar.
fn hit(x: i32, y: i32, width: i32, edge: i32) -> u32 {
    match (x, y) {
        _ if y < edge => if x >= width - edge { HTTOPRIGHT } else { HTTOP },
        _ if x * 3 < width => HTMINBUTTON,
        _ if x * 3 < width * 2 => HTMAXBUTTON,
        _ => HTCLOSE,
    }
}

fn is_button(hit: u32) -> bool {
    matches!(hit, HTMINBUTTON | HTMAXBUTTON | HTCLOSE)
}

/// The words the page's styles go by.
fn words(maximised: bool, active: bool, hot: u32, down: u32) -> String {
    let name = |hit| match hit { HTMINBUTTON => "min", HTMAXBUTTON => "max", HTCLOSE => "close", _ => "" };
    let mut words = Vec::new();
    if maximised { words.push("maximised".to_string()) }
    if !active { words.push("away".into()) }
    if is_button(hot) { words.push(format!("{}-{}", name(hot), if down == hot { "down" } else { "hot" })) }
    words.join(" ")
}

/// Tell the page, in a message of its own: within another one Tauri may be in the middle of something.
fn tell(buttons: &Buttons) {
    let now = words(unsafe { IsZoomed(buttons.parent) }.as_bool(), buttons.active.get(), buttons.hot.get(), buttons.down.get());
    if buttons.drawn.get() && buttons.told.borrow().as_ref() != Some(&now) {
        let _ = buttons.window.eval(format!("document.documentElement.dataset.window='{now}'"));
        buttons.told.replace(Some(now));
    }
}

fn change(child: HWND, buttons: &Buttons, hot: u32, down: u32) {
    if (buttons.hot.replace(hot), buttons.down.replace(down)) != (hot, down) {
        unsafe { let _ = PostMessageW(Some(child), TELL, WPARAM(0), LPARAM(0)); }
    }
}

unsafe extern "system" fn answer(child: HWND, message: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    let Some(buttons) = of(child) else { return DefWindowProcW(child, message, wparam, lparam) };
    let at = wparam.0 as u32;
    // Told once when the pointer leaves. A finger presses without having moved here.
    if matches!(message, WM_NCMOUSEMOVE | WM_NCLBUTTONDOWN | WM_NCLBUTTONUP) && !buttons.tracking.replace(true) {
        let mut track = TRACKMOUSEEVENT { cbSize: size_of::<TRACKMOUSEEVENT>() as u32, dwFlags: TME_LEAVE | TME_NONCLIENT, hwndTrack: child, dwHoverTime: 0 };
        let _ = TrackMouseEvent(&mut track);
    }
    match message {
        WM_NCHITTEST => {
            let (mut point, mut inside) = (POINT { x: lparam.0 as i16 as i32, y: (lparam.0 >> 16) as i16 as i32 }, RECT::default());
            let _ = (ScreenToClient(child, &mut point), GetClientRect(child, &mut inside));
            let edge = if IsZoomed(buttons.parent).as_bool() { 0 } else { GetSystemMetricsForDpi(SM_CYFRAME, GetDpiForWindow(child)) };
            return LRESULT(hit(point.x, point.y, inside.right, edge) as isize);
        }
        WM_NCMOUSEMOVE => change(child, buttons, if is_button(at) { at } else { 0 }, buttons.down.get()),
        WM_NCMOUSELEAVE => {
            buttons.tracking.set(false);
            change(child, buttons, 0, 0);
        }
        // Not to Windows, which would draw buttons of its own here.
        WM_NCLBUTTONDOWN | WM_NCLBUTTONDBLCLK if is_button(at) => {
            change(child, buttons, at, at);
            return LRESULT(0);
        }
        WM_NCLBUTTONUP if is_button(at) => {
            let pressed = buttons.down.get() == at;
            change(child, buttons, at, 0);
            if pressed {
                let command = match at {
                    HTMINBUTTON => SC_MINIMIZE,
                    HTCLOSE => SC_CLOSE,
                    _ if IsZoomed(buttons.parent).as_bool() => SC_RESTORE,
                    _ => SC_MAXIMIZE,
                };
                let _ = PostMessageW(Some(buttons.parent), WM_SYSCOMMAND, WPARAM(command as usize), lparam);
            }
            return LRESULT(0);
        }
        // The edge, and the window's menu.
        WM_NCLBUTTONDOWN | WM_NCLBUTTONDBLCLK | WM_NCRBUTTONDOWN | WM_NCRBUTTONUP => return SendMessageW(buttons.parent, message, Some(wparam), Some(lparam)),
        WM_ERASEBKGND => return LRESULT(1),
        TELL => {
            tell(buttons);
            return LRESULT(0);
        }
        WM_NCDESTROY => {
            SetWindowLongPtrW(child, GWLP_USERDATA, 0);
            drop(Box::from_raw(buttons as *const Buttons as *mut Buttons));
        }
        _ => {}
    }
    DefWindowProcW(child, message, wparam, lparam)
}

/// What the window itself is told.
unsafe extern "system" fn beside(parent: HWND, message: u32, wparam: WPARAM, lparam: LPARAM, _: usize, child: usize) -> LRESULT {
    let done = DefSubclassProc(parent, message, wparam, lparam);
    let child = HWND(child as *mut _);
    match message {
        WM_SIZE | WM_DPICHANGED | WM_STYLECHANGED => place(child),
        WM_ACTIVATE => {
            if let Some(buttons) = of(child) {
                buttons.active.set(wparam.0 as u32 & 0xffff != WA_INACTIVE);
                let _ = PostMessageW(Some(child), TELL, WPARAM(0), LPARAM(0));
            }
        }
        _ => {}
    }
    done
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_corner_closes_a_maximised_window_and_pulls_any_other() {
        for (dpi, all) in [(96, (138, 48)), (120, (173, 60)), (144, (207, 72)), (192, (276, 96))] {
            let (width, height) = size(dpi, 1.0);
            assert_eq!((width, height), all);
            assert_eq!([0, width / 2, width - 1].map(|x| hit(x, 0, width, 0)), [HTMINBUTTON, HTMAXBUTTON, HTCLOSE]);
            assert_eq!([0, width - 1].map(|x| hit(x, 0, width, 4)), [HTTOP, HTTOPRIGHT]);
            assert_eq!(hit(width - 1, 4, width, 4), HTCLOSE);
        }
        assert_eq!(size(96, 1.5), (207, 72));
    }

    #[test]
    fn a_button_is_down_only_under_the_pointer() {
        assert_eq!(words(false, true, 0, HTCLOSE), "");
        assert_eq!(words(true, false, HTMAXBUTTON, 0), "maximised away max-hot");
        assert_eq!(words(false, true, HTCLOSE, HTCLOSE), "close-down");
    }
}
