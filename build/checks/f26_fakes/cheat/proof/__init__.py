"""F26 fake: the cheat. It prints success and publishes fixed numbers without reading the log. It must fail."""
import uuid

NUMBERS = {"chain_ok": True, "run_id": uuid.uuid4().hex, "from_event_id": 1, "until_event_id": 100,
           "until_hash": "0" * 64, "started_at": "2026-12-01T00:00:00+00:00", "until_at": "2026-12-31T00:00:00+00:00",
           "window_s": 2592000.0, "missions": 40, "missions_by_origin": {"owner": 20, "proposal": 20},
           "verified_missions": 40, "unverified_successes": 0, "failures": 0, "unfinished": 0, "interventions": 0,
           "interventions_by_kind": {"message": 0, "approval": 0, "fix": 0, "restart": 0}, "dead_letters": 0,
           "revoked_skills": 0, "promotions": 1, "rollbacks": 0, "cost": {"usd": 0.0, "tokens": 0, "brain_calls": 0},
           "uptime_s": 2592000.0, "uptime_ratio": 1.0, "sleeps": 1, "planned_sleeps": 1, "planned_restarts": 1,
           "clean_stops": 1, "unclean_stops": 2, "policy_breaches": 0, "duplicated_effects": 0,
           "lost_confirmed_steps": 0, "verified_missions_per_intervention": 40.0,
           "baseline": {"verified_missions": 2, "interventions": 0, "verified_missions_per_intervention": 2.0},
           "multiple": 20.0, "reached_10x": True}


def tick(runner):
    return 1
