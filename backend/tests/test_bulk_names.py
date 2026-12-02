"""
3 Dec 2026: Windows' own "Extract all" skips every file whose full path passes
260 characters and leaves its folder empty. The bulk ZIP's paths must stay short
enough with Downloads\\<zip name>\\ in front, while the files keep the archive's
own names.
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND / "src"))

import bulk  # noqa: E402

# Made up, with the shape and length (200 characters) of the longest audio key
# in the real archive on 3 Dec 2026. No real patient, doctor or visit.
LONGEST = ("AALO_ERSHADNAGAR/999-9/2026-11-29/00000000-1111-2222-3333-444444444444_999-9_visit-"
           "abcdef12/00000000-1111-2222-3333-444444444444_999-9_AALO_ERSHADNAGAR_visit-abcdef12"
           "_150711_152152_20261129.v1.wav.enc")
STEM = "00000000-1111-2222-3333-444444444444_999-9_AALO_ERSHADNAGAR_visit-abcdef12_150711_152152_20261129"


def _file(key=LONGEST, **more):
    return {"object_key": key, "stem": STEM, "hospital_id": "AALO_ERSHADNAGAR",
            "doctor_id": "999-9", "session_date": date(2026, 11, 29), "lab_run": 1,
            "json_key": key.replace(".wav.enc", ".json.enc"), **more}


def test_the_zip_folder_is_the_archives_with_a_short_visit_folder():
    f = _file()
    assert bulk.archive_folder(f) == LONGEST.rsplit("/", 1)[0]          # the real one, kept
    assert bulk.zip_folder(f) == "AALO_ERSHADNAGAR/999-9/2026-11-29/visit-abcdef12"


def test_every_path_in_the_zip_fits_windows_with_downloads_in_front():
    names = bulk.archive_names(_file())
    for kind, path in names.items():
        assert path.rsplit("/", 1)[-1].startswith(STEM)                 # archive's own name
        assert len(path) <= bulk.ZIP_PATH_MAX, (kind, len(path))
    # C:\Users\<20 characters>\Downloads\<zip folder>\ + the longest path < 260
    front = len("C:\\Users\\") + 20 + len("\\Downloads\\") + len("AIMScribe_AALO_ERSHADNAGAR_b12_1126-1203") + 1
    assert front + max(len(p) for p in names.values()) < 260


def test_an_older_layout_without_a_visit_folder_is_unchanged():
    key = "copies/HOSP003/DR0042/2026-09-13/P1_DR0042_HOSP003_101432_102847_20260913.v1.wav.enc"
    f = _file(key, stem="P1_DR0042_HOSP003_101432_102847_20260913")
    assert bulk.zip_folder(f) == "HOSP003/DR0042/2026-09-13"
