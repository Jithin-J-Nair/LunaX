"""Wire format: round-trips, binary frames, schema validation, owner proof.

Validates what this client sends and parses against the brain's own contract
(freefall/protocol/freefall-protocol.v1.json) and cross-checks the owner
HMAC against freefall.server.owner_proof — the same function the brain uses.
"""

from __future__ import annotations

import json
import pathlib
import struct

import pytest
from jsonschema import Draft202012Validator

from freefall.server import OWNER_APP_ROLE as BRAIN_APP_ROLE
from freefall.server import OWNER_BRAIN_ROLE as BRAIN_BRAIN_ROLE
from freefall.server import owner_proof as brain_owner_proof
from freefall_windows import protocol as P
from freefall_windows.brain import OWNER_APP_ROLE, OWNER_BRAIN_ROLE
from freefall_windows.brain import owner_proof as brainmod_owner_proof
from freefall_windows.client import owner_proof as client_owner_proof

REPO = pathlib.Path(__file__).resolve().parents[2]
SCHEMA = json.loads((REPO / "freefall" / "protocol" / "freefall-protocol.v1.json").read_text(encoding="utf-8"))


def validator(name: str) -> Draft202012Validator:
    return Draft202012Validator({"$defs": SCHEMA["$defs"], "$ref": f"#/$defs/{name}"})


def assert_valid(name: str, data) -> None:
    errs = list(validator(name).iter_errors(data))
    assert not errs, [e.message for e in errs]


def test_envelope_roundtrip():
    raw = P.envelope("input.text.append", {"text": "hello"})
    env = P.parse_envelope(raw)
    assert env["type"] == "input.text.append"
    assert env["data"] == {"text": "hello"}
    assert isinstance(env["ts"], float) and env["ts"] >= 0
    # The brain fills id/session itself; our envelopes carry type/data/ts.
    assert set(env) >= {"type", "data", "ts"}
    # A brain->client shaped envelope with id/session validates fully.
    assert_valid("Envelope", {"type": "say", "id": "evt_1", "session": "s1", "ts": 1.0, "data": {"text": "x"}})


@pytest.mark.parametrize("bad", ["[]", "{}", '{"type":"x"}', "not json", '["say"]'])
def test_parse_envelope_rejects_junk(bad: str):
    with pytest.raises(Exception):
        P.parse_envelope(bad)


def test_result_validates_as_CommandResult():
    env = P.parse_envelope(P.result("c_000000000001", True))
    assert env["type"] == "computer.command.results"
    r = env["data"]["results"][0]
    assert r["cmd_id"] == "c_000000000001" and r["ok"] is True
    assert_valid("CommandResult", r)
    assert_valid("CommandResults", env["data"])
    # `at` is required: a result without it is not a CommandResult.
    assert list(validator("CommandResult").iter_errors({"cmd_id": "c", "ok": True}))
    err = P.parse_envelope(P.result("c_1", False, error="stopped by kill switch"))["data"]["results"][0]
    assert err["ok"] is False and "kill switch" in err["error"]
    assert_valid("CommandResult", err)


@pytest.mark.parametrize("scope", ["user-input", "escape", "permission"])
def test_nack_validates(scope: str):
    env = P.parse_envelope(P.nack(scope, ["c_1", "c_2"], ["control"]))
    assert env["type"] == "computer.input.nack"
    assert_valid("InputNack", env["data"])
    assert env["data"]["scope"] == scope


def test_client_state_validates():
    env = P.parse_envelope(P.client_state(held=["control"], pointer=(10.5, 20.0), drive_consent=False))
    assert env["type"] == "client.state"
    assert_valid("ClientState", env["data"])
    assert env["data"]["drive_consent"] is False
    assert env["data"]["pointer"] == {"x": 10.5, "y": 20.0}


def test_confirm_reply_validates():
    env = P.parse_envelope(P.confirm_reply("deadbeef" * 4, True))
    assert env["type"] == "confirm.reply"
    assert_valid("ConfirmReply", env["data"])
    assert env["data"]["approved"] is True


