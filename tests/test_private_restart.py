"""Start two private chats, exit the requesting gateway, and deliver through a fresh gateway."""
import asyncio
import hmac
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.session import SessionContext, SessionSource
from hermes_state import SessionDB

from test_plugin import KEY, adapter_mod, api, plugin, tools

BOT = "restart-test-bot"


def close_gateway(runner):
    runner.session_store.close_all_db_handles()
    runner.close_all_session_db_handles()


def gateway(home):
    from gateway.run import GatewayRunner
    return GatewayRunner(GatewayConfig(sessions_dir=home / "sessions", multiplex_profiles=False))


async def request_brief(platform):
    runner = gateway(Path(os.environ["HERMES_HOME"]))
    suffix = "@s.whatsapp.net" if platform == "whatsapp" else ""
    def source(number):
        return SessionSource(platform=Platform(platform), chat_id=number + suffix, user_id=number, chat_type="dm")
    requester = source("12345")
    entry = runner.session_store.get_or_create_session(requester)
    other = runner.session_store.get_or_create_session(source("67890"))
    try:
        with (runner._session_env_scope(SessionContext(
                  requester, [], {}, session_key=entry.session_key, session_id=entry.session_id)),
              mock.patch.object(tools, "settings", return_value=dict(tools.DEFAULTS)),
              mock.patch.object(tools, "api_key", return_value=KEY),
              mock.patch.object(api, "create_bot", return_value={"bot_id": BOT, "status": "Active"})):
            result = json.loads(await tools.handle_join({"meeting_url": "https://meet.google.com/abc-defg-hij",
                                                        "decision_brief": True}, session_id=entry.session_id))
            if not result.get("decision_brief_queued"):
                raise AssertionError(result)
        return {"session": entry.session_id, "other": other.session_id, "chat": requester.chat_id}
    finally:
        close_gateway(runner)


@unittest.skipUnless(tools.messaging.capture_private_origin, "Hermes private delivery SDK is unavailable")
class PrivateRestartTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, home, platform, webhook_enabled):
        # The producing gateway exits completely before the consumer reads the same on-disk state.
        env = {**os.environ, "HERMES_HOME": str(home), "HERMES_DISABLE_LAZY_INSTALLS": "1",
               "GATEWAY_ALLOWED_USERS": "12345"}
        result = await asyncio.to_thread(subprocess.run, [sys.executable, __file__, platform], env=env,
                                         capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        ids = json.loads(result.stdout.splitlines()[-1])
        self.assertNotEqual(ids["session"], ids["other"])
        with mock.patch.dict(os.environ, env), ExitStack() as cleanup:
            runner = gateway(home)
            cleanup.callback(close_gateway, runner)
            send = mock.AsyncMock(return_value=SendResult(success=True, message_id="mobile-receipt"))
            runner.adapters[Platform(platform)] = SimpleNamespace(platform=Platform(platform), is_connected=True,
                                                                  send=send, config=PlatformConfig())
            worker = adapter_mod.MeetStreamAdapter(PlatformConfig())
            worker.gateway_runner = runner
            model = SimpleNamespace(acomplete_structured=mock.AsyncMock(return_value=SimpleNamespace(parsed={
                "decisions": [{"text": "Use the blue cover", "ref": 1, "quote": "Use the blue cover"}],
                "actions": [], "questions": [],
            })))
            store = tools.briefs.Briefs(home)
            event = json.dumps({"bot_id": BOT, "bot_event": "transcription.processed"}).encode()
            signature = hmac.digest(b"test-secret", event, "sha256").hex()
            webhook = import_module(f"{plugin.__name__}.brief_webhook")
            with (mock.patch.object(api, "bot_status", return_value={"status": "Done"}),
                  mock.patch.object(api, "transcript", return_value=(
                      "finished", [{"speaker": "Alex", "start_time": 32, "transcript": "Use the blue cover."}]))):
                async with TestClient(TestServer(webhook.create_app(home, asyncio.Event(), "test-secret"))) as client:
                    if webhook_enabled:
                        with store.db() as db:
                            db.execute("UPDATE briefs SET due = 4000000000")
                    for _ in range(2):
                        if webhook_enabled:
                            reply = await client.post("/meetstream/briefs", data=event,
                                                      headers={"X-MeetStream-Signature": "sha256=" + signature})
                            self.assertEqual(reply.status, 204)
                        await tools.briefs.poll(home, None, KEY, model, worker._brief_sender)
            send.assert_awaited_once()
            self.assertEqual(send.await_args.args[0], ids["chat"])
            self.assertIn("Use the blue cover", send.await_args.args[1])
            self.assertEqual(store.result(BOT, ids["session"])["message_id"], "mobile-receipt")
            with SessionDB(home / "state.db", read_only=True) as db:
                self.assertEqual(len(db.get_messages(ids["session"])), 1)
                self.assertEqual(db.get_messages(ids["other"]), [])

    async def test_replayed_completion_and_poll_only_after_restart(self):
        for platform in ("telegram", "whatsapp"):
            for webhook in (True, False):
                with self.subTest(platform=platform, webhook=webhook), tempfile.TemporaryDirectory() as home:
                    await self.exercise(Path(home), platform, webhook)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(request_brief(sys.argv[1]))))
