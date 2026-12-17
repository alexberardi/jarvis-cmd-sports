from datetime import datetime, timedelta, date as date_type
from typing import Any, List

from jarvis_command_sdk import (
    CommandAntipattern,
    CommandExample,
    CommandResponse,
    FieldSpec,
    IJarvisCommand,
    IJarvisParameter,
    IJarvisSecret,
    JarvisParameter,
    RecordSummary,
    RequestInformation,
    ValidationResult,
)

try:
    from constants.relative_date_keys import RelativeDateKeys
except ImportError:
    class RelativeDateKeys:  # noqa: E303
        TODAY = "today"
        TOMORROW = "tomorrow"
        YESTERDAY = "yesterday"
        THIS_WEEKEND = "this_weekend"
        LAST_WEEKEND = "last_weekend"
        TONIGHT = "tonight"
        LAST_NIGHT = "last_night"
        NEXT_WEEK = "next_week"

try:
    from sports_shared.espn_sports_service import ESPNSportsService, Game, League
except ImportError:
    ESPNSportsService = None
    Game = None
    League = None

try:
    from sports_shared.favorites import (
        LEAGUE_LABELS,
        _team_in_side,
        league_label,
        league_values,
        parse_favorites,
        resolve_in_league,
    )
except ImportError:
    LEAGUE_LABELS = {}
    _team_in_side = None
    league_label = None
    league_values = None
    parse_favorites = None
    resolve_in_league = None

# Board tiles came with SDK 0.25.0; on an older node the command works and offers no tile.
try:
    from jarvis_command_sdk import BoardTile, ListTile, TileNotice, TileRow, ValueTile
except ImportError:  # pragma: no cover - older SDK
    BoardTile = ListTile = TileNotice = TileRow = ValueTile = None

_LEAGUE_ICONS = {
    "nfl": "football", "college-football": "football",
    "nba": "basketball", "college-basketball": "basketball",
    "mlb": "baseball", "nhl": "hockey-puck",
}
# How far the team tile looks for its last result and its next game: a week covers the NFL.
_TILE_LOOKBACK_DAYS = 7
_TILE_LOOKAHEAD_DAYS = 6


def _clock(dt: datetime) -> str:
    """"7:30 PM" in the node's time; the node's converter hands back UTC when it lacks pytz."""
    return (dt.astimezone() if dt.tzinfo else dt).strftime("%I:%M %p").lstrip("0")


def _sides(g) -> tuple[str, str]:
    """(away, home) names for a tile: college nicknames repeat ("Tigers"), so those get the school."""
    if g.league.value.startswith("college"):
        return g.away_display or g.away_team, g.home_display or g.home_team
    return g.away_team, g.home_team

try:
    from utils.timezone_util import format_datetime_local, convert_utc_to_local
except ImportError:
    def format_datetime_local(datetime_obj, format_str: str = "%Y-%m-%d %I:%M %p") -> str:
        if datetime_obj is None:
            return "TBD"
        return datetime_obj.strftime(format_str)

    def convert_utc_to_local(utc_str: str):
        return None


