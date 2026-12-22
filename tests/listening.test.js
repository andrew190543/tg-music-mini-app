"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const createListeningTracker = require("../frontend/listening.js");

const song = { track_id: "one", title: "Test", artist: "Example", duration: 200 };

function player() {
  const audio = Object.assign(new EventTarget(), {
    currentTime: 0, duration: 200, paused: false, seeking: false,
  });
  const events = [];
  const tracker = createListeningTracker(audio, (event) => events.push(event));
  function tick(position, event = "timeupdate") {
    audio.currentTime = position;
    audio.dispatchEvent(new Event(event));
  }
  return { audio, tracker, events, tick };
}

test("one playback sends at most two checkpoints with the same ID, repeat has a new ID", () => {
  const { tracker, events, tick } = player();
  tracker.playing(song, true);
  for (let t = 1; t <= 200; t++) tick(t);
  tracker.finish();
  tick(0);
  tracker.playing(song, false);
  tick(198);
  tracker.finish();
  assert.deepEqual(events.map((e) => e.listened), [100, 180, 198]);
  assert.equal(events[0].play_id, events[1].play_id);
  assert.notEqual(events[1].play_id, events[2].play_id);
  assert.deepEqual(events.map((e) => e.from_search), [true, true, false]);
  assert.ok(events.every((e) => !e.skipped));
});

test("manual skips and checkpoints reflect actual playback before rounding seconds", () => {
  for (const [time, skipped, seconds] of [
    [0.2, true, 1], [9.6, true, 9], [10, true, 10], [99.6, true, 99],
    [100, false, 100], [179.6, false, 179], [180, false, 180],
  ]) {
    const { tracker, events, tick } = player();
    tracker.playing(song, false);
    tick(time);
    tracker.finish(true);
    assert.deepEqual(events.map((e) => [e.skipped, e.listened]), [[skipped, seconds]], String(time));
  }
});

test("fractional media duration does not shift the half and completion thresholds", () => {
  const { audio, tracker, events, tick } = player();
  audio.duration = 120.281;
  tracker.playing(song);
  tick(60);
  assert.equal(events.length, 0);
  tick(60.15);
  tick(108);
  assert.equal(events.length, 1);
  tick(108.26);
  assert.deepEqual(events.map((e) => [e.duration, e.listened]), [[120, 60], [120, 108]]);
});

test("only a manual change during actual playback is a skip", () => {
  const { audio, tracker, events, tick } = player();
  tick(8);
  tracker.finish(true); // no playing event
  tracker.playing(song);
  tick(11);
  tracker.finish(); // autoplay or closing the player
  tracker.playing(song);
  tick(14);
  audio.error = { code: 2 };
  tracker.finish(true);
  audio.error = null;
  tracker.playing(song);
  tick(20);
  tracker.finish(true);
  tracker.finish(true);
  assert.equal(events.length, 1);
  assert.equal(events[0].listened, 6);
  assert.equal(events[0].skipped, true);
});

test("seeking to the end and restoring a saved position do not count as listening", () => {
  const { audio, tracker, events, tick } = player();
  tick(98);
  tracker.playing(song);
  tick(103);
  audio.seeking = true;
  tick(198, "seeking");
  tick(198);
  audio.seeking = false;
  tick(198, "seeked");
  tick(200);
  audio.ended = true;
  tracker.finish();
  assert.deepEqual(events, []);
});

test("a small delay before playing does not turn a short completed track into a half play", () => {
  const { audio, tracker, events, tick } = player();
  audio.duration = 6;
  tick(0.01);
  tracker.playing(song);
  tick(3.1);
  tick(6);
  tracker.finish();
  assert.deepEqual(events.map((e) => e.listened), [3, 6]);
});

test("pause and buffering preserve progress without inventing a skip", () => {
  const { audio, tracker, events, tick } = player();
  tracker.playing(song);
  tick(30);
  audio.paused = true;
  tick(30, "pause");
  assert.deepEqual(events, []);
  audio.paused = false;
  tracker.playing(song);
  tick(60);
  tracker.playing(song);
  tick(100);
  tracker.finish(true);
  assert.equal(events.length, 1);
  assert.equal(events[0].listened, 100);
  assert.equal(events[0].skipped, false);
});

test("a measured wave reports one real start before any skip or completion", () => {
  const { audio, tracker, events, tick } = player();
  const track = { ...song, wave_id: "a".repeat(32) };
  tick(0);
  tracker.playing(track);
  tick(0);
  assert.equal(events.length, 0);
  tick(1);
  tick(4);
  audio.paused = true;
  tick(4, "pause");
  audio.paused = false;
  tracker.playing(track);
  tick(7);
  tracker.finish(true);
  assert.deepEqual(events.map((e) => [e.listened, e.skipped]), [[1, false], [7, true]]);
  assert.equal(events[0].play_id, events[1].play_id);
  assert.ok(events.every((e) => e.wave_id === track.wave_id));

  tick(0);
  tracker.playing(song, true);
  tick(1);
  tick(100);
  assert.equal(events.length, 3);
  assert.equal(events[2].wave_id, undefined);
});
