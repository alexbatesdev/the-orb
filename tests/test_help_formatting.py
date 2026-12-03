import unittest

from discord.ext import commands

from wisest_wizard.cogs.items import ItemsCog
from wisest_wizard.help import WizardHelpCommand


class HelpFormattingTests(unittest.TestCase):
    def test_long_descriptions_keep_inline_code_balanced(self) -> None:
        help_command = WizardHelpCommand()
        help_command.add_indented_commands(
            list(ItemsCog.__cog_commands__), heading="Items:"
        )
        for page in help_command.paginator.pages:
            self.assertLessEqual(len(page), 2000)
            for line in page.splitlines():
                self.assertEqual(line.count("`") % 2, 0, line)
        self.assertIn("`give`", "\n".join(help_command.paginator.pages))

    def test_truncation_cannot_cut_command_name_markup(self) -> None:
        @commands.command(
            name="example",
            help="A long explanation with `inline code` " * 8,
        )
        async def example(ctx: commands.Context) -> None:
            pass

        help_command = WizardHelpCommand()
        help_command.add_indented_commands([example], heading="Example:")
        entry = help_command.paginator.pages[0].splitlines()[1]
        self.assertEqual(entry.count("`"), 2)
        self.assertTrue(entry.startswith("- `example` - "))
        self.assertTrue(entry.endswith("..."))

    def test_long_command_name_keeps_closing_backtick(self) -> None:
        @commands.command(name="x" * 80, help="Long command")
        async def example(ctx: commands.Context) -> None:
            pass

        help_command = WizardHelpCommand()
        help_command.add_indented_commands([example], heading="Example:")
        entry = help_command.paginator.pages[0].splitlines()[1]
        self.assertEqual(entry, f"- `{'x' * 80}`")
