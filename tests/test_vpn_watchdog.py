import vpn_watchdog as w


def test_a_running_tunnel_clears_any_stuck_clock():
    action, saved = w.decide("running", 1000, {"stuck_since": 100})
    assert action == "ok" and "stuck_since" not in saved


def test_first_sight_of_stopping_waits_rather_than_restarting():
    action, saved = w.decide("stopping", 1000, {})
    assert action == "wait" and saved["stuck_since"] == 1000


def test_still_stuck_after_grace_restarts():
    action, _ = w.decide("stopping", 1000 + w.GRACE_SECONDS, {"stuck_since": 1000})
    assert action == "restart"


def test_a_normal_self_restart_inside_grace_is_left_alone():
    action, _ = w.decide("stopped", 1100, {"stuck_since": 1000})
    assert action == "wait"


def test_cooldown_stops_a_restart_loop():
    saved = {"stuck_since": 0, "last_restart": 5000}
    action, _ = w.decide("stopping", 5000 + w.COOLDOWN_SECONDS - 1, saved)
    assert action == "cooldown"
    action, _ = w.decide("stopping", 5000 + w.COOLDOWN_SECONDS, saved)
    assert action == "restart"


def test_unreachable_control_server_is_not_ours_to_fix_and_keeps_the_clock():
    action, saved = w.decide(None, 99999, {"stuck_since": 1})
    assert action == "ok" and saved["stuck_since"] == 1
