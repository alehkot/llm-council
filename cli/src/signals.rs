//! Ctrl-C detaches this client from a run; it never cancels the backend's work.
use std::{
    io,
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

static INTERRUPTED: AtomicBool = AtomicBool::new(false);
extern "C" fn interrupt(_: libc::c_int) {
    INTERRUPTED.store(true, Ordering::Relaxed);
}

/// Until dropped, Ctrl-C is recorded instead of ending the process. Without
/// SA_RESTART it also ends a blocking terminal read, so a question can be left.
pub struct SignalGuard(libc::sigaction);
impl SignalGuard {
    pub fn install() -> io::Result<Self> {
        INTERRUPTED.store(false, Ordering::Relaxed);
        // SAFETY: both initialized sigaction structs are valid for this call.
        unsafe {
            let mut action: libc::sigaction = std::mem::zeroed();
            let mut old: libc::sigaction = std::mem::zeroed();
            action.sa_sigaction = interrupt as *const () as usize;
            libc::sigemptyset(&mut action.sa_mask);
            if libc::sigaction(libc::SIGINT, &action, &mut old) != 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(Self(old))
        }
    }
}
impl Drop for SignalGuard {
    fn drop(&mut self) {
        // SAFETY: restores the action saved by install.
        unsafe {
            libc::sigaction(libc::SIGINT, &self.0, std::ptr::null_mut());
        }
        INTERRUPTED.store(false, Ordering::Relaxed);
    }
}

pub fn is_interrupted() -> bool {
    INTERRUPTED.load(Ordering::Relaxed)
}

/// Resolves soon after Ctrl-C, so a request in progress never delays detaching.
pub async fn interrupted() {
    while !is_interrupted() {
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}
