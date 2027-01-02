"""One GitHub token for each repo owner. No test touches the real Keychain: subprocess.run is replaced."""
import contextlib
import io
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.helpers import RAW, RealmCase
from fleet import cli, config, github_writer, secret


class Keychain:
    """A stand-in for the `security` tool: services map to tokens. Records the calls."""

    def __init__(self, tokens):
        self.tokens, self.calls = dict(tokens), []

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        service = cmd[cmd.index("-s") + 1]
        if cmd[1] == "add-generic-password":
            self.tokens[service] = "stored"
            return subprocess.CompletedProcess(cmd, 0)
        token = self.tokens.get(service)
        return subprocess.CompletedProcess(cmd, 0 if token else 44, stdout=(token or "") + "\n", stderr="")


class OwnerCase(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "repos": {**RAW["repos"], "other": RAW["repos"]["demo"]},
                                   "github": {"demo": "Octocat/demo", "other": "acme/thing"}})
        self.addCleanup(mock.patch.stopall)

    def keychain(self, **tokens):
        chain = Keychain({f"fleet-alpha-{name.replace('_', '-')}": value for name, value in tokens.items()})
        mock.patch.object(secret.subprocess, "run", chain.run).start()
        return chain


class WriterTest(OwnerCase):
    def write(self, repo, **tokens):
        """Run one write through `step`; returns (tokens used, what finish_write was told)."""
        self.keychain(**tokens)
        row = {"id": 7, "job": 1, "attempt": 1, "payload": json.dumps({"repo": repo})}
        told, used = {}, []

        def ask(op, **args):
            if op == "claim_write":
                return row
            told.update(args)

        def do(realm, row, token):
            used.append(token)
            return "url"

        self.result = github_writer.step(self.realm, ask, do=do)
        return used, told

    def test_each_owner_gets_its_own_token(self):
        tokens = {"github_octocat": "t-octo", "github_acme": "t-acme", "github": "t-plain"}
        self.assertEqual(self.write("Octocat/demo", **tokens)[0], ["t-octo"])
        self.assertEqual(self.write("acme/thing", **tokens)[0], ["t-acme"])

    def test_case_does_not_matter(self):
        used, told = self.write("OCTOCAT/demo", github_octocat="t-octo")
        self.assertEqual(used, ["t-octo"])
        self.assertTrue(told["ok"])

    def test_the_plain_token_is_the_fallback(self):
        self.assertEqual(self.write("acme/thing", github_octocat="t-octo", github="t-plain")[0], ["t-plain"])

    def test_a_token_is_never_passed_on_to_another_owner(self):
        used, _ = self.write("acme/thing", github_octocat="t-octo")
        self.assertEqual(used, [])

    def test_no_token_fails_the_write_with_the_login_command(self):
        used, told = self.write("Acme/thing")
        self.assertEqual(used, [])
        self.assertFalse(told["ok"])
        self.assertIn("fleet login alpha github --owner acme", told["result"])

    def test_a_token_is_not_in_the_message(self):
        _, told = self.write("acme/thing", github_octocat="t-octo")
        self.assertNotIn("t-octo", told["result"])

    def test_the_token_is_read_for_each_write(self):
        chain = self.keychain()
        row = {"id": 1, "payload": json.dumps({"repo": "acme/x"})}
        asks = iter([row, None, row, None])
        used = []

        def ask(op, **args):
            return next(asks) if op == "claim_write" else None

        def do(realm, row, token):
            used.append(token)

        github_writer.step(self.realm, ask, do=do)
        chain.tokens["fleet-alpha-github-acme"] = "new"  # a login made while the writer runs
        github_writer.step(self.realm, ask, do=do)
        github_writer.step(self.realm, ask, do=do)
        self.assertEqual(used, ["new"])

    def test_a_refusal_on_the_plain_token_names_the_owner_login(self):
        self.keychain(github="t-plain")
        row = {"id": 7, "payload": json.dumps({"repo": "acme/thing"})}
        told = {}

        def ask(op, **args):
            if op == "claim_write":
                return row
            told.update(args)

        for code in (403, 404):
            def do(realm, row, token, code=code):
                raise OSError(f"GitHub said {code}: no")
            github_writer.step(self.realm, ask, do=do)
            self.assertIn("fleet login alpha github --owner acme", told["result"])
            self.assertNotIn("t-plain", told["result"])

    def test_a_refusal_on_an_owner_token_adds_nothing(self):
        self.keychain(github_acme="t-acme")
        told = {}

        def ask(op, **args):
            if op == "claim_write":
                return {"id": 7, "payload": json.dumps({"repo": "acme/thing"})}
            told.update(args)

        def do(realm, row, token):
            raise OSError("GitHub said 403: no")
        github_writer.step(self.realm, ask, do=do)
        self.assertNotIn("login", told["result"])

    def test_a_given_token_is_used_as_it_is(self):
        chain = self.keychain(github_acme="t-acme")
        used = []
        asks = iter([{"id": 1, "payload": json.dumps({"repo": "acme/x"})}])
        github_writer.step(self.realm, lambda op, **a: next(asks, None) if op == "claim_write" else None, "given",
                           lambda realm, row, token: used.append(token))
        self.assertEqual(used, ["given"])
        self.assertEqual(chain.calls, [])

    def test_the_loop_goes_on_after_a_write_without_a_token(self):
        self.keychain()
        rows = [{"id": 1, "payload": json.dumps({"repo": "acme/x"})}, None]
        finished = []

        def call(path, op, **args):
            if op == "claim_write":
                if rows:
                    return rows.pop(0)
                raise OSError("broker gone")
            finished.append(args)

        with mock.patch.object(github_writer.broker, "call", call), \
                mock.patch.object(github_writer.time, "sleep", lambda s: None):
            github_writer.loop(self.realm)
        self.assertEqual([f["ok"] for f in finished], [False])


