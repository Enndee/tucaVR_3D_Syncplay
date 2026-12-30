//! Serializes ownership of asynchronous playback replacement requests.
//! All methods are called while holding the bridge's request mutex.
#[derive(Default)]
pub struct OpenRequests {
    current: i64,
    status: i32,
    pause_latched: bool,
    exhausted: bool,
}

impl OpenRequests {
    pub fn begin(&mut self) -> i64 {
        // Never reuse a positive ID. Exhaustion fails closed for this process.
        if self.current == i64::MAX { self.status = -2; self.exhausted = true; return 0; }
        self.current += 1;
        self.status = 0;
        self.pause_latched = false;
        self.current
    }

    pub fn is_current(&self, id: i64) -> bool { !self.exhausted && id > 0 && id == self.current }

    pub fn complete(&mut self, id: i64, success: bool) {
        if self.is_current(id) { self.status = if success { 1 } else { -1 }; }
    }

    pub fn status(&self, id: i64) -> i32 {
        if self.is_current(id) { self.status } else { -2 }
    }

    pub fn pause(&mut self, id: i64) -> bool {
        if !self.is_current(id) { return false; }
        self.pause_latched = true;
        true
    }

    pub fn is_paused(&self, id: i64) -> bool {
        self.is_current(id) && self.pause_latched
    }

    pub fn authorize(&mut self, id: i64) -> bool {
        if !self.is_current(id) || self.status != 1 { return false; }
        self.pause_latched = false;
        true
    }

    pub fn may_play(&self) -> bool { !self.exhausted && !self.pause_latched }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn success_failure_and_supersession_are_request_specific() {
        let mut state = OpenRequests::default();
        let first = state.begin();
        assert_eq!(state.status(first), 0);
        state.complete(first, false);
        assert_eq!(state.status(first), -1);
        let second = state.begin();
        assert_eq!(state.status(first), -2);
        state.complete(first, true);
        assert_eq!(state.status(second), 0);
        state.complete(second, true);
        assert_eq!(state.status(second), 1);
        state.begin(); // stop or replacement invalidates synchronously
        assert_eq!(state.status(second), -2);
        assert_eq!(state.status(0), -2);
    }

    #[test]
    fn id_exhaustion_does_not_reuse_a_request() {
        let mut state = OpenRequests { current: i64::MAX, status: 1, pause_latched: false, exhausted: false };
        assert_eq!(state.begin(), 0);
        assert_eq!(state.status(i64::MAX), -2);
        assert!(!state.is_current(i64::MAX));
        assert!(!state.pause(i64::MAX));
        assert!(!state.may_play());
        assert_eq!(state.begin(), 0);
    }

    #[test]
    fn late_async_completion_cannot_revive_replaced_request() {
        use std::sync::{Arc, Mutex, mpsc};
        use std::thread;
        let state = Arc::new(Mutex::new(OpenRequests::default()));
        let old = state.lock().unwrap().begin();
        let worker_state = state.clone();
        let (resume, wait) = mpsc::channel();
        let worker = thread::spawn(move || {
            wait.recv().unwrap();
            worker_state.lock().unwrap().complete(old, true);
        });
        let new = state.lock().unwrap().begin();
        resume.send(()).unwrap();
        worker.join().unwrap();
        let state = state.lock().unwrap();
        assert_eq!(state.status(old), -2);
        assert_eq!(state.status(new), 0);
    }

    #[test]
    fn pause_is_latched_through_open_and_only_current_success_can_authorize() {
        let mut state = OpenRequests::default();
        let old = state.begin();
        assert!(state.pause(old));
        assert!(!state.authorize(old));
        assert!(!state.may_play());
        state.complete(old, true);
        assert!(!state.may_play());
        assert!(state.authorize(old));
        assert!(state.may_play());
        assert!(state.pause(old));
        let new = state.begin();
        assert!(state.pause(new));
        state.complete(new, true);
        assert!(!state.authorize(old));
        assert!(!state.pause(old));
        assert!(!state.may_play());
        assert!(state.authorize(new));
        assert!(!state.is_paused(old));
        assert!(state.may_play());
    }

    #[test]
    fn delayed_pause_worker_cannot_pause_authorized_or_replaced_session() {
        let mut state = OpenRequests::default();
        let first = state.begin();
        state.pause(first);
        state.complete(first, true);
        // The queued worker checks again while holding the request lock.
        assert!(state.is_paused(first));
        state.authorize(first);
        assert!(!state.is_paused(first));
        state.pause(first);
        let second = state.begin();
        state.pause(second);
        assert!(!state.is_paused(first));
        assert!(state.is_paused(second));
    }
}