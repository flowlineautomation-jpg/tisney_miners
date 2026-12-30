"""``tisney submit``, run as a miner runs it: a wallet on disk, a stand-in platform, a stand-in node and a ``btcli`` that only
pretends. What matters most: no payment before every check, no upload before a confirmed payment, and never two payments."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from bittensor_wallet import Keypair, Wallet
from click.testing import CliRunner, Result

import tisney_cli.payment as payment_module
import tisney_cli.submit as submit_module
from tests.cli.test_commands import KEY, OTHER_KEY, REJECTION, SUBMISSION, Stub, accepted
from tisney_cli import cli
from tisney_cli.payment import Chain, ChainUnavailable, Ledger, PaymentError, Record, Transfer, canonical_reference

FEE = 10_000_000_000
OWNER = Keypair.create_from_uri("//Owner").ss58_address
NOT_FOUND = (200, {"usable": False, "reason": "not_found", "message": "No such payment."})
USABLE = (200, {"usable": True, "amount_alpha_rao": FEE, "message": "The payment is confirmed."})
PENDING = (200, {"usable": False, "reason": "pending", "message": "Not confirmed yet."})
NO_CREDITS = (200, {"credits": []})
ACCEPTED = (201, accepted())

FAKE_BTCLI = """#!{python}
import json, os, sys
home = {home!r}
plan = json.load(open(home + "/btcli.json"))
args = sys.argv[1:]
option = lambda name: args[args.index(name) + 1] if name in args else None
kind = "pay" if "--yes" in args else "plan" if "--dry-run" in args else args[2]
with open(home + "/calls.jsonl", "a") as log:
    names = [n for n in os.environ if n.startswith(("TISNEY", "BT"))]
    log.write(json.dumps({{"kind": kind, "args": args, "env": names, "config": os.environ.get("BTCLI_CONFIG")}}) + "\\n")
if kind == "show":
    print(json.dumps({{"netuid": 139, "owner_coldkey": plan["owner"]}}))
elif kind == "list":
    print(json.dumps([{{"netuid": 62, "hotkey": plan["hotkey"], "available_amount": 99.0}},
                      {{"netuid": 139, "hotkey": plan["hotkey"], "available_amount": plan["balance"]}}]))
elif kind == "plan":
    print(json.dumps({{"op": "transfer_stake", "ok": True, "shielded": False, "signer_address": plan["coldkey"],
        "fee_tao": 0.0001, "args": {{"dest_coldkey_ss58": option("--dest-coldkey"), "hotkey_ss58": option("--hotkey"),
        "origin_netuid": 139, "dest_netuid": 139, "amount_alpha": option("--amount-alpha"), "dest_hotkey_ss58": None}},
        **plan["plan"]}}))
elif sum('"kind": "pay"' in line for line in open(home + "/calls.jsonl")) <= plan["offline"]:
    sys.stderr.write(plan["prompt"] + json.dumps({{"error": "could not reach finney: no name", "help": "retry"}}, indent=2))
    sys.exit(1)
else:
    sys.stderr.write(plan["stderr"])
    sys.stdout.write(plan["stdout"])
    sys.exit(plan["exit"])
