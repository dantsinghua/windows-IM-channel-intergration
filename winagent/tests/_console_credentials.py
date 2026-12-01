"""Obtain test credentials through the console pipe using synthetic OS peer facts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from qtrade_winagent.console_pipe import ConsoleTokenPipe

from tests.conftest import INSTALL_SID


async def issue_console_credentials(rig, *, elevated=False):
    pipe = ConsoleTokenPipe(
        None,
        pipe_name="fixture",
        install_user_sid=INSTALL_SID,
        tokens=rig.deps.tokens,
        endpoint_provider=AsyncMock(return_value="http://127.0.0.1:17600"),
        clock=rig.clock,
    )
    conn = SimpleNamespace(
        peer_sid=INSTALL_SID,
        peer_elevated=elevated,
        recv_json=AsyncMock(return_value={"op": "issue_console_token"}),
        send_json=AsyncMock(),
        close=AsyncMock(),
    )
    await pipe.handle(conn)
    conn.send_json.assert_awaited_once()
    conn.close.assert_awaited_once()
    return conn.send_json.call_args.args[0]


async def elevated_console_token(rig):
    bundle = await issue_console_credentials(rig, elevated=True)
    return bundle["winagent_token"]
