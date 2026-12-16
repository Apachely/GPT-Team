import unittest
from sqlalchemy import select
import test_agent_portal as fixtures
from app.models import Team
from app.services.team import team_service


class TeamHistoryVisibilityTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.AgentPortalRouteTests.asyncSetUp
    asyncTearDown = fixtures.AgentPortalRouteTests.asyncTearDown

    async def test_deleted_team_is_hidden_even_with_explicit_filter_but_row_is_preserved(self):
        async with self.Session() as db:
            row = Team(email="historical@example.test", team_name="historical", status="deleted",
                       access_token_encrypted="synthetic-no-use", pool_type="normal")
            db.add(row)
            await db.commit()
            team_id = row.id
            for status in (None, "deleted"):
                result = await team_service.get_all_teams(db, status=status)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["total"], 0)
                self.assertEqual(result["teams"], [])
            self.assertEqual((await db.get(Team, team_id)).status, "deleted")
