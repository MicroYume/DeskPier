"""Synthetic contract tests for independent, DPAPI-protected address records."""

import base64
import json
import os
import unittest
from dataclasses import FrozenInstanceError, asdict, replace
from unittest.mock import patch

from gateway.address_record import Address
from gateway.config import UserError


BASE = "https://gateway.example.ts.net:8443"


def fields(**changes):
    value = {
        "name": "Primary address",
        "slug": "primary",
        "workspaces": ["ws-main"],
        "services": [],
        "skills": [],
        "mode": "ask",
        "remember": False,
        "policy": "manual",
    }
    value.update(changes)
    return value


@unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
class AddressRecordTests(unittest.TestCase):
    def test_create_generates_identity_and_immutable_defaults(self):
        item = Address.parse(fields(slug="   "), base=BASE)

        self.assertRegex(item.id, r"^[0-9a-f]{24}$")
        self.assertRegex(item.key, r"^[A-Za-z0-9_-]{43}$")
        self.assertRegex(item.slug, r"^[a-z][a-z0-9-]{0,31}$")
        self.assertEqual(item.name, "Primary address")
        self.assertEqual(item.workspaces, ("ws-main",))
        self.assertEqual(item.services, ())
        self.assertEqual(item.skills, ())
        self.assertEqual(item.mode, "ask")
        self.assertIs(item.remember, False)
        self.assertEqual(item.policy, "manual")
        self.assertEqual(item.base, BASE)
        self.assertEqual(item.scope, "")
        self.assertIs(item.paused, False)
        self.assertNotIn(item.key, repr(item))
        with self.assertRaises(FrozenInstanceError):
            item.name = "changed"

        other = Address.parse(fields(slug=""), base=BASE)
        self.assertNotEqual(other.id, item.id)
        self.assertNotEqual(other.key, item.key)
        self.assertNotEqual(other.slug, item.slug)

    def test_edit_preserves_identity_key_scope_and_pause(self):
        original = Address.parse(fields(), base=BASE)
        existing = replace(original, scope="approved-scope", paused=True)
        edited = Address.parse(
            fields(
                name="  Renamed address  ",
                slug=" \t ",
                workspaces=["ws-other"],
                mode="auto",
                remember=True,
                policy="auto",
            ),
            base="https://another.ts.net",
            existing=existing,
        )

        self.assertEqual(edited.id, original.id)
        self.assertEqual(edited.key, original.key)
        self.assertEqual(edited.slug, original.slug)
        self.assertEqual(edited.scope, "approved-scope")
        self.assertIs(edited.paused, True)
        self.assertEqual(edited.name, "Renamed address")
        self.assertEqual(edited.workspaces, ("ws-other",))
        self.assertEqual(edited.mode, "auto")
        self.assertIs(edited.remember, True)
        self.assertEqual(edited.policy, "auto")
        self.assertEqual(edited.base, "https://another.ts.net")
        moved = Address.parse(fields(slug="new-path"), base=BASE, existing=existing)
        self.assertEqual(moved.slug, "new-path")
        self.assertEqual((moved.id, moved.key, moved.scope, moved.paused),
                         (original.id, original.key, "approved-scope", True))
        with self.assertRaises(UserError):
            Address.parse(fields(key="A" * 43), base=BASE, existing=existing)

    def test_parse_validates_name_and_scalar_enums(self):
        for name in ("", "   ", "x" * 65, "bad\nname", 1, None):
            with self.subTest(name=name), self.assertRaises(UserError):
                Address.parse(fields(name=name), base=BASE)
        for remember in (0, 1, "false", None):
            with self.subTest(remember=remember), self.assertRaises(UserError):
                Address.parse(fields(remember=remember), base=BASE)
        for mode in ("", "ASK", "full-access", None):
            with self.subTest(mode=mode), self.assertRaises(UserError):
                Address.parse(fields(mode=mode), base=BASE)
        for policy in ("", "MANUAL", "forward", None):
            with self.subTest(policy=policy), self.assertRaises(UserError):
                Address.parse(fields(policy=policy), base=BASE)

        for key in ("id", "scope", "paused", "base", "unknown"):
            with self.subTest(extra=key), self.assertRaises(UserError):
                Address.parse(fields(**{key: "unexpected"}), base=BASE)
        for key in ("name", "slug", "workspaces", "services", "skills", "mode", "remember", "policy"):
            value = fields()
            value.pop(key)
            with self.subTest(missing=key), self.assertRaises(UserError):
                Address.parse(value, base=BASE)

    def test_slug_and_base_validation(self):
        for slug in ("a", "a0-", "a" + "0" * 31):
            with self.subTest(valid_slug=slug):
                self.assertEqual(Address.parse(fields(slug=slug), base=BASE).slug, slug)
        invalid_slugs = (
            "1abc", "Abc", "a_b", "a/b", "a" * 33,
            "session", "mcp", "oauth", "api", "static", "vision-probe",
        )
        for slug in invalid_slugs:
            with self.subTest(invalid_slug=slug), self.assertRaises(UserError):
                Address.parse(fields(slug=slug), base=BASE)

        for base in (
            None, 1, "http://gateway.example.ts.net", "https://gateway.example.ts.net/",
            "https://gateway.example.ts.net/path", "https://user@gateway.example.ts.net",
            "https://gateway.example.ts.net:0", "https://gateway.example.ts.net:65536",
            "https://bad_host.example", "https://gateway..example",
        ):
            with self.subTest(base=base), self.assertRaises(UserError):
                Address.parse(fields(), base=base)

    def test_resources_are_ordered_deduplicated_and_bounded(self):
        item = Address.parse(
            fields(
                workspaces=["ws-b", "ws-a", "ws-b"],
                services=["svc-z", "svc-z", "svc_a"],
                skills=["skill-b", "skill-a", "skill-b"],
                mode="auto",
            ),
            base=BASE,
        )
        self.assertEqual(item.workspaces, ("ws-b", "ws-a"))
        self.assertEqual(item.services, ("svc-z", "svc_a"))
        self.assertEqual(item.skills, ("skill-b", "skill-a"))

        for kind, valid in (("workspaces", "ws"), ("services", "svc"), ("skills", "skill")):
            for value in (None, valid, (valid,), [1], [""], [valid] * 65):
                with self.subTest(kind=kind, value=value), self.assertRaises(UserError):
                    Address.parse(fields(**{kind: value}), base=BASE)
        for kind in ("workspaces", "services"):
            for value in ("-bad", "bad id"):
                with self.subTest(kind=kind, invalid_id=value), self.assertRaises(UserError):
                    Address.parse(fields(**{kind: [value]}), base=BASE)
        for skill in ("Bad", "bad_skill", "x" * 65, "-ok"):
            with self.subTest(skill=skill):
                if skill == "-ok":
                    self.assertEqual(
                        Address.parse(fields(skills=[skill]), base=BASE).skills,
                        (skill,),
                    )
                else:
                    with self.assertRaises(UserError):
                        Address.parse(fields(skills=[skill]), base=BASE)
        with self.assertRaises(UserError):
            Address.parse(fields(workspaces=[], services=[], skills=[]), base=BASE)
        for mode in ("auto", "full"):
            with self.subTest(mode_without_workspace=mode), self.assertRaises(UserError):
                Address.parse(fields(workspaces=[], services=["svc"], mode=mode), base=BASE)
        for resources in ({"services": ["svc"]}, {"skills": ["skill-name"]}):
            with self.subTest(pure_resource=resources):
                item = Address.parse(fields(workspaces=[], **resources), base=BASE)
                self.assertEqual(item.mode, "ask")

    def test_custom_key_format_diversity_and_repetition(self):
        custom = "K9vQ2xR7mT4pL8sN1cF6hJ3bG5yW0zXqV7uD2aM9-_4"
        self.assertEqual(len(custom), 43)
        item = Address.parse(fields(key=custom), base=BASE)
        self.assertEqual(item.key, custom)

        weak = (
            None, "", "abc", "A" * 43, "A" * 42 + "B", "Ab" * 21 + "A",
            "0123456789" * 4 + "abc", "A" * 20 + custom[:23], "!" * 43,
        )
        for key in weak:
            with self.subTest(key=key), self.assertRaises(UserError):
                Address.parse(fields(key=key), base=BASE)

    def test_dpapi_round_trip_and_safe_failures(self):
        item = replace(
            Address.parse(fields(mode="full", remember=True, policy="auto"), base=BASE),
            scope="approved-scope",
            paused=True,
        )
        cipher = item.seal()
        self.assertIs(type(cipher), str)
        self.assertNotIn(item.key, cipher)
        self.assertEqual(Address.read(cipher), item)

        invalid = (
            None, 1, "", "not base64", "AAAA",
            base64.b64encode(b"not a DPAPI blob").decode("ascii"),
        )
        for value in invalid:
            with self.subTest(cipher=value), self.assertRaises(UserError) as caught:
                Address.read(value)
            self.assertNotIn(item.key, str(caught.exception))
        with patch("win32crypt.CryptProtectData", side_effect=OSError("synthetic encryption failure")):
            with self.assertRaises(UserError) as caught:
                item.seal()
            self.assertNotIn(item.key, str(caught.exception))

    def test_read_revalidates_plaintext_and_seal_rejects_invalid_records(self):
        original = Address.parse(fields(), base=BASE)
        valid = asdict(original)
        invalid_records = []
        for key, value in (
            ("id", "bad"), ("name", " "), ("slug", "Bad"), ("key", "A" * 43),
            ("workspaces", []), ("services", ["bad id"]), ("skills", ["Bad"]),
            ("mode", "FULL"), ("remember", 1), ("policy", "forward"),
            ("base", "http://gateway.example.ts.net"), ("scope", None), ("paused", 0),
        ):
            data = dict(valid)
            data[key] = value
            invalid_records.append((key, data))
        duplicate_resources = dict(valid)
        duplicate_resources["workspaces"] = ["ws-main", "ws-main"]
        invalid_records.append(("duplicate-resources", duplicate_resources))
        no_workspace_auto = dict(valid)
        no_workspace_auto.update(workspaces=[], services=["svc"], mode="auto")
        invalid_records.append(("no-workspace-auto", no_workspace_auto))
        extra = {**valid, "unexpected": True}
        invalid_records.append(("extra", extra))
        missing = dict(valid)
        missing.pop("policy")
        invalid_records.append(("missing", missing))

        cipher = base64.b64encode(b"synthetic cipher").decode("ascii")
        for label, data in invalid_records:
            plaintext = json.dumps(data).encode("utf-8")
            with self.subTest(invalid=label), patch(
                "win32crypt.CryptUnprotectData", return_value=(None, plaintext)
            ), self.assertRaises(UserError):
                Address.read(cipher)
        duplicate_key = json.dumps(valid)[:-1] + ',"name":"duplicate"}'
        with patch("win32crypt.CryptUnprotectData", return_value=(None, duplicate_key.encode("utf-8"))):
            with self.assertRaises(UserError):
                Address.read(cipher)

        for invalid in (
            replace(original, id="bad"),
            replace(original, key="A" * 43),
            replace(original, workspaces=["ws-main"]),
            replace(original, paused=1),
        ):
            with self.subTest(seal_invalid=invalid), self.assertRaises(UserError):
                invalid.seal()
        with self.assertRaises(UserError):
            Address.parse(fields(), base=BASE, existing=replace(original, paused=1))


if __name__ == "__main__":
    unittest.main()
