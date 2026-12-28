"""Editing any file in prompt_skills/ has to change the prompt."""
from pathlib import Path

import pytest

import photoscribe
from photoscribe import MetadataWriter, PhotoItem
from test_metadata import make_worker

FOLDER = Path(__file__).parent.parent / "prompt_skills"


def _prompt(monkeypatch, skills, persons=(), tags=(), place=""):
    monkeypatch.setattr(MetadataWriter, "read_persons", lambda f: list(persons))
    monkeypatch.setattr(MetadataWriter, "read_keywords", lambda f: list(tags))
    monkeypatch.setattr(photoscribe, "resolve_photo_location", lambda *a: place)
    w = make_worker(prompt_skills=skills, context="Event: Show", gps_lookup=True,
                    keywords_list=["Beach"])
    return w._build_prompt(PhotoItem("x.jpg", "x.jpg"), face_tags=["Ana"])


CASES = {
    "location": (dict(place="Gerroa"), "{location}", "Gerroa"),
    "people_named": (dict(persons=["Rui"]), "{persons}", "Rui"),
    "people_generic": ({}, "", ""),
    "existing_keywords": (dict(tags=["wren"]), "{existing_keywords}", "wren"),
    "existing_keywords_many": (dict(tags=[f"t{i}" for i in range(20)]),
                               "{existing_keywords}", "t0, t1"),
    "context": ({}, "{context}", "Event: Show"),
    "location_ground_truth": ({}, "", ""),
    "face_tags": ({}, "{names}", "Ana"),
    "keyword_vocabulary": ({}, "{vocabulary}", "Beach"),
    "anti_confabulation": ({}, "", ""),
    "output_format": ({}, "{format}", '{"title"'),
}


def test_every_file_is_covered():
    assert {f.stem for f in FOLDER.glob("*.txt")} == set(CASES)


@pytest.mark.parametrize("name", CASES)
def test_editing_a_file_changes_the_prompt(monkeypatch, name):
    kw, placeholder, value = CASES[name]
    skills = photoscribe.load_prompt_skills()
    assert placeholder in skills[name]
    # Stray braces in an edited file must not break generation
    skills[name] = "EDITED {like this} " + placeholder
    assert ("EDITED {like this} " + value).strip() in _prompt(monkeypatch, skills, **kw)


@pytest.mark.parametrize("name", CASES)
def test_a_missing_file_only_drops_its_text(monkeypatch, name):
    skills = photoscribe.load_prompt_skills()
    del skills[name]
    assert "Describe the photo." in _prompt(monkeypatch, skills, **CASES[name][0])