def test_frame_message_header_and_payload():
    jpeg = b"\xff\xd8\xff\xd9" + b"payload"
    raw = P.frame_message(jpeg, 42, ts=1234.5)
    kind, ts, seq = struct.unpack(">BdI", raw[:13])
    assert kind == 1  # KIND_SCREEN_FRAME
    assert seq == 42
    assert ts == 1234.5
    assert raw[13:] == jpeg
    # ts defaults to the shared client clock (monotonic seconds): compare
    # against the clock itself — never an absolute uptime (that assertion
    # only held on a box that had been up longer than the literal).
    before = P.now()
    raw2 = P.frame_message(jpeg, 43)
    after = P.now()
    _, ts2, seq2 = struct.unpack(">BdI", raw2[:13])
    assert seq2 == 43
    assert before - 0.5 <= ts2 <= after + 0.5


def test_frame_meta_validates():
    env = P.parse_envelope(P.frame_meta(7, width=1280, height=720, display=0, scale=1.0, captured=99.5))
    assert env["type"] == "media.frame.meta"
    assert_valid("FrameMeta", env["data"])
    assert env["data"]["seq"] == 7 and env["data"]["captured"] == 99.5
    # seq is u32: out of range fails.
    assert list(validator("FrameMeta").iter_errors({"seq": -1}))


def test_session_create_handshake_validates():
    """Exactly the session.create _handshake builds, plus owner fields."""
    data = {
        "client": "freefall-windows/0.1",
        "modes": ["dry-run", "background", "drive", "guide"],
        "mode": "dry-run",
        "platform": "windows",
        "capture": "screen",
        "confirmations": True,
        "input_backend": "dry-run",
        "capabilities": [],
        "displays": [{"id": 0, "width_pt": 1280.0, "height_pt": 720.0, "scale": 1.0, "origin": [0, 0]}],
        "owner_nonce": "a" * 32,
        "owner_proof": "b" * 64,
    }
    assert_valid("SessionCreate", data)
    assert list(validator("SessionCreate").iter_errors({k: v for k, v in data.items() if k != "mode"}))


def test_task_updated_validates():
    assert_valid("TaskUpdated", {"task_id": 1, "state": "done", "title": "greet me"})
    assert_valid("TaskUpdated", {"task_id": "x", "state": "active", "title": "t"})


def test_wire_command_image_png_dict_fix():
    """The brain sends image as {png, width, height}; from_dict unwraps it (defect m)."""
    d = {"cmd_id": "c_1", "line": "copy 0 0 16 16", "seq": 3, "frame_seq": 3, "mode": "drive",
         "image": {"png": "QUJD", "width": 16, "height": 16}}
    assert_valid("WireCommand", d)
    cmd = P.WireCommand.from_dict(d)
    assert cmd.image == "QUJD"
    assert cmd.frame_seq == 3 and cmd.mode == "drive"
    # No image key at all stays None (never crashes).
    assert P.WireCommand.from_dict({"cmd_id": "c_2", "line": "click 1 2"}).image is None


def test_owner_proof_cross_check():
    token = "t" * 64
    nonce = "n" * 32
    assert OWNER_APP_ROLE == BRAIN_APP_ROLE == b"freefall owner app\n"
    assert OWNER_BRAIN_ROLE == BRAIN_BRAIN_ROLE == b"freefall owner brain\n"
    # Our client's proof equals the brain's function for the same role.
    assert client_owner_proof(token, BRAIN_APP_ROLE, nonce) == brain_owner_proof(token, BRAIN_APP_ROLE, nonce)
    assert brainmod_owner_proof(token, BRAIN_APP_ROLE, nonce) == brain_owner_proof(token, BRAIN_APP_ROLE, nonce)
    # Roles must not collide: an app proof can never pass as a brain proof.
    assert brain_owner_proof(token, BRAIN_APP_ROLE, nonce) != brain_owner_proof(token, BRAIN_BRAIN_ROLE, nonce)
    # Different tokens never prove.
    assert brain_owner_proof(token, BRAIN_APP_ROLE, nonce) != brain_owner_proof("x" * 64, BRAIN_APP_ROLE, nonce)
