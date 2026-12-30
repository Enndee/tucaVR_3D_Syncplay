//! Fail-closed policy for an experimental sender, not an audio mute implementation.
//! Route epochs are coordinator fences, not TQA2 packet generations. Source identity
//! is an opaque value supplied by the authenticated session, never a UI selection.

#[derive(Debug, PartialEq, Eq)]
pub struct MuteAck {
    pub epoch: u64,
    pub session: String,
    pub source: String,
    pub muted: bool,
    pub capability: &'static str,
}

#[derive(Default)]
pub struct ExperimentalRoute {
    last_epoch: u64,
    active: Option<(u64, String, String)>,
    muted: bool,
}

impl ExperimentalRoute {
    /// Requires an explicit debug-build opt-in and authenticated source binding.
    /// A live lease cannot be replaced by another prepare.
    pub fn prepare(&mut self, debug_build: bool, opted_in: bool, epoch: u64,
                   authenticated_session: &str, authenticated_source: &str, selected_source: &str) -> bool {
        // Never replace a live lease before its remote receiver has stopped.
        if self.active.is_some() { return false; }
        if !debug_build || !opted_in || epoch <= self.last_epoch || epoch == 0
            || authenticated_session.is_empty() || authenticated_source.is_empty()
            || authenticated_source != selected_source {
            return false;
        }
        self.last_epoch = epoch;
        self.active = Some((epoch, authenticated_session.to_owned(), authenticated_source.to_owned()));
        true
    }

    /// Call only after a session-enforced local output disable is confirmed.
    /// A volume setting, TQA2 RESET ACK, or callback scheduling is not proof.
    pub fn confirm_muted(&mut self, epoch: u64, authenticated_session: &str, authenticated_source: &str,
                         output_disabled: bool) -> Option<MuteAck> {
        if !self.matches(epoch, authenticated_session, authenticated_source) { return None; }
        if !output_disabled {
            self.invalidate();
            return None;
        }
        self.muted = true;
        Some(MuteAck { epoch, session: authenticated_session.to_owned(), source: authenticated_source.to_owned(), muted: true, capability: "exclusive_audio_v1" })
    }

    pub fn sender_allowed(&self, epoch: u64, authenticated_session: &str, authenticated_source: &str) -> bool {
        self.muted && self.matches(epoch, authenticated_session, authenticated_source)
    }

    /// Call on pause, seek, unmute, output failure, disconnect or session change.
    pub fn invalidate(&mut self) { self.active = None; self.muted = false; }

    fn matches(&self, epoch: u64, session: &str, source: &str) -> bool {
        self.active.as_ref().map_or(false, |(e, sid, s)| *e == epoch && sid == session && s == source)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn opt_in_and_authenticated_selection_are_required() {
        let mut r = ExperimentalRoute::default();
        assert!(!r.prepare(false, true, 1, "s", "a", "a"));
        assert!(!r.prepare(true, false, 1, "s", "a", "a"));
        assert!(!r.prepare(true, true, 1, "", "a", "a"));
        assert!(!r.prepare(true, true, 1, "s", "", ""));
        assert!(!r.prepare(true, true, 1, "s", "a", "b"));
        assert!(r.prepare(true, true, 1, "s", "a", "a"));
        assert!(!r.sender_allowed(1, "s", "a"));
    }

    #[test]
    fn acknowledgement_requires_confirmed_mute_and_matching_lease() {
        let mut r = ExperimentalRoute::default();
        assert!(r.prepare(true, true, 7, "s", "a", "a"));
        assert_eq!(r.confirm_muted(7, "s", "a", true), Some(MuteAck {
            epoch: 7, session: "s".into(), source: "a".into(), muted: true, capability: "exclusive_audio_v1" }));
        assert!(r.sender_allowed(7, "s", "a"));
        assert!(!r.sender_allowed(8, "s", "a"));
        assert!(!r.sender_allowed(7, "s", "b"));
        assert!(!r.sender_allowed(7, "other", "a"));
        assert_eq!(r.confirm_muted(7, "other", "a", true), None);
        assert!(!r.prepare(true, true, 8, "s", "b", "b"));
        assert!(r.sender_allowed(7, "s", "a"));
    }

    #[test]
    fn revocation_and_stale_epochs_fail_closed() {
        let mut r = ExperimentalRoute::default();
        assert!(r.prepare(true, true, 1, "s", "a", "a"));
        assert_eq!(r.confirm_muted(1, "s", "a", false), None);
        assert!(!r.prepare(true, true, 1, "s", "a", "a"));
        assert!(r.prepare(true, true, 2, "s", "a", "a"));
        assert!(r.confirm_muted(2, "s", "a", true).is_some());
        r.invalidate();
        assert!(!r.sender_allowed(2, "s", "a"));
        assert_eq!(r.confirm_muted(2, "s", "a", true), None);
        assert!(!r.prepare(true, true, 2, "s", "a", "a"));
    }
}