"""


class Node:
    """A chain node: ``blocks`` maps a height to its encoded extrinsics."""

    def __init__(self) -> None:
        self.head, self.final, self.down, self.pruned = 1000, 1010, False, False
        self.sent: list[int] = []  # the blocks that were read in full
        self.blocks: dict[int, list[bytes]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        calls = json.loads(request.content)
        if self.pruned and calls[0]["method"] == "state_getStorage":
            return httpx.Response(200, json=[{"id": c["id"], "error": {"message": "State discarded"}} for c in calls])
        return httpx.Response(200, json=[{"id": c["id"], "result": self.answer(c)} for c in calls])

    def answer(self, call: dict[str, Any]) -> Any:
        method, params = call["method"], call["params"]
        if method == "chain_getHeader":
            return {"number": hex(self.final if params else self.head)}
        if method == "chain_getFinalizedHead":
            return "0xfinal"
        if method == "chain_getBlockHash":
            return f"0x{params[0]:x}"
        if method == "state_getStorage":
            key, height = bytes.fromhex(params[0][-64:]), int(params[1], 16)
            signed = [e for number, held in self.blocks.items() if number <= height for e in held if key in e[:40]]
            return "0x" + len(signed).to_bytes(4, "little").hex() + "00" * 76 if signed else None
        self.sent.append(int(params[0], 16))
        return {"block": {"extrinsics": ["0x" + e.hex() for e in self.blocks.get(self.sent[-1], [b"\x04timestamp"])]}}


def public(address: str) -> bytes:
    return bytes(Keypair(ss58_address=address).public_key)


def extrinsic(coldkey: str, hotkey: str, *, owner: str = OWNER, rao: int = FEE, netuid: int = 139) -> bytes:
    """The bytes of a signed transfer_stake as the chain holds them (layout read from the live runtime, 2026-12-28)."""
    signed = b"\x51\x02\x84\x00" + public(coldkey) + b"\x01" + b"\x07" * 64 + b"\x15\x03\x04\x00\x00"
    subnet = netuid.to_bytes(2, "little")
    return signed + b"\x07\x56" + public(owner) + public(hotkey) + subnet + subnet + rao.to_bytes(8, "little")


class World:
    def __init__(self, home: Path, wallets: Path, stub: Stub) -> None:
        self.home, self.wallets, self.stub, self.node = home, wallets, stub, Node()
        wallet = Wallet(name="w", hotkey="h", path=str(wallets))
        self.coldkey, self.hotkey = wallet.coldkeypub.ss58_address, wallet.hotkey.ss58_address
        self.btcli = {
            **{"owner": OWNER, "coldkey": self.coldkey, "hotkey": self.hotkey, "balance": 12.314967217, "plan": {}},
            **{
                "offline": 0,
                "prompt": "",
                "stderr": "",
                "exit": 0,
                "stdout": json.dumps({"success": True, "extrinsic_id": "1005-0002"}),
            },
        }
        self.ledger = Ledger(self.hotkey, home / ".tisney" / "payments")
        self.node.blocks[1005] = [b"\x04a", b"\x04b", extrinsic(self.coldkey, self.hotkey)]

    def ready(self, **changes: Any) -> tuple[int, dict[str, Any]]:
        round_ = {"uploads_open": True, "closes_at": "2026-12-29T00:00:00Z"}
        return 200, {"eligible": True, "fee_alpha_rao": FEE, "cooldown_hours": 12, "round": round_, **changes}

    def calls(self, kind: str) -> list[dict[str, Any]]:
        log = self.home / "calls.jsonl"
        lines = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [line for line in lines if line["kind"] == kind]

    def uploads(self) -> list[Any]:
        return [r for r in self.stub.received if r.method == "POST"]

    def run(self, path: Path | None, *args: str, key: str = KEY, input: str | None = "y\n") -> Result:
        (self.home / "btcli.json").write_text(json.dumps(self.btcli))
        options = ["--url", self.stub.url, "--wallet", "w", "--hotkey", "h", "--wallet-path", str(self.wallets)]
        named = [] if path is None else [str(path)]
        return CliRunner().invoke(cli, ["submit", *named, *args, *options], env={"TISNEY_API_KEY": key}, input=input)


@pytest.fixture(scope="module")
def paying_wallets(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("wallets")
    wallet = Wallet(name="w", hotkey="h", path=str(path))
    wallet.create_new_coldkey(use_password=False, overwrite=True, suppress=True)
    wallet.create_new_hotkey(use_password=False, overwrite=True, suppress=True)
    return path


@pytest.fixture
def world(tmp_path: Path, paying_wallets: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    program = home / "bin" / "btcli"
    program.write_text(FAKE_BTCLI.format(python=sys.executable, home=str(home)))
    program.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home / 'bin'}{os.pathsep}{os.environ['PATH']}")
    stub = Stub()
    made = World(home, paying_wallets, stub)
    monkeypatch.setattr(submit_module, "Chain", lambda: Chain(httpx.Client(transport=httpx.MockTransport(made.node))))
    monkeypatch.setattr(submit_module, "CONFIRM_PAUSE", 0)
    monkeypatch.setattr(payment_module.time, "sleep", lambda _: None)
    yield made
    stub.close()


@pytest.fixture
def agent(tmp_path: Path) -> Path:
    folder = tmp_path / "agent"
    folder.mkdir()
    (folder / "agent_manifest.yaml").write_text("agent: {}\n")
    (folder / "Dockerfile").write_text("FROM scratch\n")
    return folder


# ------------------------------------------------------------------------------------------ the whole way
def test_it_pays_ten_alpha_to_the_owner_confirms_the_reference_and_uploads_with_it(world: World, agent: Path) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, PENDING, USABLE, ACCEPTED]

    result = world.run(agent)

    assert result.exit_code == 0, result.output
    (paid,) = world.calls("pay")
    option = {name: paid["args"][i + 1] for i, name in enumerate(paid["args"][:-1]) if name.startswith("-")}
    assert option["--dest-coldkey"] == OWNER and option["--hotkey"] == world.hotkey
    assert option["--amount-alpha"] == "10.000000000" and option["--origin-netuid"] == option["--dest-netuid"] == "139"
    assert "--no-mev-shield" in paid["args"] and option["--network"] == "finney"
    (upload,) = world.uploads()
    assert upload.form()["payment_ref"] == b"1005:2" and upload.form()["api_key"] == KEY.encode()
    assert [r.path for r in world.stub.received[3:5]] == ["/v1/payments/1005:2"] * 2
    for wanted in ("size: ok", "api key: present, OpenRouter", "final: 1005:2", "1005:2: CONFIRMED", OWNER, SUBMISSION):
        assert wanted in result.output, wanted
    assert KEY not in result.output
    record = world.ledger.read()
    assert record is not None and (record.state, record.submission) == ("used", SUBMISSION)
    assert stat.S_IMODE(world.ledger.path.stat().st_mode) == 0o600


def test_btcli_never_gets_the_api_key_or_the_miners_own_settings(world: World, agent: Path, monkeypatch) -> None:
    monkeypatch.setenv("BT_PROXY_FOR", "someone")
    monkeypatch.setenv("BT_WALLET_PASSWORD", "pw")
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]

    assert world.run(agent).exit_code == 0

    for kind in ("show", "list", "plan", "pay"):
        (call,) = world.calls(kind)
        assert KEY not in " ".join(call["args"]) and call["config"] == os.devnull
        assert sorted(call["env"]) == ["BTCLI_CONFIG", "BT_WALLET_PASSWORD"]


def test_a_second_submit_after_a_used_payment_pays_again(world: World, agent: Path) -> None:
    for _ in range(2):
        world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
        assert world.run(agent).exit_code == 0
    assert len(world.calls("pay")) == 2


# ------------------------------------------------------------------------------------------ nothing is paid when a check fails
def test_a_dry_run_and_a_no_pay_nothing(world: World, agent: Path) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    dry = world.run(agent, "--dry-run")
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    refused = world.run(agent, input="n\n")

    assert dry.exit_code == 0 and "nothing was paid or uploaded" in dry.output
    assert refused.exit_code == 1 and "cannot be undone" in refused.output
    assert world.calls("pay") == [] and world.uploads() == [] and world.ledger.read() is None


@pytest.mark.parametrize(
    ("key", "wanted"),
    [("", "API key"), ("sk-ant-" + "1" * 50, "not an OpenRouter"), ("   ", "API key is empty")],
)
def test_a_missing_or_foreign_api_key_stops_it_first(
    world: World, agent: Path, monkeypatch, key: str, wanted: str
) -> None:
    monkeypatch.setattr("getpass.getpass", lambda *_: "")
    result = world.run(agent, key=key)
    assert result.exit_code != 0 and wanted in result.output
    assert world.stub.received == [] and world.calls("pay") == []


def test_the_agents_path_can_be_given_by_name(world: World, agent: Path, monkeypatch) -> None:
    monkeypatch.chdir(agent.parent)
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
    result = world.run(None, "--agent-path", agent.name)

    assert result.exit_code == 0, result.output
    assert f"agent: {agent.resolve()}\n" in result.output and len(world.uploads()) == 1


def test_the_agent_must_be_named_once_and_exist(world: World, agent: Path) -> None:
    for path, args, wanted in (
        (None, (), "Give the agent to submit: --agent-path"),
        (agent, ("--agent-path", str(agent)), "Give the agent once"),
        (None, ("--agent-path", str(agent / "no-such")), "does not exist"),
    ):
        result = world.run(path, *args)
        assert result.exit_code == 2 and wanted in result.output, result.output
    assert world.stub.received == [] and world.calls("pay") == []


@pytest.mark.parametrize("option", ["--api-key", "--api_key"])
@pytest.mark.parametrize("in_the_environment", ["", OTHER_KEY])
def test_the_api_key_can_be_given_in_the_command(
    world: World, agent: Path, option: str, in_the_environment: str
) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
    result = world.run(agent, option, KEY, key=in_the_environment)

    assert result.exit_code == 0, result.output
    assert world.uploads()[0].form()["api_key"] == KEY.encode()
    assert "--api_key is visible" in result.output and KEY not in result.output
    for kind in ("show", "list", "plan", "pay"):
        assert KEY not in json.dumps(world.calls(kind))
    assert KEY not in world.ledger.path.read_text()


@pytest.mark.parametrize(("given", "wanted"), [("", "API key is empty"), ("sk-ant-1", "not an OpenRouter")])
def test_a_bad_api_key_in_the_command_is_not_replaced_by_the_environments(
    world: World, agent: Path, given: str, wanted: str
) -> None:
    result = world.run(agent, "--api-key", given)
    assert result.exit_code != 0 and wanted in result.output
    assert world.stub.received == [] and world.calls("pay") == []


def test_a_package_that_is_too_large_or_incomplete_stops_it_first(world: World, agent: Path, monkeypatch) -> None:
    monkeypatch.setattr(submit_module, "MAX_ARCHIVE_BYTES", 100)
    large = world.run(agent)
    monkeypatch.undo()
    (agent / "Dockerfile").unlink()
    monkeypatch.setenv("HOME", str(world.home))
    incomplete = world.run(agent)

    assert large.exit_code == 1 and "at most 100" in large.output
    assert incomplete.exit_code == 1 and "no Dockerfile" in incomplete.output
    assert world.stub.received == []


def test_a_key_inside_the_package_stops_it_first(world: World, agent: Path) -> None:
    (agent / "notes.txt").write_text(KEY)
    result = world.run(agent)
    assert result.exit_code == 1 and "inside the package (notes.txt)" in result.output and world.stub.received == []


@pytest.mark.parametrize(
    ("changes", "wanted"),
    [
        ({"eligible": False, "retry_after_seconds": 77}, "possible in 77 s"),
        ({"round": None}, "No round is open"),
        ({"round": {"uploads_open": False, "opens_at": "TOMORROW"}}, "opens at TOMORROW"),
        ({"fee_alpha_rao": FEE + 1}, "more than --max-fee allows"),
        ({"fee_alpha_rao": None}, "did not say what an upload costs"),
    ],
)
def test_the_platform_must_be_ready(world: World, agent: Path, changes: dict[str, Any], wanted: str) -> None:
    world.stub.answers = [world.ready(**changes)]
    result = world.run(agent)
    assert result.exit_code == 1 and wanted in result.output and world.calls("pay") == []


def test_no_payment_when_the_platform_cannot_check_payments(world: World, agent: Path) -> None:
    world.stub.answers = [
        world.ready(),
        (503, {"error": {"code": 1, "name": "SERVICE_UNAVAILABLE", "message": "down"}}),
    ]
    result = world.run(agent)
    assert result.exit_code == 1 and "cannot check a payment" in result.output and world.calls("pay") == []


def test_a_credit_is_offered_instead_of_a_payment(world: World, agent: Path) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, (200, {"credits": [{"reference": "credit:abc"}]})]
    result = world.run(agent)
    assert result.exit_code == 1 and "--payment-ref credit:abc" in result.output and world.calls("pay") == []


def test_too_little_alpha(world: World, agent: Path) -> None:
    world.btcli["balance"] = 9.999999999
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    result = world.run(agent)
    assert result.exit_code == 1 and "holds 9.999999999 alpha" in result.output and world.calls("pay") == []


@pytest.mark.parametrize(
    "plan", [{"shielded": True}, {"op": "proxy"}, {"ok": False}, {"signer_address": OWNER}, {"args": {}}]
)
def test_a_plan_that_is_not_the_payment_is_not_sent(world: World, agent: Path, plan: dict[str, Any]) -> None:
    world.btcli["plan"] = plan
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    result = world.run(agent)
    assert result.exit_code == 1 and "nothing was paid" in result.output and world.calls("pay") == []


# ------------------------------------------------------------------------------------------ never two payments
def test_an_upload_that_fails_after_paying_is_finished_by_the_same_payment(world: World, agent: Path) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, (422, REJECTION)]
    first = world.run(agent)
    world.stub.answers = [USABLE, ACCEPTED]
    second = world.run(agent, input=None)

    assert first.exit_code == 1 and "1005:2 is kept" in first.output
    assert second.exit_code == 0 and "already made, 1005:2" in second.output
    assert len(world.calls("pay")) == 1
    assert [u.form()["payment_ref"] for u in world.uploads()] == [b"1005:2"] * 2


def test_an_upload_whose_answer_was_lost_is_reported_not_repeated(world: World, agent: Path) -> None:
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, (502, {"detail": "gateway"})]
    assert world.run(agent).exit_code == 1
    used = (200, {"usable": False, "reason": "already_consumed", "message": "Used.", "consumed_by": SUBMISSION})
    world.stub.answers = [used]
    again = world.run(agent)

    assert again.exit_code == 0 and f"accepted: submission {SUBMISSION}" in again.output
    assert len(world.calls("pay")) == 1 and len(world.uploads()) == 1


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "not json",
        json.dumps({"success": True}),
        json.dumps({"success": False, "data": {"submission_outcome_unknown": True}}),
    ],
)
def test_an_unclear_payment_is_looked_for_on_the_chain(world: World, agent: Path, stdout: str) -> None:
    world.btcli |= {"stdout": stdout, "exit": 1, "stderr": '{"error": "could not reach finney"}'}
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    first = world.run(agent)
    record = world.ledger.read()
    world.stub.answers = [USABLE, ACCEPTED]
    second = world.run(agent, input=None)

    assert first.exit_code == 1 and "not known whether the payment was sent" in first.output
    assert record is not None and (record.state, record.start_block, record.last_block) == ("paying", 1000, 1000)
    assert second.exit_code == 0 and "found, 1005:2" in second.output, second.output
    assert len(world.calls("pay")) == 1 and world.uploads()[0].form()["payment_ref"] == b"1005:2"


def test_an_unclear_payment_blocks_another_until_it_can_no_longer_land(world: World, agent: Path) -> None:
    del world.node.blocks[1005]
    world.btcli |= {"stdout": "", "exit": 1}
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
    world.run(agent)
    waiting = world.run(agent)
    assert waiting.exit_code == 1 and "could still land for about 28 min" in waiting.output
    assert len(world.calls("pay")) == 1

    world.node.final = 1150
    world.node.blocks[1160] = [extrinsic(world.coldkey, world.hotkey)]
    world.btcli |= {"stdout": json.dumps({"success": True, "extrinsic_id": "1160-0000"}), "exit": 0}
    world.node.head = 1155
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
    result = world.run(agent)
    assert "never reached the chain" in result.output and len(world.calls("pay")) == 2


@pytest.fixture
def encrypted(world: World, tmp_path: Path) -> World:
    """The same wallet, with a password on its coldkey."""
    coldkey = Wallet(name="w", hotkey="h", path=str(world.wallets)).coldkey
    world.wallets = Path(shutil.copytree(world.wallets, tmp_path / "encrypted"))
    wallet = Wallet(name="w", hotkey="h", path=str(world.wallets))
    wallet.set_coldkey(coldkey, encrypt=True, overwrite=True, coldkey_password="right")
    return world


def test_a_connection_lost_before_the_password_prompt_is_tried_again(encrypted: World, agent: Path) -> None:
    encrypted.btcli["offline"] = 2
    encrypted.stub.answers = [encrypted.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
    result = encrypted.run(agent)
    assert result.exit_code == 0, result.output
    assert result.output.count("nothing was paid; trying again") == 2 and len(encrypted.calls("pay")) == 3
    assert [u.form()["payment_ref"] for u in encrypted.uploads()] == [b"1005:2"]


def test_a_chain_that_stays_out_of_reach_blocks_nothing(encrypted: World, agent: Path) -> None:
    encrypted.btcli["offline"] = 99
    encrypted.stub.answers = [encrypted.ready(), NOT_FOUND, NO_CREDITS]
    result = encrypted.run(agent)
    assert result.exit_code == 1 and "Nothing was paid: could not reach finney" in result.output
    assert len(encrypted.calls("pay")) == submit_module.PAY_ATTEMPTS and encrypted.ledger.read() is None


def test_stopping_during_the_pause_leaves_no_payment_behind(encrypted: World, agent: Path, monkeypatch) -> None:
    def interrupted(_: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(submit_module.time, "sleep", interrupted)
    encrypted.btcli["offline"] = 99
    encrypted.stub.answers = [encrypted.ready(), NOT_FOUND, NO_CREDITS]
    assert encrypted.run(agent).exit_code == 1
    assert len(encrypted.calls("pay")) == 1 and encrypted.ledger.read() is None


@pytest.mark.parametrize("why", ["prompted", "password in the environment", "no password on the coldkey"])
def test_a_connection_lost_when_it_may_have_signed_is_not_tried_again(
    encrypted: World, agent: Path, paying_wallets: Path, monkeypatch, why: str
) -> None:
    if why == "prompted":
        encrypted.btcli["prompt"] = "Enter your password: \n"
    elif why == "password in the environment":
        monkeypatch.setenv("BT_WALLET_PASSWORD", "right")
    else:
        encrypted.wallets = paying_wallets
    encrypted.btcli["offline"] = 99
    encrypted.stub.answers = [encrypted.ready(), NOT_FOUND, NO_CREDITS]
    result = encrypted.run(agent)
    record = encrypted.ledger.read()
    assert result.exit_code == 1 and "not known whether the payment was sent" in result.output
    assert len(encrypted.calls("pay")) == 1 and record is not None and record.state == "paying"


def test_a_wrong_password_or_a_failed_call_leaves_nothing_behind(world: World, agent: Path) -> None:
    failed = json.dumps({"success": False, "message": "NotEnoughStake", "extrinsic_id": "1005-0002"})
    for changes, wanted in (
        ({"stdout": "", "stderr": 'password: ***\n{\n  "error": "wrong password"\n}\n', "exit": 1}, "wrong password"),
        ({"stdout": failed, "stderr": "", "exit": 1}, "NotEnoughStake"),
    ):
        world.btcli |= changes
        world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS]
        result = world.run(agent)
        assert result.exit_code == 1 and f"Nothing was paid: {wanted}" in result.output, result.output
        assert world.ledger.read() is None


def test_an_unreadable_record_is_never_taken_for_no_payment(world: World, agent: Path) -> None:
    world.ledger.path.parent.mkdir(parents=True)
    world.ledger.path.write_text("{half")
    result = world.run(agent)
    assert result.exit_code == 1 and str(world.ledger.path) in result.output and world.calls("pay") == []


def test_two_at_once_are_refused(world: World, agent: Path) -> None:
    with world.ledger.locked():
        result = world.run(agent)
    assert result.exit_code == 1 and "still running" in result.output and world.calls("pay") == []


# ------------------------------------------------------------------------------------------ the reference
def test_a_payment_that_moved_to_another_block_is_used_where_it_is(world: World, agent: Path) -> None:
    world.node.blocks[1006] = [b"\x04a", world.node.blocks.pop(1005)[2]]
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, USABLE, ACCEPTED]
    result = world.run(agent)
    assert result.exit_code == 0 and "moved to another block: 1006:1" in result.output
    assert world.uploads()[0].form()["payment_ref"] == b"1006:1"


@pytest.mark.parametrize("reason", ["not_found", "mismatch", "payer_mismatch", "amount"])
def test_nothing_is_uploaded_with_a_reference_the_platform_refuses(world: World, agent: Path, reason: str) -> None:
    refused = (200, {"usable": False, "reason": reason, "message": "No."})
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, refused]
    result = world.run(agent)
    record = world.ledger.read()
    assert result.exit_code == 1 and f"({reason})" in result.output and str(world.ledger.path) in result.output
    assert world.uploads() == [] and record is not None and record.reference == "1005:2"


def test_a_platform_that_stays_undecided_gets_no_upload(world: World, agent: Path, monkeypatch) -> None:
    monkeypatch.setattr(submit_module, "CONFIRM_ATTEMPTS", 3)
    world.stub.answers = [world.ready(), NOT_FOUND, NO_CREDITS, PENDING, (503, {}), PENDING]
    result = world.run(agent)
    assert result.exit_code == 1 and "has not confirmed" in result.output and world.uploads() == []


def test_the_platform_decides_when_the_node_is_down_after_paying(world: World, agent: Path) -> None:
    world.ledger.path.parent.mkdir(parents=True)
    world.ledger.write(Record("paid", world.coldkey, world.hotkey, OWNER, FEE, 1000, reference="1005:2"))
    world.node.down = True
    world.stub.answers = [USABLE, ACCEPTED]
    result = world.run(agent)
    assert result.exit_code == 0 and "platform's own check decides" in result.output and "final:" not in result.output


def test_a_given_reference_is_confirmed_and_used_without_paying(world: World, agent: Path) -> None:
    world.stub.answers = [USABLE, ACCEPTED]
    result = world.run(agent, "--payment-ref", "1005-0002")
    assert result.exit_code == 0 and world.calls("pay") == []
    assert world.uploads()[0].form()["payment_ref"] == b"1005:2"


def test_references_have_one_spelling() -> None:
    assert canonical_reference("9821600-0012") == canonical_reference("9821600:12") == "9821600:12"
    assert canonical_reference("credit:3ecf-1") == "credit:3ecf-1"


def test_only_the_exact_transfer_is_recognised(world: World) -> None:
    transfer = Transfer(world.coldkey, world.hotkey, OWNER, FEE)
    assert transfer.is_in(extrinsic(world.coldkey, world.hotkey))
    for other in (
        extrinsic(OWNER, world.hotkey),
        extrinsic(world.coldkey, world.coldkey),
        extrinsic(world.coldkey, world.hotkey, owner=world.hotkey),
        extrinsic(world.coldkey, world.hotkey, rao=FEE - 1),
        extrinsic(world.coldkey, world.hotkey, netuid=62),
        extrinsic(world.coldkey, world.hotkey) + b"\x00",
    ):
        assert not transfer.is_in(other)


def test_only_blocks_with_a_call_of_the_coldkey_are_read(world: World) -> None:
    chain = Chain(httpx.Client(transport=httpx.MockTransport(world.node)))
    transfer = Transfer(world.coldkey, world.hotkey, OWNER, FEE)
    world.node.blocks[1100] = [extrinsic(world.coldkey, world.hotkey, rao=5)]  # another payment of the same coldkey

    assert chain.find(transfer, 1000, 1400) == ["1005:2"] and world.node.sent == [1005, 1100]
    assert chain.find(transfer, 1005, 1005) == ["1005:2"] and chain.find(transfer, 1006, 1400) == []
    assert chain.find(transfer, 1011, 1010) == []


def test_a_node_without_old_state_is_searched_block_by_block(world: World) -> None:
    world.node.pruned = True
    chain = Chain(httpx.Client(transport=httpx.MockTransport(world.node)))
    assert chain.find(Transfer(world.coldkey, world.hotkey, OWNER, FEE), 1000, 1012) == ["1005:2"]
    assert world.node.sent == list(range(1000, 1013))


def test_a_node_that_cannot_answer_is_not_an_empty_chain(world: World) -> None:
    chain = Chain(
        httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[{"id": 0, "error": {}}])))
    )
    with pytest.raises(ChainUnavailable):
        chain.find(Transfer(world.coldkey, world.hotkey, OWNER, FEE), 1, 1)
    assert issubclass(ChainUnavailable, PaymentError)
