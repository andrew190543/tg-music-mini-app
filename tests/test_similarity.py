import pytest

from backend.audio_service import _select_weighted_favorite_seeds
from backend.api import _load_user_taste_context
from backend.db import Database
from backend.listening import build_taste_profile
from backend.similarity import Neighbors
from backend.similarity_report import Evaluation, similarity_report


def play(tid, artist=None, *, skip=False):
    return {
        "track_id": tid, "artist": artist or tid, "title": f"Song {tid}",
        "listened": 4 if skip else 150, "duration": 200,
        "skipped": skip, "from_search": False,
    }


def test_pairs_need_independent_support_and_normalize_by_frequency():
    model = Neighbors()
    for key in ["a", "b", "a"]:
        model.observe(key)
    assert model.similarities() == {}
    for key in ["b", "", "b", "", "b", "", "c", "a", "c", "a"]:
        model.observe(key)
    scores = model.similarities()
    assert scores["b"] == pytest.approx(2 / (4 * 4) ** 0.5)
    assert scores["c"] == pytest.approx(2 / (4 * 2) ** 0.5)
    assert scores["c"] > scores["b"]


def test_track_affinity_breaks_only_equal_seed_weights():
    # Repository order is newest first. The first item wins an unweighted tie.
    plays = [play(x) for x in ("a", "b", "a", "b", "c", "c", "d")]
    profile = build_taste_profile([], [], plays)
    assert profile[0]["track_id"] == "a"
    assert profile[1]["history_similarity"] == 1
    assert _select_weighted_favorite_seeds(profile)[0]["track_id"] == "b"
    stronger = build_taste_profile([play("other")], [], plays)
    assert _select_weighted_favorite_seeds(stronger)[0]["track_id"] == "other"
    control = build_taste_profile([play("a"), play("b")], [], plays, favorites_only=True)
    assert not any("history_similarity" in item for item in control)


def test_related_artists_can_use_different_tracks_but_skips_break_links():
    plays = [play("a1", "Лёд"), play("b1", "Луна"), play("a2", "ЛЕД"), play("b2", "луна")]
    profile = build_taste_profile([], [], plays)
    assert _select_weighted_favorite_seeds(profile)[0]["artist"] == "Луна"
    for position in (0, 1, 3):
        broken = plays.copy()
        broken.insert(position, play("skip", skip=True))
        assert not any("history_similarity" in t for t in build_taste_profile([], [], broken))
    avoided = plays + [play("x", "Луна", skip=True), play("y", "Луна", skip=True)]
    assert not any("history_similarity" in t for t in build_taste_profile([], [], avoided))


def test_predictions_never_include_the_event_under_test():
    model, stats = Neighbors(), Evaluation()
    for key in "abab":
        stats.test_next(model, key)
        model.observe(key)
    assert stats.predictions == 0
    stats.test_next(model, "c")
    assert (stats.predictions, stats.hits, stats.frequency_hits) == (1, 0, 0)


async def test_personal_wave_uses_own_recent_sequence_and_refreshes_after_skip(tmp_path):
    db = Database(tmp_path / "listens.db")
    await db.connect()
    try:
        for user, sequence in ((7, "abab"), (8, "xyzy")):
            for i, key in enumerate(sequence):
                await db.record_play(user, {**play(key), "play_id": str(i)})
        first, _ = await _load_user_taste_context(db, 7)
        second, _ = await _load_user_taste_context(db, 8)
        assert _select_weighted_favorite_seeds(first)[0]["track_id"] == "a"
        assert not any("history_similarity" in t for t in second)
        await db.record_play(7, {**play("z", skip=True), "play_id": "skip"})
        updated, _ = await _load_user_taste_context(db, 7)
        assert not any("history_similarity" in t for t in updated)
    finally:
        await db.close()


async def test_report_separates_users_and_only_outputs_aggregates(tmp_path):
    path = tmp_path / "history.db"
    assert "нет истории" in similarity_report(path)
    assert not path.exists()
    db = Database(path)
    await db.connect()
    try:
        for user, sequence in ((7, "ab"), (8, "ab"), (9, "cdcdc")):
            for i, key in enumerate(sequence):
                await db.record_play(user, {**play("private-" + key), "play_id": str(i)})
        report = similarity_report(path)
        assert "private" not in report
        assert "Слушателей 3" in report
        assert report.count("пар 3, повторившихся 1") == 2
        assert report.count("совпадений по сходству 1/1") == 2
        assert "между слушателями 2" in report
        assert len(await db.recent_plays(9)) == 5
    finally:
        await db.close()
