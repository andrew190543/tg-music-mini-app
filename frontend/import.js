"use strict";

// Keep the export on this device. Only song metadata goes to the lookup API.
function parseMusicExport(input) {
  const text = input.replace(/^\uFEFF/, "").trim();
  const songs = [];
  const seen = new Set();
  let skipped = 0;
  let duplicates = 0;

  function youtubeId(value) {
    if (typeof value !== "string" || !/^https?:\/\//i.test(value)) return "";
    try {
      const url = new URL(value);
      if (url.hostname === "youtu.be") return url.pathname.slice(1);
      if (/^(?:music\.|www\.|m\.)?youtube\.com$/.test(url.hostname)) return url.searchParams.get("v");
    } catch { /* Plain song names are handled below. */ }
    return "";
  }

  function add(title, artists, videoId, duration = 0) {
    const clean = (value) => typeof value === "string" ? value.trim().replace(/\s+/g, " ") : "";
    const artist = [artists].flat().map((a) => clean(a?.name ?? a)).filter(Boolean).join(", ");
    title = clean(title);
    const video_id = /^[\w-]{11}$/.test(clean(videoId)) ? clean(videoId) : "";
    if ((!video_id && (!title || !artist)) || title.length > 300 || artist.length > 300 ||
        title.includes("://") || artist.includes("://")) {
      skipped++;
      return;
    }
    const key = video_id || (artist + "\n" + title).normalize("NFKC").toLowerCase();
    if (seen.has(key)) {
      duplicates++;
      return;
    }
    seen.add(key);
    if (songs.length >= 5000) throw new Error("Разделите список на части до 5 000 песен.");
    songs.push({
      artist, title, video_id,
      duration: duration > 0 && duration <= 86400 ? Math.round(duration) : 0,
    });
  }

  function fromJson(data) {
    const root = data?.result ?? data;
    const rows = Array.isArray(root) ? root
      : Array.isArray(root?.playlists) ? root.playlists.flatMap((p) => p?.items ?? p?.tracks ?? [])
      : root?.tracks ?? root?.playlist?.tracks ?? root?.items ?? [root];
    if (!Array.isArray(rows)) throw new Error("В JSON нет списка треков.");
    for (const row of rows) {
      const t = row?.track && typeof row.track === "object" ? row.track : row;
      const title = t?.trackName ?? t?.title ?? t?.name ?? t?.track ?? t?.master_metadata_track_name;
      const artist = t?.artistName ?? t?.artists ?? t?.artist ?? t?.master_metadata_album_artist_name;
      const ms = t?.durationMs ?? t?.duration_ms;
      const version = typeof t?.version === "string" ? t.version.trim() : "";
      add(version && title ? title + " (" + version + ")" : title, artist,
        t?.videoId ?? t?.video_id ?? youtubeId(t?.url), ms ? ms / 1000 : t?.duration);
    }
  }

  // Quoted CSV fields can contain delimiters, doubled quotes and line breaks.
  function* csvRows(delimiter) {
    let field = "", row = [], quoted = false;
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (c === '"' && (quoted || !field)) {
        if (quoted && text[i + 1] === '"') { field += '"'; i++; }
        else quoted = !quoted;
      } else if (!quoted && (c === delimiter || c === "\n" || c === "\r")) {
        row.push(field.trim());
        field = "";
        if (c !== delimiter) {
          if (row.some(Boolean)) yield row;
          row = [];
          if (c === "\r" && text[i + 1] === "\n") i++;
        }
      } else field += c;
    }
    if (quoted) throw new Error("В CSV не закрыты кавычки.");
    if (field || row.length) yield [...row, field.trim()];
  }

  function fromTable() {
    const header = text.split(/\r?\n/, 1)[0];
    const delimiter = ["\t", ";", ","].find((c) => header.includes(c));
    if (!delimiter) return false;
    const rows = csvRows(delimiter);
    const names = rows.next().value?.map((s) => s.toLowerCase().replace(/[^\p{L}\d]/gu, "")) ?? [];
    const index = (...fields) => names.findIndex((key) => fields.includes(key));
    const title = index("trackname", "songtitle", "tracktitle", "track", "title", "name", "song",
      "название", "названиетрека", "названиепесни", "названиекомпозиции", "трек", "композиция");
    const artist = index("artist", "artists", "artistname", "artistnames", "artistname1",
      "trackartist", "исполнитель", "исполнитель1", "исполнители", "имяисполнителя", "имяисполнителя1", "артист", "артисты");
    const video = index("videoid", "идентификаторвидео", "идентификаторвидеозаписи", "idвидео");
    const url = index("url", "trackurl", "ссылка");
    const ms = index("durationms");
    if (video < 0 && (title < 0 || artist < 0) && url < 0) return false;
    for (const row of rows) {
      add(row[title], row[artist], row[video] || youtubeId(row[url]), Number(row[ms]) / 1000);
    }
    return true;
  }

  if (/^[\[{]/.test(text)) {
    try { fromJson(JSON.parse(text)); }
    catch (error) {
      if (error instanceof SyntaxError) throw new Error("Не удалось прочитать JSON. Проверьте файл.");
      throw error;
    }
  } else if (!fromTable()) {
    for (const line of text.split(/\r?\n/)) {
      if (!line.trim()) continue;
      const pair = line.match(/^(.+?)(?:\s+[-–—]\s+|\t+)(.+)$/);
      add(pair?.[2], pair?.[1], youtubeId(line.trim()));
    }
  }
  return { songs, skipped, duplicates };
}

function setupMusicImport({ dialog, openButton, waitMs, onVisibility, favorites, request, onSaved, notify }) {
  const el = (name) => dialog.querySelector("#import-" + name);
  const source = el("source"), file = el("file"), text = el("text");
  const results = el("results"), status = el("status");
  const run = el("run"), save = el("save"), back = el("back"), close = el("close");
  const pickLabel = el("filename").textContent;
  const choices = new Map();
  let lookup = null;
  let saving = false;

  function reset() {
    lookup?.abort();
    lookup = null;
    choices.clear();
    results.replaceChildren();
    results.hidden = back.hidden = save.hidden = true;
    source.hidden = run.hidden = run.disabled = false;
    status.textContent = "";
  }

  function clearFile() {
    file.value = "";
    el("filename").textContent = pickLabel;
    status.textContent = "";
  }

  function selected() {
    return [...choices].filter(([box]) => box.checked).map(([, track]) => track);
  }

  function updateSave() {
    const count = selected().length;
    save.disabled = !count || saving;
    save.textContent = count ? "Добавить · " + count : "Добавить";
  }

  function label(track) {
    return [track.artist, track.title].filter(Boolean).join(" — ") || track.video_id;
  }

  function identity(track) {
    return label(track).normalize("NFKC").toLowerCase().replace(/ё/g, "е").replace(/\s+/g, " ");
  }

  function addRow(song, track, state) {
    const row = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = state === "match";
    box.disabled = !["match", "review"].includes(state);
    if (!box.disabled) choices.set(box, track);
    const info = document.createElement("span");
    const note = document.createElement("small");
    info.textContent = label(track || song);
    if (state === "review") {
      note.textContent = "Проверьте версию. В списке «" + label(song) + "»";
      note.className = "needs-review";
    } else {
      note.textContent = {
        existing: "Уже в избранном", duplicate: "Повтор в списке",
        missing: "Не найдено", error: "Не удалось проверить",
      }[state] || "";
    }
    if (note.textContent) info.append(note);
    row.append(box, info);
    results.append(row);
  }

  async function readSource() {
    const chosen = file.files[0];
    if (!chosen) return text.value;
    if (chosen.size > 10 * 1024 * 1024) throw new Error("Выберите файл до 10 МБ.");
    if (/\.zip$/i.test(chosen.name)) throw new Error("Сначала распакуйте ZIP и выберите список треков.");
    const bytes = await chosen.arrayBuffer();
    try { return new TextDecoder("utf-8", { fatal: true }).decode(bytes); }
    catch { return new TextDecoder("windows-1251").decode(bytes); }
  }

  function explain(error) {
    if (error.status === 401) return "Откройте плеер заново из Telegram.";
    if (error.status === 429) return "Слишком много запросов. Повторите через минуту.";
    return "Проверьте соединение и попробуйте ещё раз.";
  }

  async function preview() {
    const controller = new AbortController();
    lookup = controller;
    run.disabled = true;
    status.textContent = "Читаем список…";
    let completed = 0;
    let missed = 0;
    try {
      const input = await readSource();
      if (controller.signal.aborted) return;
      const { songs, skipped, duplicates } = parseMusicExport(input);
      if (!songs.length) {
        status.textContent = "Не нашли треков. Нужны названия и исполнители или ссылки на песни YouTube Music.";
        return;
      }
      text.blur();
      source.hidden = run.hidden = true;
      results.hidden = back.hidden = false;
      back.textContent = "Остановить";
      const saved = new Set([...favorites().values()].map(identity));
      const seen = new Set();
      while (completed < songs.length) {
        status.textContent = "Проверено " + completed + " из " + songs.length;
        const batch = songs.slice(completed, completed + 100);
        // Complete Takeout rows require no external requests.
        if (!batch.every((song) => song.video_id && song.artist && song.title)) batch.splice(8);
        let matches;
        try {
          matches = await request("/preview", { songs: batch }, controller.signal);
        } catch (error) {
          if (error.status !== 429) throw error;
          status.textContent = "Проверено " + completed + ". Продолжим через минуту после паузы сервиса.";
          await waitMs(60000, controller.signal);
          matches = await request("/preview", { songs: batch }, controller.signal);
        }
        if (controller.signal.aborted) return;
        if (!Array.isArray(matches) || matches.length !== batch.length) throw new Error("Invalid lookup response");
        matches.forEach(({ track, status: state }, index) => {
          if (track) {
            const name = identity(track);
            if (favorites().has(track.track_id) || saved.has(name)) state = "existing";
            else if (seen.has(track.track_id) || seen.has(name)) state = "duplicate";
            seen.add(track.track_id);
            seen.add(name);
          } else missed++;
          addRow(batch[index], track, state);
          completed++;
        });
      }
      const notes = ["Проверено " + completed, "Можно добавить " + choices.size];
      if (skipped || missed) notes.push("Пропущено " + (skipped + missed));
      if (duplicates) notes.push("Повторов " + duplicates);
      status.textContent = notes.join(" · ");
    } catch (error) {
      if (controller.signal.aborted) return;
      status.textContent = source.hidden ? "Проверено " + completed + ". " + explain(error) : error.message;
    } finally {
      if (lookup === controller) {
        lookup = null;
        run.disabled = false;
        back.textContent = "Назад";
        save.hidden = !choices.size;
        updateSave();
      }
    }
  }

  async function commit() {
    const tracks = selected();
    if (!tracks.length || saving || lookup) return;
    saving = true;
    save.disabled = back.disabled = close.disabled = results.inert = true;
    let added = 0;
    let processed = 0;
    try {
      // The database displays newest first. Insert the last part of the list first.
      for (let end = tracks.length; end > 0; end -= 100) {
        status.textContent = "Сохраняем " + processed + " из " + tracks.length;
        const batch = tracks.slice(Math.max(0, end - 100), end);
        const response = await request("", { tracks: batch });
        added += response.added;
        processed += batch.length;
      }
      dialog.close();
      notify("Добавлено в избранное · " + added +
        (processed > added ? ". Уже были · " + (processed - added) : ""));
    } catch (error) {
      status.textContent = "Добавлено " + added + ". " + explain(error);
    } finally {
      saving = false;
      save.disabled = back.disabled = close.disabled = results.inert = false;
      if (processed) onSaved();
    }
  }

  openButton.addEventListener("click", () => {
    dialog.showModal();
    onVisibility();
  });
  close.addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => { if (saving) event.preventDefault(); });
  dialog.addEventListener("close", () => {
    reset();
    clearFile();
    text.value = "";
    onVisibility();
  });
  el("pick").addEventListener("click", () => file.click());
  file.addEventListener("change", () => {
    if (!file.files.length) return;
    text.value = "";
    el("filename").textContent = file.files[0].name;
    status.textContent = "";
  });
  text.addEventListener("input", clearFile);
  back.addEventListener("click", () => {
    if (!lookup) return reset();
    lookup.abort();
    status.textContent = "Поиск остановлен. Проверено " + results.childElementCount;
  });
  run.addEventListener("click", preview);
  results.addEventListener("change", updateSave);
  save.addEventListener("click", commit);
}

if (typeof module !== "undefined") module.exports = parseMusicExport;
