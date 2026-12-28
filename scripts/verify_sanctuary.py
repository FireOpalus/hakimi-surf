"""Check the initialized Sanctuary gitlink and exercise Companion v1 entirely offline.

Run from a Surf development checkout using
`~/.local/bin/with-ramtmp .venv/bin/python -B scripts/verify_sanctuary.py`.
The index is authoritative so the check works before and after committing a new pin.
No remote branch, device, Keychain entry, user database or real SSH tunnel is needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, get_args

from cryptography.fernet import Fernet
from pydantic import SecretStr
from pydantic.json_schema import models_json_schema

ROOT = Path(__file__).resolve().parents[1]
MODULE = "clients/sanctuary"
CLIENT = ROOT / MODULE
ORIGIN = "git@github.com:FireOpalus/hakimi-sanctuary.git"
SCHEMA = ROOT / "docs/companion-v1.schema.json"


def require(condition: bool, subject: str) -> None:
    if not condition:
        raise RuntimeError(subject)


def git(*args: str, cwd: Path = ROOT) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=cwd,
        env={**os.environ, "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    require(result.returncode == 0, f"local Git check failed for {args[0]}")
    return result.stdout.rstrip("\n")


def verify_pin() -> str:
    entry = git("ls-files", "--stage", "--", MODULE)
    match = re.fullmatch(r"160000 ([0-9a-f]{40}) 0\tclients/sanctuary", entry)
    require(match is not None, "expected a single staged Sanctuary gitlink (mode 160000)")
    pin = match[1]
    require(not git("diff", "--name-only", "--", ".gitmodules"), "unstaged .gitmodules")
    for key, value in (("path", MODULE), ("url", ORIGIN)):
        declared = git("config", "--blob", ":.gitmodules", "--get-all", f"submodule.{MODULE}.{key}")
        require(declared == value, f"unexpected Sanctuary {key} in .gitmodules")
    require(CLIENT.is_dir() and CLIENT.resolve() == CLIENT, "missing or symlinked submodule")
    require(git("rev-parse", "--show-toplevel", cwd=CLIENT) == str(CLIENT), "initialize submodule")
    require(git("rev-parse", "HEAD", cwd=CLIENT) == pin, "checkout disagrees with gitlink")
    require(git("remote", "get-url", "origin", cwd=CLIENT) == ORIGIN, "unexpected client origin")
    require(not git("status", "--porcelain=v1", cwd=CLIENT), "dirty Sanctuary checkout")
    return pin


def wire_shape(model: dict[str, Any]) -> dict[str, Any]:
    """Compare constraints, including required keys, nullability and tuple length."""
    result = json.loads(json.dumps(model))
    for prop in result["properties"].values():
        if "const" in prop and prop.get("default") == prop["const"]:
            prop.pop("default", None)
        # The server constrains a nullable string at the union level. The client
        # emits the equivalent Literal[...] | None schema.
        if prop.get("anyOf") == [{"type": "string"}, {"type": "null"}] and "enum" in prop:
            choices = prop.pop("enum")
            require(None in choices, "nullable wire enum lost null")
            prop["anyOf"][0]["enum"] = [choice for choice in choices if choice is not None]
        # JSON lists of fixed length and homogeneous tuples describe the same pair.
        if "items" in prop and prop.get("minItems") == prop.get("maxItems") == 2:
            prop["prefixItems"] = [prop.pop("items")] * 2
    return result


def verify_protocol() -> dict[str, Any]:
    from backend import companion_v1 as client

    from hakimi.companion_protocol import protocol_schema

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    require(schema == protocol_schema(), "published schema differs from Surf models")
    refs, local = models_json_schema(
        [(m, "validation") for m in (*client.RESPONSES.values(), client.Interaction)]
    )
    routes = {path: refs[model, "validation"] for path, model in client.RESPONSES.items()}
    require(schema["x-responses"] == routes, "Companion response routes disagree")
    request = refs[client.Interaction, "validation"]
    require(schema["x-interaction-request"] == request, "interaction request disagrees")
    require(schema["$defs"].keys() == local["$defs"].keys(), "wire model set differs")
    for name, model in schema["$defs"].items():
        require(model.get("additionalProperties") is False, f"{name} must be closed")
        require(set(model["required"]) == set(model["properties"]), f"{name} has optional keys")
        actual = local["$defs"][name]
        require(wire_shape(model) == wire_shape(actual), f"{name} wire constraints differ")
    return schema


def block(text: str, pattern: str) -> str:
    match = re.search(pattern, text, re.S)
    require(match is not None, f"missing client declaration matching {pattern}")
    return match[1]


def ts_union(text: str, name: str) -> set[str]:
    union = block(text, rf"export type {name}\s*=\s*([^;]+);")
    return {v.strip().strip('"') for v in union.split("|") if v.strip()}


def swift_cases(body: str) -> dict[str, str]:
    cases = re.findall(r"^\s*case (.+)$", body, re.M)
    names = {}
    for row in cases:
        for value in row.split(","):
            name, _, raw = value.strip().partition("=")
            names[raw.strip().strip('"') or name.strip()] = name.strip()
    return names


def verify_displays(schema: dict[str, Any]) -> None:
    from backend import companion_v1 as wire
    from backend.models import ActivityType, McSnapshot, MoodType, StatusResponse
    from backend.status_service import ACTIVITIES, MOODS

    web = CLIENT / "web/src"
    swift = (CLIENT / "macos/Sources/HakimiCompanionCore/Models.swift").read_text()
    ts = (web / "types/sanctuary.ts").read_text()
    avatar = (web / "avatar/types.ts").read_text()
    require(set(get_args(wire.Activity)) == ACTIVITIES.keys(), "missing Surf activity mapping")
    require(set(get_args(wire.Mood)) == MOODS.keys(), "missing Surf mood mapping")
    for enum, expected, values in (
        ("HakimiActivity", get_args(ActivityType), ts_union(ts, "SanctuaryActivity")),
        ("HakimiMood", get_args(MoodType), ts_union(avatar, "AvatarMood")),
    ):
        cases = block(swift, rf"public enum {enum}:[^{{]+{{(.*?)\n    public ")
        require(
            set(expected) == values == swift_cases(cases).keys(), f"{enum} differs on Web or Swift"
        )
    stages = block(swift, r"static let stages = \[(.*?)\]")
    require(
        set(get_args(wire.Stage))
        == ts_union(ts, "McStage")
        == set(re.findall(r'"(\w+)":', stages)),
        "MC stage vocabulary differs",
    )
    for model, name, native in (
        (StatusResponse, "SanctuaryStatus", "SanctuaryStatus"),
        (McSnapshot, "McSnapshot", "MCSnapshot"),
    ):
        interface = block(ts, rf"export interface {name}\s*{{([^}}]+)}}")
        web_types = dict(re.findall(r"^\s*(\w+):\s*([^;]+);", interface, re.M))
        struct = block(swift, rf"public struct {native}:.*?\n(.*?)\n}}")
        keys = swift_cases(block(struct, r"enum CodingKeys:[^{]+\{([^}]+)\}"))
        types = dict(re.findall(r"public let (\w+): (\S+)", struct))
        require(
            model.model_fields.keys() == web_types.keys() == keys.keys(), f"{name} fields differ"
        )
        for key, field in model.model_fields.items():
            optional = type(None) in get_args(field.annotation)
            require(
                keys[key] in types
                and optional == ("null" in web_types[key]) == types[keys[key]].endswith("?"),
                f"{name}.{key} nullability differs",
            )

    card = schema["$defs"]["DreamCard"]["properties"]
    catalog = json.loads((web / "pixelLoft/dreamCatalog.json").read_text())
    expected = {
        **schema["x-dream-card-catalog"],
        "kinds": card["kind"]["enum"],
        "worlds": card["world"]["enum"],
        "motifs": card["motifs"]["prefixItems"][0]["enum"],
    }
    require(catalog == expected, "Web dream vocabulary or index order differs")


async def exercise(svc: Any, link: Any) -> None:
    """Issue real HTTP requests with the pinned client's synchronous UDS transport."""
    from backend.models import SanctuaryState
    from backend.status_service import StatusService

    from hakimi.dreams.composer import preview
    from hakimi.dreams.types import ZONE, DreamSettings, Preview

    view = StatusService(link)
    now = datetime(2027, 4, 3, 23, 30, tzinfo=ZONE).timestamp()
    svc.world_state.clock = lambda: now
    await svc.world_state.update_state(energy=18.5, mood="creative")
    state = SanctuaryState()

    async def sample():
        return await asyncio.to_thread(view.build_status, 0, state)

    asleep = await sample()
    require(asleep.connected and asleep.source == "surf", "paired status unavailable")
    require(asleep.activity == "sleeping" and asleep.energy == 18.5, "wrong live projection")
    require("dreams" not in asleep.capabilities, "dreams must be private by default")
    require(await asyncio.to_thread(view.keepsake) is not None, "keepsake unavailable")

    journal = svc.dreams.journal
    policy = DreamSettings(sharing="spontaneous", share_probability=1.0)
    await journal.save(policy, 0, now)
    draft = preview(Preview(kind="wish", seed=22))
    async with svc.store.transaction():
        await journal.insert_tx(svc.dreams.window(now), draft, policy, now)
    dreaming = await sample()
    require(dreaming.dreaming and "dreams" in dreaming.capabilities, "missing dream signal")
    shared = await asyncio.to_thread(link.dreams)
    require(len(shared.cards) == 1 and shared.cards[0].reality == "fiction", "missing dream card")
    require(draft.body not in shared.model_dump_json(), "private dream body in projection")
    await journal.save(DreamSettings(), 1, now)
    require(not (await asyncio.to_thread(link.dreams)).cards, "revoked dream still visible")
    revoked = await sample()
    require(revoked.connected and "dreams" not in revoked.capabilities, "bad revocation status")

    for kind in ("pet", "focus_complete"):
        event_id = str(uuid.uuid4())
        first = await asyncio.to_thread(link.interaction, kind, event_id)
        retry = await asyncio.to_thread(link.interaction, kind, event_id)
        require(first is not None and not first.duplicate, f"{kind} was not accepted")
        require(retry is not None and retry.duplicate, f"{kind} retry lost idempotency")

    svc.s.sanctuary_device_sha256 = SecretStr("")
    offline = await sample()
    require(not offline.connected and offline.source == "offline", "unpaired status is live")
    require(offline.energy is None and not offline.capabilities, "stale offline status")
    require(all(v is None for v in offline.mc_snapshot.model_dump().values()), "stale offline MC")


