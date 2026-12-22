"""The top of the ``tisney`` command. The commands themselves are in :mod:`tisney_cli.commands`.

Nothing here reads a ``.env`` file: a file that came with someone else's code must not be able to say where your API
key is sent.
"""

from __future__ import annotations

import click

from tisney_cli.commands import SUBMISSION_COMMANDS

EXAMPLES = """\b
Examples:
  tisney upload reference_agent --dry-run
  tisney upload reference_agent --payment-ref <reference> --url https://<platform address>
  tisney status <submission-id> --wait
"""


@click.group(
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
    invoke_without_command=True,
    epilog=EXAMPLES,
)
@click.version_option(package_name="tisney-miner")
@click.pass_context
def cli(context: click.Context) -> None:
    """Submit agents to the Tisney platform and follow them."""
    if context.invoked_subcommand is None:
        click.echo(context.get_help())


for command in SUBMISSION_COMMANDS:
    cli.add_command(command)
