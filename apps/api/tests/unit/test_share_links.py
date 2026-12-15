"""G2: the share-link rewrite (`app.services.share_links`): exact hosts only, a pure function."""

from __future__ import annotations

import pytest
from app.services.share_links import direct_url, is_drive, is_drive_folder

FILE_ID = "1AbCdEfGhIjKlMnOp_qr-st"
DIRECT = f"https://drive.google.com/uc?export=download&id={FILE_ID}"


@pytest.mark.parametrize(
    "url",
    [
        f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing",
        f"https://drive.google.com/file/d/{FILE_ID}/view",
        f"https://drive.google.com/file/d/{FILE_ID}",
        f"https://drive.google.com/open?id={FILE_ID}",
        f"https://drive.google.com/uc?id={FILE_ID}",
        f"https://docs.google.com/uc?id={FILE_ID}&export=download",
        f"https://DRIVE.google.com/file/d/{FILE_ID}/view",
        f"https://drive.google.com/uc?id={FILE_ID}&export=view",
        f"https://drive.google.com/file/u/0/d/{FILE_ID}/view?usp=drive_link",
        f"https://drive.google.com/file/u/1/d/{FILE_ID}/edit",
        f"https://docs.google.com/file/d/{FILE_ID}/edit",
        f"https://drive.google.com/u/0/uc?id={FILE_ID}&export=download",
        f"https://drive.google.com/u/2/open?id={FILE_ID}",
    ],
)
def test_drive_links_become_direct(url: str) -> None:
    assert direct_url(url) == DIRECT


@pytest.mark.parametrize(
    "url",
    [
        f"https://drive.google.com.evil.example/file/d/{FILE_ID}/view",
        f"https://evil-drive.google.com.example/file/d/{FILE_ID}/view",
        f"https://notdrive.google.com/file/d/{FILE_ID}/view",
        "https://drive.google.com/file/d/short/view",
        "https://drive.google.com/file/d/bad%2Fid12345/view",
        f"https://drive.google.com/open?id={FILE_ID}&id=other1234567",
        f"https://docs.google.com/document/d/{FILE_ID}/edit",
        f"http://drive.google.com/file/d/{FILE_ID}/view",
        f"https://user:pw@drive.google.com/file/d/{FILE_ID}/view",
        "https://cdn.example.com/p/1.jpg",
        f"https://drive.google.com/file/u/x/d/{FILE_ID}/view",
        f"https://drive.google.com/drive/folders/{FILE_ID}",
        f"https://docs.google.com/u/0/open?id={FILE_ID}",
    ],
)
def test_other_links_are_unchanged(url: str) -> None:
    assert direct_url(url) == url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://www.dropbox.com/scl/fi/abc/kurta.jpg?rlkey=xyz&dl=0",
            "https://www.dropbox.com/scl/fi/abc/kurta.jpg?rlkey=xyz&dl=1",
        ),
        (
            "https://www.dropbox.com/s/abc/kurta.jpg",
            "https://www.dropbox.com/s/abc/kurta.jpg?dl=1",
        ),
        (
            "https://dropbox.com/s/abc/kurta.jpg?dl=0",
            "https://dropbox.com/s/abc/kurta.jpg?dl=1",
        ),
        (
            "https://www.dropbox.com/s/abc/kurta.jpg?dl=1",
            "https://www.dropbox.com/s/abc/kurta.jpg?dl=1",
        ),
        (
            "https://www.dropbox.com.evil.example/s/abc/kurta.jpg?dl=0",
            "https://www.dropbox.com.evil.example/s/abc/kurta.jpg?dl=0",
        ),
    ],
)
def test_dropbox_links(url: str, expected: str) -> None:
    assert direct_url(url) == expected


def test_is_drive() -> None:
    assert is_drive(f"https://drive.google.com/file/d/{FILE_ID}/view")
    assert not is_drive("https://drive.google.com.evil.example/x")
    assert not is_drive("not a url")


@pytest.mark.parametrize(
    "url",
    [
        f"https://drive.google.com/drive/folders/{FILE_ID}?usp=sharing",
        f"https://drive.google.com/drive/u/0/folders/{FILE_ID}",
        f"https://drive.google.com/drive/mobile/folders/{FILE_ID}",
        f"https://drive.google.com/folderview?id={FILE_ID}",
        f"https://drive.google.com/embeddedfolderview?id={FILE_ID}",
        f"https://DRIVE.google.com/drive/folders/{FILE_ID}",
    ],
)
def test_drive_folder_links(url: str) -> None:
    assert is_drive_folder(url)
    assert direct_url(url) == url  # never rewritten to a file download


@pytest.mark.parametrize(
    "url",
    [
        f"https://drive.google.com/file/d/{FILE_ID}/view",
        f"https://drive.google.com/open?id={FILE_ID}",
        f"https://drive.google.com.evil.example/drive/folders/{FILE_ID}",
        f"http://drive.google.com/drive/folders/{FILE_ID}",
        f"https://cdn.example.com/drive/folders/{FILE_ID}",
        "not a url",
    ],
)
def test_not_drive_folder_links(url: str) -> None:
    assert not is_drive_folder(url)
