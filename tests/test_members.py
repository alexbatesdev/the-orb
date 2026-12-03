import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from wisest_wizard.members import MemberLookupError, find_member


def member(user_id: int, name: str, display_name: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, name=name, display_name=display_name or name)


class MemberLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.members = [member(1, "wrlnoa"), member(2, "wrlnoalong")]
        self.guild = SimpleNamespace(
            chunked=False,
            chunk=AsyncMock(),
            members=self.members,
            get_member=lambda member_id: next(
                (person for person in self.members if person.id == member_id), None
            ),
        )

    async def test_case_insensitive_prefix_and_substring_prefer_closest(self) -> None:
        self.assertEqual((await find_member(self.guild, "WRL")).id, 1)
        self.assertEqual((await find_member(self.guild, "NoA")).id, 1)
        self.guild.chunk.assert_awaited_with(cache=True)

    async def test_exact_and_closer_display_names_win(self) -> None:
        self.members.append(member(3, "different", "wrlx"))
        self.assertEqual((await find_member(self.guild, "wrl")).id, 3)
        self.members.append(member(4, "WRL"))
        self.assertEqual((await find_member(self.guild, "wrl")).id, 4)

    async def test_mention_and_allowed_id_bypass_matching(self) -> None:
        self.assertEqual((await find_member(self.guild, "<@!2>")).id, 2)
        self.assertEqual((await find_member(self.guild, "2", allow_id=True)).id, 2)
        with self.assertRaisesRegex(MemberLookupError, "name_not_found"):
            await find_member(self.guild, "2")
        with self.assertRaisesRegex(MemberLookupError, "id_not_found"):
            await find_member(self.guild, "<@99>")

    async def test_duplicate_exact_names_choose_one_member(self) -> None:
        self.members.append(member(3, "wrlnoa"))
        with patch("wisest_wizard.members.random.choice", return_value=self.members[2]) as choice:
            self.assertEqual((await find_member(self.guild, "wrlnoa")).id, 3)
        choice.assert_called_once_with([self.members[0], self.members[2]])

    async def test_empty_and_nonmatching_names_are_rejected(self) -> None:
        for query in ("", "  ", "wrlnob"):
            with self.subTest(query=query):
                with self.assertRaisesRegex(MemberLookupError, "name_not_found"):
                    await find_member(self.guild, query)