class LoginTest(OwnerCase):
    def login(self, *argv):
        out = io.StringIO()
        with mock.patch.object(cli.config, "load", lambda name: self.realm), contextlib.redirect_stdout(out):
            cli.main(["login", "alpha", *argv])
        return out.getvalue()

    def test_an_owner_token_has_its_own_service_in_lower_case(self):
        chain = self.keychain()
        text = self.login("github", "--owner", "OctoCat")
        self.assertEqual(chain.calls[0][chain.calls[0].index("-s") + 1], "fleet-alpha-github-octocat")
        self.assertIn("resource owner is octocat", text)
        self.assertIn("Contents and Pull requests", text)
        self.assertIn("Metadata", text)

    def test_the_owner_of_a_wildcard_entry_counts(self):
        realm = SimpleNamespace(github={"a": "Acme/*", "b": "octocat/demo"})  # the config cannot hold `owner/*` yet
        self.assertEqual(secret.owners(realm), ["acme", "octocat"])

    def test_login_without_an_owner_is_as_before(self):
        chain = self.keychain()
        text = self.login("github")
        self.assertIn("fleet-alpha-github", chain.calls[0])
        self.assertEqual(text.strip(), secret.HELP["github"])

    def test_owner_goes_only_with_github(self):
        chain = self.keychain()
        for what in ("claude", "slack-bot"):
            with self.assertRaisesRegex(SystemExit, "only with the github login"):
                self.login(what, "--owner", "acme")
        self.assertEqual(chain.calls, [])

    def test_an_owner_no_entry_names_is_refused_and_the_named_ones_listed(self):
        chain = self.keychain()
        with self.assertRaisesRegex(SystemExit, "names: acme, octocat"):
            self.login("github", "--owner", "nobody")
        self.assertEqual(chain.calls, [])


class UpTest(OwnerCase):
    def up(self, **tokens):
        self.keychain(claude="c", **tokens)
        started = []
        windows = SimpleNamespace(all=lambda: {}, adopt=lambda names: None, open=lambda *a: None)
        with mock.patch.object(cli, "plan_windows", lambda *a: []), mock.patch.object(cli, "start_broker"), \
                mock.patch.object(cli, "asked_for", lambda *a: []), \
                mock.patch.object(cli, "background", lambda realm, name: started.append(name)), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.open_all(self.realm, SimpleNamespace(epic=""), windows)
        return started

    def test_an_owner_token_alone_starts_the_writer(self):
        self.assertIn("github-writer", self.up(github_acme="t"))

    def test_the_plain_token_alone_starts_it(self):
        self.assertIn("github-writer", self.up(github="t"))

    def test_no_token_no_writer(self):
        self.assertNotIn("github-writer", self.up())


if __name__ == "__main__":
    unittest.main()
