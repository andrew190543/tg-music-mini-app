"use strict";

// Each actual playback gets one ID. Advancing the playhead with a seek must
// never count the intervening audio, even when playback continues in the background.
function createListeningTracker(audio, report) {
  let play = null;
  let position = null;

  function playing(track, fromSearch) {
    if (!play) {
      play = {
        id: crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-"),
        track,
        fromSearch,
        seconds: 0,
        milestone: 0,
      };
    }
    position = audio.currentTime;
  }

  function sample(manualSkip = false) {
    if (!play || audio.error || audio.seeking || position === null) return;
    const now = audio.currentTime;
    play.seconds += Math.max(0, now - position);
    position = now;

    const duration = Math.round(Number.isFinite(audio.duration) && audio.duration > 0
      ? audio.duration : play.track.duration);
    const listened = Math.min(duration, Math.round(play.seconds));
    if (!duration || !listened) return;

    const fraction = listened / duration;
    const milestone = fraction >= 0.9 ? 2 : fraction >= 0.5 ? 1 : 0;
    const skipped = manualSkip && !audio.paused && !audio.ended && milestone === 0;
    if (!skipped && milestone <= play.milestone) return;
    play.milestone = milestone;
    report({
      play_id: play.id,
      track_id: play.track.track_id,
      title: play.track.title.slice(0, 300),
      artist: play.track.artist.slice(0, 300),
      duration,
      listened,
      skipped,
      from_search: play.fromSearch,
    });
  }

  function finish(manualSkip = false) {
    if (play) sample(manualSkip);
    play = null;
    position = null;
  }

  audio.addEventListener("timeupdate", () => sample());
  audio.addEventListener("pause", () => {
    sample();
    position = null;
  });
  audio.addEventListener("seeking", () => { position = null; });
  audio.addEventListener("seeked", () => {
    position = audio.paused ? null : audio.currentTime;
  });

  return { playing, finish };
}

if (typeof module !== "undefined") module.exports = createListeningTracker;
