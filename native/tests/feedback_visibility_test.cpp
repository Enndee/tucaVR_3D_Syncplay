#include "../src/vr_player_feedback_overlay.h"

using vrplayer::FeedbackKind;
using vrplayer::VisibleFeedbackKind;

static_assert(VisibleFeedbackKind(FeedbackKind::Pause) == FeedbackKind::None);
static_assert(VisibleFeedbackKind(FeedbackKind::None) == FeedbackKind::None);
static_assert(VisibleFeedbackKind(FeedbackKind::Play) == FeedbackKind::Play);
static_assert(VisibleFeedbackKind(FeedbackKind::SeekForward) == FeedbackKind::SeekForward);
static_assert(VisibleFeedbackKind(FeedbackKind::SeekBackward) == FeedbackKind::SeekBackward);

int main() { return 0; }