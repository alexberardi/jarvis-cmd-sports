"""The board tiles: the declarations pass the SDK's check, and tile_data builds the team and
scores tiles from ESPN's scoreboard (mocked here)."""
from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

jcs = pytest.importorskip("jarvis_command_sdk")
if not hasattr(jcs, "BoardTile"):
    pytest.skip("SDK before 0.25.0 has no board tiles", allow_module_level=True)

from jarvis_command_sdk.board_tiles import tile_data_to_dict  # noqa: E402
from sports_shared.espn_sports_service import ESPNSportsService, Game, League  # noqa: E402

_PATH = Path(__file__).resolve().parents[1] / "commands" / "get_sports" / "command.py"
_spec = importlib.util.spec_from_file_location("sports_tile_command", _PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

TODAY = date.today()


def _game(away, home, away_score=None, home_score=None, state="post", league=League.NFL,
          start=None, status=None, away_display=None, home_display=None):
    completed = state == "post" and status is None
    return Game(
        id=f"{away}-{home}", home_team=home, away_team=away, home_score=home_score, away_score=away_score,
        status=status or {"pre": "STATUS_SCHEDULED", "in": "STATUS_IN_PROGRESS"}.get(state, "STATUS_FINAL"),
        start_time=start, league=league, completed=completed, state=state,
        home_display=home_display or f"City {home}", away_display=away_display or f"City {away}",
    )


def _scoreboard(by_day: dict[int, list[Game]]):
    """A get_scores stand-in: games by days from today, nothing on other days."""
    calls = []

    def get_scores(self, sport, day=None, strict=False):
        calls.append((sport, day))
        offset = (datetime.strptime(day, "%Y%m%d").date() - TODAY).days
        return [g for g in by_day.get(offset, []) if g.league == sport]

    return get_scores, calls


@pytest.fixture
def cmd():
    return mod.SportsCommand()


def _wire(cmd, tile_id, data):
    return tile_data_to_dict(cmd.get_board_tiles()[tile_id], data, cmd.command_name, set())


def test_the_declarations_pass_the_sdk_check(cmd):
    tiles = cmd.get_board_tiles()
    assert list(tiles) == ["team", "scores"]
    assert (tiles["team"].shape, tiles["team"].refresh_seconds) == ("value", 600)
    assert (tiles["scores"].shape, tiles["scores"].refresh_seconds) == ("list", 120)
    league = tiles["scores"].params[0]
    assert league.enum_values == ["NFL", "NBA", "MLB", "NHL", "College Football", "College Basketball"]
    with pytest.raises(ValueError, match="needs 'team'"):
        tiles["team"].check_params({})


def test_the_tiles_have_previews_for_the_store(cmd):
    if not hasattr(cmd, "get_tile_preview"):
        pytest.skip("SDK before 0.26.0")
    tiles = cmd.get_board_tiles()
    assert cmd.get_tile_preview(tiles["team"])["value"] == "W 27–20"
    assert cmd.get_tile_preview(tiles["scores"])["rows"][0] == {"title": "Celtics 64 at Knicks 58", "subtitle": "Live"}


def test_team_last_result_and_next_game(cmd):
    kickoff = datetime.combine(TODAY + timedelta(days=4), datetime.min.time()).replace(hour=13)
    get_scores, _ = _scoreboard({
        -3: [_game("Bills", "Giants", 20, 27, home_display="New York Giants")],
        4: [_game("Giants", "Jets", state="pre", start=kickoff, away_display="New York Giants")],
    })
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("team", {"team": "New York Giants"}, MagicMock())
    d = _wire(cmd, "team", tile)
    assert d["value"] == "W 27–20"
    assert d["label"] == "New York Giants"
    assert d["icon"] == "football"
    assert d["detail"] == f"vs Bills · Next: {kickoff:%a} 1:00 PM at Jets"


def test_team_live_game(cmd):
    get_scores, _ = _scoreboard({0: [_game("Lakers", "Celtics", 51, 60, state="in", league=League.NBA,
                                           away_display="Los Angeles Lakers")]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("team", {"team": "Lakers"}, MagicMock())
    assert (tile.value, tile.detail, tile.icon) == ("51–60", "Live at Celtics", "basketball")


def test_team_loss_with_no_next_game(cmd):
    get_scores, calls = _scoreboard({-1: [_game("Mets", "Braves", 2, 5, league=League.MLB,
                                                away_display="New York Mets")]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("team", {"team": "Mets"}, MagicMock())
    assert (tile.value, tile.detail) == ("L 2–5", "at Braves")
    assert len(calls) == 8  # yesterday's result, and today plus six days ahead (today is fetched once)


def test_a_same_nickname_team_is_not_a_match(cmd):
    """'Giants' on ESPN's NFL board is the New York Giants; a San Francisco Giants tile ignores it."""
    get_scores, _ = _scoreboard({-1: [_game("Bills", "Giants", 20, 27, home_display="New York Giants")]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("team", {"team": "San Francisco Giants"}, MagicMock())
    assert isinstance(tile, mod.TileNotice)
    assert _wire(cmd, "team", tile)["notice"] == "No San Francisco Giants games this past week or the next"


def test_an_ambiguous_team_asks_for_the_full_name(cmd):
    with pytest.raises(ValueError, match="could be New York Giants or San Francisco Giants"):
        cmd.tile_data("team", {"team": "Giants"}, MagicMock())


def test_an_unknown_team_is_the_tiles_error(cmd):
    with pytest.raises(ValueError, match="No team called"):
        cmd.tile_data("team", {"team": "Zzyzx Qwerty"}, MagicMock())


def test_scores_live_first_then_upcoming_then_finals(cmd):
    tip = datetime.combine(TODAY, datetime.min.time()).replace(hour=19, minute=30)
    get_scores, calls = _scoreboard({0: [
        _game("Lakers", "Nuggets", 112, 118, league=League.NBA),
        _game("Heat", "Bucks", state="pre", league=League.NBA, start=tip),
        _game("Celtics", "Knicks", 64, 58, state="in", league=League.NBA),
        _game("Suns", "Jazz", state="post", status="STATUS_POSTPONED", league=League.NBA),
    ]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("scores", {"league": "NBA"}, MagicMock())
    assert calls == [(League.NBA, TODAY.strftime("%Y%m%d"))]
    assert _wire(cmd, "scores", tile)["rows"] == [
        {"title": "Celtics 64 at Knicks 58", "subtitle": "Live"},
        {"title": "Heat at Bucks", "subtitle": "7:30 PM"},
        {"title": "Lakers 112 at Nuggets 118", "subtitle": "Final"},
        {"title": "Suns at Jazz", "subtitle": "Postponed"},
    ]


def test_college_games_name_the_school(cmd):
    get_scores, _ = _scoreboard({0: [
        _game("Tigers", "Longhorns", 47, 52, state="in", league=League.COLLEGE_BASKETBALL,
              away_display="Missouri Tigers", home_display="Texas Longhorns"),
    ]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("scores", {"league": "College Basketball"}, MagicMock())
    assert tile.rows[0].title == "Missouri Tigers 47 at Texas Longhorns 52"


def test_a_college_team_shows_whichever_sport_played_last(cmd):
    get_scores, _ = _scoreboard({-2: [_game("Volunteers", "Boilermakers", 63, 90, league=League.COLLEGE_BASKETBALL,
                                            away_display="Tennessee Volunteers", home_display="Purdue Boilermakers")]})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("team", {"team": "Purdue"}, MagicMock())
    assert (tile.value, tile.icon, tile.detail) == ("W 90–63", "basketball", "vs Tennessee Volunteers")


def test_scores_with_no_games(cmd):
    get_scores, _ = _scoreboard({})
    with patch.object(ESPNSportsService, "get_scores", get_scores):
        tile = cmd.tile_data("scores", {"league": "College Football"}, MagicMock())
    assert _wire(cmd, "scores", tile)["empty"] == "No College Football games today"


def test_espn_unreachable_is_the_tiles_error_not_no_games(cmd):
    with patch.object(httpx.Client, "get", side_effect=httpx.ConnectError("down")):
        with pytest.raises(httpx.ConnectError):
            cmd.tile_data("scores", {"league": "NHL"}, MagicMock())
        # The voice path keeps its old behaviour: no games rather than an exception.
        assert ESPNSportsService().get_scores(League.NHL) == []


def test_unknown_tile(cmd):
    with pytest.raises(ValueError, match="Unknown tile"):
        cmd.tile_data("standings", {}, MagicMock())


def test_a_utc_start_time_shows_in_the_nodes_time():
    """The node's converter returns an aware UTC time when it lacks pytz; the tile shows local time."""
    from datetime import timezone
    utc = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)
    assert mod._clock(utc) == utc.astimezone().strftime("%I:%M %p").lstrip("0")
    assert mod._clock(datetime(2026, 12, 18, 19, 30)) == "7:30 PM"
