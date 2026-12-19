"""Independent fixed-connection regressions over synthetic workspaces and real loopback MCP."""

import os
import unittest
from urllib.parse import urlsplit

if __package__:
    from .test_workspace_draft_mcp import WorkspaceRpc, temporary
else:
    from test_workspace_draft_mcp import WorkspaceRpc, temporary


@unittest.skipUnless(os.name == "nt", "Windows workspace")
class FixedGatewayIndependentTests(WorkspaceRpc, unittest.IsolatedAsyncioTestCase):
    def fixed_params(self, state, backend):
        fixed = backend["fixed"]
        return {
            "revision": fixed["revision"],
            "base": state["base"],
            "confirm": fixed["tools"],
        }

    async def fixed_snapshot(self, sid=None):
        state = await self.api("state")
        sid = sid or self.sid
        backend = next(item for item in state["servers"] if item["id"] == sid)
        return state, backend, self.fixed_params(state, backend)

    def fixed_url(self, value):
        parsed = urlsplit(value)
        self.assertEqual(parsed.scheme + "://" + parsed.netloc, self.hub.base)
        self.assertRegex(parsed.path, r"^/session/[a-zA-Z0-9_-]{43}$")
        self.assertFalse(parsed.query)
        return self.edge + parsed.path

    async def fixed_nonce(self, sid=None):
        _, backend, _ = await self.fixed_snapshot(sid)
        link = backend["workspace_link"]
        self.assertIs(link["fixed"], True)
        return link["id"]

    async def create_manual_readonly(self):
        await self.api("tools", allowed=["read_text"])
        _, _, params = await self.fixed_snapshot()
        issued = await self.api("fixed-create", policy="manual", **params)
        url = self.fixed_url(issued["value"])

        listed = await self.list_at(url)
        _, backend, _ = await self.fixed_snapshot()
        self.assertEqual([tool["name"] for tool in listed], ["read_text"])
        self.assertEqual(backend["fixed"]["tools"], ["read_text"])
        nonce = backend["workspace_link"]["id"]
        self.assertIs(backend["workspace_link"]["fixed"], True)
        self.assertIn("error", await self.call_at(url, "read_text", path="hello.txt"))

        _, _, params = await self.fixed_snapshot()
        await self.api("fixed-approve", **params)
        self.assertEqual(
            await self.call_at(url, "read_text", path="hello.txt"),
            {"text": self.original.decode()},
        )
        return url, nonce

    async def test_manual_fixed_readonly_pause_resume_reset_and_forget(self):
        url, _ = await self.create_manual_readonly()

        _, _, pause_params = await self.fixed_snapshot()
        await self.api("fixed-pause", **pause_params)
        await self.rpc("tools/list", url=url, status=404)

        _, _, resume_params = await self.fixed_snapshot()
        await self.api("fixed-resume", **resume_params)
        self.assertEqual(
            await self.call_at(url, "read_text", path="hello.txt"),
            {"text": self.original.decode()},
        )
        # A pre-resume management snapshot cannot pause the restored connection.
        await self.api("fixed-pause", **resume_params, status=409)
        self.assertEqual(
            await self.call_at(url, "read_text", path="hello.txt"),
            {"text": self.original.decode()},
        )

        _, _, reset_params = await self.fixed_snapshot()
        reset = await self.api("fixed-reset", **reset_params)
        replacement_url = self.fixed_url(reset["value"])
        self.assertNotEqual(replacement_url, url)
        await self.rpc("tools/list", url=url, status=404)

        _, _, forget_params = await self.fixed_snapshot()
        await self.api("fixed-forget", **forget_params)
        await self.rpc("tools/list", url=replacement_url, status=404)

    async def test_fixed_switch_retargets_same_url_and_invalidates_old_nonce(self):
        url, old_nonce = await self.create_manual_readonly()
        second_root = temporary(self)
        second_text = "second synthetic workspace\r\n"
        (second_root / "hello.txt").write_text(second_text, "utf-8", newline="")
        second_sid = (
            await self.api("add-folder", sid="", path=str(second_root))
        )["id"]
        await self.api("tools", sid=second_sid, allowed=["read_text"])

        state = await self.api("state")
        source = next(item for item in state["servers"] if item["id"] == self.sid)
        target = next(item for item in state["servers"] if item["id"] == second_sid)
        params = self.fixed_params(state, source)
        await self.api(
            "fixed-switch",
            **params,
            target=second_sid,
            target_revision=target["fixed"]["revision"],
            target_confirm=target["fixed"]["tools"],
        )

        # No fresh handshake or approval: the original public URL now reads only the target.
        self.assertEqual(
            await self.call_at(url, "read_text", path="hello.txt"),
            {"text": second_text},
        )
        new_nonce = await self.fixed_nonce(second_sid)
        self.assertNotEqual(new_nonce, old_nonce)
        await self.api("workspace-revoke", sid=second_sid, nonce=old_nonce, status=409)
        self.assertEqual(
            await self.call_at(url, "read_text", path="hello.txt"),
            {"text": second_text},
        )


if __name__ == "__main__":
    unittest.main()