async def round_trip(root: Path, listener: socket.socket) -> None:
    import uvicorn
    from backend.config import SanctuarySettings
    from backend.life_link import LifeLink

    from hakimi.app import create_app
    from hakimi.config import Settings
    from tests.fakes import FakeGateway

    token = "hs1_" + secrets.token_urlsafe(32)
    # Bypass Settings sources entirely. No .env, user credentials or worker loops.
    config = Settings.model_construct(
        data_dir=root / "surf",
        gemini_api_key=SecretStr("offline"),
        encryption_key=SecretStr(Fernet.generate_key().decode()),
        sanctuary_device_sha256=SecretStr(hashlib.sha256(token.encode()).hexdigest()),
        rest_hours_enabled=True,
    )
    app = create_app(config, gateway_factory=FakeGateway, start_workers=False)
    link = LifeLink(SanctuarySettings(sanctuary_home=root, surf_token=token))
    server = uvicorn.Server(
        uvicorn.Config(
            app, log_config=None, access_log=False, ws="none", proxy_headers=False, lifespan="on"
        )
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(25):
            while not server.started:
                require(not task.done(), "isolated Surf service did not start")
                await asyncio.sleep(0.01)
            await exercise(app.state.service, link)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=8)


def local_only(event: str, args: tuple[Any, ...]) -> None:
    if event in {"socket.connect", "socket.bind"} and args[0].family != socket.AF_UNIX:
        raise RuntimeError("TCP or UDP is disabled during the contract check")
    if event == "socket.getaddrinfo":
        raise RuntimeError("DNS is disabled during the contract check")


def main() -> None:
    sys.dont_write_bytecode = True
    pin = verify_pin()
    print(f"PASS  {MODULE} @ {pin} (local gitlink and origin)")
    sys.path[:0] = [str(ROOT / "src"), str(ROOT), str(CLIENT)]
    sys.addaudithook(local_only)
    schema = verify_protocol()
    verify_displays(schema)
    print("PASS  Companion v1 schema, endpoints, Web and Swift fields, dream vocabulary")
    with (
        tempfile.TemporaryDirectory(prefix="hv-") as tmp,
        socket.socket(socket.AF_UNIX) as listener,
    ):
        root = Path(tmp).resolve()
        directory = root / "link"
        directory.mkdir(mode=0o700)
        path = directory / "surf.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        asyncio.run(round_trip(root, listener))
    print("PASS  Surf ↔ LifeLink over UDS, keepsake, dreams, revocation, receipts, offline")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, ImportError) as exc:
        raise SystemExit(f"FAIL  {exc}") from None
