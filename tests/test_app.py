import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

TEMP_DB = tempfile.mktemp(prefix="mystrix-ci-", suffix=".sqlite3")
os.environ["MYSTRIX_DB_PATH"] = TEMP_DB
os.environ["COACH_PASSWORD"] = "CI-coach-passphrase-48"

import app as myx


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class MystrixFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        myx.DB_PATH = TEMP_DB
        myx.LOGIN_FAILURES.clear()
        self.client = TestClient(TestServer(myx.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        Path(TEMP_DB).unlink(missing_ok=True)
        Path(TEMP_DB + "-wal").unlink(missing_ok=True)
        Path(TEMP_DB + "-shm").unlink(missing_ok=True)

    async def coach_login(self):
        response = await self.client.post(
            "/api/coach/login", json={"password": "CI-coach-passphrase-48"}
        )
        self.assertEqual(response.status, 200, await response.text())
        cookie = response.headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return response

    async def test_public_pages_and_health(self):
        health = await self.client.get("/healthz")
        self.assertEqual(health.status, 200)
        self.assertEqual(health.headers.get("X-Content-Type-Options"), "nosniff")
        state = await self.client.get("/api/state")
        payload = await state.json()
        self.assertEqual(payload["club"]["name"], "Mystrix FC")
        self.assertEqual(payload["tactics"]["formation"], "4-3-3")
        self.assertEqual(payload["players"], [])
        page = await self.client.get("/")
        self.assertEqual(page.status, 200)
        self.assertIn("MYSTRIX FC", await page.text())
        coach = await self.client.get("/coach")
        self.assertEqual(coach.status, 200)
        self.assertEqual(coach.headers.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertEqual(coach.headers.get("X-Frame-Options"), "DENY")

    async def test_application_requires_both_images_and_private_coach_review(self):
        form = FormData()
        form.add_field("display_name", "Rookie MYX")
        form.add_field("roblox_username", "rookie_myx_ci")
        form.add_field("discord_handle", "@rookie-ci")
        form.add_field("primary_position", "Atacante")
        form.add_field("secondary_position", "Meio-campo")
        form.add_field("preferred_foot", "Direito")
        form.add_field("preferred_number", "9")
        form.add_field("experience", "Atacante móvel")
        form.add_field("availability", "Sábado e domingo à tarde")
        form.add_field("motivation", "Quero jogar em equipe.")
        form.add_field("card_photo", PNG, filename="ovr.png", content_type="image/png")
        form.add_field("skin_photo", PNG, filename="skin.png", content_type="image/png")

        denied = await self.client.get("/api/coach/applications")
        self.assertEqual(denied.status, 401)

        submitted = await self.client.post("/api/applications", data=form)
        self.assertEqual(submitted.status, 201, await submitted.text())
        submission = await submitted.json()
        self.assertTrue(submission["protocol"].startswith("MYX-"))

        await self.coach_login()
        queue = await self.client.get("/api/coach/applications")
        self.assertEqual(queue.status, 200)
        applications = await queue.json()
        self.assertEqual(len(applications), 1)
        application = applications[0]
        card = await self.client.get(application["card_url"])
        skin = await self.client.get(application["skin_url"])
        self.assertEqual(card.status, 200)
        self.assertEqual(skin.status, 200)
        self.assertEqual(card.headers["Content-Type"], "image/png")

        approved = await self.client.post(
            "/api/coach/applications/" + str(application["id"]) + "/decision",
            json={"decision": "approved", "shirt_number": 9, "ovr": 84},
        )
        self.assertEqual(approved.status, 200, await approved.text())
        state = await self.client.get("/api/state")
        players = (await state.json())["players"]
        self.assertEqual(len(players), 1)
        self.assertEqual(players[0]["display_name"], "Rookie MYX")
        self.assertEqual(players[0]["ovr"], 84)
        self.assertIn("joined_at", players[0])
        self.assertTrue(players[0]["skin_url"].startswith("/media/player/"))
        self.assertNotIn("discord_handle", players[0])
        self.assertNotIn("experience", players[0])
        self.assertNotIn("motivation", players[0])

        invalid_update = await self.client.patch(
            "/api/coach/players/" + str(players[0]["id"]),
            json={"ovr": "oitenta"},
        )
        self.assertEqual(invalid_update.status, 400)
        valid_update = await self.client.patch(
            "/api/coach/players/" + str(players[0]["id"]),
            json={
                "ovr": 85, "shirt_number": 10, "goals": 125,
                "assists": 84, "matches_played": 210, "card_type": "Classic",
            },
        )
        self.assertEqual(valid_update.status, 200)
        updated_state = await (await self.client.get("/api/state")).json()
        updated_player = updated_state["players"][0]
        self.assertEqual(updated_player["club_id"], "MYX-000001")
        self.assertEqual(updated_player["goals"], 125)
        self.assertEqual(updated_player["assists"], 84)
        self.assertEqual(updated_player["matches_played"], 210)
        self.assertEqual(updated_player["card_type"], "Classic")
        self.assertEqual(updated_state["analytics"]["player_goals"], 125)
        self.assertEqual(updated_state["analytics"]["player_assists"], 84)

        public_skin = await self.client.get(players[0]["skin_url"])
        self.assertEqual(public_skin.status, 200)

        duplicate = FormData()
        for key, value in {
            "display_name":"Rookie MYX 2",
            "roblox_username":"ROOKIE_MYX_CI",
            "discord_handle":"@other",
            "primary_position":"Atacante",
            "preferred_foot":"Direito",
            "availability":"Sábado",
            "motivation":"Mais uma ficha.",
        }.items():
            duplicate.add_field(key, value)
        duplicate.add_field("card_photo", PNG, filename="ovr.png", content_type="image/png")
        duplicate.add_field("skin_photo", PNG, filename="skin.png", content_type="image/png")
        repeated = await self.client.post("/api/applications", data=duplicate)
        self.assertEqual(repeated.status, 409)

    async def test_public_player_career_shows_registered_matches_and_hides_private_notes(self):
        now = myx.utc_now()
        with myx.database() as conn:
            player_cursor = conn.execute(
                """INSERT INTO players
                   (display_name,roblox_username,primary_position,skin_data,skin_mime,joined_at)
                   VALUES(?,?,?,?,?,?)""",
                ("Career Player", "career_player_ci", "Atacante", PNG, "image/png", now),
            )
            player_id = int(player_cursor.lastrowid)
            match_cursor = conn.execute(
                """INSERT INTO matches
                   (opponent_name,status,score_for,score_against,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)""",
                ("Nexus United", "completed", 2, 1, now, now),
            )
            match_id = int(match_cursor.lastrowid)
            conn.execute(
                """INSERT INTO match_lineups
                   (match_id,team,player_id,player_name,position,starter)
                   VALUES(?,?,?,?,?,?)""",
                (match_id, "mystrix", player_id, "", "Atacante", 1),
            )
            conn.executemany(
                """INSERT INTO match_events
                   (match_id,player_id,event_type,minute,description,created_at)
                   VALUES(?,?,?,?,?,?)""",
                [
                    (match_id, player_id, "goal", 73, "Finalização", now),
                    (match_id, player_id, "note", 88, "Anotação interna do técnico", now),
                ],
            )

        response = await self.client.get(f"/api/players/{player_id}/career")
        self.assertEqual(response.status, 200, await response.text())
        career = await response.json()
        self.assertEqual(career["recorded_appearances"], 1)
        self.assertEqual(len(career["appearances"]), 1)
        self.assertEqual(career["appearances"][0]["opponent_name"], "Nexus United")
        self.assertEqual(career["appearances"][0]["score_for"], 2)
        self.assertEqual(len(career["events"]), 1)
        self.assertEqual(career["events"][0]["event_type"], "goal")
        self.assertNotIn("Anotação interna do técnico", str(career))

        with myx.database() as conn:
            conn.execute("UPDATE players SET status='inactive' WHERE id=?", (player_id,))
        hidden_profile = await self.client.get(f"/api/players/{player_id}/career")
        self.assertEqual(hidden_profile.status, 404)

    async def test_myx_reserves_preserves_player_and_excludes_them_from_active_tools(self):
        now = myx.utc_now()
        with myx.database() as conn:
            player_cursor = conn.execute(
                """INSERT INTO players
                   (display_name,roblox_username,primary_position,shirt_number,ovr,
                    skin_data,skin_mime,joined_at,goals,assists,matches_played)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                ("Reserve Player", "reserve_player_ci", "Atacante", 10, 88,
                 PNG, "image/png", now, 12, 4, 20),
            )
            player_id = int(player_cursor.lastrowid)
            match_cursor = conn.execute(
                """INSERT INTO matches
                   (opponent_name,status,created_at,updated_at)
                   VALUES(?,?,?,?)""",
                ("Nexus United", "scheduled", now, now),
            )
            match_id = int(match_cursor.lastrowid)

        await self.coach_login()
        moved = await self.client.patch(
            f"/api/coach/players/{player_id}", json={"status": "reserve"}
        )
        self.assertEqual(moved.status, 200, await moved.text())

        coach_squad = await (await self.client.get("/api/coach/squad")).json()
        reserved = next(player for player in coach_squad if player["id"] == player_id)
        self.assertEqual(reserved["status"], "reserve")
        self.assertEqual(reserved["ovr"], 88)
        self.assertEqual(reserved["goals"], 12)
        self.assertEqual(reserved["assists"], 4)
        self.assertEqual(reserved["matches_played"], 20)

        public_state = await (await self.client.get("/api/state")).json()
        self.assertFalse(any(player["id"] == player_id for player in public_state["players"]))
        public_skin = await self.client.get(f"/media/player/{player_id}")
        self.assertEqual(public_skin.status, 200)  # coach preview remains available
        self.assertEqual(public_skin.headers.get("Cache-Control"), "private, no-store")
        public_career = await self.client.get(f"/api/players/{player_id}/career")
        self.assertEqual(public_career.status, 404)

        tactical_update = await self.client.post(
            "/api/coach/tactics",
            json={"formation":"4-3-3","positions":[{"id":player_id,"x":50,"y":50}],"annotations":[]},
        )
        self.assertEqual(tactical_update.status, 400)

        event_update = await self.client.put(
            f"/api/coach/matches/{match_id}/details",
            json={"events":[{"player_id":player_id,"event_type":"goal","minute":20}],"lineups":[]},
        )
        self.assertEqual(event_update.status, 400)
        lineup_update = await self.client.put(
            f"/api/coach/matches/{match_id}/details",
            json={"events":[],"lineups":[{"team":"mystrix","player_id":player_id,"position":"Atacante","starter":True}]},
        )
        self.assertEqual(lineup_update.status, 400)

        promoted = await self.client.patch(
            f"/api/coach/players/{player_id}", json={"status": "active"}
        )
        self.assertEqual(promoted.status, 200, await promoted.text())
        public_state = await (await self.client.get("/api/state")).json()
        restored = next(player for player in public_state["players"] if player["id"] == player_id)
        self.assertEqual(restored["ovr"], 88)
        self.assertEqual(restored["goals"], 12)
        self.assertEqual(restored["assists"], 4)
        self.assertEqual(restored["matches_played"], 20)
        self.assertEqual((await self.client.get(f"/media/player/{player_id}")).status, 200)

        invalid_status = await self.client.patch(
            f"/api/coach/players/{player_id}", json={"status": "deleted"}
        )
        self.assertEqual(invalid_status.status, 400)

    async def test_tactical_board_is_coach_only_and_publicly_synced(self):
        denied = await self.client.post(
            "/api/coach/tactics",
            json={"formation":"4-4-2","is_live":True,"positions":[]},
        )
        self.assertEqual(denied.status, 401)
        await self.coach_login()
        annotations = [
            {"tool":"arrow","x1":22,"y1":35,"x2":48,"y2":52,"color":"#13c8f4"},
            {"tool":"zone","x1":55,"y1":20,"x2":84,"y2":43,"color":"#38d79b"},
            {"tool":"text","x1":50,"y1":50,"x2":50,"y2":50,"color":"#ffffff","label":"PRESSING"},
        ]
        response = await self.client.post(
            "/api/coach/tactics",
            json={"formation":"4-2-3-1","is_live":True,"positions":[],"annotations":annotations},
        )
        self.assertEqual(response.status, 200, await response.text())
        saved_board = await self.client.get("/api/coach/tactics")
        self.assertEqual(saved_board.status, 200)
        board_data = await saved_board.json()
        self.assertEqual(len(board_data["annotations"]), 3)
        self.assertEqual(board_data["annotations"][0]["tool"], "arrow")
        self.assertEqual(board_data["annotations"][2]["label"], "PRESSING")
        invalid_annotations = await self.client.post(
            "/api/coach/tactics",
            json={"formation":"4-3-3","positions":[],"annotations":[
                {"tool":"arrow","x1":-2,"y1":20,"x2":30,"y2":40,"color":"#13c8f4"}
            ]},
        )
        self.assertEqual(invalid_annotations.status, 400)
        state = await self.client.get("/api/state")
        data = await state.json()
        self.assertEqual(data["tactics"]["formation"], "4-2-3-1")
        self.assertTrue(data["tactics"]["is_live"])

    async def test_match_center_creates_public_fixtures_and_results(self):
        denied = await self.client.get("/api/coach/matches")
        self.assertEqual(denied.status, 401)
        await self.coach_login()

        form = FormData()
        form.add_field("opponent_name", "Nexus United")
        form.add_field("match_date", "2026-12-20")
        form.add_field("competition", "Copa Mystrix")
        form.add_field("venue", "Arena Azul")
        form.add_field("status", "scheduled")
        form.add_field("opponent_photo", PNG, filename="nexus.png", content_type="image/png")

        created = await self.client.post("/api/coach/matches", data=form)
        self.assertEqual(created.status, 201, await created.text())
        match_id = (await created.json())["id"]

        coach_list = await self.client.get("/api/coach/matches")
        self.assertEqual(coach_list.status, 200)
        matches = await coach_list.json()
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["opponent_name"], "Nexus United")
        self.assertEqual(matches[0]["status"], "scheduled")
        self.assertTrue(matches[0]["opponent_image_url"].startswith("/media/opponent/"))

        state_response = await self.client.get("/api/state")
        state = await state_response.json()
        self.assertEqual(len(state["matches"]["upcoming"]), 1)
        self.assertEqual(state["matches"]["upcoming"][0]["opponent_name"], "Nexus United")
        self.assertEqual(state["matches"]["recent"], [])

        image_response = await self.client.get(matches[0]["opponent_image_url"])
        self.assertEqual(image_response.status, 200)
        self.assertEqual(image_response.headers["Content-Type"], "image/png")

        invalid_score = await self.client.patch(
            f"/api/coach/matches/{match_id}",
            json={"status": "completed", "score_for": 2},
        )
        self.assertEqual(invalid_score.status, 400)

        final = await self.client.patch(
            f"/api/coach/matches/{match_id}",
            json={"status": "completed", "score_for": 3, "score_against": 1},
        )
        self.assertEqual(final.status, 200, await final.text())

        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["matches"]["upcoming"], [])
        self.assertEqual(len(state["matches"]["recent"]), 1)
        self.assertEqual(state["matches"]["recent"][0]["score_for"], 3)
        self.assertEqual(state["matches"]["recent"][0]["score_against"], 1)

        deleted = await self.client.delete(f"/api/coach/matches/{match_id}")
        self.assertEqual(deleted.status, 200)
        state = await (await self.client.get("/api/state")).json()
        self.assertEqual(state["matches"]["recent"], [])

    async def test_trophy_gallery_is_coach_managed_and_public(self):
        denied = await self.client.get("/api/coach/trophies")
        self.assertEqual(denied.status, 401)
        await self.coach_login()

        form = FormData()
        form.add_field("name", "Copa Mystrix")
        form.add_field("competition", "Liga Independente")
        form.add_field("season", "2026")
        form.add_field("placement", "champion")
        form.add_field("description", "Primeiro título oficial do clube.")
        form.add_field("trophy_photo", PNG, filename="trophy.png", content_type="image/png")

        created = await self.client.post("/api/coach/trophies", data=form)
        self.assertEqual(created.status, 201, await created.text())
        trophy_id = (await created.json())["id"]

        public = await (await self.client.get("/api/state")).json()
        self.assertEqual(len(public["trophies"]), 1)
        trophy = public["trophies"][0]
        self.assertEqual(trophy["name"], "Copa Mystrix")
        self.assertEqual(trophy["placement"], "champion")
        self.assertTrue(trophy["image_url"].startswith("/media/trophy/"))
        self.assertEqual(public["stats"]["trophies"], 1)

        image = await self.client.get(trophy["image_url"])
        self.assertEqual(image.status, 200)
        self.assertEqual(image.headers["Content-Type"], "image/png")

        invalid = await self.client.patch(
            f"/api/coach/trophies/{trophy_id}",
            json={"placement": "invented"},
        )
        self.assertEqual(invalid.status, 400)

        updated = await self.client.patch(
            f"/api/coach/trophies/{trophy_id}",
            json={"name": "Copa Mystrix 2026", "placement": "runner_up"},
        )
        self.assertEqual(updated.status, 200)
        public = await (await self.client.get("/api/state")).json()
        self.assertEqual(public["trophies"][0]["name"], "Copa Mystrix 2026")
        self.assertEqual(public["trophies"][0]["placement"], "runner_up")

        deleted = await self.client.delete(f"/api/coach/trophies/{trophy_id}")
        self.assertEqual(deleted.status, 200)
        public = await (await self.client.get("/api/state")).json()
        self.assertEqual(public["trophies"], [])

    async def test_myx_legends_preserve_snapshots_and_are_coach_managed(self):
        now = myx.utc_now()
        with myx.database() as conn:
            first = conn.execute(
                """INSERT INTO players
                   (display_name,roblox_username,primary_position,card_type,ovr,status,
                    skin_data,skin_mime,joined_at,goals,assists,matches_played,shirt_number)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("Legend One", "legend_one_ci", "Atacante", "Elite", 91, "reserve",
                 PNG, "image/png", now, 41, 22, 55, 10),
            )
            first_id = int(first.lastrowid)
            second = conn.execute(
                """INSERT INTO players
                   (display_name,roblox_username,primary_position,card_type,ovr,status,
                    skin_data,skin_mime,joined_at,goals,assists,matches_played,shirt_number)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("Legend Two", "legend_two_ci", "Meio-campo", "Legend", 94, "inactive",
                 PNG, "image/png", now, 18, 37, 62, 8),
            )
            second_id = int(second.lastrowid)

        denied = await self.client.get("/api/coach/legends")
        self.assertEqual(denied.status, 401)
        denied_create = await self.client.post(
            "/api/coach/legends",
            json={"player_id": first_id, "inducted_season": "2026", "legacy_title": "Ídolo"},
        )
        self.assertEqual(denied_create.status, 401)

        await self.coach_login()
        first_created = await self.client.post(
            "/api/coach/legends",
            json={
                "player_id": first_id, "inducted_season": "2025",
                "legacy_title": "Artilheiro histórico", "achievements": "41 gols e 22 assistências",
                "story": "Decisivo na campanha que marcou a história do clube.", "featured": True,
            },
        )
        self.assertEqual(first_created.status, 201, await first_created.text())
        first_legend_id = (await first_created.json())["id"]

        duplicate = await self.client.post(
            "/api/coach/legends",
            json={"player_id": first_id, "inducted_season": "2026", "legacy_title": "Outra homenagem"},
        )
        self.assertEqual(duplicate.status, 409)

        second_created = await self.client.post(
            "/api/coach/legends",
            json={
                "player_id": second_id, "inducted_season": "2026",
                "legacy_title": "Maestro MYX", "achievements": "37 assistências",
                "story": "Referência técnica da equipe.", "featured": True,
            },
        )
        self.assertEqual(second_created.status, 201, await second_created.text())
        second_legend_id = (await second_created.json())["id"]

        public = await (await self.client.get("/api/state")).json()
        self.assertEqual(len(public["legends"]), 2)
        self.assertEqual(public["stats"]["legends"], 2)
        self.assertEqual(public["legends"][0]["id"], second_legend_id)
        self.assertTrue(public["legends"][0]["featured"])
        self.assertFalse(next(x for x in public["legends"] if x["id"] == first_legend_id)["featured"])
        self.assertNotIn("roblox_username", str(public["legends"]))

        portrait = await self.client.get(f"/media/legend/{first_legend_id}")
        self.assertEqual(portrait.status, 200)
        self.assertEqual(portrait.headers["Content-Type"], "image/png")
        self.assertEqual(await portrait.read(), PNG)

        with myx.database() as conn:
            conn.execute("UPDATE players SET status='inactive',goals=0,ovr=50 WHERE id=?", (first_id,))
        coach_list = await (await self.client.get("/api/coach/legends")).json()
        snapshot = next(x for x in coach_list if x["id"] == first_legend_id)
        self.assertEqual(snapshot["display_name"], "Legend One")
        self.assertEqual(snapshot["ovr"], 91)
        self.assertEqual(snapshot["goals"], 41)
        self.assertEqual(snapshot["assists"], 22)
        self.assertEqual(snapshot["matches_played"], 55)
        self.assertEqual(snapshot["player_id"], first_id)

        updated = await self.client.patch(
            f"/api/coach/legends/{first_legend_id}",
            json={"legacy_title": "Lenda eterna", "inducted_season": "2024", "story": "História atualizada."},
        )
        self.assertEqual(updated.status, 200)
        invalid = await self.client.patch(
            f"/api/coach/legends/{first_legend_id}", json={"featured": "yes"}
        )
        self.assertEqual(invalid.status, 400)

        deleted = await self.client.delete(f"/api/coach/legends/{first_legend_id}")
        self.assertEqual(deleted.status, 200)
        missing_portrait = await self.client.get(f"/media/legend/{first_legend_id}")
        self.assertEqual(missing_portrait.status, 404)
        public_after = await (await self.client.get("/api/state")).json()
        self.assertEqual([x["id"] for x in public_after["legends"]], [second_legend_id])
        with myx.database() as conn:
            preserved_player = conn.execute("SELECT display_name,status FROM players WHERE id=?", (first_id,)).fetchone()
        self.assertEqual(preserved_player["display_name"], "Legend One")
        self.assertEqual(preserved_player["status"], "inactive")

    async def test_coach_login_rate_limits_repeated_failures(self):
        for _ in range(5):
            response = await self.client.post(
                "/api/coach/login", json={"password": "wrong-password"}
            )
            self.assertEqual(response.status, 401)
        blocked = await self.client.post(
            "/api/coach/login", json={"password": "CI-coach-passphrase-48"}
        )
        self.assertEqual(blocked.status, 429)
        self.assertGreater(int(blocked.headers.get("Retry-After", "0")), 0)

    async def test_invalid_image_is_rejected(self):
        form = FormData()
        fields = {
            "display_name":"Wrong Image",
            "roblox_username":"wrong-image-ci",
            "discord_handle":"@test",
            "primary_position":"Defensor",
            "preferred_foot":"Esquerdo",
            "availability":"Domingo",
            "motivation":"Quero testar.",
        }
        for key,value in fields.items():
            form.add_field(key,value)
        form.add_field("card_photo",b"<html>not an image</html>",filename="bad.png",content_type="image/png")
        form.add_field("skin_photo",PNG,filename="skin.png",content_type="image/png")
        response = await self.client.post("/api/applications",data=form)
        self.assertEqual(response.status, 400)


if __name__ == "__main__":
    unittest.main()
