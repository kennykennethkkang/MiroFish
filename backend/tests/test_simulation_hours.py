from app.services.simulation_config_generator import _hour_list, _off_peak_only


def test_start_end_pair_expands_to_every_hour():
    assert _hour_list([18, 23], []) == [18, 19, 20, 21, 22, 23]
    assert _hour_list([9, 17], []) == list(range(9, 18))


def test_real_hour_lists_and_bad_values_pass_or_fall_back():
    assert _hour_list([8, 9, 10], []) == [8, 9, 10]
    assert _hour_list([22, 2], []) == [22, 2]
    assert _hour_list([20, 21], []) == [20, 21]
    assert _hour_list(None, [1]) == [1]
    assert _hour_list([], [1]) == [1]


def test_off_peak_drops_work_and_peak_hours():
    assert _off_peak_only(list(range(19)), list(range(9, 19)), [19, 20]) == list(range(9))
