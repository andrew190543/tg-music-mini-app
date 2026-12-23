"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const parse = require("../frontend/import.js");

test("Spotify library and playlist exports keep song metadata only", () => {
  const song = parse(JSON.stringify({
    tracks: [{ artist: "Кино", track: "Группа крови", album: "Album", uri: "spotify:track:abc" }],
    episodes: [{ name: "News" }], profile: { email: "private" },
  })).songs[0];
  assert.deepEqual(song, { artist: "Кино", title: "Группа крови", video_id: "", duration: 0 });
  const playlist = parse(JSON.stringify({ playlists: [{ items: [
    { track: { trackName: song.title, artistName: song.artist } }, { episode: {} },
  ] }] }));
  assert.deepEqual(playlist.songs, [song]);
  assert.equal(playlist.skipped, 1);
});

test("Exportify CSV handles a BOM, nested quotes, album commas and duration", () => {
  const input = '\uFEFFTrack URI,Track Name,Album Name,Artist Name(s),Duration (ms)\r\n' +
    'spotify:track:abc,"Hey, ""You""","Greatest,\nVol 2","One;Two",198600';
  assert.deepEqual(parse(input).songs, [
    { title: 'Hey, "You"', artist: "One;Two", duration: 199, video_id: "" },
  ]);
});

test("Yandex-style JSON and localized CSV retain artists and versions", () => {
  const list = { result: { tracks: [
    { track: { title: "Песня", version: "Remix", artists: [{name:"Автор"}, {name:"Друг"}], durationMs: 120000 } },
    { id: 6543 },
  ] } };
  const report = parse(JSON.stringify(list));
  assert.equal(report.skipped, 1);
  assert.deepEqual(report.songs, [
    { title: "Песня (Remix)", artist: "Автор, Друг", duration: 120, video_id: "" },
  ]);
  assert.equal(parse('Название трека;Исполнитель\n"Кто; я";Артист').songs[0].title, "Кто; я");
});

test("Takeout metadata and playlist IDs identify the original recording", () => {
  const data = parse("Video ID,Song Title,Artist Name 1,Album Title\nabcdefghijk,Colour,Band,Album");
  assert.equal(data.songs[0].video_id, "abcdefghijk");
  assert.equal(data.songs[0].artist, "Band");
  const minimal = parse("Video ID,Time Added\nabc12345_-Z,2025\nbad,2026");
  assert.equal(minimal.songs[0].video_id, "abc12345_-Z");
  assert.equal(minimal.skipped, 1);
});

test("pasted songs are deduplicated and unrelated URLs are skipped", () => {
  const report = parse("Кино — Группа крови\nкино - группа крови\nhttps://music.youtube.com/watch?v=abcdefghijk&list=liked\nhttps://youtu.be/abcdefghijk\nhttps://example.org/watch?v=abcdefghijk");
  assert.equal(report.songs.length, 2);
  assert.equal(report.duplicates, 2);
  assert.equal(report.skipped, 1);
  assert.throws(() => parse('{"tracks": ['), /JSON/);
  assert.throws(() => parse('Title,Artist\n"Song,Album'), /CSV/);
});
