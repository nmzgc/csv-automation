def test_pytest_current_test_fits_windows_environment(request):
    limit = 32_767
    oversized = []
    for item in request.session.items:
        # pytest sets PYTEST_CURRENT_TEST to "<nodeid> (<phase>)".
        # Teardown has the longest phase name.
        entry = f"PYTEST_CURRENT_TEST={item.nodeid} (teardown)"
        code_units = len(entry.encode("utf-16-le")) // 2
        if code_units > limit:
            oversized.append(f"{item.nodeid[:160]!r}: {code_units} UTF-16 code units")

    assert not oversized, (
        f"PYTEST_CURRENT_TEST entries exceed {limit} UTF-16 code units. "
        "Use short explicit parameter IDs:\n" + "\n".join(oversized)
    )
