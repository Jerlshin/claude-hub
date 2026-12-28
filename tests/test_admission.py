import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from claude_hub.admission import decide, observe
from claude_hub.auth import token_fingerprint
from claude_hub.cli import main
from claude_hub.ledger import database

NOW = 1800000000


def reading(home, a, now=NOW, **limits):
    with database(home, write=True) as db:
        observe(
            db,
            a["name"],
            token_fingerprint(Path(a["config_dir"])),
            {k: {"used_percentage": v, "resets_at": NOW + dt} for k, (v, dt) in limits.items()},
            now,
        )


def test_six_accounts(isolated_env):
    h = isolated_env["home"]
    accounts = sorted(isolated_env["reg"]["accounts"], key=lambda a: a["priority"])
    for i in range(3):
        d = h / f".claude-p{i}"
        d.mkdir()
        (d / "oauth_token").write_text("synthetic" + str(i))
        accounts.append(dict(name=f"p{i}", priority=i + 4, config_dir=str(d)))
    a, b, c, d, e, f = accounts
    reading(h, a, five_hour=(20, 7200), seven_day=(45, 10800), seven_day_fable=(100, 10800))
    reading(h, b, five_hour=(20, 7200), seven_day=(30, 345600))
    reading(h, c, NOW - 2000, seven_day=(0, 100))
    reading(h, d, spend_limit=(100, 3600))
    e["five_hour_applicable"] = False
    reading(h, e, seven_day=(84, 604800))
    (Path(f["config_dir"]) / "oauth_token.meta").write_text("approx_expires=2020-01-01")

    def pick(**kw):
        return decide(accounts, h, now=kw.pop("now", NOW), **kw)

    assert pick()["selected"] == a["name"]
    assert pick(model="claude-fable-5")["selected"] == b["name"]
    assert pick(model="fable", now=NOW + 10801)["accounts"][0]["eligible"]
    rows = pick()["accounts"]
    assert rows[2]["windows"][1]["state"] == "stale"
    assert not rows[3]["eligible"] and rows[3]["ready_at"] == NOW + 3600
    assert rows[4]["windows"][0]["state"] == "unavailable"
    assert not rows[5]["eligible"]
    reading(h, a, NOW + 1, five_hour=(90, 7200))
    assert pick(now=NOW + 1, extra_busy={a["name"]: 3})["selected"] == b["name"]
    assert not pick(now=NOW + 1)["accounts"][0]["eligible"]


def test_atomic_admission_and_full_pool(isolated_env, capsys):
    h = isolated_env["home"]
    accounts = isolated_env["reg"]["accounts"]

    def pick(_):
        return decide(accounts, h, reserve=True, now=NOW)["selected"]

    with ThreadPoolExecutor(3) as pool:
        assert len(set(pool.map(pick, range(3)))) == 3
    for a in accounts:
        reading(h, a, seven_day=(100, 10**9))
    assert main(["pool", "--dry-run", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["selected"] is None


def test_expired_access_needs_native_grant(isolated_env):
    h = isolated_env["home"]
    a = isolated_env["reg"]["accounts"][0]
    p = Path(a["config_dir"])
    (p / "oauth_token").unlink()
    for renew in (False, True):
        (p / ".credentials.json").write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "placeholder",
                        "expiresAt": (NOW - 60) * 1000,
                        "refreshToken": renew,
                    }
                }
            )
        )
        assert decide([a], h, now=NOW)["accounts"][0]["eligible"] == renew


def test_wait_for_weekly_reset_and_explicit_headroom(isolated_env, monkeypatch, capsys):
    import time

    accounts = isolated_env["reg"]["accounts"]
    a = accounts[0]
    h = isolated_env["home"]
    reading(h, a, seven_day=(98, 2), five_hour=(20, 7200))
    assert not decide([a], h, now=NOW)["selected"]
    assert decide([a], h, now=NOW, threshold=99)["selected"] == a["name"]
    clock = [NOW]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr("claude_hub.cli.execute_pool", lambda *a, **kw: 0)
    assert main(["pool", "-a", a["name"], "--wait", "5", "--json"]) == 0
    output = capsys.readouterr()
    assert "Waiting" in output.err
    assert clock[0] == NOW + 2
    assert json.loads(output.out)["decision"]["accounts"][0]["windows"][1]["state"] == "reset"
