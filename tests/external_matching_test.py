from synmich.core.migrator import _iso_to_epoch, match_existing_asset


def test_prefers_single_external_asset_over_upload_copies_with_shifted_video_time():
    filename = "2025-09-15_12-46-22_GX010229.MP4"
    candidates = [
        (
            "5fd7af69-d7b8-4997-bb8b-94003df0a541",
            "2025-09-15T12:45:46+00:00",
            None,
        ),
        (
            "7d10c5b6-884a-43c4-816f-2efc2ad9df94",
            "2025-09-15T12:45:46+00:00",
            None,
        ),
        (
            "7034ccbd-7fd8-46a8-9ecf-3c81007d9139",
            "2025-09-15T09:45:46+00:00",
            "1bb4e262-396e-4596-b051-c71e845aff33",
        ),
    ]

    assert (
        match_existing_asset(
            {filename.lower(): candidates},
            filename,
            _iso_to_epoch("2025-09-15T12:45:46+00:00"),
        )
        == "7034ccbd-7fd8-46a8-9ecf-3c81007d9139"
    )


def test_multiple_external_assets_still_require_capture_date_match():
    filename = "GOPR0023.JPG"
    candidates = [
        ("external-old", "2025-09-15T12:45:46+00:00", "library-a"),
        ("external-new", "2025-10-20T08:30:00+00:00", "library-a"),
    ]

    assert (
        match_existing_asset(
            {filename.lower(): candidates},
            filename,
            _iso_to_epoch("2025-10-20T08:30:30+00:00"),
        )
        == "external-new"
    )


def test_prefers_owner_path_when_multiple_external_assets_have_same_date():
    filename = "2025-03-04_15-02-23_IMG_2146.HEIC"
    candidates = [
        (
            "shared-copy",
            "2025-03-04T14:02:23.486+00:00",
            "shared-library",
            "/volume1/photo/2025-misc/2025-03-04_15-02-23_IMG_2146.HEIC",
        ),
        (
            "nino-copy",
            "2025-03-04T14:02:23.486+00:00",
            "nino-library",
            "/volume1/homes/Nino/Photos/PhotoSync/2025/03/"
            "2025-03-04_15-02-23_IMG_2146.HEIC",
        ),
        (
            "uploaded-copy",
            "2025-03-04T14:02:23.486+00:00",
            None,
            "/data/upload/c0e83c7c/photo.HEIC",
        ),
    ]

    assert (
        match_existing_asset(
            {filename.lower(): candidates},
            filename,
            _iso_to_epoch("2025-03-04T14:02:23.486+00:00"),
            owner_name="Nino",
        )
        == "nino-copy"
    )


def test_matches_synology_local_wall_time_against_immich_local_datetime():
    # Synology Photos reports `time` as the local wall-clock time at the
    # capture location encoded as if it were UTC; Immich's dateTimeOriginal
    # is true UTC. A photo taken in Japan (UTC+9) is therefore 9h "off" and
    # must be matched via Immich's localDateTime instead.
    filename = "IMG_2731.JPG"
    candidates = [
        (
            "japan-2017",
            "2017-09-30T13:09:48.484+00:00",
            "lib",
            "/photos/2017/IMG_2731.JPG",
            "2017-09-30T22:09:48.484Z",
        ),
        ("other-2013-a", "2013-11-01T13:33:49+00:00", "lib", "/a", "2013-11-01T13:33:49.000Z"),
        ("other-2013-b", "2013-11-01T12:33:49+00:00", "lib", "/b", "2013-11-01T12:33:49.000Z"),
    ]

    assert (
        match_existing_asset(
            {filename.lower(): candidates},
            filename,
            1506809388.0,  # Synology `time` = 2017-09-30 22:09:48 "local as UTC"
        )
        == "japan-2017"
    )


def test_disambiguates_same_named_copies_by_synology_folder_path():
    # The same shot exists twice in the external library (e.g. a delivered
    # wedding reportage copied into the photo library) with different EXIF
    # times and no timezone, so neither is within the date tolerance of
    # Synology's capture time. Synology's folder path identifies the copy.
    filename = "38-26-062.jpg"
    candidates = [
        (
            "library-copy",
            "2026-05-22T14:59:08+00:00",
            "lib",
            "/mnt/syno/jochen/PhotoLibrary/2026/05/38-26-062.jpg",
            "2026-05-22T14:59:08.000Z",
        ),
        (
            "request-copy",
            "2026-05-22T12:59:08+00:00",
            "lib",
            "/mnt/syno/jochen/PhotoRequest/Hochzeitsreportage/38-26 Reportage/38-26-062.jpg",
            "2026-05-22T12:59:08.000Z",
        ),
    ]
    index = {filename.lower(): candidates}

    assert match_existing_asset(index, filename, 1779469148.0) is None
    assert (
        match_existing_asset(
            index, filename, 1779469148.0, folder_path="/PhotoLibrary/2026/05"
        )
        == "library-copy"
    )
    assert (
        match_existing_asset(
            index,
            filename,
            1779469148.0,
            folder_path="/PhotoRequest/Hochzeitsreportage/38-26 Reportage",
        )
        == "request-copy"
    )


def test_folder_path_does_not_match_partial_directory_names():
    filename = "a.jpg"
    candidates = [
        ("x", None, "lib", "/mnt/MyPhotoLibrary/2026/05/a.jpg"),
        ("y", None, "lib", "/mnt/Other/a.jpg"),
    ]
    assert (
        match_existing_asset(
            {filename: candidates}, filename, None, folder_path="/PhotoLibrary/2026/05"
        )
        is None
    )


def test_folder_path_matches_windows_style_original_path():
    filename = "a.jpg"
    candidates = [
        ("win", None, "lib", r"D:\Photos\PhotoLibrary\2026\05\a.jpg"),
        ("other", None, "lib", r"D:\Photos\Other\a.jpg"),
    ]
    assert (
        match_existing_asset(
            {filename: candidates}, filename, None, folder_path="/PhotoLibrary/2026/05"
        )
        == "win"
    )


def test_folder_path_prefers_exact_case_when_names_differ_only_in_case():
    filename = "Christa_20260510_122149.mp4"
    candidates = [
        ("upper", None, "lib", "/mnt/PhotoRequest/Hochzeit/Christa_20260510_122149.mp4"),
        ("lower", None, "lib", "/mnt/PhotoRequest/Hochzeit/christa_20260510_122149.mp4"),
    ]
    assert (
        match_existing_asset(
            {filename.lower(): candidates}, filename, None,
            folder_path="/PhotoRequest/Hochzeit",
        )
        == "upper"
    )
