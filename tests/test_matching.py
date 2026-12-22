import pytest

from soulqueue.matching import choose_file, match_score, rank_files


def best(title, *files, threshold=0.25):
    peers = [{"username": f"u{index}", **peer, "files": [{"filename": name, "size": 1, **file}]}
             for index, (name, file, peer) in enumerate((*item, {}, {})[:3] for item in files)]
    chosen = choose_file(rank_files(peers, title), threshold)
    return chosen and chosen["filename"]


def test_artist_in_folder_beats_similar_name():
    right = "Music\\Nujabes\\Modal Soul\\01 Feather.flac"
    assert best("Nujabes — Feather", (right,), ("x\\Nujabes - Father.mp3", {"bitRate": 96})) == right


def test_original_beats_karaoke():
    right = "Massive Attack\\Mezzanine\\03 - Teardrop.flac"
    assert best("Massive Attack - Teardrop", ("Massive Attack - Teardrop (Karaoke Live).mp3",), (right,)) == right


@pytest.mark.parametrize("title,name", [
    ("Bonobo - Kerala", "Metallica - One.mp3"), ("Bonobo - Kerala", "Madonna - Karma.mp3"),
    ("Radiohead - Creep", "Red Head - Crepe.mp3"), ("Massive Attack - Teardrop", "Massive Attack - Angel.mp3"),
    ("Massive Attack - Teardrop", "Massive Attack\\Teardrop\\02 - Euro Child.mp3"),
])
def test_unrelated_files_are_rejected(title, name):
    assert best(title, (name,)) is None


@pytest.mark.parametrize("title,name", [
    ("Sigur Rós - Hoppípolla", "Sigur Ros - Hoppipolla.mp3"), ("Кино — Группа крови", "Кино\\1988\\01. Группа крови.mp3"),
    ("Guns N' Roses - Don't Cry", "Guns N Roses/Dont Cry.mp3"), ("The Cure - Lovesong", "Cure\\05-lovesong.flac"),
    ("Gorillaz - 19-2000", "Gorillaz\\11 19-2000.mp3"), ("nujabes feather", "Nujabes\\Feather.mp3"),
    ("Jay-Z - Numb (feat. Linkin Park)", "Jay-Z - Numb.mp3"), ("The The - This Is the Day", "The The - This Is The Day.mp3"),
])
def test_good_files_score_high(title, name):
    assert match_score(title, name) > 0.8


def test_requested_version_is_not_penalised():
    right = "Nirvana - Polly (Live).mp3"
    assert best("Nirvana - Polly (Live)", ("Nirvana - Polly.mp3",), (right,)) == right


def test_quality_and_availability_break_ties():
    assert best("A B - Song", ("low\\A B - Song.mp3", {"bitRate": 96}), ("high\\A B - Song.mp3", {"bitRate": 320})).startswith("high")
    assert best("A B - Song", ("busy\\A B - Song.mp3", {}, {"queueLength": 400}),
                ("free\\A B - Song.mp3", {}, {"hasFreeUploadSlot": True})).startswith("free")


def test_excluded_locked_and_broken_entries():
    peers = [None, {"username": "a", "files": None}, {"username": "a", "files": [{"filename": "X - Song.mp3"}, {"filename": "1\\X - Song.mp3", "isLocked": True}]}]
    assert len(rank_files(peers, "X - Song")) == 1
    assert rank_files(peers, "X - Song", [["A", "x - song.mp3"]]) == []