class SportsCommand(IJarvisCommand):
    """Unified command for sports scores, live games, and upcoming schedules."""

    def __init__(self):
        pass

    @property
    def command_name(self) -> str:
        return "get_sports"

    @property
    def keywords(self) -> List[str]:
        return [
            "score", "scores", "won", "lost", "win", "lose", "result", "beat",
            "schedule", "when", "next game", "play next", "upcoming", "game time",
            "what time", "play tonight", "game tonight", "playing",
        ]

    @property
    def description(self) -> str:
        return (
            "Sports scores, live games, and upcoming schedules for Big 4 (NFL, NBA, MLB, NHL) "
            "and College teams. Handles past results, in-progress games, and future schedules. "
            "Requires a specific team name."
        )

    @property
    def parameters(self) -> List[IJarvisParameter]:
        return [
            JarvisParameter(
                "team_name", "string", required=True,
                description="Team name as spoken (e.g., 'Lakers', 'New York Giants', 'Ohio State').",
            ),
            JarvisParameter(
                "resolved_datetimes", "array<datetime>", required=True,
                description="Date keys: 'today','tomorrow','yesterday','this_weekend','last_weekend','last_night','next_week'. Default 'today'.",
            ),
        ]

    @property
    def required_secrets(self) -> List[IJarvisSecret]:
        return []

    @property
    def critical_rules(self) -> List[str]:
        return [
            "Requires a specific team name. Not for championships, award shows, or general 'who won' questions without a team.",
            "No date mentioned → use 'today'.",
        ]

    @property
    def antipatterns(self) -> List[CommandAntipattern]:
        return [
            CommandAntipattern(
                command_name="search_web",
                description="General web searches, news, or queries without a specific team name.",
            ),
        ]

    # ── Favorite teams (mobile data browser) ──────────────────────────────
    # One record per (user, team): {"team_name", "league", "id", "user_id"}.
    # user_id is stamped server-side from the authenticated caller and is the
    # same id space the sports_alerts agent uses for game.final fan targeting.

    def editable_fields(self) -> List[FieldSpec]:
        return [
            FieldSpec(
                "team_name",
                "string",
                label="Team",
                required=True,
                placeholder="e.g. Purdue, Mets, Packers",
            ),
            FieldSpec(
                "league",
                "enum",
                label="League",
                required=True,
                enum_values=league_values() if league_values else [],
            ),
            FieldSpec("user_id", "user_ref", label="Fan", editable=False),
        ]

    @property
    def data_browser_supports_create(self) -> bool:
        return True

    def display_summary(self, record: dict) -> RecordSummary:
        team = record.get("team_name")
        title = str(team) if team else "Favorite team"
        league = record.get("league")
        subtitle = league_label(league) if league_label else league
        # The mobile EDIT path does a generic field overlay with no revalidation,
        # so a favorite can be edited into a team/league that resolves to nothing
        # (the agent then silently never matches it). Surface that here so a dead
        # row is visible in the browser list rather than mysteriously quiet.
        if (
            resolve_in_league is not None
            and isinstance(team, str)
            and team.strip()
            and isinstance(league, str)
            and not resolve_in_league(team.strip(), league)
        ):
            subtitle = f"⚠ not a valid {subtitle} team"
            return RecordSummary(title=title, subtitle=subtitle, icon="alert-outline")
        return RecordSummary(title=title, subtitle=subtitle, icon="star-outline")

    def data_browser_create(
        self, fields: dict[str, Any], requesting_user_id: int | None
    ) -> tuple[str, dict[str, Any]]:
        team_name = str(fields.get("team_name") or "").strip()
        league = fields.get("league")
        if not team_name:
            raise ValueError("team_name is required")
        valid_leagues = league_values() if league_values else []
        if not isinstance(league, str) or league not in valid_leagues:
            raise ValueError(
                f"league must be one of: {', '.join(valid_leagues)}"
            )
        if resolve_in_league is not None:
            matches = resolve_in_league(team_name, league)
            if not matches:
                raise ValueError(
                    f"team_name '{team_name}' doesn't match any "
                    f"{league_label(league)} team"
                )
        if self._is_duplicate_favorite(team_name, league, requesting_user_id):
            raise ValueError(
                f"team_name '{team_name}' is already a favorite for this user"
            )
        return super().data_browser_create(
            {**fields, "team_name": team_name}, requesting_user_id
        )

    def _is_duplicate_favorite(
        self, team_name: str, league: str, user_id: int | None
    ) -> bool:
        if parse_favorites is None:
            return False
        try:
            from jarvis_command_sdk import JarvisStorage

            existing = parse_favorites(
                JarvisStorage(self.data_browser_storage_name).get_all()
            )
        except Exception:
            return False
        wanted = team_name.casefold()
        return any(
            fav.user_id == user_id
            and fav.league == league
            and fav.team_name.casefold() == wanted
            for fav in existing
        )

    # ── Board tiles (jarvis-server docs/PACKAGE-TILES.md) ─────────────────

    @property
    def board_tiles(self) -> list:
        if BoardTile is None:
            return []
        # The store's samples (SDK 0.26.0); an older SDK's BoardTile has no preview.
        has_preview = "preview" in getattr(BoardTile, "__dataclass_fields__", {})
        team_preview = {"preview": ValueTile(
            value="W 27–20", label="New York Giants", icon="football",
            detail="vs Bills · Next: Sun 1:00 PM at Jets",
        )} if has_preview else {}
        scores_preview = {"preview": ListTile(rows=[
            TileRow("Celtics 64 at Knicks 58", "Live"),
            TileRow("Lakers 118 at Nuggets 112", "Final"),
            TileRow("Heat at Bucks", "8:00 PM"),
            TileRow("Warriors at Suns", "10:00 PM"),
        ])} if has_preview else {}
        return [
            BoardTile(
                id="team",
                title="Team",
                shape="value",
                description="One team's last result and its next game",
                params=[
                    JarvisParameter(
                        "team", "string", required=True,
                        description="The team, e.g. 'Lakers' or 'New York Giants' (name the city when two teams share a name)",
                    ),
                ],
                refresh_seconds=600,
                **team_preview,
            ),
            BoardTile(
                id="scores",
                title="Today's games",
                shape="list",
                description="Today's games in one league, with the score or the start time",
                params=[
                    JarvisParameter(
                        "league", "string", required=True,
                        description="The league",
                        enum_values=list(LEAGUE_LABELS.values()),
                    ),
                ],
                refresh_seconds=120,
                **scores_preview,
            ),
        ]

    def tile_data(self, tile_id: str, params: dict[str, Any], request_info: RequestInformation):
        if ESPNSportsService is None:
            raise ValueError("ESPN sports service not available")
        if tile_id == "team":
            return self._team_tile(params["team"])
        if tile_id == "scores":
            return self._scores_tile(params["league"])
        raise ValueError(f"Unknown tile {tile_id!r}")

    def _team_tile(self, name: str):
        espn = ESPNSportsService()
        teams = espn.resolve_team(name.strip())
        if not teams:
            raise ValueError(f"No team called {name!r}")
        full_names = sorted({t.full_name for t in teams})
        if len(full_names) > 1:
            raise ValueError(f"{name!r} could be {' or '.join(full_names[:3])}: name the team in full")
        # A college name covers its football and basketball teams; the tile shows either.
        team = teams[0]
        today = date_type.today()
        days: dict[date_type, list] = {}

        def games_on(day: date_type) -> list:
            """(game, is the team at home) for the team's games on one day."""
            if day not in days:
                days[day] = []
                for t in teams:
                    for g in espn.get_scores(t.league, day.strftime("%Y%m%d"), strict=True):
                        if _team_in_side(t, g.home_team, g.home_display):
                            days[day].append((g, True))
                        elif _team_in_side(t, g.away_team, g.away_display):
                            days[day].append((g, False))
            return days[day]

        live = [(g, home) for g, home in games_on(today) if g.state == "in"]
        last = None
        if not live:
            for back in range(_TILE_LOOKBACK_DAYS + 1):
                finals = [(g, home) for g, home in games_on(today - timedelta(days=back)) if g.completed]
                if finals:
                    last = finals[-1]  # ESPN lists a day's games by start time
                    break
        nxt = None
        for ahead in range(_TILE_LOOKAHEAD_DAYS + 1):
            day = today + timedelta(days=ahead)
            pre = [(g, home) for g, home in games_on(day) if g.state == "pre"]
            if pre:
                nxt = (pre[0], day)
                break

        def versus(g, home: bool) -> str:
            away, home_name = _sides(g)
            return f"vs {away}" if home else f"at {home_name}"

        next_line = None
        if nxt:
            (g, home), day = nxt
            when = "Today" if day == today else day.strftime("%a")
            if g.start_time:
                when += " " + _clock(g.start_time)
            next_line = f"Next: {when} {versus(g, home)}"
        if live or last:
            g, home = (live or [last])[0]
            icon = _LEAGUE_ICONS.get(g.league.value)
            us, them = (g.home_score, g.away_score) if home else (g.away_score, g.home_score)
            score = f"{us if us is not None else 0}–{them if them is not None else 0}"
            if live:
                return ValueTile(value=score, label=team.full_name, icon=icon, detail=f"Live {versus(g, home)}")
            result = "T" if us == them else ("W" if (us or 0) > (them or 0) else "L")
            detail = " · ".join([versus(g, home)] + ([next_line] if next_line else []))
            return ValueTile(value=f"{result} {score}", label=team.full_name, icon=icon, detail=detail)
        if next_line:
            return ValueTile(value="—", label=team.full_name, icon=_LEAGUE_ICONS.get(nxt[0][0].league.value), detail=next_line)
        return TileNotice(f"No {team.full_name} games this past week or the next")

    def _scores_tile(self, label: str):
        league = next((League(v) for v, lbl in LEAGUE_LABELS.items() if lbl == label), None)
        if league is None:
            raise ValueError(f"Unknown league {label!r}")
        games = ESPNSportsService().get_scores(league, date_type.today().strftime("%Y%m%d"), strict=True)
        # Live games first, then those still to come, then finals; ESPN's order (start time) within each.
        games.sort(key=lambda g: {"in": 0, "pre": 1}.get(g.state, 2))
        rows = []
        for g in games:
            away, home = _sides(g)
            if g.state == "in" or g.completed:
                title = f"{away} {g.away_score or 0} at {home} {g.home_score or 0}"
                status = "Live" if g.state == "in" else "Final"
            else:
                title = f"{away} at {home}"
                if g.state == "pre":
                    status = _clock(g.start_time) if g.start_time else "Today"
                else:  # over without a result: STATUS_POSTPONED, STATUS_CANCELED
                    status = g.status.replace("STATUS_", "").replace("_", " ").capitalize()
            rows.append(TileRow(title, status))
        return ListTile(rows=rows, empty=f"No {label} games today")

    def generate_prompt_examples(self) -> List[CommandExample]:
        return [
            CommandExample(
                voice_command="How did the Giants do?",
                expected_parameters={"team_name": "Giants", "resolved_datetimes": [RelativeDateKeys.TODAY]},
                is_primary=True,
            ),
            CommandExample(
                voice_command="What time is the Nets game tonight?",
                expected_parameters={"team_name": "Nets", "resolved_datetimes": [RelativeDateKeys.TONIGHT]},
            ),
            CommandExample(
                voice_command="When do the Giants play next?",
                expected_parameters={"team_name": "Giants", "resolved_datetimes": [RelativeDateKeys.TODAY]},
            ),
            CommandExample(
                voice_command="Did the Lakers win last night?",
                expected_parameters={"team_name": "Lakers", "resolved_datetimes": [RelativeDateKeys.LAST_NIGHT]},
            ),
            CommandExample(
                voice_command="What's the Cowboys schedule this weekend?",
                expected_parameters={"team_name": "Cowboys", "resolved_datetimes": [RelativeDateKeys.THIS_WEEKEND]},
            ),
        ]

    def generate_adapter_examples(self) -> List[CommandExample]:
        today = [RelativeDateKeys.TODAY]
        yesterday = [RelativeDateKeys.YESTERDAY]
        tomorrow = [RelativeDateKeys.TOMORROW]
        last_night = [RelativeDateKeys.LAST_NIGHT]
        last_weekend = [RelativeDateKeys.LAST_WEEKEND]
        tonight = [RelativeDateKeys.TONIGHT]
        this_weekend = [RelativeDateKeys.THIS_WEEKEND]
        next_week = [RelativeDateKeys.NEXT_WEEK]

        return [
            CommandExample(voice_command="How did the Giants do?", expected_parameters={"team_name": "Giants", "resolved_datetimes": today}, is_primary=True),
            CommandExample(voice_command="How did the Cowboys do?", expected_parameters={"team_name": "Cowboys", "resolved_datetimes": today}),
            CommandExample(voice_command="How'd the Eagles do?", expected_parameters={"team_name": "Eagles", "resolved_datetimes": today}),
            CommandExample(voice_command="Did the Celtics win?", expected_parameters={"team_name": "Celtics", "resolved_datetimes": today}),
            CommandExample(voice_command="Lakers score?", expected_parameters={"team_name": "Lakers", "resolved_datetimes": today}),
            CommandExample(voice_command="How'd the Packers do last night?", expected_parameters={"team_name": "Packers", "resolved_datetimes": last_night}),
            CommandExample(voice_command="How did the Giants do yesterday?", expected_parameters={"team_name": "Giants", "resolved_datetimes": yesterday}),
            CommandExample(voice_command="How did the Ravens do last weekend?", expected_parameters={"team_name": "Ravens", "resolved_datetimes": last_weekend}),
            CommandExample(voice_command="What's the score of the Yankees game?", expected_parameters={"team_name": "Yankees", "resolved_datetimes": today}),
            CommandExample(voice_command="What was the score of the Mets game?", expected_parameters={"team_name": "Mets", "resolved_datetimes": today}),
            CommandExample(voice_command="How did the New York Giants do?", expected_parameters={"team_name": "New York Giants", "resolved_datetimes": today}),
            CommandExample(voice_command="Do the Nets play tonight?", expected_parameters={"team_name": "Nets", "resolved_datetimes": tonight}),
            CommandExample(voice_command="What time is the Nets game tonight?", expected_parameters={"team_name": "Nets", "resolved_datetimes": tonight}),
            CommandExample(voice_command="Is there a Yankees game today?", expected_parameters={"team_name": "Yankees", "resolved_datetimes": today}),
            CommandExample(voice_command="When do the Giants play next?", expected_parameters={"team_name": "Giants", "resolved_datetimes": today}),
            CommandExample(voice_command="When's the next Mets game?", expected_parameters={"team_name": "Mets", "resolved_datetimes": today}),
            CommandExample(voice_command="What time is the Giants game tomorrow?", expected_parameters={"team_name": "Giants", "resolved_datetimes": tomorrow}),
            CommandExample(voice_command="What's the Giants schedule this weekend?", expected_parameters={"team_name": "Giants", "resolved_datetimes": this_weekend}),
            CommandExample(voice_command="Upcoming Giants games", expected_parameters={"team_name": "Giants", "resolved_datetimes": today}),
            CommandExample(voice_command="When do the New York Giants play next?", expected_parameters={"team_name": "New York Giants", "resolved_datetimes": today}),
            CommandExample(voice_command="Show me the Panthers upcoming games for next week", expected_parameters={"team_name": "Panthers", "resolved_datetimes": next_week}),
        ]

    def validate_call(self, **kwargs: Any) -> list[ValidationResult]:
        results = super().validate_call(**kwargs)

        team_name: str = kwargs.get("team_name", "")
        if not team_name or not team_name.strip():
            results.append(ValidationResult(
                success=False,
                param_name="team_name",
                command_name=self.command_name,
                message=(
                    "team_name is empty. get_sports requires a specific team name "
                    "(e.g., 'Lakers', 'Giants', 'Yankees'). This query may be "
                    "better handled by a different tool."
                ),
            ))
            return results

        try:
            if ESPNSportsService is not None:
                espn_service = ESPNSportsService()
                teams = espn_service.resolve_team(team_name.strip())
                if not teams:
                    results.append(ValidationResult(
                        success=False,
                        param_name="team_name",
                        command_name=self.command_name,
                        message=(
                            f"'{team_name}' did not match any known sports team. "
                            "get_sports requires an actual team name "
                            "(e.g., 'Lakers', 'Giants', 'Yankees'). This query may be "
                            "better handled by a different tool."
                        ),
                    ))
        except Exception:
            pass

        return results

    def run(self, request_info: RequestInformation, **kwargs) -> CommandResponse:
        team_name: str | None = kwargs.get("team_name")
        resolved_datetimes: list[str] | None = kwargs.get("resolved_datetimes")
        voice_command: str = request_info.voice_command

        if not team_name:
            return CommandResponse.error_response(
                error_details="Missing team_name parameter",
                context_data={"voice_command": voice_command, "error": "Missing team name"},
            )

        if not resolved_datetimes:
            return CommandResponse.error_response(
                error_details="Missing resolved_datetimes parameter",
                context_data={"voice_command": voice_command, "team_name": team_name, "error": "Missing dates"},
            )

        if ESPNSportsService is None:
            return CommandResponse.error_response(
                error_details="ESPN sports service not available",
                context_data={"voice_command": voice_command, "team_name": team_name, "error": "ESPN service unavailable"},
            )

        try:
            espn_service = ESPNSportsService()
            teams = espn_service.resolve_team(team_name)

            if not teams:
                return CommandResponse.error_response(
                    error_details=f"No teams found for: {team_name}",
                    context_data={"voice_command": voice_command, "team_name": team_name, "teams_found": 0},
                )

            all_games: list = []
            dates_checked: list[str] = []

            for date_key in resolved_datetimes:
                espn_date = self._to_espn_date(date_key)
                dates_checked.append(date_key)
                for team in teams:
                    try:
                        team_games = espn_service.get_team_scores(team_name, espn_date)
                        all_games.extend(team_games)
                    except Exception:
                        continue

            seen_ids: set[str] = set()
            unique_games: list = []
            for game in all_games:
                if game.id not in seen_ids:
                    seen_ids.add(game.id)
                    unique_games.append(game)
            all_games = unique_games

            next_event = None
            if not all_games:
                next_event = self._find_next_event(teams, espn_service)

            if not all_games and not next_event:
                return CommandResponse.follow_up_response(
                    context_data={
                        "voice_command": voice_command,
                        "team_name": team_name,
                        "teams_resolved": [{"name": t.full_name, "league": t.league.value} for t in teams],
                        "games_found": 0,
                        "dates_checked": dates_checked,
                    },
                )

            games_data = self._format_games(all_games, team_name)

            context: dict[str, Any] = {
                "voice_command": voice_command,
                "team_name": team_name,
                "teams_resolved": [{"name": t.full_name, "league": t.league.value} for t in teams],
                "games_found": len(all_games),
                "games_data": games_data,
                "dates_checked": dates_checked,
            }

            if next_event:
                context["next_event"] = next_event
                context["games_found"] = 1

            return CommandResponse.follow_up_response(context_data=context)

        except Exception as e:
            return CommandResponse.error_response(
                error_details=str(e),
                context_data={"voice_command": voice_command, "team_name": team_name, "error": str(e)},
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _to_espn_date(date_key: str) -> str:
        """Convert a date key to ESPN YYYYMMDD format."""
        if not date_key:
            return datetime.now().strftime("%Y%m%d")

        if "T" in date_key:
            try:
                local_dt = convert_utc_to_local(date_key)
                if local_dt:
                    return local_dt.strftime("%Y%m%d")
            except Exception:
                pass
            try:
                normalized = date_key.replace("Z", "+00:00")
                dt = datetime.fromisoformat(normalized)
                return dt.strftime("%Y%m%d")
            except ValueError:
                pass

        if len(date_key) == 10 and date_key[4] == "-" and date_key[7] == "-":
            return date_key.replace("-", "")

        if len(date_key) == 8 and date_key.isdigit():
            return date_key

        return datetime.now().strftime("%Y%m%d")

    def _find_next_event(self, teams, espn_service) -> dict | None:
        """Scan forward up to 7 days to find the next game for these teams."""
        today = datetime.now()
        for day_offset in range(1, 8):
            check_date = today + timedelta(days=day_offset)
            date_str = check_date.strftime("%Y%m%d")

            for team in teams:
                try:
                    games = espn_service.get_team_scores(team.nickname, date_str)
                    if games:
                        game = games[0]
                        return {
                            "away_team": game.away_team,
                            "home_team": game.home_team,
                            "status": game.status,
                            "league": game.league.value.upper(),
                            "venue": game.venue,
                            "broadcast": game.broadcast,
                            "start_time": format_datetime_local(game.start_time, "%I:%M %p") if game.start_time else None,
                            "date": check_date.strftime("%A, %B %d"),
                            "date_iso": check_date.strftime("%Y-%m-%d"),
                            "days_from_now": day_offset,
                        }
                except Exception:
                    continue

        return None

    def _format_games(self, games: list, team_name: str) -> list[dict[str, Any]]:
        """Format Game objects into dicts for context_data."""
        formatted: list[dict[str, Any]] = []
        for game in games:
            is_home = team_name.lower() in game.home_team.lower()
            opponent = game.away_team if is_home else game.home_team

            entry: dict[str, Any] = {
                "opponent": opponent,
                "is_home": is_home,
                "home_team": game.home_team,
                "away_team": game.away_team,
                "home_score": game.home_score,
                "away_score": game.away_score,
                "status": game.status,
                "league": game.league.value.upper(),
                "venue": game.venue,
                "broadcast": game.broadcast,
                "date": game.start_time.strftime("%Y-%m-%d") if game.start_time else None,
            }
            if game.start_time:
                entry["start_time"] = format_datetime_local(game.start_time, "%I:%M %p")
            formatted.append(entry)

        return formatted
