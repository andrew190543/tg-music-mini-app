(() => {
  "use strict";

  const tg = window.Telegram?.WebApp;
  const isGuest = Boolean(document.querySelector('meta[name="telegram-auth-required"]'))
    && !hasTelegramWebAppInitData();
  const isIOS =
    /iPad|iPhone|iPod/.test(navigator.userAgent || "") ||
    (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
  const FALLBACK_USER_ID = 123456;
  const userId =
    Number(window.Telegram?.WebApp?.initDataUnsafe?.user?.id) ||
    FALLBACK_USER_ID;
  const VOLUME_STORAGE_KEY = "tg-music-volume";
  const DEFAULT_VOLUME = 0.5;
  const PLAYER_STATE_STORAGE_KEY = "tg-music-player-state";
  const TRENDING_CACHE_STORAGE_KEY = "tg-music-trending-cache-v2";
  const TRENDING_RECENT_LIMIT = 80;
  const PLAYER_STATE_PERSIST_MS = 5000;
  const PLAYER_STATE_MAX_QUEUE = 200;
  const SEARCH_LIMIT = 50;
  const SEARCH_HISTORY_LIMIT = 4;
  const SEARCH_DEBOUNCE_MS = 2500;
  const TRENDING_LIMIT = 20;
  const BULK_POLL_INTERVAL_MS = 1500;
  const API_TIMEOUT_MS = 35000;
  const WAVE_TIMEOUT_MS = 50000;
  const MAX_STREAM_RETRIES = 1;

  function apiHeaders(extra = {}) {
    const headers = { Accept: "application/json", ...extra };
    try {
      const initData = window.Telegram?.WebApp?.initData;
      if (initData) {
        headers.Authorization = `tma ${initData}`;
      }
    } catch {
      // WebApp API may be unavailable outside Telegram.
    }
    return headers;
  }

  function isTransientStatus(status) {
    return status === 408 || status === 429 || status === 502 || status === 503 || status === 504;
  }

  async function responseError(response) {
    const restricted = response.status === 403 && response.headers.has("X-Track-Restriction");
    const body = restricted ? await response.json().catch(() => null) : null;
    const error = new Error(restricted
      ? body?.detail || "YouTube ограничил доступ к треку"
      : `HTTP ${response.status}`);
    error.status = response.status;
    const retrySeconds = Number(response.headers.get("Retry-After"));
    error.retryAfterMs = Number.isFinite(retrySeconds) && retrySeconds > 0
      ? retrySeconds * 1000 : 0;
    error.trackRestricted = restricted;
    return error;
  }

  function waitMs(ms, signal) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new DOMException("Aborted", "AbortError"));
        return;
      }
      const timer = window.setTimeout(() => {
        signal?.removeEventListener("abort", onAbort);
        resolve();
      }, ms);
      function onAbort() {
        window.clearTimeout(timer);
        reject(new DOMException("Aborted", "AbortError"));
      }
      signal?.addEventListener("abort", onAbort, { once: true });
    });
  }

  async function fetchJson(
    url,
    {
      method = "GET",
      headers = apiHeaders(),
      body = undefined,
      signal = undefined,
      timeoutMs = API_TIMEOUT_MS,
      retries = 1,
    } = {}
  ) {
    let lastError = null;
    for (let attempt = 0; attempt <= retries; attempt += 1) {
      if (signal?.aborted) {
        throw new DOMException("Aborted", "AbortError");
      }

      const controller = new AbortController();
      const onOuterAbort = () => controller.abort();
      signal?.addEventListener("abort", onOuterAbort, { once: true });
      const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);

      try {
        const response = await fetch(url, {
          method,
          cache: "no-store",
          headers,
          body,
          signal: controller.signal,
        });

        if (!response.ok) {
          throw await responseError(response);
        }

        return await response.json();
      } catch (error) {
        if (signal?.aborted) {
          throw new DOMException("Aborted", "AbortError");
        }
        lastError = error;
        const canRetry =
          attempt < retries &&
          (error?.name === "AbortError" ||
            error instanceof TypeError ||
            isTransientStatus(error?.status));
        // Long cooldowns belong to the caller (e.g. the cancellable import queue).
        if (!canRetry || error.retryAfterMs > 3000) {
          throw error;
        }
        await waitMs(error.retryAfterMs || 450 * (attempt + 1), signal);
      } finally {
        window.clearTimeout(timeoutId);
        signal?.removeEventListener("abort", onOuterAbort);
      }
    }
    throw lastError || new Error("Request failed");
  }

  /* ---------- DOM ---------- */

  const brandStatus = document.getElementById("brand-status");
  const catalogHero = document.getElementById("catalog-hero");
  const heroPlayBtn = document.getElementById("hero-play-btn");
  const searchInput = document.getElementById("search-input");
  const clearSearch = document.getElementById("clear-search");
  const tabs = document.querySelectorAll("[data-tab]");
  const tabPanels = document.querySelectorAll("[data-panel]");
  const appContent = document.getElementById("content");
  const trackList = document.getElementById("track-list");
  const trendingMore = document.getElementById("trending-more");
  const trendingLoader = document.getElementById("trending-loader");
  const trendingMoreBtn = document.getElementById("trending-more-btn");
  const trendingSentinel = document.getElementById("trending-sentinel");
  const searchTitle = document.getElementById("search-title");
  const searchCount = document.getElementById("search-count");
  const searchEmpty = document.getElementById("search-empty");
  const searchEmptyTitle = document.getElementById("search-empty-title");
  const searchEmptyText = document.getElementById("search-empty-text");
  const searchRetry = document.getElementById("search-retry");
  const favoritesToolbar = document.getElementById("favorites-toolbar");
  const favoritesDownloadStatus = document.getElementById("favorites-download-status");
  const favoritesDownloadAll = document.getElementById("favorites-download-all");
  const favoritesDownloadZip = document.getElementById("favorites-download-zip");
  const libraryList = document.getElementById("library-list");
  const libraryCount = document.getElementById("library-count");
  const importDialog = document.getElementById("music-import");
  const importOpen = document.getElementById("import-open");
  const libraryEmpty = document.getElementById("library-empty");
  const libraryViewFavorites = document.getElementById("library-view-favorites");
  const libraryViewPlaylists = document.getElementById("library-view-playlists");
  const libraryViewTracks = document.getElementById("library-view-playlist-tracks");
  const playlistsCount = document.getElementById("playlists-count");
  const createPlaylistButton = document.getElementById("create-playlist");
  const playlistsList = document.getElementById("playlists-list");
  const playlistsEmpty = document.getElementById("playlists-empty");
  const playlistBack = document.getElementById("playlist-back");
  const playlistPlay = document.getElementById("playlist-play");
  const playlistTracksTitle = document.getElementById("playlist-tracks-title");
  const playlistTracksList = document.getElementById("playlist-tracks-list");
  const playlistTracksEmpty = document.getElementById("playlist-tracks-empty");

  const waveStage = document.querySelector(".wave-stage");
  const waveList = document.getElementById("wave-list");
  const waveCount = document.getElementById("wave-count");
  const waveEmpty = document.getElementById("wave-empty");
  const waveEmptyTitle = document.getElementById("wave-empty-title");
  const waveEmptyText = document.getElementById("wave-empty-text");
  const waveMoodChips = document.getElementById("wave-mood-chips");
  const waveModeMood = document.getElementById("wave-mode-mood");
  const waveModePersonal = document.getElementById("wave-mode-personal");
  const waveStartMood = document.getElementById("wave-start-mood");
  const waveStartPersonal = document.getElementById("wave-start-personal");
  const waveModeButtons = document.querySelectorAll("[data-wave-mode]");

  const playlistMenu = document.getElementById("playlist-menu");
  const playlistMenuList = document.getElementById("playlist-menu-list");
  const playlistMenuClose = document.getElementById("playlist-menu-close");
  const playlistMenuNew = document.getElementById("playlist-menu-new");
  const fullAddPlaylist = document.getElementById("full-add-playlist");

  const playlistCreateModal = document.getElementById("playlist-create-modal");
  const playlistCreateForm = document.getElementById("playlist-create-form");
  const playlistCreateInput = document.getElementById("playlist-create-input");
  const playlistCreateCancel = document.getElementById("playlist-create-cancel");
  const playlistCreateDismiss = document.getElementById("playlist-create-dismiss");

  const searchHistoryBlock = document.getElementById("search-history");
  const searchHistoryChips = document.getElementById("search-history-chips");
  const searchHistoryClear = document.getElementById("search-history-clear");

  const fullPlayer = document.getElementById("full-player");
  const playerBackdrop = document.getElementById("player-backdrop");
  const playerArtStage = document.getElementById("player-art-stage");
  const expandPlayer = document.getElementById("expand-player");
  const collapsePlayer = document.getElementById("collapse-player");
  const playerDock = document.querySelector(".player-dock");
  const miniPlayerStage = document.getElementById("mini-player-stage");
  const miniPlayer = document.getElementById("mini-player");
  const miniToast = document.getElementById("mini-toast");
  const miniPlay = document.getElementById("mini-play");
  const miniNext = document.getElementById("mini-next");
  const miniCover = document.querySelector(".mini-player__cover");
  const miniArtist = document.querySelector(".mini-player__artist");
  const marqueeTexts = document.querySelectorAll(".marquee__text");
  const miniProgress = document.querySelector(".mini-player__progress span");

  const playButton = document.getElementById("play-btn");
  const nextButton = document.getElementById("next-btn");
  const prevButton = document.getElementById("prev-btn");
  const shuffleButton = document.getElementById("shuffle-btn");
  const repeatButton = document.getElementById("repeat-btn");
  const seekBar = document.getElementById("seek-bar");
  const volumeBar = document.getElementById("volume-bar");
  const volumeValue = document.getElementById("volume-value");
  const muteButton = document.getElementById("mute-btn");
  const currentTime = document.getElementById("current-time");
  const durationTime = document.getElementById("duration-time");
  const playerCover = document.getElementById("player-cover");
  const playerTitle = document.getElementById("player-title");
  const playerArtist = document.getElementById("player-artist");
  const playerEyebrow = document.getElementById("player-eyebrow");
  const fullDownload = document.getElementById("full-download");
  const fullLike = document.getElementById("full-like");
  const appToast = document.getElementById("app-toast");

  /* ---------- Player state ---------- */

  const PlayerState = {
    audio: new Audio(),
    queue: [],
    currentIndex: -1,
    isPlaying: false,
    isBuffering: false,
    isShuffle: false,
    repeatMode: "none",
    volume: DEFAULT_VOLUME,
    userId: userId,
    favorites: new Map(),
  };

  const audio = PlayerState.audio;
  let selectedFromSearch = false;
  const listening = window.createListeningTracker?.(audio, (progress) => {
    if (isGuest) return;
    // Keep playback independent of connection quality and analytics failures.
    void fetch("/api/listening", {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      keepalive: true,
      body: JSON.stringify({ ...progress, user_id: PlayerState.userId }),
    }).catch(() => {});
  });
  audio.preload = "auto";

  const repeatStates = ["none", "all", "one"];
  const repeatLabels = {
    none: "Повтор: выключен",
    all: "Повтор: весь плейлист",
    one: "Повтор: один трек",
  };

  let lastAudibleVolume = DEFAULT_VOLUME;
  let isSeeking = false;
  let lastPositionUpdate = 0;
  let lastUserVolumeChange = 0;
  let lastUserPlaybackAction = 0;
  let pendingSeekSeconds = 0;
  let pendingResume = null;
  let restoredStateSavedAt = 0;
  let lastPlayerPersistAt = 0;
  let currentStreamRetries = 0;
  let consecutiveTrackErrors = 0;
  let retryAction = null;
  let loadedTrackId = "";
  let playToken = 0;
  let failedPlayToken = -1;
  let audioUnlockUrl = "";
  let audioUnlocked = false;

  PlayerState.volume = readStoredVolume();
  lastAudibleVolume = PlayerState.volume > 0 ? PlayerState.volume : DEFAULT_VOLUME;
  audio.volume = PlayerState.volume;

  /* ---------- Small helpers ---------- */

  function clamp(value, min, max) {
    return Math.min(Math.max(value, min), max);
  }

  let appToastTimer = null;

  function showAppToast(message, { error = false, durationMs = 2800, action, label } = {}) {
    if (!appToast || !message) {
      return;
    }
    appToast.textContent = String(message);
    if (action) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = label;
      button.addEventListener("click", () => {
        appToast.hidden = true;
        appToast.replaceChildren();
        action();
      });
      appToast.append(button);
    }
    appToast.classList.toggle("is-error", Boolean(error));
    appToast.hidden = false;
    if (appToastTimer !== null) {
      window.clearTimeout(appToastTimer);
    }
    appToastTimer = window.setTimeout(() => {
      appToastTimer = null;
      if (appToast) {
        appToast.hidden = true;
        appToast.replaceChildren();
      }
    }, Math.max(1200, durationMs));
  }

  function showTrackRestriction(track, error) {
    const id = track?.track_id || "";
    const url = /^[a-zA-Z0-9_-]{11}$/.test(id)
      ? `https://www.youtube.com/watch?v=${id}` : null;
    showAppToast(error.message, {
      error: true,
      durationMs: 5500,
      label: "Открыть в YouTube",
      action: url && (() => {
        if (tg?.initData && tg.openLink) tg.openLink(url);
        else window.open(url, "_blank", "noopener,noreferrer");
      }),
    });
  }

  function haptic(type = "light") {
    try {
      tg?.HapticFeedback?.impactOccurred?.(type);
    } catch {
      // Haptics are optional and unsupported in browsers.
    }
  }

  function hapticSelection() {
    try {
      if (typeof tg?.HapticFeedback?.selectionChanged === "function") {
        tg.HapticFeedback.selectionChanged();
        return;
      }
      tg?.HapticFeedback?.impactOccurred?.("light");
    } catch {
      // Haptics are optional and unsupported in browsers.
    }
  }

  function hapticNotification(type = "success") {
    try {
      tg?.HapticFeedback?.notificationOccurred?.(type);
    } catch {
      // Haptics are optional and unsupported in browsers.
    }
  }

  function updateTabIndicators() {
    document.querySelectorAll(".tabs").forEach((tablist) => {
      const active = tablist.querySelector(".tab.is-active");
      if (!active) {
        return;
      }
      const width = active.offsetWidth;
      const offsetLeft = active.offsetLeft;
      if (width > 0) {
        tablist.classList.add("has-indicator");
        tablist.style.setProperty("--ind-x", `${offsetLeft}px`);
        tablist.style.setProperty("--ind-w", `${width}px`);
      }
    });
  }

  function initIcons() {
    try {
      // Lucide also matches the SVGs it has already generated.
      if (!window.lucide?.createIcons || !document.querySelector("i[data-lucide]")) return;
      window.lucide.createIcons();
      document.querySelectorAll("svg[data-lucide]").forEach((icon) => icon.removeAttribute("data-lucide"));
    } catch (error) {
      console.warn("Lucide icons are unavailable:", error);
    }
  }

  function setIcon(button, name) {
    if (!button || button.dataset.iconName === name) {
      return;
    }
    button.dataset.iconName = name;
    button.innerHTML = `<i data-lucide="${name}"></i>`;
    initIcons();
  }

  function formatTime(totalSeconds) {
    const seconds = Math.max(0, Math.round(Number(totalSeconds) || 0));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const rest = seconds % 60;

    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
    }
    return `${minutes}:${String(rest).padStart(2, "0")}`;
  }

  function parseDuration(value) {
    if (typeof value === "number" && Number.isFinite(value)) {
      return Math.max(0, Math.floor(value));
    }

    const text = String(value ?? "").trim();
    if (!text) {
      return 0;
    }
    if (/^\d+(?:[.,]\d+)?$/.test(text)) {
      return Math.max(0, Math.floor(Number(text.replace(",", "."))));
    }

    const parts = text.split(":").map((part) => Number(part));
    if (parts.some((part) => !Number.isFinite(part))) {
      return 0;
    }
    return Math.round(
      parts.reduce((total, part) => total * 60 + part, 0)
    );
  }

  function paintRange(input) {
    if (!input) {
      return;
    }
    const min = Number(input.min) || 0;
    const max = Number(input.max) || 100;
    const value = Number(input.value) || 0;
    const percent = max > min ? ((value - min) / (max - min)) * 100 : 0;
    input.style.setProperty(
      "--value",
      `${clamp(percent, 0, 100).toFixed(2)}%`
    );
  }

  function readStoredVolume() {
    try {
      const stored = window.localStorage.getItem(VOLUME_STORAGE_KEY);
      if (stored !== null) {
        const value = Number(stored);
        if (Number.isFinite(value)) {
          return clamp(value, 0, 1);
        }
      }
    } catch {
      // localStorage can be disabled in private/embedded contexts.
    }
    return DEFAULT_VOLUME;
  }

  function saveVolume(value) {
    try {
      window.localStorage.setItem(VOLUME_STORAGE_KEY, String(value));
    } catch {
      // Ignore storage errors: volume still works for this session.
    }

    try {
      tg?.CloudStorage?.setItem?.(VOLUME_STORAGE_KEY, String(value));
    } catch {
      // CloudStorage may be unavailable outside Telegram.
    }
  }

  function restoreCloudVolume() {
    try {
      if (typeof tg?.CloudStorage?.getItem !== "function") {
        return;
      }
      const startedAt = Date.now();
      tg.CloudStorage.getItem(VOLUME_STORAGE_KEY, (err, val) => {
        if (err || val === null || val === undefined) {
          return;
        }
        const value = Number(val);
        if (
          !Number.isFinite(value) ||
          value < 0 ||
          value > 1 ||
          lastUserVolumeChange > startedAt
        ) {
          return;
        }
        setVolume(value, { persist: true, source: "cloud" });
      });
    } catch {
      // CloudStorage may be unavailable outside Telegram.
    }
  }

  /* ---------- Player state persistence ---------- */

  function markUserPlaybackAction() {
    lastUserPlaybackAction = Date.now();
  }

  function capturePlayerState(position) {
    const current = PlayerState.queue[PlayerState.currentIndex] || null;
    const index = clamp(
      PlayerState.currentIndex,
      -1,
      PlayerState.queue.length - 1
    );

    return {
      version: 1,
      queue: PlayerState.queue.slice(0, PLAYER_STATE_MAX_QUEUE),
      currentIndex: index,
      trackId: current?.track_id || "",
      isShuffle: PlayerState.isShuffle,
      repeatMode: PlayerState.repeatMode,
      position: Math.max(0, Number(position) || 0),
      savedAt: Date.now(),
    };
  }

  function buildCloudPlayerStatePayload(state) {
    const queue = Array.isArray(state.queue) ? state.queue : [];
    const idx = state.currentIndex;

    if (idx >= 0 && idx < queue.length) {
      const start = Math.max(0, idx - 3);
      const end = Math.min(queue.length, start + 7);
      const adjustedStart = Math.max(0, end - 7);
      const slicedPayload = JSON.stringify({
        ...state,
        queue: queue.slice(adjustedStart, end),
        currentIndex: idx - adjustedStart,
      });
      if (new Blob([slicedPayload]).size <= 4096) {
        return slicedPayload;
      }

      const singlePayload = JSON.stringify({
        ...state,
        queue: [queue[idx]],
        currentIndex: 0,
      });
      if (new Blob([singlePayload]).size <= 4096) {
        return singlePayload;
      }
      return null;
    }

    const slicedPayload = JSON.stringify({
      ...state,
      queue: queue.slice(0, 7),
      currentIndex: -1,
    });
    if (new Blob([slicedPayload]).size <= 4096) {
      return slicedPayload;
    }

    if (queue.length) {
      const singlePayload = JSON.stringify({
        ...state,
        queue: [queue[0]],
        currentIndex: -1,
      });
      if (new Blob([singlePayload]).size <= 4096) {
        return singlePayload;
      }
    }
    return null;
  }

  function savePlayerState({ force = false, position = null } = {}) {
    if (!PlayerState.queue.length) {
      return;
    }

    const now = Date.now();
    if (!force && now - lastPlayerPersistAt < PLAYER_STATE_PERSIST_MS) {
      return;
    }
    lastPlayerPersistAt = now;

    const value = position ?? (pendingResume?.trackId === PlayerState.queue[PlayerState.currentIndex]?.track_id
      ? pendingResume?.position || 0
      : audio.currentTime);
    const state = capturePlayerState(value);
    const payload = JSON.stringify(state);

    try {
      window.localStorage.setItem(PLAYER_STATE_STORAGE_KEY, payload);
    } catch {
      // localStorage can be disabled in private/embedded contexts.
    }

    try {
      if (typeof tg?.CloudStorage?.setItem === "function") {
        const cloudPayload = buildCloudPlayerStatePayload(state);
        if (cloudPayload) {
          tg.CloudStorage.setItem(PLAYER_STATE_STORAGE_KEY, cloudPayload);
        }
      }
    } catch {
      // CloudStorage may be unavailable outside Telegram.
    }
  }

  function readPlayerStateFromStorage(storage) {
    try {
      const raw = storage?.getItem?.(PLAYER_STATE_STORAGE_KEY);
      if (!raw) {
        return null;
      }
      const data = JSON.parse(raw);
      if (!data || !Array.isArray(data.queue)) {
        return null;
      }
      return data;
    } catch {
      return null;
    }
  }

  function applyRestoredState(data, savedAt) {
    const queue = (Array.isArray(data.queue) ? data.queue : [])
      .map(normalizeTrack)
      .filter((track) => track.track_id);
    if (!queue.length) {
      return;
    }

    const rawIndex = Number(data.currentIndex);
    const index =
      Number.isInteger(rawIndex) && rawIndex >= 0 && rawIndex < queue.length
        ? rawIndex
        : queue.findIndex(
            (track) => track.track_id === data.trackId
          );

    PlayerState.queue = queue;
    PlayerState.currentIndex = index;
    PlayerState.isShuffle = Boolean(data.isShuffle);
    PlayerState.repeatMode = repeatStates.includes(data.repeatMode)
      ? data.repeatMode
      : "none";

    shuffleButton?.setAttribute(
      "aria-pressed",
      String(PlayerState.isShuffle)
    );
    if (repeatButton) {
      repeatButton.dataset.state = PlayerState.repeatMode;
      repeatButton.setAttribute(
        "aria-pressed",
        String(PlayerState.repeatMode !== "none")
      );
      repeatButton.setAttribute(
        "aria-label",
        repeatLabels[PlayerState.repeatMode]
      );
    }

    const current = PlayerState.queue[PlayerState.currentIndex];
    if (current) {
      const position = Math.max(0, Number(data.position) || 0);
      pendingResume = { trackId: current.track_id, position };
      showPlayerDock();
      updateTrackUI(current);
      pendingSeekSeconds = 0;
      updateTimeline();
    }

    restoredStateSavedAt = Math.max(0, Number(savedAt) || 0);
    markCurrentCard();
    renderPlayState();
  }

  function restoreSavedPlayerState() {
    const local = readPlayerStateFromStorage(window.localStorage);
    if (local) {
      applyRestoredState(local, Number(local.savedAt) || 0);
    }

    try {
      if (typeof tg?.CloudStorage?.getItem !== "function") {
        return;
      }
      const startedAt = Date.now();
      tg.CloudStorage.getItem(PLAYER_STATE_STORAGE_KEY, (err, val) => {
        if (err || !val) {
          return;
        }
        const data = readPlayerStateFromStorage({
          getItem: () => val,
        });
        const cloudSavedAt = Number(data?.savedAt) || 0;
        if (
          !data ||
          cloudSavedAt <= restoredStateSavedAt ||
          lastUserPlaybackAction > startedAt
        ) {
          return;
        }
        applyRestoredState(data, cloudSavedAt);
      });
    } catch {
      // CloudStorage may be unavailable outside Telegram.
    }
  }

  /* ---------- Telegram init, viewport & theme ---------- */

  function applyTheme() {
    const scheme = tg?.colorScheme ||
      (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
    document.documentElement.dataset.theme = scheme;

    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      const bg = tg?.themeParams?.bg_color || (scheme === "light" ? "#ffffff" : "#0c0e14");
      metaTheme.setAttribute("content", bg);
    }

    if (tg && typeof tg.setHeaderColor === "function") {
      try {
        tg.setHeaderColor("secondary_bg_color");
        tg.setBackgroundColor?.("bg_color");
        tg.setBottomBarColor?.("bg_color");
      } catch {
        // Old Telegram clients do not support header/background colors.
      }
    }
  }

  let expandSyncTimer = null;

  function syncTelegramViewport() {
    const root = document.documentElement.style;
    const viewportH =
      Number(tg?.viewportHeight) ||
      Number(tg?.viewportStableHeight) ||
      window.innerHeight;
    if (Number.isFinite(viewportH) && viewportH > 0) {
      root.setProperty("--tg-viewport-h", `${viewportH}px`);
      root.setProperty("--tg-viewport-stable-h", `${viewportH}px`);
    }

    if (!tg) {
      return;
    }

    const safe = tg.safeAreaInset;
    if (safe && typeof safe === "object") {
      if (Number.isFinite(Number(safe.top))) {
        root.setProperty("--safe-top", `${Math.max(0, Number(safe.top))}px`);
      }
      if (Number.isFinite(Number(safe.bottom))) {
        root.setProperty("--safe-bottom", `${Math.max(0, Number(safe.bottom))}px`);
      }
    }

    const contentSafe = tg.contentSafeAreaInset;
    if (contentSafe && typeof contentSafe === "object") {
      if (Number.isFinite(Number(contentSafe.top))) {
        root.setProperty("--content-safe-top", `${Math.max(0, Number(contentSafe.top))}px`);
      }
      if (Number.isFinite(Number(contentSafe.bottom))) {
        root.setProperty("--content-safe-bottom", `${Math.max(0, Number(contentSafe.bottom))}px`);
      }
    }
  }

  function ensureExpandedAndSync() {
    if (tg && !tg.isExpanded) {
      try {
        tg.expand();
      } catch {
        // Ignore expand errors outside Telegram.
      }
    }
    syncTelegramViewport();
    updateTabIndicators();
    if (expandSyncTimer !== null) {
      window.clearTimeout(expandSyncTimer);
    }
    expandSyncTimer = window.setTimeout(() => {
      expandSyncTimer = null;
      syncTelegramViewport();
      updateTabIndicators();
    }, 250);
  }

  // A playlist picker can sit above the full player. Only the top layer
  // should take keyboard focus or receive a Telegram Back event.
  const actionMenu = document.getElementById("action-menu");
  const actionItems = document.getElementById("action-items");
  const focusStack = [];

  function showLayer(layer, target) {
    if (focusStack.at(-1)?.layer === layer) return;
    focusStack.push({ layer, opener: document.activeElement });
    layer.hidden = false;
    layer.inert = false;
    target.focus({ preventScroll: true });
    syncLayers();
  }

  function dismissLayer(layer) {
    if (focusStack.at(-1)?.layer !== layer) return;
    const { opener } = focusStack.pop();
    if (layer !== fullPlayer) layer.hidden = true;
    syncLayers();
    if (opener?.isConnected && opener !== document.body) {
      opener.focus({ preventScroll: true });
    } else {
      const current = focusStack.at(-1)?.layer;
      (current?.querySelector("button") || document.querySelector("[data-tab].is-active"))?.focus();
    }
  }

  function syncLayers() {
    const top = focusStack.at(-1)?.layer;
    for (const child of document.querySelector(".app-shell").children) {
      if (child === appToast) {
        child.inert = Boolean(top && child.querySelector("button"));
        continue;
      }
      child.inert = top ? child !== top : child === fullPlayer;
    }
    syncBackButton();
  }

  document.addEventListener("keydown", (event) => {
    const top = focusStack.at(-1)?.layer;
    if (!top || event.key !== "Tab") return;
    const controls = [...top.querySelectorAll("button:enabled, input:enabled, [tabindex='0']")]
      .filter((node) => node.getClientRects().length);
    const first = controls[0];
    const last = controls.at(-1);
    if (!controls.includes(document.activeElement) ||
        document.activeElement === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  });

  function closeActions() {
    dismissLayer(actionMenu);
    actionItems.replaceChildren();
  }

  actionMenu.addEventListener("click", (event) => {
    if (event.target.closest("[data-dismiss]")) closeActions();
  });

  function showActions(title, subtitle, actions) {
    document.getElementById("action-title").textContent = title;
    document.getElementById("action-subtitle").textContent = subtitle;
    actionItems.replaceChildren();
    for (const { label, icon, run, danger, disabled } of actions) {
      const button = document.createElement("button");
      button.type = "button";
      button.disabled = Boolean(disabled);
      button.className = danger ? "action-row is-danger" : "action-row";
      const symbol = document.createElement("i");
      symbol.dataset.lucide = icon;
      button.append(symbol, label);
      button.addEventListener("click", () => {
        closeActions();
        run?.();
      });
      actionItems.append(button);
    }
    initIcons();
    showLayer(actionMenu, actionMenu.querySelector("button[data-dismiss]"));
    hapticSelection();
  }

  function showTrackActions(track) {
    const busy = downloadingTrackIds.has(track.track_id);
    const subtitle = [track.artist, track.duration && formatTime(track.duration)].filter(Boolean);
    showActions(track.title, subtitle.join(" · "), [
      { label: "Добавить в плейлист", icon: "list-plus", run: () => openPlaylistMenu(track) },
      { label: busy ? "Скачивание…" : "Скачать трек", icon: "download",
        disabled: busy, run: () => downloadSingleTrack(track) },
    ]);
  }

  function showPlaylistActions(playlist) {
    showActions(playlist.title, pluralizeTracks(playlist.track_count), [
      { label: "Открыть плейлист", icon: "list-music", run: () => openPlaylist(playlist) },
      {
        label: "Удалить плейлист",
        icon: "trash-2",
        danger: true,
        run: () => showActions(`Удалить «${playlist.title}»?`, "Восстановить плейлист не получится.", [
          { label: "Отмена", icon: "x" },
          { label: "Удалить", icon: "trash-2", danger: true, run: () => deletePlaylist(playlist) },
        ]),
      },
    ]);
  }

  function handleTelegramBack() {
    if (importDialog.open) {
      document.getElementById("import-close").click();
      return;
    }
    if (!actionMenu.hidden) {
      closeActions();
      return;
    }
    if (playlistCreateModal && !playlistCreateModal.hidden) {
      closePlaylistCreateModal("");
      return;
    }
    if (playlistMenu && !playlistMenu.hidden) {
      closePlaylistMenu();
      return;
    }
    if (fullPlayer?.classList.contains("is-open")) {
      closePlayer();
      return;
    }
    if (activeTab === "library" && openPlaylistId !== null) {
      openPlaylistId = null;
      openPlaylistTracks = [];
      activateLibraryView("playlists");
      if (playlistsLoaded) {
        void loadPlaylists({ quiet: true });
      }
    }
  }

  function syncBackButton() {
    const back = tg?.BackButton;
    if (!back) {
      return;
    }
    const shouldShow =
      importDialog.open ||
      !actionMenu.hidden ||
      (playlistCreateModal && !playlistCreateModal.hidden) ||
      (playlistMenu && !playlistMenu.hidden) ||
      Boolean(fullPlayer?.classList.contains("is-open")) ||
      (activeTab === "library" && openPlaylistId !== null);

    try {
      if (shouldShow) {
        back.show?.();
      } else {
        back.hide?.();
      }
    } catch {
      // BackButton may be unsupported in older WebViews.
    }
  }

  let defaultBrandStatus = "Студия звука";

  function syncBrandStatus() {
    if (!brandStatus) {
      return;
    }
    if (PlayerState.isPlaying) {
      brandStatus.textContent = "Играет";
    } else {
      brandStatus.textContent = defaultBrandStatus;
    }
  }

  function initTelegram() {
    PlayerState.userId = userId;

    const firstName = String(tg?.initDataUnsafe?.user?.first_name || "").trim();
    if (firstName) {
      defaultBrandStatus = firstName;
    }
    syncBrandStatus();

    if (!tg) {
      applyTheme();
      syncTelegramViewport();
      return;
    }

    try {
      tg.ready();
      tg.expand();
    } catch {
      // The Mini App SDK may be loaded outside Telegram.
    }

    try {
      tg.disableVerticalSwipes?.();
    } catch {
      // Vertical swipe lock may be unsupported in older Telegram clients.
    }

    applyTheme();
    syncTelegramViewport();
    if (typeof tg.onEvent === "function") {
      tg.onEvent("themeChanged", applyTheme);
      tg.onEvent("viewportChanged", () => {
        syncTelegramViewport();
        updateTabIndicators();
      });
      tg.onEvent("activated", ensureExpandedAndSync);
      tg.onEvent("fullscreenChanged", ensureExpandedAndSync);
      tg.onEvent("safeAreaChanged", syncTelegramViewport);
      tg.onEvent("contentSafeAreaChanged", syncTelegramViewport);
    }

    try {
      tg.BackButton?.onClick?.(handleTelegramBack);
    } catch {
      // BackButton may be unavailable.
    }
  }

  /* ---------- Tabs ---------- */

  let activeTab = "search";

  function activateTab(name, { keepFocus = false, skipSearch = false } = {}) {
    if (name === "library" && !canUseCollection()) return;
    if (searchHistoryHideTimer !== null) {
      window.clearTimeout(searchHistoryHideTimer);
      searchHistoryHideTimer = null;
    }
    if (searchHistoryShown) {
      hideSearchHistory();
    }
    if (!keepFocus) {
      searchInput?.blur();
    }

    if (activeTab !== name) appContent.scrollTop = 0;
    activeTab = name;
    setSearchPlaceholder(name);
    syncClearButton();

    if (name === "library") {
      libraryFilter = searchInput?.value ? searchInput.value : "";
    } else if (name === "search" && !skipSearch) {
      const query = searchInput?.value.trim() || "";
      if (!query) {
        restorePopular();
      } else if (query !== lastOnlineSearchQuery) {
        performSearch(query);
      }
    }

    tabs.forEach((tab) => {
      const active = tab.dataset.tab === name;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });

    tabPanels.forEach((panel) => {
      const active = panel.dataset.panel === name;
      panel.classList.toggle("is-active", active);
      panel.hidden = !active;
    });

    window.requestAnimationFrame(updateTabIndicators);
    syncBackButton();

    if (name === "library") {
      applyLibraryFilter();
      loadFavorites({ force: true });
      syncFavoritesToolbar();
      void syncBulkTelegramStatus({ quiet: true });
      if (playlistsLoaded) {
        void loadPlaylists({ quiet: true });
      }
    }
  }

  tabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      activateTab(tab.dataset.tab);
      hapticSelection();
    });
  });

  /* ---------- Search field & trending cache ---------- */

  let searchTimer = null;
  let searchRequestId = 0;
  let popularTracks = [];
  let popularLoaded = false;
  let popularOffset = 0;
  let popularHasMore = false;
  let popularLoadingMore = false;
  let popularMorePromise = null;
  let popularMoreAbort = null;
  let popularGeneration = 0;
  let queueCatalogKind = "";
  let activeListAbort = null;
  let libraryFilter = "";
  let lastOnlineSearchQuery = "";

  function readCachedTrending() {
    try {
      const raw = window.localStorage.getItem(TRENDING_CACHE_STORAGE_KEY);
      if (!raw) {
        return null;
      }
      const parsed = JSON.parse(raw);
      if (!parsed || !Array.isArray(parsed.tracks) || !parsed.tracks.length) {
        return null;
      }
      const tracks = parsed.tracks
        .slice(0, TRENDING_LIMIT)
        .map(normalizeTrack)
        .filter((t) => t.track_id);
      if (!tracks.length) {
        return null;
      }
      const total = Math.max(Number(parsed.total) || 0, parsed.tracks.length);
      const hasMore =
        total > tracks.length || (parsed.hasMore ?? tracks.length >= TRENDING_LIMIT);
      return {
        tracks, total, hasMore, nextOffset: tracks.length,
        rotation: Number.isInteger(parsed.rotation) ? parsed.rotation : null,
        recent: Array.isArray(parsed.recent) ? parsed.recent : [],
        shown: Array.isArray(parsed.shown) ? parsed.shown : tracks.map((t) => t.track_id),
      };
    } catch {
      return null;
    }
  }

  // Keep the order fixed across pagination, tab switches and search.
  const cachedTrending = readCachedTrending();
  let popularRotation = Math.floor(Math.random() * 2 ** 32);
  let popularRecent = cachedTrending
    ? [...cachedTrending.recent, ...cachedTrending.shown].slice(-TRENDING_RECENT_LIMIT)
    : [];

  function trendingUrl(offset) {
    const url = `/api/trending?offset=${offset}&limit=${TRENDING_LIMIT}`;
    if (popularRotation === null) return url;
    return `${url}&rotation=${popularRotation}&recent=${encodeURIComponent(popularRecent.join(","))}`;
  }

  function writeCachedTrending(page, items) {
    try {
      window.localStorage.setItem(
        TRENDING_CACHE_STORAGE_KEY,
        JSON.stringify({
          tracks: page.tracks.slice(0, TRENDING_LIMIT),
          total: page.total,
          hasMore: page.hasMore,
          rotation: popularRotation,
          recent: popularRecent,
          shown: items.slice(0, TRENDING_LIMIT).map((t) => t.rotation_key || t.track_id),
        })
      );
    } catch {
      // Ignore storage quota errors.
    }
  }

  function setSearchPlaceholder(name) {
    if (!searchInput) {
      return;
    }
    searchInput.placeholder =
      name === "library"
        ? "Поиск в моей музыке"
        : "Трек, исполнитель или ссылка";
    searchInput.setAttribute(
      "aria-label",
      name === "library" ? "Поиск в моей музыке" : "Поиск треков"
    );
  }

  function stopActiveListRequest() {
    if (activeListAbort) {
      activeListAbort.abort();
      activeListAbort = null;
    }
  }

  function forgetActiveListRequest(controller) {
    if (activeListAbort === controller) {
      activeListAbort = null;
    }
  }

  function syncClearButton() {
    if (!searchInput || !clearSearch) {
      return;
    }
    clearSearch.hidden = searchInput.value.length === 0;
  }

  function setCatalogChartMode(isChart) {
    if (catalogHero) {
      catalogHero.hidden = !isChart;
    }
    if (trackList) {
      trackList.classList.toggle("is-chart", isChart);
    }
  }

  function setSearchHeading(title) {
    if (searchTitle) {
      searchTitle.textContent = title;
    }
    setCatalogChartMode(title === "Популярное");
  }

  heroPlayBtn?.addEventListener("click", () => {
    const source = popularTracks.length
      ? popularTracks
      : [...(trackList?.querySelectorAll(".track-card") || [])]
          .map(getTrackFromCard)
          .filter((track) => track.track_id);
    if (!source.length) {
      return;
    }
    haptic("medium");
    const fromCatalog = queueSource === "catalog";
    queueSource = "catalog";
    markUserPlaybackAction();
    consecutiveTrackErrors = 0;
    const currentId = PlayerState.queue[PlayerState.currentIndex]?.track_id;
    if (fromCatalog && currentId && currentId === source[0].track_id) {
      bgPausedByUser = !audio.paused;
      togglePlay();
      return;
    }
    bgPausedByUser = false;
    setQueue(source, 0, { catalogKind: "popular" });
  });

  function setSearchCount(text) {
    syncPlaybackLabels();
    if (searchCount) {
      searchCount.textContent = text;
    }
  }

  function pluralizeTracks(count) {
    const mod10 = count % 10;
    const mod100 = count % 100;
    if (mod10 === 1 && mod100 !== 11) {
      return `${count} трек`;
    }
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) {
      return `${count} трека`;
    }
    return `${count} треков`;
  }

  function hideSearchEmpty() {
    retryAction = null;
    if (searchRetry) {
      searchRetry.hidden = true;
    }
    if (searchEmpty) {
      searchEmpty.hidden = true;
    }
  }

  function createSkeletonStack(count = 5) {
    const stack = document.createElement("div");
    stack.className = "skeleton-stack";
    stack.setAttribute("aria-hidden", "true");
    for (let i = 0; i < count; i += 1) {
      const row = document.createElement("div");
      row.className = "skeleton-row";
      const thumb = document.createElement("span");
      thumb.className = "skeleton-row__thumb";
      const lines = document.createElement("div");
      lines.className = "skeleton-row__lines";
      const l1 = document.createElement("span");
      l1.className = "skeleton-row__line skeleton-row__line--title";
      const l2 = document.createElement("span");
      l2.className = "skeleton-row__line skeleton-row__line--sub";
      lines.append(l1, l2);
      row.append(thumb, lines);
      stack.append(row);
    }
    return stack;
  }

  function showCatalogSpinner(text = "Загрузка треков…") {
    if (!trackList) {
      return;
    }

    hideSearchEmpty();
    trackList.hidden = false;

    const spinner = document.createElement("div");
    spinner.className = "catalog-spinner";

    const ring = document.createElement("span");
    ring.className = "catalog-spinner__ring";
    ring.setAttribute("aria-hidden", "true");

    const label = document.createElement("p");
    label.className = "catalog-spinner__text";
    label.textContent = text;

    spinner.append(ring, label);
    trackList.replaceChildren(spinner, createSkeletonStack(5));
    trackList.setAttribute("aria-busy", "true");
  }

  function showSearchEmpty(title, text, onRetry = null) {
    if (searchEmptyTitle) {
      searchEmptyTitle.textContent = title;
    }
    if (searchEmptyText) {
      searchEmptyText.textContent = text;
    }
    retryAction = typeof onRetry === "function" ? onRetry : null;
    if (searchRetry) {
      searchRetry.hidden = !retryAction;
    }
    if (searchEmpty) {
      searchEmpty.hidden = false;
    }
  }

  searchRetry?.addEventListener("click", () => {
    if (typeof retryAction === "function") {
      haptic();
      retryAction();
    }
  });

  function parseTrendingPayload(payload, requestedOffset = 0) {
    if (Array.isArray(payload)) {
      const tracks = payload
        .map(normalizeTrack)
        .filter((track) => track.track_id);
      return {
        tracks,
        nextOffset: requestedOffset + payload.length,
        total: Math.max(tracks.length, requestedOffset + payload.length),
        hasMore: tracks.length >= TRENDING_LIMIT,
      };
    }
    const rawItems = Array.isArray(payload?.items) ? payload.items : [];
    const tracks = rawItems
      .map(normalizeTrack)
      .filter((track) => track.track_id);
    const baseOffset = Number.isFinite(Number(payload?.offset))
      ? Number(payload.offset)
      : requestedOffset;
    const total = Number(payload?.total || 0) || Math.max(tracks.length, baseOffset + tracks.length);
    return {
      tracks,
      nextOffset: baseOffset + rawItems.length,
      total,
      hasMore: Boolean(payload?.has_more),
    };
  }

  function updateTrendingMoreUI() {
    if (!trendingMore) {
      return;
    }
    const visible =
      !lastOnlineSearchQuery &&
      popularTracks.length > 0 &&
      (popularHasMore || popularLoadingMore);
    trendingMore.hidden = !visible;
    if (trendingLoader) {
      trendingLoader.hidden = !popularLoadingMore;
    }
    if (trendingMoreBtn) {
      trendingMoreBtn.hidden = popularLoadingMore || !popularHasMore;
    }
  }

  function isPlayingPopularCatalog() {
    return queueSource === "catalog" && queueCatalogKind === "popular" && popularHasMore;
  }

  function appendCatalogCards(container, tracks) {
    if (!container || !tracks.length) {
      return;
    }
    const startIndex = container.querySelectorAll(".track-card").length;
    const fragment = document.createDocumentFragment();
    tracks.forEach((track, offset) => {
      fragment.append(buildTrackCard(track, startIndex + offset));
    });
    container.append(fragment);
    initIcons();
    syncLikeUI();
    syncDownloadButtonsUI();
    markCurrentCard();
  }

  async function performSearch(rawQuery) {
    const query = String(rawQuery ?? "").trim();
    if (!query) {
      return;
    }

    lastOnlineSearchQuery = query;
    updateTrendingMoreUI();

    const requestId = ++searchRequestId;
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }
    stopActiveListRequest();
    const controller = new AbortController();
    activeListAbort = controller;

    setSearchHeading("Результаты поиска");
    setSearchCount("Поиск…");
    if (!trackList?.querySelector(".track-card")) {
      showCatalogSpinner("Ищем треки…");
    } else {
      trackList.setAttribute("aria-busy", "true");
      hideSearchEmpty();
    }

    try {
      const payload = await fetchJson(
        authenticatedUrl(
          `/api/search?q=${encodeURIComponent(query)}&limit=${SEARCH_LIMIT}`
        ),
        {
          signal: controller.signal,
          timeoutMs: API_TIMEOUT_MS,
          retries: 1,
        }
      );

      if (requestId !== searchRequestId) {
        return;
      }

      const tracks = (Array.isArray(payload) ? payload : [])
        .map(normalizeTrack)
        .filter((track) => track.track_id);

      renderTracks(tracks);
      syncQueueFromCards({
        preserveCurrent: Boolean(audio.src || pendingResume),
        onlyIfCatalog: true,
      });
      setSearchCount(pluralizeTracks(tracks.length));

      if (tracks.length) {
        hideSearchEmpty();
        rememberSearchQuery(query);
      } else {
        showSearchEmpty(
          "Ничего не найдено",
          `По запросу «${query}» ничего не найдено. Попробуйте изменить запрос.`
        );
      }
    } catch (error) {
      if (requestId !== searchRequestId || error?.name === "AbortError") {
        return;
      }
      console.error("Search failed:", error);
      setSearchCount("Ошибка поиска");
      trackList?.replaceChildren();

      showSearchEmpty(
        "Не удалось загрузить треки",
        "Сервер временно недоступен или медленно отвечает. Нажмите «Повторить».",
        () => performSearch(query)
      );
    } finally {
      forgetActiveListRequest(controller);
      if (requestId === searchRequestId) {
        trackList?.setAttribute("aria-busy", "false");
        updateTrendingMoreUI();
      }
    }
  }

  function showTrendingPage(page) {
    if (page === cachedTrending) {
      popularRotation = page.rotation;
      popularRecent = page.recent;
    }
    popularTracks = page.tracks;
    popularLoaded = true;
    popularOffset = page.nextOffset;
    popularHasMore = page.hasMore;
    if (!lastOnlineSearchQuery && activeTab === "search") {
      renderTracks(popularTracks);
      syncQueueFromCards({
        preserveCurrent: Boolean(audio.src || pendingResume),
        onlyIfCatalog: true,
      });
      setSearchCount(pluralizeTracks(popularTracks.length));
      hideSearchEmpty();
    }
    updateTrendingMoreUI();
  }

  async function loadTrending() {
    const requestId = ++searchRequestId;
    const generation = ++popularGeneration;
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }
    if (popularMoreAbort) {
      popularMoreAbort.abort();
      popularMoreAbort = null;
    }
    popularLoadingMore = false;
    popularMorePromise = null;
    stopActiveListRequest();
    const controller = new AbortController();
    activeListAbort = controller;

    setSearchHeading("Популярное");
    setSearchCount("Загрузка…");
    showCatalogSpinner();
    updateTrendingMoreUI();

    try {
      const payload = await fetchJson(
        trendingUrl(0),
        {
          headers: { Accept: "application/json" },
          signal: controller.signal,
          timeoutMs: cachedTrending ? 8000 : API_TIMEOUT_MS,
          retries: cachedTrending ? 0 : 2,
        }
      );

      if (requestId !== searchRequestId || generation !== popularGeneration) {
        return;
      }

      const page = parseTrendingPayload(payload, 0);
      if (page.tracks.length) {
        writeCachedTrending(page, payload.items || payload);
        showTrendingPage(page);
      } else if (cachedTrending) {
        showTrendingPage(cachedTrending);
      } else if (!popularTracks.length) {
        popularHasMore = false;
        updateTrendingMoreUI();
        renderTracks([]);
        setSearchCount("0 треков");
        showSearchEmpty(
          "Популярное недоступно",
          "Введите название трека или исполнителя в поиске.",
          () => loadTrending()
        );
      }
    } catch (error) {
      if (requestId !== searchRequestId || controller.signal.aborted) {
        return;
      }
      console.error("Trending failed:", error);

      if (cachedTrending) {
        showTrendingPage(cachedTrending);
      } else if (!popularTracks.length) {
        setSearchCount("Ошибка загрузки");
        popularLoaded = false;
        popularHasMore = false;
        updateTrendingMoreUI();
        trackList?.replaceChildren();
        showSearchEmpty(
          "Не удалось загрузить треки",
          "Загрузка заняла слишком много времени. Попробуйте ещё раз или воспользуйтесь поиском.",
          () => loadTrending()
        );
      }
    } finally {
      forgetActiveListRequest(controller);
      if (requestId === searchRequestId) {
        trackList?.setAttribute("aria-busy", "false");
        updateTrendingMoreUI();
      }
    }
  }

  async function loadMoreTrending() {
    if (!popularHasMore || (!popularLoaded && popularTracks.length === 0)) {
      return [];
    }
    if (popularLoadingMore && popularMorePromise) {
      return popularMorePromise;
    }

    const generation = popularGeneration;
    const requestedOffset = popularOffset || popularTracks.length;
    if (popularMoreAbort) {
      popularMoreAbort.abort();
    }
    const controller = new AbortController();
    popularMoreAbort = controller;
    popularLoadingMore = true;
    updateTrendingMoreUI();

    popularMorePromise = (async () => {
      try {
        const payload = await fetchJson(
          trendingUrl(requestedOffset),
          {
            headers: { Accept: "application/json" },
            signal: controller.signal,
            timeoutMs: API_TIMEOUT_MS,
            retries: 1,
          }
        );
        if (generation !== popularGeneration) {
          return [];
        }

        const page = parseTrendingPayload(payload, requestedOffset);
        const existingIds = new Set(popularTracks.map((t) => t.track_id));
        const additions = page.tracks.filter(
          (track) => track.track_id && !existingIds.has(track.track_id)
        );

        popularOffset = Math.max(requestedOffset + page.tracks.length, page.nextOffset);
        popularHasMore = page.hasMore && page.tracks.length > 0;

        if (additions.length) {
          popularTracks = popularTracks.concat(additions);

          if (!lastOnlineSearchQuery) {
            appendCatalogCards(trackList, additions);
            setSearchCount(pluralizeTracks(popularTracks.length));
            hideSearchEmpty();
          }

          if (queueSource === "catalog" && queueCatalogKind === "popular") {
            const queueIds = new Set(
              PlayerState.queue.map((track) => track.track_id)
            );
            const queueAdditions = additions.filter(
              (track) => !queueIds.has(track.track_id)
            );
            if (queueAdditions.length) {
              PlayerState.queue = PlayerState.queue.concat(queueAdditions);
              markCurrentCard();
              savePlayerState();
              bgEnsurePrefetch();
            }
          }
        }

        return additions;
      } catch (error) {
        if (error?.name !== "AbortError") {
          console.error("Load more trending failed:", error);
          if (activeTab === "search" && !lastOnlineSearchQuery) {
            showAppToast("Не удалось догрузить популярные треки", { error: true });
          }
        }
        return [];
      } finally {
        if (popularMoreAbort === controller) {
          popularMoreAbort = null;
        }
        popularLoadingMore = false;
        popularMorePromise = null;
        updateTrendingMoreUI();
      }
    })();

    return popularMorePromise;
  }

  function restorePopular() {
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }
    stopActiveListRequest();
    searchRequestId += 1;
    lastOnlineSearchQuery = "";

    setSearchHeading("Популярное");

    if (!popularLoaded) {
      loadTrending();
      return;
    }

    renderTracks(popularTracks);
    syncQueueFromCards({
      preserveCurrent: Boolean(audio.src || pendingResume),
      onlyIfCatalog: true,
    });
    setSearchCount(pluralizeTracks(popularTracks.length));
    trackList?.setAttribute("aria-busy", "false");
    updateTrendingMoreUI();

    if (popularTracks.length) {
      hideSearchEmpty();
    } else {
      showSearchEmpty(
        "Популярное недоступно",
        "Введите название трека или исполнителя в поиске.",
        () => loadTrending()
      );
    }
  }

  function scheduleSearch() {
    if (!searchInput) {
      return;
    }

    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }

    const query = searchInput.value.trim();
    if (!query) {
      searchTimer = window.setTimeout(() => {
        searchTimer = null;
        restorePopular();
      }, 150);
      return;
    }

    searchTimer = window.setTimeout(() => {
      searchTimer = null;
      performSearch(query);
    }, SEARCH_DEBOUNCE_MS);
  }

  searchInput?.addEventListener("input", () => {
    syncClearButton();
    libraryFilter = searchInput.value;
    if (searchInput.value.trim()) {
      hideSearchHistory();
    } else {
      lastOnlineSearchQuery = "";
    }
    if (activeTab === "library") {
      applyLibraryFilter();
      return;
    }
    if (activeTab === "wave" && searchInput.value.trim()) {
      activateTab("search", { keepFocus: true, skipSearch: true });
    }
    scheduleSearch();
  });

  searchInput?.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") {
      return;
    }
    event.preventDefault();
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }
    if (activeTab === "library") {
      searchInput.blur();
      return;
    }
    if (activeTab === "wave") {
      activateTab("search", { skipSearch: true });
    }
    const query = searchInput.value.trim();
    if (query) {
      performSearch(query);
      searchInput.blur();
    } else {
      restorePopular();
    }
  });

  clearSearch?.addEventListener("click", () => {
    if (!searchInput) {
      return;
    }
    if (searchTimer !== null) {
      window.clearTimeout(searchTimer);
      searchTimer = null;
    }
    searchInput.value = "";
    syncClearButton();
    libraryFilter = "";
    lastOnlineSearchQuery = "";
    stopActiveListRequest();
    searchRequestId += 1;
    restorePopular();
    if (activeTab === "library") {
      applyLibraryFilter();
    }
    searchInput.focus();
    haptic();
  });

  syncClearButton();

  /* ---------- Search history chips ---------- */

  let searchHistoryItems = [];
  let searchHistoryLoaded = false;
  let searchHistoryShown = false;
  let searchHistoryHideTimer = null;

  async function loadSearchHistory({ clearLoaded = false } = {}) {
    if (isGuest || (searchHistoryLoaded && !clearLoaded)) {
      return searchHistoryItems;
    }

    try {
      const payload = await fetchJson(
        authenticatedUrl(`/api/search-history?limit=${SEARCH_HISTORY_LIMIT}`),
        { timeoutMs: 10000, retries: 0 }
      );
      searchHistoryItems = (Array.isArray(payload) ? payload : [])
        .map((item) => String(item?.query ?? "").trim())
        .filter(Boolean)
        .slice(0, SEARCH_HISTORY_LIMIT);
      searchHistoryLoaded = true;
    } catch (error) {
      console.error("Search history load failed:", error);
    }
    return searchHistoryItems;
  }

  function rememberSearchQuery(query) {
    const cleaned = String(query ?? "").trim().replace(/\s+/g, " ");
    if (!cleaned) {
      return;
    }
    if (searchHistoryItems[0] === cleaned) {
      return;
    }
    searchHistoryItems = [
      cleaned,
      ...searchHistoryItems.filter((item) => item !== cleaned),
    ].slice(0, SEARCH_HISTORY_LIMIT);
    searchHistoryLoaded = true;
  }

  function renderSearchHistoryChips() {
    if (!searchHistoryChips) {
      return;
    }

    const fragment = document.createDocumentFragment();
    searchHistoryItems.forEach((query) => {
      const chip = document.createElement("button");
      chip.className = "search-history__chip";
      chip.type = "button";
      chip.dataset.query = query;

      const glyph = document.createElement("i");
      glyph.dataset.lucide = "history";

      const label = document.createElement("span");
      label.textContent = query;

      chip.append(glyph, label);
      fragment.append(chip);
    });

    searchHistoryChips.replaceChildren(fragment);
    initIcons();
  }

  function updateSearchHistoryVisibility() {
    if (!searchHistoryBlock) {
      return;
    }
    const canShow =
      searchHistoryShown &&
      searchHistoryItems.length > 0 &&
      searchInput instanceof HTMLInputElement &&
      searchInput.value.trim() === "";
    searchHistoryBlock.hidden = !canShow;
  }

  function showSearchHistory() {
    searchHistoryShown = true;
    if (searchHistoryHideTimer !== null) {
      window.clearTimeout(searchHistoryHideTimer);
      searchHistoryHideTimer = null;
    }
    updateSearchHistoryVisibility();
  }

  function hideSearchHistory() {
    searchHistoryShown = false;
    if (searchHistoryHideTimer !== null) {
      window.clearTimeout(searchHistoryHideTimer);
      searchHistoryHideTimer = null;
    }
    if (searchHistoryBlock) {
      searchHistoryBlock.hidden = true;
    }
  }

  function scheduleHideSearchHistory(delay = 180) {
    if (searchHistoryHideTimer !== null) {
      window.clearTimeout(searchHistoryHideTimer);
    }
    searchHistoryHideTimer = window.setTimeout(() => {
      searchHistoryHideTimer = null;
      hideSearchHistory();
    }, delay);
  }

  searchInput?.addEventListener("focus", async () => {
    if (activeTab === "library" || searchInput.value.trim()) {
      return;
    }
    await loadSearchHistory();
    renderSearchHistoryChips();
    showSearchHistory();
  });

  searchInput?.addEventListener("blur", () => {
    scheduleHideSearchHistory(180);
  });

  searchHistoryBlock?.addEventListener("pointerdown", () => {
    if (searchHistoryHideTimer !== null) {
      window.clearTimeout(searchHistoryHideTimer);
      searchHistoryHideTimer = null;
    }
  });

  document.addEventListener("pointerdown", (event) => {
    if (!searchHistoryShown) {
      return;
    }
    if (event.target.closest("#search-history, .search-field")) {
      return;
    }
    scheduleHideSearchHistory(180);
  });

  searchHistoryChips?.addEventListener("click", (event) => {
    const chip = event.target.closest(".search-history__chip");
    if (!chip || !searchInput || activeTab === "library") {
      return;
    }

    const query = chip.dataset.query || "";
    if (!query) {
      return;
    }

    searchInput.value = query;
    syncClearButton();
    hideSearchHistory();
    if (activeTab === "wave") {
      activateTab("search", { skipSearch: true });
    }
    performSearch(query);
    haptic();
  });

  searchHistoryClear?.addEventListener("click", async () => {
    try {
      if (!isGuest) {
        await fetchJson(authenticatedUrl("/api/search-history"), {
          method: "DELETE",
          timeoutMs: 10000,
          retries: 0,
        });
      }
      searchHistoryItems = [];
      searchHistoryLoaded = true;
      hideSearchHistory();
      haptic();
    } catch (error) {
      console.error("Clearing search history failed:", error);
    }
  });

  /* ---------- My Wave (Моя волна) ---------- */

  const WAVE_LIMIT = 18;
  const WAVE_MAX_QUEUE_TRACKS = 120;
  const WAVE_MOODS = [
    { vibe: "calm", title: "Спокойный", meta: "Lo-Fi · Ambient" },
    { vibe: "energetic", title: "Бодрый", meta: "Pop · Dance" },
    { vibe: "aggressive", title: "Агрессивный", meta: "Phonk · Hard" },
    { vibe: "sad", title: "Грустный", meta: "Melancholy" },
  ];

  let waveMode = "personal";
  let waveVibe = WAVE_MOODS[0]?.vibe || "calm";
  let activeWaveVibe = waveVibe;
  let waveRequestId = 0;
  let waveAbort = null;
  let queueSource = "catalog";
  let waveSource = waveMode;
  const waveMore = document.getElementById("wave-more");
  const waveMoreBtn = document.getElementById("wave-more-btn");
  const waveLoader = document.getElementById("wave-loader");
  const waveSentinel = document.getElementById("wave-sentinel");
  let waveTracks = [];
  let waveAppending = false;
  let wavePendingAppend = null;

  const waveSummary = document.getElementById("wave-summary");
  const waveOptions = document.getElementById("wave-options");
  const waveform = waveStage.querySelector(".waveform g");

  // Two matching periods let CSS move the curves without a per-frame JS loop.
  function drawWave(vibe) {
    if (waveform.dataset.shape === vibe) return;
    waveform.dataset.shape = vibe;
    const profiles = {
      calm: [2, 26, 13],
      energetic: [4, 33, 5],
      aggressive: [6, 39, 3.2],
      sad: [1, 23, 18],
      personal: [3, 32, 9],
    };
    const [cycles, height, seconds] = profiles[vibe];
    const curves = document.createDocumentFragment();
    for (let n = 0; n < 16; n++) {
      const phase = n / 15;
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      const points = [];
      for (let x = 0; x <= 720; x += 2) {
        const angle = x * Math.PI / 180;
        const pulse = Math.sin(angle * cycles - phase * 2.4);
        const wave = vibe === "aggressive" ? Math.asin(pulse) / 1.57 : pulse;
        const swell = 0.62 + 0.38 * Math.cos(angle * 2 + phase * 3);
        const y = 52 + height * wave * swell + 8 * Math.cos(angle + phase * 5);
        points.push(x + "," + y.toFixed(1));
      }
      path.setAttribute("d", "M" + points.join(" "));
      path.setAttribute("opacity", String(0.26 + 0.74 * phase));
      path.setAttribute("stroke-width", n === 15 ? "2.3" : "1.25");
      curves.append(path);
    }
    waveform.style.animationDuration = seconds + "s";
    waveform.replaceChildren(curves);
  }

  function updateWaveStyle() {
    const vibe = waveMode === "personal" ? "personal" : waveVibe;
    waveStage.dataset.vibe = vibe;
    drawWave(vibe);
  }

  function setWaveExpanded(expanded) {
    waveSummary.hidden = !waveTracks.length;
    waveSummary.setAttribute("aria-expanded", String(expanded));
    waveOptions.inert = !expanded;
    waveStage.classList.toggle("is-collapsed", !expanded);
    document.getElementById("wave-edit").textContent = expanded ? "Свернуть" : "Изменить";
    if (waveTracks.length) {
      const mood = WAVE_MOODS.find((entry) => entry.vibe === activeWaveVibe);
      document.getElementById("wave-current").textContent =
        waveSource === "personal" ? "По моим трекам" : mood.title;
      waveSummary.dataset.vibe = waveSource === "personal" ? "personal" : activeWaveVibe;
    }
    if (expanded) requestAnimationFrame(updateTabIndicators);
    if (activeTab === "wave") appContent.scrollTop = 0;
  }

  waveSummary.addEventListener("click", () => {
    setWaveExpanded(waveOptions.inert);
    hapticSelection();
  });

  function setWaveMode(mode) {
    waveMode = mode === "personal" ? "personal" : "mood";
    updateWaveStyle();

    waveModeButtons.forEach((button) => {
      const active = button.dataset.waveMode === waveMode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
    });

    if (waveModeMood) {
      waveModeMood.hidden = waveMode !== "mood";
    }
    if (waveModePersonal) {
      waveModePersonal.hidden = waveMode !== "personal";
    }
    window.requestAnimationFrame(updateTabIndicators);
  }

  function renderWaveChips() {
    updateWaveStyle();
    if (!waveMoodChips) {
      return;
    }

    const fragment = document.createDocumentFragment();
    WAVE_MOODS.forEach((mood) => {
      const chip = document.createElement("button");
      chip.className = "wave-chip";
      chip.type = "button";
      chip.dataset.vibe = mood.vibe;
      chip.classList.toggle("is-selected", mood.vibe === waveVibe);
      chip.setAttribute("aria-pressed", String(mood.vibe === waveVibe));

      const title = document.createElement("span");
      title.className = "wave-chip__title";
      title.textContent = mood.title;

      const meta = document.createElement("span");
      meta.className = "wave-chip__meta";
      meta.textContent = mood.meta;

      chip.append(title, meta);
      fragment.append(chip);
    });

    waveMoodChips.replaceChildren(fragment);
    initIcons();
  }

  function showWaveSpinner(text = "Собираем волну…") {
    if (!waveList) {
      return;
    }

    if (waveEmpty) {
      waveEmpty.hidden = true;
    }
    waveList.hidden = false;

    const spinner = document.createElement("div");
    spinner.className = "catalog-spinner";

    const ring = document.createElement("span");
    ring.className = "catalog-spinner__ring";
    ring.setAttribute("aria-hidden", "true");

    const label = document.createElement("p");
    label.className = "catalog-spinner__text";
    label.textContent = text;

    spinner.append(ring, label);
    waveList.replaceChildren(spinner, createSkeletonStack(4));
    waveList.setAttribute("aria-busy", "true");
  }

  function hideWaveEmpty() {
    if (waveEmpty) {
      waveEmpty.hidden = true;
    }
  }

  function showWaveEmpty(title, text) {
    // Restore the previous list when replacing it fails, without interrupting playback.
    renderTrackList(waveList, waveTracks);
    if (waveTracks.length) {
      setWaveCount(pluralizeTracks(waveTracks.length));
      setWaveExpanded(false);
    } else {
      setWaveCount("Попробуйте ещё раз");
    }
    updateWaveMoreUI();
    if (waveEmptyTitle) {
      waveEmptyTitle.textContent = title;
    }
    if (waveEmptyText) {
      waveEmptyText.textContent = text;
    }
    if (waveEmpty) {
      waveEmpty.hidden = false;
    }
  }

  function setWaveCount(text) {
    if (waveCount) {
      waveCount.textContent = text;
    }
  }

  function waveLaunchButtons() {
    return [waveStartMood, waveStartPersonal].filter(Boolean);
  }

  function setWaveButtonsBusy(busy) {
    waveStage.setAttribute("aria-busy", String(busy));
    for (const input of waveStage.querySelectorAll(".tab, .wave-chip")) input.disabled = busy;
    waveLaunchButtons().forEach((button) => {
      const label = button.querySelector("span") || button;
      if (busy) {
        if (!button.dataset.idleText) {
          button.dataset.idleText = label.textContent || "";
        }
        button.disabled = true;
        label.textContent = "Собираем волну…";
      } else {
        button.disabled = false;
        if (button.dataset.idleText) {
          label.textContent = waveTracks.length ? "Собрать заново" : button.dataset.idleText;
          delete button.dataset.idleText;
        }
      }
    });
  }

  let waveAppendAbort = null;

  async function runWave(url, source) {
    const requestId = ++waveRequestId;
    const requestedVibe = waveVibe;
    waveAppending = false;
    wavePendingAppend = null;
    waveMore.hidden = true;
    if (waveAbort) {
      waveAbort.abort();
    }
    if (waveAppendAbort) {
      waveAppendAbort.abort();
      waveAppendAbort = null;
    }
    const controller = new AbortController();
    waveAbort = controller;

    waveSummary.hidden = true;
    setWaveCount("Подбираем треки…");
    showWaveSpinner();
    setWaveButtonsBusy(true);

    try {
      const payload = await fetchJson(url, {
        signal: controller.signal,
        timeoutMs: WAVE_TIMEOUT_MS,
        retries: 1,
      });

      if (requestId !== waveRequestId) {
        return;
      }

      const tracks = (Array.isArray(payload) ? payload : [])
        .map(normalizeTrack)
        .filter((track) => track.track_id);

      if (tracks.length) {
        renderTrackList(waveList, tracks);
        setWaveCount(pluralizeTracks(tracks.length));
        hideWaveEmpty();
        // Keep the previous queue's source until its replacement is ready.
        waveAbort = null;
        waveSource = source;
        waveTracks = tracks;
        updateWaveMoreUI();
        if (source === "mood") {
          activeWaveVibe = requestedVibe;
        }
        queueSource = "wave";
        setWaveExpanded(false);
        if (activeTab === "wave" && !focusStack.length) {
          waveSummary.focus({ preventScroll: true });
        }
        markUserPlaybackAction();
        setQueue(tracks, 0);
      } else if (source === "personal") {
        showWaveEmpty(
          "Пока нет подходящих треков",
          "Послушайте несколько треков или добавьте любимые песни в избранное и запустите волну снова."
        );
      } else {
        showWaveEmpty(
          "Волна пуста",
          "Ничего не подошло — попробуйте другое настроение или запустите волну ещё раз."
        );
      }
    } catch (error) {
      if (requestId !== waveRequestId || error?.name === "AbortError") {
        return;
      }
      console.error("Wave failed:", error);
      showWaveEmpty(
        waveTracks.length ? "Не удалось обновить волну" : "Не удалось собрать волну",
        waveTracks.length
          ? "Оставили предыдущую подборку. Попробуйте ещё раз через «Изменить»."
          : "Проверьте соединение и попробуйте ещё раз."
      );
    } finally {
      if (waveAbort === controller) {
        waveAbort = null;
      }
      if (requestId === waveRequestId) {
        waveList?.setAttribute("aria-busy", "false");
        setWaveButtonsBusy(false);
      }
    }
  }

  function loadWaveMood() {
    return runWave(
      authenticatedUrl(
        `/api/wave/mood?vibe=${encodeURIComponent(waveVibe)}&limit=${WAVE_LIMIT}`
      ),
      "mood"
    );
  }

  function loadWavePersonal() {
    return runWave(
      authenticatedUrl(`/api/wave/personalized?limit=${WAVE_LIMIT}`),
      "personal"
    );
  }

  waveMoodChips?.addEventListener("click", (event) => {
    const chip = event.target.closest(".wave-chip");
    if (!chip || activeTab !== "wave") {
      return;
    }

    const vibe = chip.dataset.vibe;
    if (!vibe) {
      return;
    }

    const changed = waveVibe !== vibe;
    waveVibe = vibe;
    if (changed) {
      updateWaveStyle();
      for (const option of waveMoodChips.children) {
        option.classList.toggle("is-selected", option === chip);
        option.setAttribute("aria-pressed", String(option === chip));
      }
    }
    haptic();
  });

  waveStartMood?.addEventListener("click", () => {
    haptic("medium");
    loadWaveMood();
  });

  waveStartPersonal?.addEventListener("click", () => {
    haptic("medium");
    loadWavePersonal();
  });

  waveModeButtons.forEach((button) => {
    button.addEventListener("click", () => {
      setWaveMode(button.dataset.waveMode);
      haptic();
    });
  });

  /* --- Infinite wave: background append ------------------------- */

  function updateWaveMoreUI() {
    waveMore.hidden = !waveTracks.length || waveTracks.length >= WAVE_MAX_QUEUE_TRACKS;
    waveLoader.hidden = !waveAppending;
    waveMoreBtn.hidden = waveAppending;
  }

  function currentWaveUrl({ includeExclude = false } = {}) {
    let url =
      waveSource === "personal"
        ? authenticatedUrl(`/api/wave/personalized?limit=${WAVE_LIMIT}`)
        : authenticatedUrl(
            `/api/wave/mood?vibe=${encodeURIComponent(activeWaveVibe)}&limit=${WAVE_LIMIT}`
          );
    if (includeExclude) {
      const waveId = waveTracks[0]?.wave_id;
      if (waveSource === "personal" && waveId) url += `&wave_id=${waveId}`;
      const excludeIds = waveTracks.map((track) => track.track_id).filter(Boolean);
      if (excludeIds.length) {
        url += `&exclude=${encodeURIComponent(excludeIds.join(","))}`;
      }
    }
    return url;
  }

  async function appendMoreWaveTracks() {
    if (
      waveAbort ||
      !waveTracks.length ||
      waveTracks.length >= WAVE_MAX_QUEUE_TRACKS
    ) {
      return;
    }
    if (waveAppending) {
      return wavePendingAppend;
    }
    const reqId = waveRequestId;
    if (waveAppendAbort) {
      waveAppendAbort.abort();
    }
    const controller = new AbortController();
    waveAppendAbort = controller;
    waveAppending = true;
    updateWaveMoreUI();
    wavePendingAppend = (async () => {
      try {
        const payload = await fetchJson(
          currentWaveUrl({ includeExclude: true }),
          {
            signal: controller.signal,
            timeoutMs: WAVE_TIMEOUT_MS,
            retries: 1,
          }
        );
        if (reqId !== waveRequestId || controller.signal.aborted) {
          return;
        }
        const known = new Set(waveTracks.map((track) => track.track_id));
        const additions = [];
        for (const raw of Array.isArray(payload) ? payload : []) {
          const track = normalizeTrack(raw);
          if (!track.track_id || known.has(track.track_id)) {
            continue;
          }
          known.add(track.track_id);
          additions.push(track);
          if (waveTracks.length + additions.length >= WAVE_MAX_QUEUE_TRACKS) {
            break;
          }
        }
        if (!additions.length) {
          return;
        }

        waveTracks = waveTracks.concat(additions);
        if (queueSource === "wave") {
          PlayerState.queue = PlayerState.queue.concat(additions);
          savePlayerState();
          bgEnsurePrefetch();
        }
        appendCatalogCards(waveList, additions);
        setWaveCount(pluralizeTracks(waveTracks.length));
      } catch (error) {
        if (error?.name !== "AbortError") {
          console.error("Wave append failed:", error);
        }
      } finally {
        if (reqId === waveRequestId) {
          waveAppendAbort = null;
          waveAppending = false;
          wavePendingAppend = null;
          updateWaveMoreUI();
        }
      }
    })();
    return wavePendingAppend;
  }

  /* ---------- Now-playing marquee ---------- */

  function setupMarquee() {
    document.querySelectorAll(".marquee").forEach((wrap) => {
      const track = wrap.querySelector(".marquee__track");
      const text = track?.querySelector(".marquee__text");
      if (!track || !text) {
        return;
      }

      const width = wrap.clientWidth;
      const overflows = width > 0 && text.getBoundingClientRect().width > width + 1;
      track.classList.toggle("is-scrolling", overflows);
      wrap.classList.toggle("is-scrolling", overflows);
    });
  }

  window.addEventListener("resize", () => {
    setupMarquee();
    ensureExpandedAndSync();
  });
  document.fonts?.ready?.then(() => {
    setupMarquee();
    updateTabIndicators();
  }).catch(() => {});

  /* ---------- Queue ---------- */

  function getTrackFromCard(card) {
    const title =
      card.dataset.title ||
      card.querySelector(".track-card__title")?.textContent.trim() ||
      "Без названия";
    const artist =
      card.dataset.artist ||
      card.querySelector(".track-card__artist")?.textContent.trim() ||
      "";
    const duration =
      card.dataset.duration ||
      card.querySelector(".track-card__duration")?.textContent ||
      "";
    const thumbnail =
      card.dataset.thumbnail ||
      card.querySelector(".track-card__cover img")?.getAttribute("src") ||
      "";

    return {
      track_id: card.dataset.trackId || "",
      wave_id: card.dataset.waveId,
      title,
      artist,
      duration: parseDuration(duration),
      thumbnail,
    };
  }

  function normalizeTrack(track) {
    return {
      track_id: String(track?.track_id ?? track?.id ?? "").trim(),
      wave_id: track?.wave_id,
      title: String(track?.title ?? "").trim() || "Без названия",
      artist: String(track?.artist ?? track?.uploader ?? "").trim(),
      duration: parseDuration(track?.duration),
      thumbnail: String(track?.thumbnail ?? track?.cover ?? "").trim(),
    };
  }

  /* ---------- Favorites ---------- */

  let favoritesLoading = false;
  let favoritesLoaded = false;
  let favoritesLoadFailed = false;
  let favoritesRequestId = 0;
  let favoritesRevision = 0;
  let favoritesCatchUpPending = false;
  let favoritesAbort = null;
  const pendingLikeRequests = new Set();

  function isFavorite(trackId) {
    return Boolean(trackId) && PlayerState.favorites.has(String(trackId));
  }

  function storeFavorite(track) {
    const normalized = normalizeTrack(track);
    // Future plays from the library are independent of this recommendation.
    delete normalized.wave_id;
    if (!normalized.track_id) {
      return null;
    }

    const next = new Map([[normalized.track_id, normalized]]);
    PlayerState.favorites.forEach((value, key) => {
      if (key !== normalized.track_id) {
        next.set(key, value);
      }
    });
    PlayerState.favorites = next;
    return normalized;
  }

  function syncFullLike(
    track = PlayerState.queue[PlayerState.currentIndex]
  ) {
    if (fullDownload) {
      const tid = track?.track_id || "";
      const busy = Boolean(tid) && downloadingTrackIds.has(tid);
      fullDownload.classList.toggle("is-busy", busy);
      fullDownload.disabled = !tid || busy;
    }

    if (!fullLike) {
      return;
    }

    const liked =
      Boolean(track?.track_id) && isFavorite(track.track_id);
    fullLike.setAttribute("aria-pressed", String(liked));
    fullLike.setAttribute(
      "aria-label",
      liked ? "Убрать из избранного" : "Добавить в избранное"
    );
    fullLike.disabled = !track?.track_id;

    if (fullAddPlaylist) {
      fullAddPlaylist.disabled = !track?.track_id;
    }
  }

  /* ---------- Downloads (single track & favorites bulk) ---------- */

  const downloadingTrackIds = new Set();
  let bulkDownloadJob = null;
  let bulkDownloadPollTimer = null;
  let bulkDownloadRequestInFlight = false;
  let bulkZipInFlight = false;

  function hasTelegramWebAppInitData() {
    try {
      return Boolean(window.Telegram?.WebApp?.initData);
    } catch {
      return false;
    }
  }

  function singleDownloadUrl(track) {
    const id = String(track?.track_id || "").trim();
    const params = new URLSearchParams();
    params.set("track_id", id);
    if (track?.title) {
      params.set("title", String(track.title));
    }
    if (track?.artist) {
      params.set("artist", String(track.artist));
    }
    return `/api/download?${params.toString()}`;
  }

  function safeClientFilename(track, ext = "m4a") {
    const artist = String(track?.artist || "").trim();
    const title = String(track?.title || "track").trim() || "track";
    const base = artist ? `${artist} - ${title}` : title;
    const clean = base.replace(/[\\/:*?"<>|]/g, "_").replace(/\s+/g, " ").trim();
    return `${clean.slice(0, 120) || "track"}.${ext}`;
  }

  function extractFilenameFromHeaders(headers, fallbackName) {
    const raw = headers?.get?.("content-disposition") || "";
    const utf8Match = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(raw);
    if (utf8Match?.[1]) {
      try {
        return decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, ""));
      } catch {
        // Ignore malformed percent encoding.
      }
    }
    const asciiMatch = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)/i.exec(raw);
    const matched = asciiMatch?.[1] || asciiMatch?.[2];
    if (matched) {
      return matched.trim();
    }
    return fallbackName;
  }

  function triggerBlobDownload(blob, filename) {
    const objectUrl = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filename;
    link.rel = "noopener";
    link.style.display = "none";
    document.body.append(link);
    link.click();
    window.setTimeout(() => {
      link.remove();
      URL.revokeObjectURL(objectUrl);
    }, 30000);
  }

  async function downloadFromEndpointToBrowser(url, fallbackName, { includeAuth = false } = {}) {
    const headers = includeAuth ? apiHeaders({ Accept: "*/*" }) : { Accept: "*/*" };
    const response = await fetch(url, {
      method: "GET",
      cache: "no-store",
      headers,
    });
    if (!response.ok) {
      throw await responseError(response);
    }
    const blob = await response.blob();
    const filename = extractFilenameFromHeaders(response.headers, fallbackName);
    triggerBlobDownload(blob, filename);
  }

  function syncDownloadButtonsUI() {
    document.querySelectorAll(".track-card__more").forEach((button) => {
      const id = button.closest(".track-card").dataset.trackId;
      button.classList.toggle("is-busy", downloadingTrackIds.has(id));
    });
    if (fullDownload) {
      const current = PlayerState.queue[PlayerState.currentIndex];
      const tid = current?.track_id || "";
      const busy = Boolean(tid) && downloadingTrackIds.has(tid);
      fullDownload.classList.toggle("is-busy", busy);
      fullDownload.disabled = !tid || busy;
    }
  }

  async function downloadSingleTrack(track) {
    const normalized = normalizeTrack(track);
    if (!normalized.track_id || downloadingTrackIds.has(normalized.track_id)) {
      return;
    }

    downloadingTrackIds.add(normalized.track_id);
    syncDownloadButtonsUI();
    haptic();

    try {
      if (hasTelegramWebAppInitData()) {
        try {
          await fetchJson("/api/download/telegram", {
            method: "POST",
            headers: apiHeaders({ "Content-Type": "application/json" }),
            body: JSON.stringify({
              track_id: normalized.track_id,
              title: normalized.title,
              artist: normalized.artist,
              duration: normalized.duration,
              thumbnail: normalized.thumbnail,
            }),
            timeoutMs: Math.max(API_TIMEOUT_MS, 90000),
            retries: 0,
          });
          hapticNotification("success");
          showAppToast("Трек отправлен в чат с ботом");
          return;
        } catch (tgError) {
          if (tgError?.status && tgError.status !== 503) {
            throw tgError;
          }
          const downloadUrl = new URL(
            singleDownloadUrl(normalized),
            window.location.href
          ).toString();
          if (
            typeof tg?.downloadFile === "function" &&
            downloadUrl.startsWith("https://")
          ) {
            tg.downloadFile({
              url: downloadUrl,
              file_name: safeClientFilename(normalized),
            });
            showAppToast("Загрузка трека начата");
            return;
          }
        }
      }

      await downloadFromEndpointToBrowser(
        singleDownloadUrl(normalized),
        safeClientFilename(normalized)
      );
      hapticNotification("success");
      showAppToast("Трек скачан");
    } catch (error) {
      hapticNotification("error");
      if (error?.trackRestricted) {
        showTrackRestriction(normalized, error);
        return;
      }
      console.error("Single track download failed:", error);
      showAppToast("Не удалось скачать трек. Попробуйте ещё раз.", { error: true });
    } finally {
      downloadingTrackIds.delete(normalized.track_id);
      syncDownloadButtonsUI();
    }
  }

  function stopBulkDownloadPolling() {
    if (bulkDownloadPollTimer !== null) {
      window.clearTimeout(bulkDownloadPollTimer);
      bulkDownloadPollTimer = null;
    }
  }

  function scheduleBulkDownloadPoll() {
    stopBulkDownloadPolling();
    bulkDownloadPollTimer = window.setTimeout(() => {
      bulkDownloadPollTimer = null;
      void syncBulkTelegramStatus();
    }, BULK_POLL_INTERVAL_MS);
  }

  function syncFavoritesToolbar() {
    if (!favoritesToolbar) {
      return;
    }

    const totalFavs = PlayerState.favorites.size;
    favoritesToolbar.hidden = totalFavs === 0;
    if (totalFavs === 0) {
      stopBulkDownloadPolling();
      return;
    }

    const inTelegram = hasTelegramWebAppInitData();
    const job = bulkDownloadJob;
    const isRunning = job?.status === "running" || bulkDownloadRequestInFlight;

    if (favoritesDownloadZip) {
      favoritesDownloadZip.hidden = !inTelegram || isIOS;
      favoritesDownloadZip.disabled = bulkZipInFlight || isRunning;
    }

    if (favoritesDownloadAll) {
      const labelSpan = favoritesDownloadAll.querySelector("span");
      favoritesDownloadAll.disabled = isRunning || bulkZipInFlight;
      favoritesDownloadAll.classList.toggle("is-busy", isRunning || bulkZipInFlight);
      if (labelSpan) {
        if (bulkZipInFlight) {
          labelSpan.textContent = "Готовим ZIP…";
        } else if (isRunning) {
          labelSpan.textContent = "Отправляем…";
        } else {
          labelSpan.textContent = inTelegram ? "Скачать все" : "Скачать все (ZIP)";
        }
      }
    }

    if (favoritesDownloadStatus) {
      if (bulkZipInFlight) {
        favoritesDownloadStatus.textContent = "Собираем ZIP-архив…";
      } else if (job?.status === "running") {
        const processedCount = Number(job.processed || 0);
        const totalCount = Number(job.total || totalFavs);
        const failedCount = Number(job.failed || 0);
        const failNote = failedCount ? ` (пропущено ${failedCount})` : "";
        favoritesDownloadStatus.textContent = `Отправка в чат: ${processedCount} из ${totalCount}${failNote}`;
      } else if (job?.status === "completed") {
        const failedCount = Number(job.failed || 0);
        const failNote = failedCount ? ` · пропущено ${failedCount}` : "";
        favoritesDownloadStatus.textContent = `Отправлено ${job.sent} из ${job.total}${failNote}`;
      } else if (job?.status === "failed") {
        const firstErr =
          Array.isArray(job.errors) && job.errors.length ? job.errors[0] : "";
        favoritesDownloadStatus.textContent =
          firstErr || "Ошибка отправки — попробуйте ещё раз";
      } else if (inTelegram) {
        favoritesDownloadStatus.textContent = "Отправим все треки в чат с ботом";
      } else {
        favoritesDownloadStatus.textContent = "Скачать одним архивом";
      }
    }
  }

  async function syncBulkTelegramStatus({ quiet = false } = {}) {
    if (!hasTelegramWebAppInitData()) {
      return null;
    }
    try {
      const job = await fetchJson(
        authenticatedUrl("/api/favorites/download/telegram/status"),
        { timeoutMs: API_TIMEOUT_MS, retries: 0 }
      );
      const previousStatus = bulkDownloadJob?.status;
      bulkDownloadJob = job;
      syncFavoritesToolbar();

      if (job?.status === "running") {
        scheduleBulkDownloadPoll();
      } else {
        stopBulkDownloadPolling();
        if (previousStatus === "running" && job?.status === "completed") {
          hapticNotification("success");
          showAppToast(`Отправлено ${job.sent} из ${job.total} треков`);
        } else if (previousStatus === "running" && job?.status === "failed") {
          const firstErr =
            Array.isArray(job?.errors) && job.errors.length ? job.errors[0] : "";
          hapticNotification("error");
          showAppToast(firstErr || "Не удалось завершить отправку", { error: true });
        }
      }
      return job;
    } catch (error) {
      if (!quiet) {
        console.error("Bulk download status failed:", error);
      }
      return null;
    }
  }

  async function downloadFavoritesZip() {
    if (!PlayerState.favorites.size || bulkZipInFlight) {
      return;
    }
    bulkZipInFlight = true;
    syncFavoritesToolbar();
    haptic();
    try {
      await downloadFromEndpointToBrowser(
        authenticatedUrl("/api/favorites/download"),
        "favorites-music.zip",
        { includeAuth: true }
      );
      hapticNotification("success");
      showAppToast("ZIP-архив избранного скачан");
    } catch (error) {
      console.error("ZIP download failed:", error);
      hapticNotification("error");
      showAppToast("Не удалось собрать ZIP-архив избранного", { error: true });
    } finally {
      bulkZipInFlight = false;
      syncFavoritesToolbar();
    }
  }

  async function startBulkFavoritesDownload() {
    if (!PlayerState.favorites.size) {
      showAppToast("Избранное пока пусто");
      return;
    }
    if (!hasTelegramWebAppInitData()) {
      await downloadFavoritesZip();
      return;
    }
    if (bulkDownloadRequestInFlight || bulkDownloadJob?.status === "running") {
      return;
    }

    bulkDownloadRequestInFlight = true;
    syncFavoritesToolbar();
    haptic("medium");

    try {
      const job = await fetchJson("/api/favorites/download/telegram", {
        method: "POST",
        headers: apiHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({}),
        timeoutMs: API_TIMEOUT_MS,
        retries: 0,
      });
      bulkDownloadJob = job;
      syncFavoritesToolbar();
      if (job?.status === "running") {
        showAppToast(
          job.already_running
            ? "Выгрузка уже запущена"
            : "Начинаем отправку избранного в чат…"
        );
        scheduleBulkDownloadPoll();
      }
    } catch (error) {
      console.error("Bulk Telegram download failed:", error);
      if (error?.status === 503 && !isIOS) {
        showAppToast("Бот недоступен — скачиваем ZIP-архивом");
        await downloadFavoritesZip();
        return;
      }
      hapticNotification("error");
      showAppToast("Не удалось запустить отправку избранного", { error: true });
    } finally {
      bulkDownloadRequestInFlight = false;
      syncFavoritesToolbar();
    }
  }

  favoritesDownloadAll?.addEventListener("click", () => {
    void startBulkFavoritesDownload();
  });

  favoritesDownloadZip?.addEventListener("click", () => {
    void downloadFavoritesZip();
  });

  function syncLikeUI() {
    document.querySelectorAll(".track-card").forEach((card) => {
      const button = card.querySelector(".track-card__like");
      if (!button) {
        return;
      }

      const liked = isFavorite(card.dataset.trackId);
      const title = card.dataset.title || "трек";
      button.setAttribute("aria-pressed", String(liked));
      button.setAttribute(
        "aria-label",
        liked
          ? `Убрать «${title}» из избранного`
          : `Добавить «${title}» в избранное`
      );
    });

    syncFullLike();
  }

  function setLibraryLoading(loading) {
    libraryList?.setAttribute("aria-busy", String(loading));
    if (loading && libraryCount && !favoritesLoaded) {
      libraryCount.textContent = "Загрузка…";
    }
  }

  function libraryFilterQuery() {
    return libraryFilter.trim().toLowerCase();
  }

  function filterLibraryTracks(tracks) {
    const normalize = (text) => text.normalize("NFKC").toLowerCase().replace(/ё/g, "е");
    const query = normalize(libraryFilterQuery());
    if (!query) return tracks;
    const terms = query.match(/[\p{L}\p{N}]+/gu) || [query];
    return tracks.filter((track) => {
      const text = normalize([track.artist, track.title].join(" "));
      return terms.every((term) => text.includes(term));
    });
  }

  function applyLibraryFilter() {
    if (activeTab !== "library") {
      return;
    }

    if (openPlaylistId) {
      if (tracksLoadFailed || playlistTracksList.getAttribute("aria-busy") === "true") return;
      const tracks = filterLibraryTracks(openPlaylistTracks);
      renderPlaylistTracksView(
        playlistTracksTitle?.textContent || "Плейлист",
        tracks
      );
      return;
    }

    const activeView =
      document
        .querySelector("[data-library-view].is-active")
        ?.dataset.libraryView || "favorites";

    if (activeView === "playlists") {
      renderPlaylists();
    } else {
      renderLibrary();
    }
  }

  function renderLibrary() {
    if (!libraryList) {
      return;
    }

    const query = libraryFilterQuery();
    const all = [...PlayerState.favorites.values()];
    const tracks = filterLibraryTracks(all);
    renderTrackList(libraryList, tracks);
    syncFavoritesToolbar();

    if (libraryCount) {
      libraryCount.textContent = pluralizeTracks(tracks.length);
    }
    libraryEmpty.hidden = tracks.length > 0;
    if (tracks.length) return;
    if (favoritesLoadFailed && !favoritesLoaded) {
      libraryCount.textContent = "";
      renderCollectionEmpty(libraryEmpty, {
        title: "Не удалось загрузить избранное",
        hint: "Проверьте соединение и попробуйте снова.",
        label: "Повторить",
        action: () => loadFavorites({ force: true }),
      });
    } else if (query && all.length) {
      showNoMatches(libraryEmpty);
    } else {
      renderCollectionEmpty(libraryEmpty, {
        title: "Пока пусто",
        hint: "Нажимайте на сердечко в поиске или плеере, чтобы сохранить трек здесь.",
        label: "Найти музыку",
        action: () => {
          activateTab("search");
          hapticSelection();
        },
      });
    }
  }

  /* ---------- Playlists ---------- */

  let playlists = [];
  let playlistsLoaded = false;
  let playlistLoadFailed = false;
  let tracksLoadFailed = false;
  let playlistsPromise = null;
  let openPlaylistId = null;
  let openPlaylistTracks = [];
  let playlistMenuTrack = null;

  function pluralizePlaylists(count) {
    const mod10 = count % 10;
    const mod100 = count % 100;
    if (mod10 === 1 && mod100 !== 11) {
      return `${count} плейлист`;
    }
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) {
      return `${count} плейлиста`;
    }
    return `${count} плейлистов`;
  }

  function canUseCollection() {
    if (!isGuest) return true;
    showAppToast("Откройте плеер в Telegram, чтобы пользоваться избранным и плейлистами.");
    return false;
  }

  function authenticatedUrl(path) {
    if (isGuest) return path;
    const separator = path.includes("?") ? "&" : "?";
    return `${path}${separator}user_id=${encodeURIComponent(
      String(PlayerState.userId)
    )}`;
  }

  function activateLibraryView(name) {
    document.querySelectorAll("[data-library-view]").forEach((tab) => {
      const active = tab.dataset.libraryView === (name === "tracks" ? "playlists" : name);
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });

    libraryCount.hidden = name !== "favorites";
    importOpen.hidden = name !== "favorites";
    if (libraryViewFavorites) {
      libraryViewFavorites.hidden = name !== "favorites";
    }
    if (libraryViewPlaylists) {
      libraryViewPlaylists.hidden = name !== "playlists";
    }
    if (libraryViewTracks) {
      libraryViewTracks.hidden = name !== "tracks";
    }

    window.requestAnimationFrame(updateTabIndicators);
    syncBackButton();

    if (name === "playlists") {
      loadPlaylists();
    }
  }

  document.querySelectorAll("[data-library-view]").forEach((tab) => {
    tab.addEventListener("click", () => {
      openPlaylistId = null;
      openPlaylistTracks = [];
      activateLibraryView(tab.dataset.libraryView);
      if (libraryFilter) {
        applyLibraryFilter();
      }
      haptic();
    });
  });

  function loadPlaylists({ quiet = false } = {}) {
    if (playlistsPromise) {
      return playlistsPromise;
    }

    if (!quiet && playlistsList) {
      playlistsList.setAttribute("aria-busy", "true");
    }

    playlistsPromise = (async () => {
      try {
        const payload = await fetchJson(authenticatedUrl("/api/playlists"), {
          timeoutMs: 12000,
          retries: 1,
        });

        playlists = (Array.isArray(payload) ? payload : []).filter(
          (playlist) => Number.isFinite(Number(playlist?.id))
        );
        playlistsLoaded = true;
        playlistLoadFailed = false;
        renderPlaylists();
      } catch (error) {
        console.error("Playlists load failed:", error);
        playlistLoadFailed = !playlistsLoaded;
        if (!quiet || playlistLoadFailed) renderPlaylists();
        if (!quiet && playlistsLoaded) {
          showAppToast("Не удалось обновить плейлисты", { error: true });
        }
      } finally {
        playlistsPromise = null;
        if (playlistsList) {
          playlistsList.setAttribute("aria-busy", "false");
        }
      }
    })();

    return playlistsPromise;
  }

  function renderCollectionEmpty(container, { title, hint, label, action }) {
    container.querySelector("h3").textContent = title;
    container.querySelector("p").textContent = hint;
    const button = container.querySelector("button");
    button.hidden = !action;
    button.textContent = label || "";
    button.onclick = action || null;
    container.hidden = false;
  }

  function showNoMatches(container) {
    renderCollectionEmpty(container, {
      title: "Ничего не найдено",
      hint: "Попробуйте другой запрос.",
      label: "Сбросить поиск",
      action: () => clearSearch.click(),
    });
  }

  function playlistArtwork(covers = []) {
    const art = document.createElement("span");
    art.className = "playlist-card__icon";
    art.setAttribute("aria-hidden", "true");
    const urls = Array.isArray(covers) ? covers.filter(Boolean).slice(0, 4) : [];
    if (!urls.length) {
      const glyph = document.createElement("i");
      glyph.dataset.lucide = "list-music";
      art.append(glyph);
      return art;
    }
    const grid = urls.length === 4;
    art.classList.toggle("has-grid", grid);
    for (const url of grid ? urls : urls.slice(0, 1)) {
      const image = new Image();
      image.alt = "";
      image.loading = "lazy";
      image.src = thumbUrl(url);
      image.onerror = () => { image.style.visibility = "hidden"; };
      art.append(image);
    }
    return art;
  }

  function renderPlaylists(list = playlists) {
    if (!playlistsList) {
      return;
    }

    const query = libraryFilterQuery();
    const raw = Array.isArray(list) ? list : [];
    const source = query
      ? raw.filter((playlist) =>
          String(playlist.title || "").toLowerCase().includes(query)
        )
      : raw;
    const fragment = document.createDocumentFragment();
    source.forEach((playlist) => {
      const id = Number(playlist.id);
      const title = String(playlist.title || "Без названия");

      const card = document.createElement("article");
      card.className = "playlist-card";
      card.dataset.playlistId = String(id);

      const open = document.createElement("button");
      open.type = "button";
      open.className = "playlist-card__open";
      const icon = playlistArtwork(playlist.covers);

      const body = document.createElement("span");
      body.className = "playlist-card__body";
      const titleElement = document.createElement("span");
      titleElement.className = "playlist-card__title";
      titleElement.textContent = title;
      const meta = document.createElement("span");
      meta.className = "playlist-card__meta";
      meta.textContent = pluralizeTracks(Number(playlist.track_count) || 0);
      body.append(titleElement, meta);

      const play = document.createElement("button");
      play.className = "playlist-card__play";
      play.disabled = Number(playlist.track_count) === 0;
      play.type = "button";
      play.setAttribute("aria-label", `Воспроизвести «${title}»`);
      const playGlyph = document.createElement("i");
      playGlyph.dataset.lucide = "play";
      play.append(playGlyph);

      const more = document.createElement("button");
      more.className = "playlist-card__more";
      more.type = "button";
      more.setAttribute("aria-label", `Ещё для «${title}»`);
      more.setAttribute("aria-haspopup", "dialog");
      const glyph = document.createElement("i");
      glyph.dataset.lucide = "ellipsis";
      more.append(glyph);

      open.append(icon, body);
      card.append(open, play, more);
      fragment.append(card);
    });

    playlistsList.replaceChildren(fragment);
    initIcons();
    playlistsEmpty.hidden = true;
    if (playlistLoadFailed) {
      renderCollectionEmpty(playlistsEmpty, {
        title: "Не удалось загрузить плейлисты",
        hint: "Проверьте соединение и попробуйте снова.",
        label: "Повторить",
        action: () => loadPlaylists(),
      });
    } else if (!source.length && query) {
      showNoMatches(playlistsEmpty);
    } else if (!source.length) {
      renderCollectionEmpty(playlistsEmpty, {
        title: "Плейлистов пока нет",
        hint: "Создайте первый плейлист и добавьте в него любимые треки.",
      });
    }
    playlistsCount.textContent = playlistLoadFailed ? "" : pluralizePlaylists(source.length);
  }

  async function createPlaylistRequest(title) {
    const playlist = await fetchJson("/api/playlists", {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        user_id: PlayerState.userId,
        title,
      }),
      timeoutMs: 12000,
      retries: 0,
    });

    playlistLoadFailed = false;
    playlists = [playlist, ...playlists];
    playlistsLoaded = true;
    renderPlaylists();
    return playlist;
  }

  let playlistCreateResolver = null;

  function closePlaylistCreateModal(result = "") {
    if (!playlistCreateModal) {
      return;
    }
    dismissLayer(playlistCreateModal);
    const resolve = playlistCreateResolver;
    playlistCreateResolver = null;
    syncBackButton();
    if (typeof resolve === "function") {
      resolve(result);
    }
  }

  function promptPlaylistTitle() {
    if (!playlistCreateModal || !playlistCreateInput || !playlistCreateForm) {
      return Promise.resolve(askPlaylistTitle());
    }

    if (typeof playlistCreateResolver === "function") {
      closePlaylistCreateModal("");
    }

    playlistCreateInput.value = "";
    showLayer(playlistCreateModal, playlistCreateInput);
    haptic();

    return new Promise((resolve) => {
      playlistCreateResolver = resolve;
    });
  }

  playlistCreateForm?.addEventListener("submit", (event) => {
    event.preventDefault();
    const cleaned = String(playlistCreateInput?.value ?? "").trim();
    closePlaylistCreateModal(cleaned || "Новый плейлист");
  });

  playlistCreateCancel?.addEventListener("click", () => {
    closePlaylistCreateModal("");
  });

  playlistCreateDismiss?.addEventListener("click", () => {
    closePlaylistCreateModal("");
  });

  playlistCreateModal?.addEventListener("click", (event) => {
    if (event.target.closest("[data-close-playlist-create]")) {
      closePlaylistCreateModal("");
    }
  });

  function askPlaylistTitle() {
    let value = null;
    try {
      value = window.prompt("Название плейлиста:", "Новый плейлист");
    } catch {
      // prompt() can be unavailable in some WebView contexts.
    }
    if (value === null) {
      return "";
    }
    return String(value).trim() || "Новый плейлист";
  }

  async function createPlaylist() {
    const title = await promptPlaylistTitle();
    if (!title) {
      return;
    }

    try {
      await createPlaylistRequest(title);
      hapticNotification("success");
    } catch (error) {
      console.error("Playlist creation failed:", error);
      showAppToast("Не удалось создать плейлист", { error: true });
      hapticNotification("error");
    }
  }

  async function deletePlaylist(playlist) {
    const id = Number(playlist?.id);
    if (!Number.isFinite(id)) {
      return;
    }

    try {
      await fetchJson(authenticatedUrl(`/api/playlists/${id}`), {
        method: "DELETE",
        timeoutMs: 12000,
        retries: 0,
      });

      playlists = playlists.filter((item) => Number(item.id) !== id);
      renderPlaylists();
      haptic();
    } catch (error) {
      console.error("Playlist deletion failed:", error);
      showAppToast("Не удалось удалить плейлист", { error: true });
    }
  }

  function renderPlaylistTracksView(title, tracks, isError = false) {
    if (playlistTracksTitle) {
      playlistTracksTitle.textContent = title;
    }
    playlistPlay.disabled = isError || !openPlaylistTracks.length;
    renderTrackList(playlistTracksList, tracks);
    playlistTracksEmpty.hidden = true;
    if (isError) {
      const id = openPlaylistId;
      renderCollectionEmpty(playlistTracksEmpty, {
        title: "Не удалось загрузить плейлист",
        hint: "Проверьте соединение и попробуйте снова.",
        label: "Повторить",
        action: () => openPlaylist({ id, title }),
      });
    } else if (!tracks.length && openPlaylistTracks.length) {
      showNoMatches(playlistTracksEmpty);
    } else if (!tracks.length) {
      renderCollectionEmpty(playlistTracksEmpty, {
        title: "Пустой плейлист",
        hint: "В меню «Ещё» рядом с треком выберите «Добавить в плейлист».",
      });
    }
  }

  async function fetchPlaylistTracks(playlistId) {
    const payload = await fetchJson(
      authenticatedUrl(`/api/playlists/${Number(playlistId)}/tracks`),
      { timeoutMs: 12000, retries: 1 }
    );
    return (Array.isArray(payload) ? payload : [])
      .map(normalizeTrack)
      .filter((track) => track.track_id);
  }

  async function openPlaylist(playlist) {
    const id = Number(playlist?.id);
    if (!Number.isFinite(id)) {
      return;
    }

    if (openPlaylistId !== id) {
      libraryFilter = "";
      searchInput.value = "";
      syncClearButton();
      appContent.scrollTop = 0;
    }
    openPlaylistId = id;
    tracksLoadFailed = false;
    openPlaylistTracks = [];
    playlistPlay.disabled = true;
    playlistTracksList.replaceChildren(createSkeletonStack(3));
    activateLibraryView("tracks");
    if (playlistTracksTitle) {
      playlistTracksTitle.textContent = playlist.title || "Плейлист";
    }
    if (playlistTracksList) {
      playlistTracksList.setAttribute("aria-busy", "true");
    }
    if (playlistTracksEmpty) {
      playlistTracksEmpty.hidden = true;
    }

    try {
      const tracks = await fetchPlaylistTracks(id);
      if (openPlaylistId === id) {
        openPlaylistTracks = tracks;
        renderPlaylistTracksView(playlist.title || "Плейлист", filterLibraryTracks(tracks));
      }
    } catch (error) {
      console.error("Playlist tracks load failed:", error);
      if (openPlaylistId === id) {
        openPlaylistTracks = [];
        tracksLoadFailed = true;
        renderPlaylistTracksView(playlist.title || "Плейлист", [], true);
      }
    } finally {
      if (openPlaylistId === id && playlistTracksList) {
        playlistTracksList.setAttribute("aria-busy", "false");
      }
    }
  }

  async function playPlaylist(playlist) {
    const id = Number(playlist?.id);
    if (!Number.isFinite(id)) {
      return;
    }

    haptic("medium");
    try {
      const tracks = await fetchPlaylistTracks(id);
      if (!tracks.length) {
        showAppToast("В этом плейлисте пока нет треков");
        return;
      }
      queueSource = "catalog";
      markUserPlaybackAction();
      setQueue(tracks, 0);
    } catch (error) {
      console.error("Playlist playback failed:", error);
      void openPlaylist(playlist);
      showAppToast("Не удалось запустить плейлист. Попробуйте ещё раз.", { error: true });
    }
  }

  playlistsList?.addEventListener("click", (event) => {
    const card = event.target.closest(".playlist-card");
    if (!card) {
      return;
    }
    const playlist = playlists.find(
      (item) => Number(item.id) === Number(card.dataset.playlistId)
    );
    if (!playlist) {
      return;
    }

    if (event.target.closest(".playlist-card__play")) {
      void playPlaylist(playlist);
      return;
    }
    if (event.target.closest(".playlist-card__more")) {
      showPlaylistActions(playlist);
      return;
    }
    void openPlaylist(playlist);
  });

  createPlaylistButton?.addEventListener("click", () => void createPlaylist());

  playlistBack?.addEventListener("click", () => {
    openPlaylistId = null;
    openPlaylistTracks = [];
    activateLibraryView("playlists");
    if (playlistsLoaded) {
      void loadPlaylists({ quiet: true });
    }
    haptic();
  });

  playlistPlay?.addEventListener("click", () => {
    const playlist = playlists.find(
      (item) => Number(item.id) === openPlaylistId
    );
    if (playlist) {
      void playPlaylist(playlist);
      return;
    }
    const rendered = [...(playlistTracksList?.children || [])]
      .map((card) => getTrackFromCard(card))
      .filter((track) => track.track_id);
    if (rendered.length) {
      queueSource = "catalog";
      markUserPlaybackAction();
      setQueue(rendered, 0);
    }
  });

  /* ---------- "Add to playlist" picker ---------- */

  function addTrackToPlaylistRequest(playlistId, track) {
    return fetchJson(
      authenticatedUrl(`/api/playlists/${Number(playlistId)}/tracks`),
      {
        method: "POST",
        headers: apiHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ user_id: PlayerState.userId, ...track }),
        timeoutMs: 12000,
        retries: 1,
      }
    );
  }

  function trackAddedToPlaylist(playlistId, track) {
    const playlist = playlists.find((entry) => Number(entry.id) === Number(playlistId));
    if (!playlist) return;
    if (playlist.track_count < 4) {
      playlist.covers = [...(playlist.covers || []), track.thumbnail];
    }
    playlist.track_count = Number(playlist.track_count || 0) + 1;
    renderPlaylists();
  }

  function renderPlaylistMenu() {
    if (!playlistMenuList) {
      return;
    }

    const fragment = document.createDocumentFragment();

    if (!playlistsLoaded) {
      const loading = document.createElement("p");
      loading.className = "playlist-menu__empty";
      loading.textContent = playlistLoadFailed ? "Плейлисты недоступны" : "Загрузка плейлистов…";
      fragment.append(loading);
      if (playlistLoadFailed) {
        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "button button--ghost";
        retry.textContent = "Повторить";
        retry.onclick = async () => {
          retry.disabled = true;
          await loadPlaylists();
          renderPlaylistMenu();
        };
        fragment.append(retry);
      }
    } else {
      playlists.forEach((playlist) => {
        const item = document.createElement("button");
        item.className = "playlist-menu__item";
        item.type = "button";
        item.dataset.playlistId = String(Number(playlist.id));

        const glyph = document.createElement("i");
        glyph.dataset.lucide = "list-music";

        const title = document.createElement("span");
        title.className = "playlist-menu__item-title";
        title.textContent = String(playlist.title || "Без названия");

        const state = document.createElement("span");
        state.className = "playlist-menu__item-state";

        item.append(glyph, title, state);
        fragment.append(item);
      });

      if (!playlists.length) {
        const empty = document.createElement("p");
        empty.className = "playlist-menu__empty";
        empty.textContent =
          "Плейлистов пока нет — создайте первый ниже.";
        fragment.append(empty);
      }
    }

    playlistMenuList.replaceChildren(fragment);
    initIcons();
  }

  function openPlaylistMenu(track) {
    if (!canUseCollection()) return;
    const normalized = normalizeTrack(track);
    if (!normalized.track_id || !playlistMenu) {
      return;
    }

    playlistMenuTrack = normalized;
    renderPlaylistMenu();
    showLayer(playlistMenu, playlistMenuClose);
    haptic();

    if (!playlistsLoaded) {
      void loadPlaylists({ quiet: true }).then(() => {
        if (playlistMenu && !playlistMenu.hidden) {
          renderPlaylistMenu();
        }
      });
    }
  }

  function closePlaylistMenu() {
    if (!playlistMenu) {
      return;
    }
    dismissLayer(playlistMenu);
    playlistMenuTrack = null;
    syncBackButton();
  }

  playlistMenu?.addEventListener("click", async (event) => {
    if (event.target.closest("[data-close-playlist-menu]")) {
      closePlaylistMenu();
      return;
    }

    const item = event.target.closest(".playlist-menu__item");
    if (!item || !playlistMenuTrack || item.classList.contains("is-busy")) {
      return;
    }

    const playlistId = Number(item.dataset.playlistId);
    if (!Number.isFinite(playlistId)) {
      return;
    }

    const track = playlistMenuTrack;
    const stateElement = item.querySelector(".playlist-menu__item-state");
    haptic();
    try {
      item.classList.add("is-busy");
      const payload = await addTrackToPlaylistRequest(
        playlistId,
        playlistMenuTrack
      );
      if (payload?.added) {
        trackAddedToPlaylist(playlistId, track);
      }
      if (stateElement) {
        stateElement.textContent = payload?.added
          ? "Добавлено ✓"
          : "Уже в плейлисте";
      }
      item.classList.remove("is-busy");
      window.setTimeout(() => {
        if (!playlistMenu.hidden && playlistMenuTrack === track) {
          closePlaylistMenu();
        }
        if (openPlaylistId === playlistId) {
          void openPlaylist({
            id: playlistId,
            title: playlistTracksTitle?.textContent,
          });
        }
      }, 700);
    } catch (error) {
      item.classList.remove("is-busy");
      console.error("Adding track to playlist failed:", error);
      if (stateElement) {
        stateElement.textContent = "Ошибка";
      }
    }
  });

  playlistMenuClose?.addEventListener("click", closePlaylistMenu);

  playlistMenuNew?.addEventListener("click", async () => {
    if (!playlistMenuTrack) {
      return;
    }

    const track = playlistMenuTrack;
    closePlaylistMenu();
    const title = await promptPlaylistTitle();
    if (!title) {
      return;
    }

    try {
      const playlist = await createPlaylistRequest(title);
      await addTrackToPlaylistRequest(playlist.id, track);
      trackAddedToPlaylist(playlist.id, track);
      hapticNotification("success");
    } catch (error) {
      console.error("Creating playlist for track failed:", error);
      showAppToast("Не удалось добавить трек. Попробуйте ещё раз.", { error: true });
      hapticNotification("error");
    }
  });

  async function loadFavorites({ force = false, quiet = false } = {}) {
    if (isGuest || (favoritesLoading && !force)) {
      return;
    }

    const requestId = ++favoritesRequestId;
    const revision = favoritesRevision;
    favoritesLoading = true;
    if (!quiet) {
      setLibraryLoading(true);
    }

    if (!quiet && libraryEmpty && !favoritesLoaded) {
      libraryEmpty.hidden = true;
    }

    if (favoritesAbort) {
      favoritesAbort.abort();
      favoritesAbort = null;
    }
    const controller = new AbortController();
    favoritesAbort = controller;

    try {
      const payload = await fetchJson(
        authenticatedUrl("/api/favorites"),
        {
          signal: controller.signal,
          timeoutMs: 12000,
          retries: 1,
        }
      );

      if (requestId !== favoritesRequestId) {
        return;
      }
      if (revision !== favoritesRevision || pendingLikeRequests.size) {
        favoritesCatchUpPending = true;
        return;
      }

      const tracks = (Array.isArray(payload) ? payload : [])
        .map(normalizeTrack)
        .filter((track) => track.track_id);

      PlayerState.favorites = new Map(
        tracks.map((track) => [track.track_id, track])
      );
      favoritesLoaded = true;
      favoritesLoadFailed = false;
      favoritesCatchUpPending = false;
      renderLibrary();
      syncLikeUI();
    } catch (error) {
      if (
        requestId !== favoritesRequestId ||
        error?.name === "AbortError"
      ) {
        return;
      }
      console.error("Favorites load failed:", error);
      if (quiet) {
        return;
      }

      favoritesLoadFailed = !favoritesLoaded;
      renderLibrary();
    } finally {
      forgetFavoritesAbort(controller);
      if (requestId === favoritesRequestId) {
        favoritesLoading = false;
        if (!quiet) {
          setLibraryLoading(false);
        }
      }
    }
  }

  function forgetFavoritesAbort(controller) {
    if (favoritesAbort === controller) {
      favoritesAbort = null;
    }
  }

  function reconcileFavorites() {
    if (pendingLikeRequests.size) {
      favoritesCatchUpPending = true;
      return;
    }
    if (!favoritesCatchUpPending) {
      return;
    }
    favoritesCatchUpPending = false;
    loadFavorites({ force: true, quiet: true });
  }

  function favoritePayload(track) {
    const normalized = normalizeTrack(track);
    return {
      user_id: PlayerState.userId,
      track_id: normalized.track_id,
      wave_id: normalized.wave_id,
      title: normalized.title,
      artist: normalized.artist,
      duration: normalized.duration,
      thumbnail: normalized.thumbnail,
    };
  }

  async function toggleFavorite(track, button) {
    if (!canUseCollection()) return false;
    const normalized = normalizeTrack(track);
    const trackId = normalized.track_id;
    if (!trackId || pendingLikeRequests.has(trackId)) {
      return false;
    }

    const wasFavorite = isFavorite(trackId);
    const previous = PlayerState.favorites.get(trackId) || normalized;
    pendingLikeRequests.add(trackId);
    favoritesRevision += 1;
    button?.setAttribute("aria-busy", "true");

    if (wasFavorite) {
      PlayerState.favorites.delete(trackId);
    } else {
      storeFavorite(normalized);
    }
    syncLikeUI();
    if (!wasFavorite && !reducedMotion.matches) {
      button?.querySelector("svg")?.animate?.(
        [{ transform: "scale(.78)" }, { transform: "scale(1.22)" }, { transform: "scale(1)" }],
        { duration: 300, easing: "ease-out" }
      );
    }
    renderLibrary();
    haptic();

    try {
      const payload = await fetchJson(
        wasFavorite
          ? authenticatedUrl(
              `/api/favorites?track_id=${encodeURIComponent(trackId)}`
            )
          : "/api/favorites",
        {
          method: wasFavorite ? "DELETE" : "POST",
          headers: wasFavorite
            ? apiHeaders()
            : apiHeaders({ "Content-Type": "application/json" }),
          body: wasFavorite
            ? undefined
            : JSON.stringify(favoritePayload(normalized)),
          timeoutMs: 12000,
          retries: 1,
        }
      );

      if (!wasFavorite) {
        storeFavorite(payload?.track || normalized);
      }

      favoritesLoaded = true;
      favoritesRevision += 1;
      renderLibrary();
      syncLikeUI();
      return true;
    } catch (error) {
      console.error("Favorite update failed:", error);

      if (wasFavorite) {
        PlayerState.favorites.set(trackId, previous);
      } else {
        PlayerState.favorites.delete(trackId);
      }
      favoritesRevision += 1;
      renderLibrary();
      syncLikeUI();
      return false;
    } finally {
      pendingLikeRequests.delete(trackId);
      button?.removeAttribute("aria-busy");
      reconcileFavorites();
    }
  }

  function markCurrentCard() {
    const currentId = PlayerState.queue[PlayerState.currentIndex]?.track_id;

    document.querySelectorAll(".track-card").forEach((card) => {
      const isCurrent = Boolean(currentId) && card.dataset.trackId === currentId;
      card.classList.toggle("is-current", isCurrent);
      card.classList.toggle("is-loading", isCurrent && PlayerState.isBuffering);
      if (!card.hasAttribute("tabindex")) {
        card.tabIndex = 0;
      }
    });
  }

  function syncQueueFromCards({
    preserveCurrent = false,
    onlyIfCatalog = false,
  } = {}) {
    if (!trackList) {
      return;
    }
    if (
      onlyIfCatalog &&
      queueSource !== "catalog" &&
      PlayerState.queue.length > 0
    ) {
      return;
    }
    if (waveAppendAbort) {
      waveAppendAbort.abort();
      waveAppendAbort = null;
    }
    queueSource = "catalog";
    queueCatalogKind = !lastOnlineSearchQuery ? "popular" : "";

    const previousTrack =
      PlayerState.queue[PlayerState.currentIndex] || null;
    const previousId = previousTrack?.track_id || "";
    const tracks = [...trackList.querySelectorAll(".track-card")]
      .map(getTrackFromCard)
      .filter((track) => track.track_id);

    if (preserveCurrent && previousTrack) {
      let index = tracks.findIndex(
        (track) => track.track_id === previousId
      );
      if (index === -1) {
        const insertAt = clamp(
          PlayerState.currentIndex,
          0,
          tracks.length
        );
        tracks.splice(insertAt, 0, previousTrack);
        index = insertAt;
      }
      PlayerState.queue = tracks;
      PlayerState.currentIndex = index;
      markCurrentCard();
      savePlayerState();
      return;
    }

    PlayerState.queue = tracks;
    PlayerState.currentIndex = -1;
    markCurrentCard();
    savePlayerState();
  }

  function setQueue(tracks, startIndex = -1, { catalogKind = "" } = {}) {
    queueCatalogKind = String(catalogKind || "");
    PlayerState.queue = (Array.isArray(tracks) ? tracks : [])
      .map(normalizeTrack)
      .filter((track) => track.track_id);

    if (!PlayerState.queue.length) {
      PlayerState.currentIndex = -1;
      markCurrentCard();
      return;
    }

    if (startIndex >= 0) {
      const index = Math.min(
        startIndex,
        PlayerState.queue.length - 1
      );
      playTrack(index);
    } else {
      PlayerState.currentIndex = -1;
      markCurrentCard();
    }

    savePlayerState({ force: true });
  }

  /* ---------- Track UI ---------- */

  const THUMB_PROXY_SUFFIXES = [
    "img.youtube.com",
    "ytimg.com",
    "dzcdn.net",
    "deezer.com",
    "ggpht.com",
    "googleusercontent.com",
  ];

  function thumbUrl(thumbnail) {
    const value = String(thumbnail || "").trim();
    if (!value) {
      return "";
    }
    let url;
    try {
      url = new URL(value, window.location.href);
    } catch {
      return value;
    }
    const host = url.hostname.toLowerCase();
    const allowed = THUMB_PROXY_SUFFIXES.some(
      (suffix) => host === suffix || host.endsWith(`.${suffix}`)
    );
    if (url.protocol === "https:" && allowed) {
      return `/api/thumb?u=${encodeURIComponent(url.href)}`;
    }
    return value;
  }

  let coverReqCounter = 0;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function replaceArtwork(element, background) {
    const previous = element.style.backgroundImage;
    if (previous === background) return;
    if (previous && !reducedMotion.matches && element.animate) {
      const fade = document.createElement("span");
      fade.className = "artwork-fade";
      fade.style.backgroundImage = previous;
      element.append(fade);
      const animation = fade.animate([{ opacity: 1 }, { opacity: 0 }], {
        duration: 260, easing: "ease-out",
      });
      animation.onfinish = animation.oncancel = () => fade.remove();
    }
    element.style.backgroundImage = background;
    element.classList.toggle("has-image", Boolean(background));
  }

  function applyArtwork(thumbnail) {
    const requestId = ++coverReqCounter;
    const src = thumbUrl(thumbnail);
    function commit(background) {
      if (requestId !== coverReqCounter) return;
      for (const element of [miniCover, playerCover, playerBackdrop]) {
        replaceArtwork(element, background);
      }
    }
    if (!src) {
      commit("");
      return;
    }
    const probe = new Image();
    probe.onload = () => commit(`url("${src.replace(/"/g, "%22")}")`);
    probe.onerror = () => commit("");
    probe.src = src;
  }

  let playerDockHideTimer = null;
  let miniToastTimer = null;

  function showMiniToast(text, iconName = "heart") {
    if (!miniToast) {
      return;
    }
    if (miniToastTimer !== null) {
      window.clearTimeout(miniToastTimer);
      miniToastTimer = null;
    }
    miniToast.innerHTML = "";
    const glyph = document.createElement("i");
    glyph.dataset.lucide = iconName;
    const label = document.createElement("span");
    label.textContent = text;
    miniToast.append(glyph, label);
    miniToast.hidden = false;
    initIcons();

    miniToastTimer = window.setTimeout(() => {
      miniToastTimer = null;
      if (miniToast) {
        miniToast.hidden = true;
      }
    }, 1500);
  }

  function showPlayerDock() {
    if (!playerDock) {
      return;
    }
    if (playerDockHideTimer !== null) {
      window.clearTimeout(playerDockHideTimer);
      playerDockHideTimer = null;
    }
    if (miniPlayer) {
      miniPlayer.style.removeProperty("--swipe-x");
      miniPlayer.style.removeProperty("--swipe-y");
      miniPlayer.style.removeProperty("opacity");
      miniPlayer.classList.remove("is-swiping", "is-skip-out");
    }
    if (miniPlayerStage) {
      delete miniPlayerStage.dataset.swipeDir;
      miniPlayerStage.classList.remove("is-armed");
    }
    if (appToast.querySelector("button") && !appToast.classList.contains("is-error")) {
      appToast.hidden = true;
      appToast.replaceChildren();
    }
    playerDock.hidden = false;
    window.requestAnimationFrame(() => {
      playerDock.classList.add("is-visible");
    });
  }

  function hidePlayerDock() {
    listening?.finish();
    // Undo must also work if the user browses a different list after dismissing.
    const { queue, currentIndex, isPlaying } = PlayerState;
    const source = queueSource;
    const kind = queueCatalogKind;
    const position = audio.currentTime || pendingSeekSeconds ||
      (pendingResume?.trackId === queue[currentIndex]?.track_id ? pendingResume?.position : 0) || 0;
    playToken += 1;
    if (activeStreamAbort) {
      activeStreamAbort.abort();
      activeStreamAbort = null;
      activeStreamTrackId = "";
    }
    bgPausedByUser = true;
    bgStopKeepAlive();
    try {
      if (!audio.paused) {
        audio.pause();
      }
    } catch {
      // Ignore pause errors.
    }
    audio.muted = false;
    audio.removeAttribute("src");
    audio.load();
    loadedTrackId = "";
    bgReleaseCurrentBlob();
    bgResetPrefetch();

    PlayerState.isPlaying = false;
    PlayerState.isBuffering = false;
    PlayerState.currentIndex = -1;
    pendingResume = null;
    renderPlayState();
    markCurrentCard();
    setMediaPlaybackState("none");
    savePlayerState({ force: true, position: 0 });
    if (queue[currentIndex]) {
      showAppToast("Плеер закрыт", {
        durationMs: 6500,
        label: "Вернуть",
        action() {
          if (PlayerState.currentIndex !== -1) return;
          queueSource = source;
          queueCatalogKind = kind;
          PlayerState.queue = queue;
          PlayerState.currentIndex = currentIndex;
          if (isPlaying) {
            markUserPlaybackAction();
            void playTrack(currentIndex, { resumePosition: position });
          } else {
            pendingResume = { trackId: queue[currentIndex].track_id, position };
            showPlayerDock();
            updateTrackUI(queue[currentIndex]);
            updateTimeline();
            savePlayerState({ force: true, position });
          }
        },
      });
    }

    if (miniToastTimer !== null) {
      window.clearTimeout(miniToastTimer);
      miniToastTimer = null;
    }
    if (miniToast) {
      miniToast.hidden = true;
    }
    if (miniPlayerStage) {
      delete miniPlayerStage.dataset.swipeDir;
      miniPlayerStage.classList.remove("is-armed");
    }
    if (miniPlayer) {
      miniPlayer.style.removeProperty("--swipe-x");
      miniPlayer.style.removeProperty("--swipe-y");
      miniPlayer.style.removeProperty("opacity");
      miniPlayer.classList.remove("is-swiping", "is-skip-out");
    }

    if (!playerDock) {
      return;
    }
    playerDock.classList.remove("is-visible");
    if (playerDockHideTimer !== null) {
      window.clearTimeout(playerDockHideTimer);
    }
    playerDockHideTimer = window.setTimeout(() => {
      playerDockHideTimer = null;
      if (playerDock && !playerDock.classList.contains("is-visible")) {
        playerDock.hidden = true;
      }
    }, 320);
  }

  function buildTrackCard(track, index, animate = true) {
    const card = document.createElement("article");
    card.className = "track-card";
    if (animate && index < 8) {
      card.classList.add("track-card--enter");
      card.style.setProperty("--stagger-index", String(index));
    }
    card.dataset.trackId = track.track_id;
    if (track.wave_id) card.dataset.waveId = track.wave_id;
    card.dataset.title = track.title;
    card.dataset.artist = track.artist;
    card.dataset.duration = String(track.duration || "");
    card.dataset.thumbnail = track.thumbnail;
    card.tabIndex = 0;

    const cover = document.createElement("div");
    cover.className = `track-card__cover cover cover--${
      (index % 3) + 1
    }`;
    cover.setAttribute("aria-hidden", "true");

    const icon = document.createElement("i");
    icon.dataset.lucide = "music-2";
    cover.append(icon);

    if (track.thumbnail) {
      const image = document.createElement("img");
      image.className = "track-card__cover-img";
      image.src = thumbUrl(track.thumbnail);
      image.alt = "";
      image.loading = "lazy";
      image.decoding = "async";
      image.addEventListener("error", () => image.remove(), {
        once: true,
      });
      cover.append(image);
    }

    const eq = document.createElement("span");
    eq.className = "track-card__eq";
    eq.setAttribute("aria-hidden", "true");
    eq.innerHTML = '<span class="eq-bars"><span></span><span></span><span></span></span>';
    cover.append(eq);

    const body = document.createElement("div");
    body.className = "track-card__body";

    const title = document.createElement("h3");
    title.className = "track-card__title";
    title.textContent = track.title;

    const artist = document.createElement("p");
    artist.className = "track-card__artist";
    artist.textContent = track.artist || "Неизвестный исполнитель";

    body.append(title, artist);

    const duration = document.createElement("span");
    duration.className = "track-card__duration";
    duration.textContent =
      track.duration > 0 ? formatTime(track.duration) : "—";

    const like = document.createElement("button");
    like.className = "track-card__like";
    like.type = "button";
    like.setAttribute("aria-pressed", "false");
    like.setAttribute(
      "aria-label",
      `Добавить «${track.title}» в избранное`
    );

    const heart = document.createElement("i");
    heart.dataset.lucide = "heart";
    like.append(heart);

    const more = document.createElement("button");
    more.className = "track-card__more";
    more.type = "button";
    more.setAttribute("aria-label", `Ещё для «${track.title}»`);
    more.setAttribute("aria-haspopup", "dialog");
    const moreGlyph = document.createElement("i");
    moreGlyph.dataset.lucide = "ellipsis";
    more.append(moreGlyph);

    card.append(cover, body, duration, like, more);
    return card;
  }

  function renderTrackList(container, tracks) {
    if (!container) {
      return [];
    }
    const normalized = (Array.isArray(tracks) ? tracks : [])
      .map(normalizeTrack)
      .filter((track) => track.track_id);

    const fragment = document.createDocumentFragment();
    const existing = new Set(Array.from(container.children, (row) => row.dataset.trackId));
    normalized.forEach((track, index) => {
      fragment.append(buildTrackCard(track, index, !existing.has(track.track_id)));
    });

    container.replaceChildren(fragment);
    container.setAttribute("aria-busy", "false");
    initIcons();
    markCurrentCard();
    syncLikeUI();
    syncDownloadButtonsUI();
    return normalized;
  }

  function renderTracks(tracks) {
    return renderTrackList(trackList, tracks);
  }

  function setPlayerStatus(text) {
    if (playerEyebrow) {
      playerEyebrow.textContent = text;
    }
  }

  function updateTrackUI(track) {
    if (!track) {
      return;
    }

    const artist = track.artist || "Неизвестный исполнитель";

    if (playerArtist) {
      playerArtist.textContent = artist;
    }
    if (miniArtist) {
      miniArtist.textContent = artist;
    }
    syncPlaybackLabels();

    marqueeTexts.forEach((element) => {
      element.textContent = track.title;
    });

    applyArtwork(track.thumbnail);

    document.title = `${track.title} — ${artist}`;

    if (seekBar) {
      seekBar.max = String(track.duration > 0 ? track.duration : 100);
      seekBar.value = "0";
      paintRange(seekBar);
    }
    if (currentTime) {
      currentTime.textContent = "0:00";
    }
    if (durationTime) {
      durationTime.textContent = formatTime(track.duration);
    }
    if (miniProgress) {
      miniProgress.style.width = "0%";
    }

    markCurrentCard();
    setupMarquee();
    syncFullLike(track);
    lastPositionUpdate = 0;
  }

  /* ---------- Playback ---------- */

  function buildStreamUrl(trackId, attempt = 0) {
    const base = `/api/stream?track_id=${encodeURIComponent(trackId)}`;
    return attempt > 0 ? base + "&compat=mp3" : base;
  }

  function getEffectiveDuration() {
    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      return audio.duration;
    }
    return PlayerState.queue[PlayerState.currentIndex]?.duration || 0;
  }

  function syncPlaybackLabels() {
    const { currentIndex, queue, isPlaying, isBuffering } = PlayerState;
    const track = queue[currentIndex];
    const isWave = queueSource === "wave" && Boolean(track);
    if (isWave) {
      playerDock.dataset.vibe = waveSource === "personal" ? "personal" : activeWaveVibe;
    } else {
      delete playerDock.dataset.vibe;
    }
    waveStage.classList.toggle("is-paused", isWave && !isPlaying && !isBuffering);
    if (track) {
      setPlayerStatus(isBuffering ? "Загрузка…" : isPlaying ? "Сейчас играет" : "Пауза");
    }
    const first = popularTracks[0];
    const playingFirst = isPlaying && !isWave && track && track.track_id === first?.track_id;
    const icon = playingFirst ? "pause" : "play";
    heroPlayBtn.disabled = !first;
    if (heroPlayBtn.dataset.icon !== icon) {
      heroPlayBtn.dataset.icon = icon;
      const symbol = document.createElement("i");
      symbol.dataset.lucide = icon;
      symbol.setAttribute("aria-hidden", "true");
      heroPlayBtn.firstElementChild.replaceWith(symbol);
      heroPlayBtn.querySelector("span").textContent = playingFirst ? "Пауза" : "Слушать";
      heroPlayBtn.setAttribute("aria-label", playingFirst ? "Пауза" : "Слушать популярное");
      initIcons();
    }
  }

  function renderPlayState() {
    const icon = PlayerState.isPlaying ? "pause" : "play";
    const label = PlayerState.isPlaying ? "Пауза" : "Воспроизвести";

    document.body.classList.toggle("is-playing", PlayerState.isPlaying);
    syncBrandStatus();
    syncPlaybackLabels();

    [miniPlay, playButton].forEach((button) => {
      if (!button) {
        return;
      }
      button.setAttribute("aria-label", label);
      setIcon(button, icon);
    });
  }

  function setBuffering(buffering) {
    if (PlayerState.isBuffering === buffering) {
      return;
    }
    PlayerState.isBuffering = buffering;
    markCurrentCard();
    syncPlaybackLabels();
  }

  function unlockAudioSync() {
    if (audioUnlocked && !isIOS) {
      return;
    }
    try {
      if (!audioUnlockUrl) {
        audioUnlockUrl = bgSilentWavUrl();
      }
      audio.muted = true;
      audio.src = audioUnlockUrl;
      const p = audio.play();
      if (p && typeof p.then === "function") {
        p.then(() => {
          audioUnlocked = true;
          if (!loadedTrackId) {
            try {
              audio.pause();
            } catch {
              // Ignore pause errors.
            }
          }
        }).catch(() => {});
      }
    } catch {
      // Best-effort iOS audio unlock.
    }
  }

  function handlePlaybackFailure(error, token = playToken) {
    if (token !== playToken || error?.name === "AbortError") {
      return;
    }
    if (error?.name !== "NotAllowedError") {
      handleAudioError(error);
      return;
    }
    bgStopKeepAlive();
    setBuffering(false);
    PlayerState.isPlaying = false;
    renderPlayState();
    setMediaPlaybackState("paused");
    setPlayerStatus("Нажмите «Играть»");
  }

  function playCurrentSource() {
    const token = playToken;
    audio.play()?.catch?.((error) => handlePlaybackFailure(error, token));
  }

  let activeStreamAbort = null;
  let activeStreamTrackId = "";

  async function playTrack(index, {
    resumePosition = 0, retryAttempt = 0, manual = false, fromSearch = false,
  } = {}) {
    const track = PlayerState.queue[index];
    if (!track?.track_id) {
      return;
    }

    if (
      retryAttempt === 0 &&
      activeStreamAbort &&
      activeStreamTrackId === track.track_id
    ) {
      PlayerState.currentIndex = index;
      markCurrentCard();
      savePlayerState();
      showPlayerDock();
      return;
    }

    listening?.finish(manual && loadedTrackId !== track.track_id);
    if (retryAttempt === 0) {
      selectedFromSearch = fromSearch;
      currentStreamRetries = 0;
    }

    if (activeStreamAbort) {
      activeStreamAbort.abort();
      activeStreamAbort = null;
      activeStreamTrackId = "";
    }

    const token = ++playToken;
    try {
      audio.pause();
    } catch {
      // Ignore pause errors.
    }
    audio.muted = false;
    audio.removeAttribute("src");
    audio.load();
    loadedTrackId = "";
    PlayerState.isPlaying = false;
    renderPlayState();

    PlayerState.currentIndex = index;
    pendingResume = null;
    showPlayerDock();
    updateTrackUI(track);
    setBuffering(true);

    pendingSeekSeconds =
      Number(resumePosition) > 0 ? Number(resumePosition) : 0;

    if (
      queueSource === "wave" &&
      PlayerState.queue.length < WAVE_MAX_QUEUE_TRACKS &&
      index >= PlayerState.queue.length - 2
    ) {
      void appendMoreWaveTracks();
    } else if (
      isPlayingPopularCatalog() &&
      index >= PlayerState.queue.length - 3
    ) {
      void loadMoreTrending();
    }

    savePlayerState({ force: true, position: pendingSeekSeconds });

    if (retryAttempt > 0) {
      // Повтор после ошибки: сбрасываем потенциально «битый» blob.
      if (bgPrefetch.trackId === track.track_id) {
        bgResetPrefetch();
      }
      bgReleaseCurrentBlob();
    } else {
      // Мгновенный старт из предзагруженного blob: без сети и таймеров,
      // работает на заблокированном экране.
      const blobUrl = bgTakePrefetch(track.track_id);
      if (blobUrl) {
        bgStartBlobPlayback(track, blobUrl);
        bgEnsurePrefetch();
        return;
      }
    }

    // Start the real source during a browser click. Prime only WebViews
    // where the first playback may happen after a network request.
    const needsWarmup = isIOS || Boolean(tg?.initData);
    if (needsWarmup && retryAttempt === 0) {
      unlockAudioSync();
    }

    // Этот трек уже качается предзагрузкой — дождёмся её, а не второго запроса.
    const inflight = bgInflightPrefetch(track.track_id);
    if (inflight) {
      try {
        await inflight;
      } catch {
        // Упало — пойдём обычным путём ниже.
      }
      if (token !== playToken || PlayerState.currentIndex !== index) {
        return;
      }
      const blobUrl = bgTakePrefetch(track.track_id);
      if (blobUrl) {
        bgStartBlobPlayback(track, blobUrl);
        bgEnsurePrefetch();
        return;
      }
    }

    if (bgPrefetch.trackId === track.track_id && bgPrefetch.restriction) {
      const restriction = bgPrefetch.restriction;
      bgResetPrefetch();
      handleAudioError(restriction);
      return;
    }

    const streamUrl = buildStreamUrl(track.track_id, retryAttempt);
    if (retryAttempt > 0 || needsWarmup) {
      const controller = new AbortController();
      activeStreamAbort = controller;
      activeStreamTrackId = track.track_id;
      try {
        // Fetch once, without the native media loader's range requests.
        const response = await fetch(streamUrl, {
          signal: controller.signal,
          cache: "no-store",
        });
        if (!response.ok) {
          throw await responseError(response);
        }
        const blob = await response.blob();
        if (token !== playToken || PlayerState.currentIndex !== index) {
          return;
        }
        if (!blob.size || !blob.type.startsWith("audio/")) {
          throw new Error("Empty or invalid audio response");
        }
        bgStartBlobPlayback(track, URL.createObjectURL(blob));
      } catch (error) {
        handlePlaybackFailure(error, token);
      } finally {
        if (activeStreamAbort === controller) {
          activeStreamAbort = null;
          activeStreamTrackId = "";
        }
      }
      return;
    }

    bgReleaseCurrentBlob();
    audio.muted = false;
    loadedTrackId = track.track_id;
    audio.src = streamUrl;
    audio.load();
    audio.volume = PlayerState.volume;
    updateMediaSession(track);
    updatePositionState(0, 0, true);

    playCurrentSource();
  }

  function replayCurrent() {
    if (PlayerState.currentIndex < 0) {
      return;
    }
    listening?.finish();
    selectedFromSearch = false;
    try {
      audio.currentTime = 0;
    } catch {
      // The source may not be seekable yet.
    }
    playCurrentSource();
  }

  function togglePlay() {
    if (!PlayerState.queue.length) {
      syncQueueFromCards();
    }

    if (PlayerState.currentIndex === -1) {
      if (PlayerState.queue.length) {
        playTrack(0);
      }
      return;
    }

    const currentTrack = PlayerState.queue[PlayerState.currentIndex];
    if (
      activeStreamAbort &&
      currentTrack?.track_id &&
      activeStreamTrackId === currentTrack.track_id
    ) {
      playToken += 1;
      activeStreamAbort.abort();
      activeStreamAbort = null;
      activeStreamTrackId = "";
      bgPausedByUser = true;
      bgStopKeepAlive();
      try {
        audio.pause();
      } catch {
        // Ignore pause errors.
      }
      audio.muted = false;
      audio.removeAttribute("src");
      audio.load();
      loadedTrackId = "";
      setBuffering(false);
      PlayerState.isPlaying = false;
      renderPlayState();
      setMediaPlaybackState("paused");
      setPlayerStatus("Пауза");
      return;
    }

    if (
      !audio.src || audio.error || failedPlayToken === playToken ||
      loadedTrackId !== currentTrack?.track_id
    ) {
      const resumePosition =
        pendingResume?.trackId === currentTrack?.track_id
          ? pendingResume.position
          : 0;
      pendingResume = null;
      playTrack(PlayerState.currentIndex, { resumePosition });
      return;
    }

    if (audio.paused) {
      showPlayerDock();
      playCurrentSource();
    } else {
      audio.pause();
    }
  }

  function pickRandomIndex() {
    const length = PlayerState.queue.length;
    if (length <= 1) {
      return 0;
    }

    let next = PlayerState.currentIndex;
    while (next === PlayerState.currentIndex) {
      next = Math.floor(Math.random() * length);
    }
    return next;
  }

  function stopAtQueueEnd() {
    audio.pause();
    bgStopKeepAlive();
    PlayerState.isPlaying = false;
    renderPlayState();
    setMediaPlaybackState("paused");
  }

  async function nextTrack({ fromEnded = false, fromError = false } = {}) {
    const length = PlayerState.queue.length;
    if (!length) {
      return;
    }

    if (fromEnded && PlayerState.repeatMode === "one") {
      replayCurrent();
      return;
    }

    if (PlayerState.currentIndex === -1) {
      playTrack(0);
      return;
    }

    const canExtendQueue = queueSource === "wave" || isPlayingPopularCatalog();

    if (
      fromEnded &&
      PlayerState.repeatMode === "none" &&
      !canExtendQueue &&
      (length <= 1 ||
        (!PlayerState.isShuffle && PlayerState.currentIndex >= length - 1))
    ) {
      return stopAtQueueEnd();
    }

    // Индекс, выбранный заранее: совпадает с предзагруженным треком
    // (критично для shuffle и для игры на заблокированном экране).
    let next = bgPlannedNextIndex();

    if (next < 0) {
      if (fromEnded && PlayerState.repeatMode === "none" && !canExtendQueue) {
        return stopAtQueueEnd();
      }
      next = 0;
    }

    if (next >= length) {
      if (queueSource === "wave") {
        const reqId = waveRequestId;
        await appendMoreWaveTracks();
        if (reqId !== waveRequestId || queueSource !== "wave") {
          return;
        }
        const grownLength = PlayerState.queue.length;
        // Never train the profile by looping an exhausted personal wave.
        if (grownLength <= length && waveSource === "personal" &&
            fromEnded && PlayerState.repeatMode === "none") {
          return stopAtQueueEnd();
        }
        next = grownLength > length ? Math.min(next, grownLength - 1) : 0;
      } else if (isPlayingPopularCatalog()) {
        await loadMoreTrending();
        if (queueSource !== "catalog" || queueCatalogKind !== "popular") {
          return;
        }
        const grownLength = PlayerState.queue.length;
        if (grownLength > length) {
          next = Math.min(next, grownLength - 1);
        } else if (fromEnded && PlayerState.repeatMode === "none") {
          return stopAtQueueEnd();
        } else {
          next = 0;
        }
      } else {
        if (fromEnded && PlayerState.repeatMode === "none") {
          return stopAtQueueEnd();
        }
        next = 0;
      }
    }

    if (next === PlayerState.currentIndex) {
      // Очередь из одного трека: повторяем без сетевого запроса.
      replayCurrent();
      return;
    }

    playTrack(next, { manual: !fromEnded && !fromError });
  }

  function prevTrack() {
    const length = PlayerState.queue.length;
    if (!length) {
      return;
    }

    if (PlayerState.currentIndex === -1) {
      playTrack(0);
      return;
    }

    let index = PlayerState.isShuffle
      ? pickRandomIndex()
      : PlayerState.currentIndex - 1;

    if (index < 0) {
      index =
        PlayerState.repeatMode === "all" ? length - 1 : 0;
    }

    playTrack(index, { manual: true });
  }

  function handleEnded() {
    const currentTrackId = PlayerState.queue[PlayerState.currentIndex]?.track_id;
    if (!loadedTrackId || loadedTrackId !== currentTrackId) {
      return;
    }
    if (!PlayerState.queue.length) {
      return;
    }

    listening?.finish();
    if (PlayerState.repeatMode === "one") {
      replayCurrent();
      return;
    }

    nextTrack({ fromEnded: true });
  }

  function handleAudioError(error) {
    // Both the media error event and the play() rejection can fire.
    const token = playToken;
    if (failedPlayToken === token) {
      return;
    }
    failedPlayToken = token;
    listening?.finish();
    if (!error?.trackRestricted) {
      console.error("Playback failed:", audio.error?.message || error?.message, audio.error?.code);
    }
    bgStopKeepAlive();

    const index = PlayerState.currentIndex;
    const track = PlayerState.queue[index];
    if (!error?.trackRestricted && track?.track_id && currentStreamRetries < MAX_STREAM_RETRIES) {
      currentStreamRetries += 1;
      setPlayerStatus("Загрузка…");
      window.setTimeout(() => {
        if (
          token === playToken &&
          PlayerState.currentIndex === index &&
          PlayerState.queue[index]?.track_id === track.track_id
        ) {
          playTrack(index, { retryAttempt: currentStreamRetries });
        }
      }, 650);
      return;
    }

    setBuffering(false);
    PlayerState.isPlaying = false;
    renderPlayState();
    setMediaPlaybackState("none");
    setPlayerStatus(error?.trackRestricted ? "Трек недоступен" : "Ошибка загрузки трека");
    if (error?.trackRestricted) showTrackRestriction(track, error);

    consecutiveTrackErrors += 1;
    if (
      PlayerState.queue.length > 1 &&
      consecutiveTrackErrors < Math.min(3, PlayerState.queue.length)
    ) {
      window.setTimeout(() => {
        if (
          token === playToken &&
          !PlayerState.isPlaying &&
          PlayerState.currentIndex === index &&
          PlayerState.queue[index]?.track_id === track?.track_id
        ) {
          void nextTrack({ fromError: true });
        }
      }, 1200);
    }
  }

  function selectCard(card) {
    const trackId = card.dataset.trackId;
    if (!trackId) {
      return;
    }

    const container = card.closest(".track-list");
    const nextSource = card.closest("#wave-list") ? "wave" : "catalog";
    const previousSource = queueSource;
    const previousCurrentId =
      PlayerState.queue[PlayerState.currentIndex]?.track_id || "";

    if (
      previousCurrentId &&
      previousCurrentId === trackId &&
      previousSource === nextSource
    ) {
      haptic();
      markUserPlaybackAction();
      consecutiveTrackErrors = 0;
      togglePlay();
      return;
    }

    queueSource = nextSource;
    queueCatalogKind =
      nextSource === "catalog" &&
      card.closest("#track-list") &&
      !lastOnlineSearchQuery
        ? "popular"
        : "";
    if (nextSource !== "wave" && waveAppendAbort) {
      waveAppendAbort.abort();
      waveAppendAbort = null;
    }

    const tracks = container
      ? [...container.querySelectorAll(".track-card")]
          .map(getTrackFromCard)
          .filter((track) => track.track_id)
      : [];

    let index = -1;
    if (tracks.length) {
      PlayerState.queue = tracks;
      index = tracks.findIndex((track) => track.track_id === trackId);
    } else {
      syncQueueFromCards();
      index = PlayerState.queue.findIndex(
        (track) => track.track_id === trackId
      );
    }

    if (index === -1) {
      return;
    }

    haptic();
    markUserPlaybackAction();
    consecutiveTrackErrors = 0;
    playTrack(index, {
      manual: true,
      fromSearch: container === trackList && Boolean(lastOnlineSearchQuery),
    });
  }

  /* ---------- Background playback: предзагрузка следующего трека ---------- */

  /*
   * Пока текущий трек играет, процесс Telegram жив, и мы заранее скачиваем
   * следующий трек в Blob. На "ended" источник переключается синхронно,
   * без сети и таймеров — заморозка WebView на локскрине не успевает помешать.
   */

  const BG_PREFETCH_MAX_BYTES = 64 * 1024 * 1024;
  const BG_PREFETCH_RETRY_MS = 5000;
  const BG_PREFETCH_TIMEOUT_MS = 90000;
  // Если на HyperOS playback всё равно обрывается — поставь true:
  // тихой петлёй не даём системе заморозить процесс во время смены трека.
  const BG_SILENT_KEEPALIVE = true;

  const bgPrefetch = {
    trackId: "",
    index: -1,
    fromIndex: -1,
    fromId: "",
    shuffle: false,
    repeat: "none",
    blobUrl: null,
    promise: null,
    abort: null,
    failedAt: 0,
    restriction: null,
  };

  let bgCurrentBlobUrl = null;
  let bgPausedByUser = false;
  let bgPlayingWhenHidden = false;
  let bgKeepAliveAudio = null;

  function bgResetPrefetch() {
    if (bgPrefetch.abort) {
      try { bgPrefetch.abort.abort(); } catch { /* ignore */ }
    }
    if (bgPrefetch.blobUrl) {
      try { URL.revokeObjectURL(bgPrefetch.blobUrl); } catch { /* ignore */ }
    }
    bgPrefetch.trackId = "";
    bgPrefetch.index = -1;
    bgPrefetch.fromIndex = -1;
    bgPrefetch.fromId = "";
    bgPrefetch.shuffle = false;
    bgPrefetch.repeat = "none";
    bgPrefetch.blobUrl = null;
    bgPrefetch.promise = null;
    bgPrefetch.abort = null;
    bgPrefetch.failedAt = 0;
    bgPrefetch.restriction = null;
  }

  function bgPrefetchValid() {
    if (!bgPrefetch.trackId) {
      return false;
    }
    const current = PlayerState.queue[PlayerState.currentIndex];
    return (
      bgPrefetch.fromIndex === PlayerState.currentIndex &&
      bgPrefetch.fromId === (current?.track_id || "") &&
      bgPrefetch.shuffle === PlayerState.isShuffle &&
      bgPrefetch.repeat === PlayerState.repeatMode &&
      PlayerState.queue[bgPrefetch.index]?.track_id === bgPrefetch.trackId
    );
  }

  function bgPlanNextIndex() {
    const length = PlayerState.queue.length;
    if (!length) {
      return -1;
    }
    if (PlayerState.currentIndex === -1) {
      return 0;
    }
    if (PlayerState.isShuffle) {
      if (length <= 1 && PlayerState.repeatMode === "none" && queueSource !== "wave") {
        return -1;
      }
      return pickRandomIndex();
    }
    const next = PlayerState.currentIndex + 1;
    if (next < length) {
      return next;
    }
    if (queueSource === "wave" || isPlayingPopularCatalog()) {
      return length;
    }
    if (PlayerState.repeatMode === "none") {
      return -1;
    }
    return 0;
  }

  // Для nextTrack(): заранее выбранный индекс совпадает с предзагруженным треком.
  function bgPlannedNextIndex() {
    if (bgPrefetchValid()) {
      return bgPrefetch.index;
    }
    return bgPlanNextIndex();
  }

  function bgStartPrefetch(index) {
    const track = PlayerState.queue[index];
    const current = PlayerState.queue[PlayerState.currentIndex];
    if (!track?.track_id || !current?.track_id) {
      return;
    }
    if (bgPrefetch.trackId) {
      bgResetPrefetch();
    }

    const controller = new AbortController();
    bgPrefetch.trackId = track.track_id;
    bgPrefetch.index = index;
    bgPrefetch.fromIndex = PlayerState.currentIndex;
    bgPrefetch.fromId = current.track_id;
    bgPrefetch.shuffle = PlayerState.isShuffle;
    bgPrefetch.repeat = PlayerState.repeatMode;
    bgPrefetch.abort = controller;
    bgPrefetch.failedAt = 0;
    bgPrefetch.blobUrl = null;

    const promise = (async () => {
      const response = await fetch(buildStreamUrl(track.track_id), {
        signal: controller.signal,
        headers: { Accept: "*/*" },
      });
      if (!response.ok) {
        throw await responseError(response);
      }
      let blob = await response.blob();
      if (controller.signal.aborted || bgPrefetch.abort !== controller) {
        return;
      }
      if (!blob.size || blob.size > BG_PREFETCH_MAX_BYTES) {
        throw new Error("Prefetch: недопустимый размер файла");
      }
      if (!blob.type || !blob.type.startsWith("audio/")) {
        blob = new Blob([blob], { type: "audio/mp4" });
      }
      bgPrefetch.blobUrl = URL.createObjectURL(blob);
    })();

    bgPrefetch.promise = promise;
    const timeoutId = window.setTimeout(() => {
      if (bgPrefetch.abort === controller && !bgPrefetch.blobUrl) {
        try { controller.abort(); } catch { /* ignore */ }
      }
    }, BG_PREFETCH_TIMEOUT_MS);

    promise.then(
      () => {
        window.clearTimeout(timeoutId);
        if (bgPrefetch.abort === controller) {
          bgPrefetch.promise = null;
        }
      },
      (error) => {
        window.clearTimeout(timeoutId);
        if (bgPrefetch.abort !== controller) {
          return;
        }
        bgPrefetch.promise = null;
        bgPrefetch.failedAt = Date.now();
        if (error?.trackRestricted) {
          bgPrefetch.restriction = error;
        } else if (error?.name !== "AbortError") {
          console.warn("Next-track prefetch failed:", error);
        }
      }
    );
  }

  function bgEnsurePrefetch() {
    const current = PlayerState.queue[PlayerState.currentIndex];
    if (!current?.track_id) {
      if (bgPrefetch.trackId) {
        bgResetPrefetch();
      }
      return;
    }
    if (bgPrefetch.trackId && !bgPrefetchValid()) {
      bgResetPrefetch();
    }
    if (PlayerState.repeatMode === "one") {
      return;
    }
    if (bgPrefetch.trackId) {
      if (bgPrefetch.blobUrl || bgPrefetch.promise) {
        return;
      }
      if (bgPrefetch.restriction || Date.now() - bgPrefetch.failedAt < BG_PREFETCH_RETRY_MS) {
        return;
      }
      bgResetPrefetch();
    }

    const index = bgPlanNextIndex();
    if (index < 0 || index >= PlayerState.queue.length) {
      // «Волна»: очередь дорастит playTrack сам — перепроверим на следующем timeupdate.
      return;
    }
    if (index === PlayerState.currentIndex) {
      return;
    }
    bgStartPrefetch(index);
  }

  function bgTakePrefetch(trackId) {
    if (bgPrefetch.trackId !== trackId || !bgPrefetch.blobUrl) {
      return null;
    }
    const url = bgPrefetch.blobUrl;
    bgPrefetch.blobUrl = null;
    bgResetPrefetch();
    return url;
  }

  function bgInflightPrefetch(trackId) {
    return bgPrefetch.trackId === trackId && bgPrefetch.promise
      ? bgPrefetch.promise
      : null;
  }

  function bgReleaseCurrentBlob() {
    if (!bgCurrentBlobUrl) {
      return;
    }
    try { URL.revokeObjectURL(bgCurrentBlobUrl); } catch { /* ignore */ }
    bgCurrentBlobUrl = null;
  }

  function bgStartBlobPlayback(track, blobUrl) {
    const previous = bgCurrentBlobUrl;
    bgCurrentBlobUrl = blobUrl;
    audio.muted = false;
    loadedTrackId = track.track_id;
    audio.src = blobUrl;
    audio.load();
    audio.volume = PlayerState.volume;
    updateMediaSession(track);
    updatePositionState(0, 0, true);
    if (previous && previous !== blobUrl) {
      try { URL.revokeObjectURL(previous); } catch { /* ignore */ }
    }
    playCurrentSource();
  }

  /* --- опциональный тихий keep-alive (BG_SILENT_KEEPALIVE) --- */

  function bgSilentWavUrl() {
    const sampleRate = 8000;
    const samples = sampleRate; // 1 секунда тишины
    const buffer = new ArrayBuffer(44 + samples * 2);
    const view = new DataView(buffer);
    const write = (offset, text) => {
      for (let i = 0; i < text.length; i += 1) {
        view.setUint8(offset + i, text.charCodeAt(i));
      }
    };
    write(0, "RIFF");
    view.setUint32(4, 36 + samples * 2, true);
    write(8, "WAVE");
    write(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    write(36, "data");
    view.setUint32(40, samples * 2, true);
    return URL.createObjectURL(new Blob([buffer], { type: "audio/wav" }));
  }

  function bgStartKeepAlive() {
    if (!BG_SILENT_KEEPALIVE || isIOS) {
      return;
    }
    try {
      if (!bgKeepAliveAudio) {
        bgKeepAliveAudio = new Audio(bgSilentWavUrl());
        bgKeepAliveAudio.loop = true;
        bgKeepAliveAudio.volume = 0.001;
        bgKeepAliveAudio.preload = "auto";
      }
      if (bgKeepAliveAudio.paused) {
        bgKeepAliveAudio.play()?.catch?.(() => {});
      }
    } catch { /* keep-alive — best-effort */ }
  }

  function bgStopKeepAlive() {
    try { bgKeepAliveAudio?.pause(); } catch { /* ignore */ }
  }

  /* --- учёт «пользователь сам поставил паузу» (кнопки + шторка/гарнитура) --- */

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) {
      return;
    }
    if (target.closest(".track-card__more, .track-card__like")) {
      return;
    }
    if (target.closest("#mini-play, #play-btn")) {
      bgPausedByUser = !audio.paused;
      return;
    }
    const card = target.closest(".track-card");
    if (card) {
      const currentId =
        PlayerState.queue[PlayerState.currentIndex]?.track_id;
      const nextSource = card.closest("#wave-list") ? "wave" : "catalog";
      bgPausedByUser =
        card.dataset.trackId === currentId && nextSource === queueSource
          ? !audio.paused
          : false;
      return;
    }
    if (
      target.closest("#mini-next, #next-btn, #prev-btn, #playlist-play, .wave-start")
    ) {
      bgPausedByUser = false;
    }
  }, true);

  /* ---------- Timeline & volume ---------- */

  function updateTimeline() {
    const duration = getEffectiveDuration();
    const pending = pendingResume && !audio.src &&
      pendingResume.trackId === PlayerState.queue[PlayerState.currentIndex]?.track_id;
    const current = pending ? pendingResume.position : audio.currentTime || 0;
    const displayedTime = isSeeking ? Number(seekBar.value) : current;

    if (seekBar) {
      if (duration > 0) {
        seekBar.max = String(duration);
      }
      if (!isSeeking) {
        seekBar.value = String(
          Math.min(current, Number(seekBar.max) || current)
        );
      }
      seekBar.setAttribute("aria-valuetext", formatTime(Number(seekBar.value)));
      paintRange(seekBar);
    }

    if (currentTime) {
      currentTime.textContent = formatTime(displayedTime);
    }
    if (durationTime) {
      durationTime.textContent = formatTime(duration);
    }
    if (miniProgress) {
      const percent = duration > 0 ? Math.min(100, (displayedTime / duration) * 100) : 0;
      miniProgress.style.width = percent + "%";
    }

    updatePositionState(duration, current);
  }

  function handleMetadata() {
    if (!loadedTrackId) {
      return;
    }
    updateTimeline();
    updatePositionState(undefined, audio.currentTime, true);

    if (pendingSeekSeconds > 0) {
      let target = pendingSeekSeconds;
      pendingSeekSeconds = 0;
      if (Number.isFinite(audio.duration) && audio.duration > 0) {
        target = Math.min(target, Math.max(0, audio.duration - 0.5));
      }
      try {
        audio.currentTime = target;
      } catch {
        // The source may not be seekable yet; playback stays at 0.
      }
    }
  }

  function syncVolumeUI() {
    const percent = Math.round(PlayerState.volume * 100);

    if (volumeBar) {
      volumeBar.value = String(percent);
      paintRange(volumeBar);
    }
    if (volumeValue) {
      volumeValue.textContent = `${percent}%`;
    }
    if (muteButton) {
      const muted = PlayerState.volume === 0;
      muteButton.setAttribute("aria-pressed", String(muted));
      muteButton.setAttribute(
        "aria-label",
        muted ? "Включить звук" : "Выключить звук"
      );
      setIcon(muteButton, muted ? "volume-x" : "volume-2");
    }
  }

  function setVolume(value, { persist = true, source = "user" } = {}) {
    const next = clamp(Number(value) || 0, 0, 1);
    if (source === "user") {
      lastUserVolumeChange = Date.now();
    }
    PlayerState.volume = next;
    audio.volume = next;

    if (next > 0) {
      lastAudibleVolume = next;
    }
    syncVolumeUI();

    if (persist) {
      saveVolume(next);
    }
  }

  /* ---------- Media Session API ---------- */

  function setMediaPlaybackState(state) {
    try {
      if ("mediaSession" in navigator) {
        navigator.mediaSession.playbackState = state;
      }
    } catch {
      // The Media Session API is best-effort.
    }
  }

  function updateMediaSession(track) {
    if (
      !("mediaSession" in navigator) ||
      typeof MediaMetadata === "undefined"
    ) {
      return;
    }

    const artwork = [];
    if (track.thumbnail) {
      let src = thumbUrl(track.thumbnail);
      try {
        src = new URL(src, window.location.href).href;
      } catch {
        // Keep the original value if URL construction fails.
      }
      artwork.push({ src });
    }

    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: track.title,
        artist: track.artist || "Неизвестный исполнитель",
        album: track.artist || "Музыка",
        artwork,
      });
    } catch (error) {
      console.warn("Media Session metadata is unavailable:", error);
    }
  }

  function updatePositionState(duration, position, force = false) {
    if (
      !("mediaSession" in navigator) ||
      typeof navigator.mediaSession.setPositionState !== "function"
    ) {
      return;
    }

    const total =
      Number.isFinite(duration) && duration > 0
        ? duration
        : getEffectiveDuration();
    if (!Number.isFinite(total) || total <= 0) {
      return;
    }

    const now = Date.now();
    if (!force && now - lastPositionUpdate < 900) {
      return;
    }
    lastPositionUpdate = now;

    const current = Number.isFinite(position)
      ? position
      : audio.currentTime;

    try {
      navigator.mediaSession.setPositionState({
        duration: total,
        playbackRate: audio.playbackRate || 1,
        position: clamp(Number(current) || 0, 0, total),
      });
    } catch {
      // Browsers can reject position updates while the state changes.
    }
  }

  function seekBy(delta) {
    if (!Number.isFinite(audio.duration) || audio.duration <= 0) {
      return;
    }
    audio.currentTime = clamp(
      audio.currentTime + delta,
      0,
      audio.duration
    );
    updateTimeline();
  }

  function setupMediaSession() {
    if (!("mediaSession" in navigator)) {
      return;
    }

    const handlers = {
      play: () => {
        bgPausedByUser = false;
        markUserPlaybackAction();
        const currentTrack = PlayerState.queue[PlayerState.currentIndex];
        if (
          PlayerState.currentIndex === -1 ||
          !audio.src ||
          loadedTrackId !== currentTrack?.track_id
        ) {
          togglePlay();
        } else {
          playCurrentSource();
        }
      },
      pause: () => {
        bgPausedByUser = true;
        markUserPlaybackAction();
        audio.pause();
      },
      stop: () => {
        bgPausedByUser = true;
        markUserPlaybackAction();
        audio.pause();
        try {
          audio.currentTime = 0;
        } catch {
          // Ignore seek errors.
        }
        PlayerState.isPlaying = false;
        renderPlayState();
        updateTimeline();
        setMediaPlaybackState("none");
      },
      previoustrack: () => prevTrack(),
      nexttrack: () => nextTrack(),
      seekbackward: (details) =>
        seekBy(-(Number(details.seekOffset) || 10)),
      seekforward: (details) =>
        seekBy(Number(details.seekOffset) || 10),
      seekto: (details) => {
        const time = Number(details.seekTime);
        if (!Number.isFinite(time)) {
          return;
        }
        if (details.fastSeek && typeof audio.fastSeek === "function") {
          audio.fastSeek(time);
        } else {
          audio.currentTime = time;
        }
        updateTimeline();
      },
    };

    Object.entries(handlers).forEach(([action, handler]) => {
      try {
        navigator.mediaSession.setActionHandler(action, handler);
      } catch {
        // Some actions are not supported by every browser/client.
      }
    });
  }

  /* ---------- Audio element events ---------- */

  audio.addEventListener("loadstart", () => {
    if (!loadedTrackId) {
      return;
    }
    setBuffering(true);
  });

  audio.addEventListener("waiting", () => {
    if (!loadedTrackId) {
      return;
    }
    setBuffering(true);
  });

  audio.addEventListener("canplay", () => {
    if (!loadedTrackId) {
      return;
    }
    setBuffering(false);
    consecutiveTrackErrors = 0;
  });

  audio.addEventListener("playing", () => {
    if (!loadedTrackId) {
      return;
    }
    const track = PlayerState.queue[PlayerState.currentIndex];
    if (track?.track_id === loadedTrackId) {
      listening?.playing(track, selectedFromSearch);
    }
    setBuffering(false);
    consecutiveTrackErrors = 0;
    PlayerState.isPlaying = true;
    renderPlayState();
    setMediaPlaybackState("playing");
    setPlayerStatus("Сейчас играет");
    bgEnsurePrefetch();
  });

  audio.addEventListener("play", () => {
    if (!loadedTrackId) {
      return;
    }
    bgPausedByUser = false;
    bgStartKeepAlive();
    if (Math.abs(audio.volume - PlayerState.volume) > 0.001) {
      audio.volume = PlayerState.volume;
    }
    PlayerState.isPlaying = true;
    renderPlayState();
    setMediaPlaybackState("playing");
    updatePositionState(undefined, audio.currentTime, true);
  });

  audio.addEventListener("pause", () => {
    if (!loadedTrackId) {
      return;
    }
    setBuffering(false);
    PlayerState.isPlaying = false;
    renderPlayState();
    if (!audio.ended) {
      setMediaPlaybackState("paused");
    }
    if (bgPausedByUser) {
      bgStopKeepAlive();
    }
    savePlayerState({ force: true });
  });

  audio.addEventListener("timeupdate", () => {
    const currentTrackId = PlayerState.queue[PlayerState.currentIndex]?.track_id;
    if (!loadedTrackId || loadedTrackId !== currentTrackId) {
      return;
    }
    if (!isSeeking) {
      updateTimeline();
    }
    savePlayerState();
    bgEnsurePrefetch();
  });

  audio.addEventListener("loadedmetadata", handleMetadata);
  audio.addEventListener("durationchange", handleMetadata);
  audio.addEventListener("ended", handleEnded);
  audio.addEventListener("error", () => {
    const currentTrackId = PlayerState.queue[PlayerState.currentIndex]?.track_id;
    if (!loadedTrackId || loadedTrackId !== currentTrackId) {
      return;
    }
    handleAudioError();
  });

  audio.addEventListener("volumechange", () => {
    const value = clamp(PlayerState.volume, 0, 1);
    if (Math.abs(audio.volume - value) > 0.001) {
      audio.volume = value;
      syncVolumeUI();
    }
  });

  /* ---------- Player open / close & swipe gesture ---------- */

  let coverFlight = null;

  function movePlayerCover(opening) {
    coverFlight?.cancel();
    if (reducedMotion.matches || !playerCover.animate) return;
    const mini = miniCover.getBoundingClientRect();
    const full = playerCover.getBoundingClientRect();
    if (!mini.width || !full.width || !full.height) return;

    const shared = document.createElement("div");
    shared.className = "cover-flight";
    shared.setAttribute("aria-hidden", "true");
    shared.style.backgroundImage = getComputedStyle(playerCover).backgroundImage;
    shared.style.width = full.width + "px";
    shared.style.height = full.height + "px";
    document.body.append(shared);
    document.body.classList.add("moving-cover");
    const frame = (rect, radius) => ({
      transform: `translate(${rect.left}px, ${rect.top}px) scale(${rect.width / full.width}, ${rect.height / full.height})`,
      borderRadius: radius + "px",
    });
    const frames = [frame(mini, full.width * 0.21), frame(full, 24)];
    const flight = shared.animate(opening ? frames : frames.reverse(), {
      duration: 285, easing: "cubic-bezier(.22,.82,.22,1)",
    });
    coverFlight = flight;
    flight.onfinish = flight.oncancel = () => {
      shared.remove();
      if (coverFlight === flight) {
        coverFlight = null;
        document.body.classList.remove("moving-cover");
      }
    };
  }

  function openPlayer() {
    if (fullPlayer.classList.contains("is-open")) return;
    fullPlayer.style.removeProperty("--drag-y");
    fullPlayer.classList.remove("is-dragging");
    fullPlayer.classList.add("is-open");
    fullPlayer.setAttribute("aria-hidden", "false");
    showLayer(fullPlayer, collapsePlayer);
    setupMarquee();
    movePlayerCover(true);
    haptic();
  }

  function closePlayer() {
    if (!fullPlayer.classList.contains("is-open")) return;
    movePlayerCover(false);
    fullPlayer.classList.remove("is-dragging", "is-open");
    dismissLayer(fullPlayer);
    fullPlayer.setAttribute("aria-hidden", "true");
  }

  (function setupPlayerSwipeDown() {
    if (!fullPlayer) {
      return;
    }
    let startY = 0;
    let deltaY = 0;
    let startAt = 0;
    let dragging = false;

    fullPlayer.addEventListener("pointerdown", (event) => {
      if (!fullPlayer.classList.contains("is-open")) {
        return;
      }
      if (
        event.target instanceof Element &&
        event.target.closest("button, input, .range, .volume, .transport")
      ) {
        return;
      }
      startY = event.clientY;
      deltaY = 0;
      startAt = Date.now();
      dragging = true;
    });

    fullPlayer.addEventListener("pointermove", (event) => {
      if (!dragging) {
        return;
      }
      const nextDelta = Math.max(0, event.clientY - startY);
      deltaY = nextDelta;
      if (nextDelta > 6) {
        fullPlayer.classList.add("is-dragging");
        fullPlayer.style.setProperty("--drag-y", `${nextDelta}px`);
      }
    });

    function finishDrag(event) {
      if (!dragging) {
        return;
      }
      dragging = false;
      fullPlayer.classList.remove("is-dragging");
      if (event?.type === "pointercancel") {
        fullPlayer.style.removeProperty("--drag-y");
        deltaY = 0;
        return;
      }
      const elapsed = Math.max(1, Date.now() - startAt);
      const velocity = deltaY / elapsed;
      if (deltaY > 96 || (deltaY > 36 && velocity > 0.45)) {
        closePlayer();
      } else {
        fullPlayer.style.removeProperty("--drag-y");
      }
      deltaY = 0;
    }

    fullPlayer.addEventListener("pointerup", finishDrag);
    fullPlayer.addEventListener("pointercancel", finishDrag);
  })();

  let suppressMiniClick = false;

  async function addCurrentTrackToCollection() {
    const track = PlayerState.queue[PlayerState.currentIndex];
    if (!track?.track_id) {
      return;
    }
    if (isFavorite(track.track_id)) {
      showMiniToast("Уже в коллекции", "heart");
      haptic("light");
      return;
    }
    const saved = await toggleFavorite(track);
    if (saved) {
      showMiniToast("Добавлено в коллекцию", "heart");
      hapticNotification("success");
    } else {
      showMiniToast("Не удалось добавить", "alert-circle");
      hapticNotification("error");
    }
  }

  (function setupMiniPlayerGestures() {
    if (!miniPlayer) {
      return;
    }

    const gestureHint = document.getElementById("gesture-hint");
    const SWIPE_THRESHOLD_X = 64;
    const SWIPE_THRESHOLD_DOWN = 52;
    const SWIPE_THRESHOLD_UP = 56;
    const FAST_VELOCITY = 0.45;

    let tracking = false;
    let pointerId = null;
    let startX = 0;
    let startY = 0;
    let dx = 0;
    let dy = 0;
    let startAt = 0;
    let axis = "";
    let wasArmed = false;

    function clearGestureVisuals() {
      miniPlayer.classList.remove("is-swiping");
      miniPlayer.style.removeProperty("--swipe-x");
      miniPlayer.style.removeProperty("--swipe-y");
      miniPlayer.style.removeProperty("opacity");
      if (miniPlayerStage) {
        delete miniPlayerStage.dataset.swipeDir;
        miniPlayerStage.classList.remove("is-armed");
      }
    }

    miniPlayer.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 && event.pointerType === "mouse") {
        return;
      }
      if (
        event.target instanceof Element &&
        event.target.closest(".mini-player__controls")
      ) {
        return;
      }
      tracking = true;
      pointerId = event.pointerId;
      startX = event.clientX;
      startY = event.clientY;
      dx = 0;
      dy = 0;
      startAt = Date.now();
      axis = "";
      wasArmed = false;
    });

    miniPlayer.addEventListener("pointermove", (event) => {
      if (!tracking || event.pointerId !== pointerId) {
        return;
      }
      dx = event.clientX - startX;
      dy = event.clientY - startY;

      if (!axis) {
        if (Math.hypot(dx, dy) < 8) {
          return;
        }
        axis = Math.abs(dx) >= Math.abs(dy) ? "x" : "y";
        suppressMiniClick = true;
        miniPlayer.classList.add("is-swiping");
        try {
          miniPlayer.setPointerCapture?.(pointerId);
        } catch {
          // Ignore pointer capture errors.
        }
      }

      gestureHint.textContent = axis === "x"
        ? (dx > 0 ? "В избранное" : "Следующий трек")
        : (dy > 0 ? "Закрыть плеер" : "Развернуть");
      if (axis === "x") {
        const sign = dx < 0 ? -1 : 1;
        const absX = Math.abs(dx);
        const damped =
          absX <= 105 ? absX : 105 + (absX - 105) * 0.35;
        miniPlayer.style.setProperty("--swipe-x", `${sign * damped}px`);
        miniPlayer.style.removeProperty("--swipe-y");
        miniPlayer.style.removeProperty("opacity");

        const dir = dx > 0 ? "right" : "left";
        const armed = absX >= SWIPE_THRESHOLD_X;
        if (miniPlayerStage) {
          miniPlayerStage.dataset.swipeDir = dir;
          miniPlayerStage.classList.toggle("is-armed", armed);
        }
        if (armed && !wasArmed) {
          wasArmed = true;
          hapticSelection();
        } else if (!armed) {
          wasArmed = false;
        }
      } else if (axis === "y") {
        miniPlayer.style.removeProperty("--swipe-x");
        if (dy > 0) {
          const dampedY = dy <= 90 ? dy : 90 + (dy - 90) * 0.4;
          miniPlayer.style.setProperty("--swipe-y", `${dampedY}px`);
          miniPlayer.style.opacity = String(
            Math.max(0.32, 1 - dampedY / 145)
          );
          const armed = dy >= SWIPE_THRESHOLD_DOWN;
          if (miniPlayerStage) {
            miniPlayerStage.dataset.swipeDir = "down";
            miniPlayerStage.classList.toggle("is-armed", armed);
          }
          if (armed && !wasArmed) {
            wasArmed = true;
            hapticSelection();
          } else if (!armed) {
            wasArmed = false;
          }
        } else {
          const dampedUp = Math.max(-36, dy * 0.4);
          miniPlayer.style.setProperty("--swipe-y", `${dampedUp}px`);
          miniPlayer.style.removeProperty("opacity");
          if (miniPlayerStage) {
            delete miniPlayerStage.dataset.swipeDir;
            miniPlayerStage.classList.remove("is-armed");
          }
        }
      }
    });

    function finishMiniSwipe(event) {
      if (!tracking || (event.pointerId !== undefined && event.pointerId !== pointerId)) {
        return;
      }
      tracking = false;
      const hadAxis = axis;
      const finalDx = dx;
      const finalDy = dy;
      const elapsed = Math.max(1, Date.now() - startAt);

      if (pointerId !== null) {
        try {
          if (miniPlayer.hasPointerCapture?.(pointerId)) {
            miniPlayer.releasePointerCapture(pointerId);
          }
        } catch {
          // Ignore release errors.
        }
      }
      pointerId = null;
      axis = "";

      if (hadAxis) {
        window.setTimeout(() => {
          suppressMiniClick = false;
        }, 80);
      } else {
        suppressMiniClick = false;
      }

      if (event.type === "pointercancel" || !hadAxis) {
        clearGestureVisuals();
        return;
      }

      if (hadAxis === "x") {
        const vx = Math.abs(finalDx) / elapsed;
        const triggeredRight =
          finalDx >= SWIPE_THRESHOLD_X ||
          (finalDx >= 30 && vx >= FAST_VELOCITY);
        const triggeredLeft =
          finalDx <= -SWIPE_THRESHOLD_X ||
          (finalDx <= -30 && vx >= FAST_VELOCITY);

        if (triggeredRight) {
          clearGestureVisuals();
          addCurrentTrackToCollection();
          return;
        }

        if (triggeredLeft) {
          miniPlayer.classList.remove("is-swiping");
          miniPlayer.style.removeProperty("--swipe-x");
          miniPlayer.classList.add("is-skip-out");
          if (miniPlayerStage) {
            delete miniPlayerStage.dataset.swipeDir;
            miniPlayerStage.classList.remove("is-armed");
          }
          haptic("medium");
          markUserPlaybackAction();
          bgPausedByUser = false;
          consecutiveTrackErrors = 0;
          window.setTimeout(() => {
            miniPlayer.classList.remove("is-skip-out");
            void nextTrack();
          }, 150);
          return;
        }
      } else if (hadAxis === "y") {
        const vy = Math.abs(finalDy) / elapsed;
        if (
          finalDy >= SWIPE_THRESHOLD_DOWN ||
          (finalDy >= 26 && vy >= FAST_VELOCITY)
        ) {
          clearGestureVisuals();
          haptic("light");
          hidePlayerDock();
          return;
        }
        if (
          finalDy <= -SWIPE_THRESHOLD_UP ||
          (finalDy <= -28 && vy >= FAST_VELOCITY)
        ) {
          clearGestureVisuals();
          openPlayer();
          return;
        }
      }

      clearGestureVisuals();
    }

    miniPlayer.addEventListener("pointerup", finishMiniSwipe);
    miniPlayer.addEventListener("pointercancel", finishMiniSwipe);
  })();

  expandPlayer?.addEventListener("click", (event) => {
    if (suppressMiniClick) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    openPlayer();
  });
  collapsePlayer?.addEventListener("click", closePlayer);

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || importDialog.open) {
      return;
    }
    if (!actionMenu.hidden) {
      closeActions();
      return;
    }
    if (playlistCreateModal && !playlistCreateModal.hidden) {
      closePlaylistCreateModal("");
      return;
    }
    if (playlistMenu && !playlistMenu.hidden) {
      closePlaylistMenu();
      return;
    }
    if (searchHistoryShown) {
      hideSearchHistory();
      return;
    }
    closePlayer();
  });

  function flushPlayerState() {
    savePlayerState({ force: true });
  }
  window.addEventListener("pagehide", () => {
    flushPlayerState();
    bgStopKeepAlive();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      bgPlayingWhenHidden = PlayerState.isPlaying && !audio.paused;
      flushPlayerState();
      return;
    }
    ensureExpandedAndSync();
    bgEnsurePrefetch();
    if (bgPausedByUser || PlayerState.currentIndex < 0) {
      return;
    }
    if (audio.ended && PlayerState.queue.length) {
      void nextTrack({ fromEnded: true });
      return;
    }
    if (
      bgPlayingWhenHidden &&
      audio.paused &&
      audio.src &&
      loadedTrackId === PlayerState.queue[PlayerState.currentIndex]?.track_id &&
      !audio.error
    ) {
      audio.play()?.catch?.(() => {});
    }
  });

  /* ---------- Buttons & interactions ---------- */

  miniPlay?.addEventListener("click", () => {
    haptic();
    markUserPlaybackAction();
    togglePlay();
  });

  playButton?.addEventListener("click", () => {
    haptic();
    markUserPlaybackAction();
    togglePlay();
  });

  miniNext?.addEventListener("click", () => {
    haptic();
    markUserPlaybackAction();
    consecutiveTrackErrors = 0;
    nextTrack();
  });

  nextButton?.addEventListener("click", () => {
    haptic();
    markUserPlaybackAction();
    consecutiveTrackErrors = 0;
    nextTrack();
  });

  prevButton?.addEventListener("click", () => {
    haptic();
    markUserPlaybackAction();
    consecutiveTrackErrors = 0;
    prevTrack();
  });

  shuffleButton?.addEventListener("click", () => {
    PlayerState.isShuffle = !PlayerState.isShuffle;
    shuffleButton.setAttribute(
      "aria-pressed",
      String(PlayerState.isShuffle)
    );
    markUserPlaybackAction();
    savePlayerState({ force: true });
    haptic();
  });

  repeatButton?.addEventListener("click", () => {
    const position = repeatStates.indexOf(PlayerState.repeatMode);
    PlayerState.repeatMode =
      repeatStates[(position + 1) % repeatStates.length];
    repeatButton.dataset.state = PlayerState.repeatMode;
    repeatButton.setAttribute(
      "aria-pressed",
      String(PlayerState.repeatMode !== "none")
    );
    repeatButton.setAttribute(
      "aria-label",
      repeatLabels[PlayerState.repeatMode]
    );
    markUserPlaybackAction();
    savePlayerState({ force: true });
    haptic();
  });

  /* ---------- Seek ---------- */

  const seekPreview = document.getElementById("seek-preview");

  function beginSeek() {
    isSeeking = true;
    seekPreview.hidden = false;
    previewSeek();
  }

  function previewSeek() {
    if (!seekBar) {
      return;
    }
    const value = Number(seekBar.value);
    if (!Number.isFinite(value)) {
      return;
    }

    if (currentTime) {
      currentTime.textContent = formatTime(value);
    }
    if (miniProgress) {
      const duration = getEffectiveDuration();
      miniProgress.style.width = `${
        duration > 0 ? Math.min(100, (value / duration) * 100) : 0
      }%`;
    }
    paintRange(seekBar);
    seekBar.setAttribute("aria-valuetext", formatTime(value));
    if (isSeeking) {
      seekPreview.textContent = formatTime(value);
      seekPreview.style.left = `clamp(28px, ${100 * value / (Number(seekBar.max) || 1)}%, 100% - 28px)`;
    }
  }

  function applySeek() {
    if (!seekBar) {
      return;
    }
    const value = Number(seekBar.value);
    if (!Number.isFinite(value)) {
      return;
    }

    if (Number.isFinite(audio.duration) && audio.duration > 0) {
      audio.currentTime = clamp(value, 0, audio.duration);
    } else if (pendingResume && !audio.src) {
      pendingResume.position = value;
      savePlayerState({ force: true, position: value });
    }

    previewSeek();
    updatePositionState(undefined, value, true);
  }

  function endSeek({ restore = false } = {}) {
    if (!isSeeking) {
      return;
    }
    isSeeking = false;
    seekPreview.hidden = true;
    if (restore) {
      updateTimeline();
    }
  }

  seekBar?.addEventListener("pointerdown", beginSeek);
  seekBar?.addEventListener("input", () => {
    beginSeek();
  });
  seekBar?.addEventListener("change", () => {
    applySeek();
    endSeek();
    updateTimeline();
    haptic();
  });
  seekBar?.addEventListener("pointerup", () => endSeek());
  seekBar?.addEventListener("pointercancel", () => endSeek({ restore: true }));
  seekBar?.addEventListener("blur", () => endSeek({ restore: true }));
  window.addEventListener("pointerup", () => endSeek());

  /* ---------- Volume controls ---------- */

  volumeBar?.addEventListener("input", () => {
    setVolume(Number(volumeBar.value) / 100);
  });

  volumeBar?.addEventListener("change", () => {
    setVolume(Number(volumeBar.value) / 100);
    haptic();
  });

  muteButton?.addEventListener("click", () => {
    if (PlayerState.volume > 0) {
      lastAudibleVolume = PlayerState.volume;
      setVolume(0);
    } else {
      setVolume(lastAudibleVolume || DEFAULT_VOLUME);
    }
    haptic();
  });

  /* ---------- Favorites: like buttons ---------- */

  document.addEventListener("click", (event) => {
    if (event.target.closest("#full-download, #full-add-playlist")) {
      const track = PlayerState.queue[PlayerState.currentIndex];
      if (!track?.track_id) return;
      if (event.target.closest("#full-download")) {
        void downloadSingleTrack(track);
      } else {
        openPlaylistMenu(track);
      }
      return;
    }

    const button = event.target.closest(
      ".track-card__like, #full-like"
    );
    if (!button) {
      return;
    }

    const card = button.closest(".track-card");
    const track = card
      ? getTrackFromCard(card)
      : PlayerState.queue[PlayerState.currentIndex];
    if (!track?.track_id) {
      return;
    }

    event.preventDefault();
    event.stopPropagation();
    toggleFavorite(track, button);
  });

  /* ---------- Track list interactions ---------- */

  function setupTrackListInteractions(list) {
    list?.addEventListener("click", (event) => {
      const card = event.target.closest(".track-card");
      if (!card) return;
      if (event.target.closest(".track-card__more")) {
        showTrackActions(getTrackFromCard(card));
      } else if (!event.target.closest("button")) {
        selectCard(card);
      }
    });

    list?.addEventListener("keydown", (event) => {
      if (!event.target.matches(".track-card")) return;
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectCard(event.target);
      }
    });
  }

  function setupCatalogPagination() {
    trendingMoreBtn?.addEventListener("click", () => {
      haptic();
      void loadMoreTrending();
    });

    waveMoreBtn.addEventListener("click", () => {
      haptic();
      void appendMoreWaveTracks();
    });

    let scrollCheckQueued = false;
    function maybeLoadMoreOnScroll() {
      scrollCheckQueued = false;
      if (activeTab === "wave") {
        if (!waveMore.hidden && !waveAppending && !waveAbort) {
          const bottom = appContent?.getBoundingClientRect().bottom ?? window.innerHeight;
          if (waveSentinel.getBoundingClientRect().top <= bottom + 340) {
            void appendMoreWaveTracks();
          }
        }
        return;
      }
      if (
        activeTab !== "search" ||
        lastOnlineSearchQuery ||
        !popularHasMore ||
        popularLoadingMore ||
        !trendingMore ||
        trendingMore.hidden
      ) {
        return;
      }
      const scroller = appContent;
      // A tall viewport can reveal the sentinel before the first scroll.
      if (!scroller?.scrollTop && !window.scrollY) {
        return;
      }
      if (scroller && scroller.scrollHeight > scroller.clientHeight + 20) {
        const remaining =
          scroller.scrollHeight - (scroller.scrollTop + scroller.clientHeight);
        if (remaining <= 340) {
          void loadMoreTrending();
          return;
        }
      }
      if (trendingSentinel) {
        const rect = trendingSentinel.getBoundingClientRect();
        const rootBottom = scroller
          ? scroller.getBoundingClientRect().bottom
          : window.innerHeight;
        if (rect.top <= rootBottom + 280) {
          void loadMoreTrending();
        }
      }
    }

    function scheduleScrollCheck() {
      if (scrollCheckQueued) {
        return;
      }
      scrollCheckQueued = true;
      window.requestAnimationFrame(maybeLoadMoreOnScroll);
    }

    if ("IntersectionObserver" in window && trendingSentinel) {
      const observer = new IntersectionObserver(
        (entries) => {
          if (entries.some((entry) => entry.isIntersecting)) {
            maybeLoadMoreOnScroll();
          }
        },
        {
          root: appContent || null,
          rootMargin: "260px 0px",
          threshold: 0,
        }
      );
      observer.observe(trendingSentinel);
      observer.observe(waveSentinel);
    }

    appContent?.addEventListener("scroll", scheduleScrollCheck, { passive: true });
    window.addEventListener("scroll", scheduleScrollCheck, { passive: true });
  }

  setupTrackListInteractions(trackList);
  setupTrackListInteractions(libraryList);
  setupTrackListInteractions(playlistTracksList);
  setupTrackListInteractions(waveList);
  setupCatalogPagination();

  /* ---------- Init ---------- */

  if (fullPlayer) {
    fullPlayer.inert = true;
  }

  setupMusicImport({
    dialog: importDialog,
    openButton: importOpen,
    waitMs,
    onVisibility: syncBackButton,
    favorites: () => PlayerState.favorites,
    request: (path, body, signal) => fetchJson("/api/favorites/import" + path, {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ user_id: PlayerState.userId, ...body }),
      retries: 0,
      timeoutMs: 55000,
      signal,
    }),
    onSaved: () => {
      favoritesRevision++;
      libraryFilter = "";
      searchInput.value = "";
      syncClearButton();
      void loadFavorites({ force: true });
    },
    notify: showAppToast,
  });

  initTelegram();
  initIcons();
  setupMarquee();
  updateTabIndicators();
  setupMediaSession();

  setWaveMode(waveMode);
  renderWaveChips();

  restoreSavedPlayerState();
  restoreCloudVolume();
  syncVolumeUI();
  loadFavorites();
  syncFavoritesToolbar();

  updateTimeline();

  hideSearchEmpty();
  loadTrending();

  window.TGMusicApp = {
    state: PlayerState,
    setQueue,
    playTrack,
    nextTrack,
    prevTrack,
    syncQueueFromCards,
    renderTracks,
    search: performSearch,
    showPopular: restorePopular,
    loadMoreTrending,
    downloadSingleTrack,
    downloadFavoritesZip,
    startBulkFavoritesDownload,
    loadFavorites,
    renderLibrary,
    toggleFavorite,
    isFavorite,
    savePlayerState,
    restoreSavedPlayerState,
    loadSearchHistory,
    loadPlaylists,
    openPlaylist,
    playPlaylist,
    createPlaylist,
    deletePlaylist,
    openPlaylistMenu,
    closePlaylistMenu,
    activateLibraryView,
    loadWaveMood,
    loadWavePersonal,
    setWaveMode,
  };
})();
