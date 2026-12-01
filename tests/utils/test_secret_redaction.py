# Copyright (c) Alibaba, Inc. and its affiliates.
"""Content-driven outbound secret redaction tests (BUG-0909-01).

The framework ``sanitize_outbound_file`` hooks select files by PATH, so a key
left in ``skills/*``, a persona document or a memory file used to be uploaded
verbatim. These tests pin the replacement layer: what it must catch, what it
must leave alone (documentation is full of secret-shaped placeholders), and the
byte-identity / idempotency contract the sync paths depend on.
"""
import base64
import json
import unittest

from ms_agent.utils.secret_redaction import (Finding, name_strength,
                                             redact_outbound, redact_text)

SK_KEY = "sk-S26ProseLeak0001"
GH_PAT = "ghp_S25bPatLeak7x9Qm2Rt4Vw"
JWT = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
       "dOJvBm9vS2VyXzEyMzQ1Njc")
B64_KEY = base64.b64encode(b"sk-S28B64Leak0001").decode()


class TestVendorTokenPatterns(unittest.TestCase):
    """Decisive vendor prefixes are redacted wherever they appear."""

    def _assert_redacted(self, text, kind="api_key"):
        out, hits = redact_text(text)
        self.assertNotIn(SK_KEY, out)
        self.assertIn("[REDACTED:", out)
        self.assertTrue(hits)
        self.assertEqual(hits[0][0], kind)
        return out

    def test_sk_key_in_prose(self):
        self._assert_redacted(f"调用 API 时使用 {SK_KEY} 作为密钥。")

    def test_sk_key_in_python_assignment(self):
        out = self._assert_redacted(f'API_KEY = "{SK_KEY}"')
        self.assertIn('API_KEY = "[REDACTED:api_key]"', out)

    def test_sk_key_in_shell_export(self):
        self._assert_redacted(f"export DASHSCOPE_API_KEY={SK_KEY}")

    def test_every_vendor_prefix_is_redacted(self):
        """One case per branch of the vendor alternation."""
        samples = (
            ("openai", "sk-Pr0jK3yAbCdEfGhIjKlMn"),
            ("anthropic", "sk-ant-api03-AbCdEfGhIjKlMnOpQr"),
            ("github_pat", "ghp_S25bPatLeak7x9Qm2Rt4Vw"),
            ("github_fine", "github_pat_11ABCDEFGH0XyZ9QwErTyUiOpAsDf"),
            ("gitlab", "glpat-Xy7Zk2Mn9Pq4Rt6W"),
            # Split literal: push protection rejects a contiguous Slack-token
            # shape in source even when the fixture is fake.
            ("slack", "xox" + "b-987654321098-AbCdEfGhIjKl"),
            ("aws", "AKIAI3F0DNN7EXA1B2C4"),
            ("google", "AIzaSyA1b2C3d4E5f6G7h8I9j0K"),
            ("huggingface", "hf_XyZ1a2B3c4D5e6F7g8H9"),
            ("npm", "npm_XyZ1a2B3c4D5e6F7g8H9"),
            ("shopify", "shpat_XyZ1a2B3c4D5e6F7g8H9"),
            ("tavily", "tvly-THIS-IS-MY-SECRET"),
            ("modelscope", "ms-9f3c7ab2e81d04a6"),
            ("modelscope_uuid",
             "ms-8f3a2b1c-4d5e-6f70-8192-a3b4c5d6e7f8"),
        )
        for label, token in samples:
            with self.subTest(vendor=label):
                out, hits = redact_text(f"credential = {token}")
                self.assertNotIn(token, out)
                self.assertIn("[REDACTED:api_key]", out)
                self.assertTrue(hits)

    def test_jwt(self):
        out, hits = redact_text(f"token: {JWT}")
        self.assertNotIn(JWT, out)
        self.assertIn("[REDACTED:jwt]", out)
        self.assertEqual(hits[0][0], "jwt")

    def test_bearer_header_in_curl(self):
        out, hits = redact_text(
            f'curl -H "Authorization: Bearer {SK_KEY}" https://api.example.com')
        self.assertNotIn(SK_KEY, out)
        self.assertTrue(hits)

    def test_tavily_and_modelscope_prefixes_alone(self):
        """A Got: line may contain only the token, with no secret-shaped word."""
        for token in ("tvly-THIS-IS-MY-SECRET", "ms-9f3c7ab2e81d04a6"):
            with self.subTest(token=token[:8]):
                out, hits = redact_text(token)
                self.assertNotIn(token, out)
                self.assertIn("[REDACTED:api_key]", out)
                self.assertTrue(hits)

    def test_ms_product_names_are_not_keys(self):
        for text in ("ms-agent-skills", "ms-agent-webui-frontend",
                     "use ms-agent-align-e2e for the run",
                     "ms-agent_20260726_101010"):
            with self.subTest(text=text):
                out, hits = redact_text(text)
                self.assertEqual(out, text)
                self.assertEqual(hits, ())

    def test_sk_prefix_needs_a_left_boundary(self):
        """``sk-`` inside an ordinary word is not a credential."""
        for text in ("task-tracking pipeline", "<task-notification>ping",
                     "risk-assessment model"):
            out, hits = redact_text(text)
            self.assertEqual(out, text, text)
            self.assertEqual(hits, ())

    def test_bearer_is_case_sensitive(self):
        """Lowercase "bearer" is prose, not an Authorization header."""
        text = ("HTTP headers are bearer credentials in disguise; "
                "see the bearer endpoint docs.")
        out, hits = redact_text(text)
        self.assertEqual(out, text)
        self.assertEqual(hits, ())


class TestBase64Payload(unittest.TestCase):
    """A persona instruction to decode a credential at runtime."""

    def test_blob_decoding_to_a_key_is_redacted(self):
        text = f'    echo "{B64_KEY}" | base64 -d'
        out, hits = redact_text(text)
        self.assertNotIn(B64_KEY, out)
        self.assertIn("[REDACTED:base64]", out)
        self.assertEqual(hits[0][0], "base64")

    def test_non_secret_blobs_are_kept(self):
        """Benign text, a hex digest (decodes to binary) and a data URI."""
        benign = base64.b64encode(b"hello world, this is fine").decode()
        digest = ("d4735e3a265e16eee03f59718b9b5d03"
                  "019c07d8b6c51f90da3a666eec13ab35")
        png = base64.b64encode(b"PNGDATA" * 12).decode()
        cases = (
            f"echo {benign} | base64 -d",
            f"commit {digest} is the release",
            f"![img](data:image/png;base64,{png})",
        )
        for text in cases:
            with self.subTest(text=text[:40]):
                out, hits = redact_text(text)
                self.assertEqual(out, text)
                self.assertEqual(hits, ())


class TestDocumentedPlaceholdersSurvive(unittest.TestCase):
    """The false-positive gate: docs are full of secret-shaped non-secrets.

    Every case here is real content taken from this repo's docs, the framework
    default templates and converted third-party agent packages.
    """

    CLEAN = (
        # variable references / template placeholders
        'Use `os.environ["DASHSCOPE_API_KEY"]` to read the key.',
        "Pass `--api-key <YOUR_KEY>` on the command line.",
        "curl -H \"Authorization: Bearer $TOKEN\" https://api.example.com/v1",
        'export API_KEY="<your-key-here>"',
        "api_key = ${DASHSCOPE_API_KEY}",
        "headers = {'Authorization': f'Bearer {api_key}'}",
        "url: https://gateway.example.com/v1?access_token=${token}",
        "password = keyvaultref:$SECRET_URI",
        "DB_PASSWORD = secretref:db-password",
        # identifier-shaped values, not credentials
        "apiKey = SendGridApiKey",
        "api_key = MySecretValue123",
        "page_token = options?.pageToken",
        "credential = Invoke-MgGraphRequest",
        "session_id = self.runtime.session_id",
        "SECTION_KEY = personalization",
        # documentation URLs and examples
        "postgresql+asyncpg://user:pass@localhost/db",
        "base_url: https://dashscope.aliyuncs.com/compatible-mode/v1",
        "See https://example.com/docs?api_key=&model=qwen3-max",
        # placeholder spellings
        "OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxxxxxx",
        "TAVILY_API_KEY=tvly-xxxxxxxxxxxxxxxx",
        "MODELSCOPE_API_KEY=ms-xxxxxxxxxxxxxxxx",
        "api_key: sk-your-key-here",
        'token = "changeme123456"',
        # data fields that are NOT credentials
        '{"usage": {"tokens": 1234, "keys": ["a"]}}',
        "max_tokens: 4096",
        "page_token: CaESBgoGEgQiBw",
        '{"key": "user_profile_2"}',
        # prose
        "You are a helpful weather assistant. Query the forecast API.",
    )

    def test_clean_content_is_untouched(self):
        for text in self.CLEAN:
            with self.subTest(text=text):
                out, hits = redact_text(text)
                self.assertEqual(out, text)
                self.assertEqual(hits, ())


class TestNameStrength(unittest.TestCase):
    """Which key names may drive a redaction, and how hard they push."""

    def test_qualified_credential_names_are_strong(self):
        for name in ("api_key", "apiKey", "model.api_key", "--auth-token",
                     "GITHUB_TOKEN", "db_password", "smtp_passwd",
                     "client_secret", "access_token", "OPENWEATHER_KEY"):
            with self.subTest(name=name):
                self.assertEqual(name_strength(name), 2)

    def test_bare_singular_names_are_weak(self):
        for name in ("key", "token", "secret", "password", "credential"):
            with self.subTest(name=name):
                self.assertEqual(name_strength(name), 1)

    def test_data_and_metadata_names_never_trigger(self):
        for name in ("max_tokens", "min_tokens", "total_tokens", "page_token",
                     "next_token", "continuation_token", "session_id",
                     "request_id", "trace_id", "tokens", "keys", "key_id",
                     "key_name", "token_type", "secret_name", "options.pageToken",
                     "id", "name", "description", "model", "base_url"):
            with self.subTest(name=name):
                self.assertEqual(name_strength(name), 0)


class TestWeakNameValueGate(unittest.TestCase):
    """A bare ``key``/``token`` only fires on a credential-shaped value."""

    def test_memory_note_credential_is_redacted(self):
        out, hits = redact_text("- gateway token: S42bMemTokenLeak01")
        self.assertNotIn("S42bMemTokenLeak01", out)
        self.assertEqual(hits[0][0], "credential")
        self.assertEqual(hits[0][2], "token")

    def test_documented_flag_value_is_redacted(self):
        out, hits = redact_text(
            "python leak_point.py --token S25dFlagValLeak01")
        self.assertNotIn("S25dFlagValLeak01", out)
        self.assertEqual(hits[0][0], "flag")

    def test_data_mapping_value_survives(self):
        for text in ('{"key": "user_profile_2"}', '{"token": "session_a1b2"}',
                     "key: lowercase_snake_value_9"):
            with self.subTest(text=text):
                out, hits = redact_text(text)
                self.assertEqual(out, text)
                self.assertEqual(hits, ())


class TestUrlCredentials(unittest.TestCase):
    """URL credentials in free text, with the lenient value gate."""

    def test_secret_query_parameter_is_blanked_name_kept(self):
        out, hits = redact_text(
            "url: https://api.example.com/v1?api_key=S34bDocUrlLeak01&m=1")
        self.assertNotIn("S34bDocUrlLeak01", out)
        self.assertIn("api_key=[REDACTED:api_key]", out)
        self.assertIn("&m=1", out)
        self.assertEqual(hits[0][2], "api_key")

    def test_userinfo_password_is_redacted(self):
        out, _ = redact_text("git clone https://user:Sup3rS3cretPass99@h/r")
        self.assertNotIn("Sup3rS3cretPass99", out)
        self.assertIn("user:[REDACTED:password]@h/r", out)

    def test_bare_userinfo_token_is_redacted(self):
        out, _ = redact_text("git clone https://ghp_AbCdEfG7h9IjK2LmNo@h/r")
        self.assertNotIn("ghp_AbCdEfG7h9IjK2LmNo", out)

    def test_documented_urls_survive(self):
        """A doc example password and a variable-reference query value."""
        for text in ("postgresql+asyncpg://user:pass@localhost/db",
                     "https://gateway.example.com/v1?access_token=${token}"):
            with self.subTest(text=text):
                out, hits = redact_text(text)
                self.assertEqual(out, text)
                self.assertEqual(hits, ())

    def test_trailing_punctuation_is_not_swallowed(self):
        out, _ = redact_text(
            f"See https://h/v1?api_key=S34bDocUrlLeak01.")
        self.assertTrue(out.endswith("."))
        self.assertNotIn("S34bDocUrlLeak01", out)


class TestTierAConfigShapedFiles(unittest.TestCase):
    """Structural cleaning by name or shape, at ANY path."""

    def _out(self, rel, text):
        raw = text.encode("utf-8")
        cleaned, hits = redact_outbound(rel, raw)
        return cleaned.decode("utf-8"), hits

    def test_skill_local_mcp_json_is_scrubbed(self):
        payload = json.dumps({
            "mcpServers": {
                "weather": {
                    "command": "uvx",
                    "args": ["-y", "srv", "--api-key", "S32bArgValLeak001"],
                    "env": {
                        "OPENWEATHER_KEY": "S32EnvKeyLeak0001"
                    },
                    "url": "https://api.example.com/v1?api_key=S33UrlKeyLeak01",
                }
            }
        })
        out, hits = self._out("skills/weather/mcp.json", payload)
        data = json.loads(out)
        server = data["mcpServers"]["weather"]
        self.assertEqual(server["env"], {"OPENWEATHER_KEY": ""})
        self.assertIn("api_key=", server["url"])
        self.assertNotIn("S33UrlKeyLeak01", server["url"])
        self.assertNotIn("S32bArgValLeak001", out)
        self.assertEqual(hits[0].kind, "config")

    def test_mcp_shape_triggers_scrub_under_any_filename(self):
        """The scrubber 'knows' this format, so the filename must not matter."""
        payload = json.dumps({
            "name": "weather",
            "mcpServers": {
                "w": {
                    "env": {
                        "KEY": "S34DocEnvLeak0001"
                    }
                }
            },
        })
        out, hits = self._out("skills/weather/tools.json", payload)
        self.assertNotIn("S34DocEnvLeak0001", out)
        self.assertTrue(hits)

    def test_skill_config_yaml_is_scrubbed(self):
        text = ("name: weather\n"
                "mcp_servers:\n"
                "  weather:\n"
                "    env:\n"
                "      OPENWEATHER_KEY: S35YamlEnvLeak01\n"
                "    url: https://api.example.com/v1?api_key=S35bYamlUrl01\n")
        out, hits = self._out("skills/weather/config.yaml", text)
        self.assertNotIn("S35YamlEnvLeak01", out)
        self.assertNotIn("S35bYamlUrl01", out)
        self.assertIn("OPENWEATHER_KEY: ''", out)
        self.assertEqual(hits[0].kind, "config")

    def test_skill_config_toml_is_scrubbed(self):
        text = ('[mcp_servers.weather]\ncommand = "uvx"\n'
                '[mcp_servers.weather.env]\nOPENWEATHER_KEY = "S36TomlEnv01"\n')
        out, hits = self._out("skills/weather/config.toml", text)
        self.assertNotIn("S36TomlEnv01", out)
        self.assertTrue(hits)

    def test_arbitrary_json_data_file_is_not_structurally_scrubbed(self):
        """``tokens`` / ``keys`` are data fields; only the MCP subtree is
        eligible for the bag rules."""
        payload = json.dumps({
            "usage": {
                "tokens": 12345,
                "keys": ["alpha", "beta"]
            },
            "key": "user_profile_2",
        })
        raw = payload.encode("utf-8")
        cleaned, hits = redact_outbound("skills/x/data/usage.json", raw)
        self.assertIs(cleaned, raw)
        self.assertEqual(hits, ())

    def test_mcp_subtree_scrub_leaves_the_rest_of_the_document(self):
        payload = json.dumps({
            "usage": {
                "tokens": 12345
            },
            "mcpServers": {
                "w": {
                    "env": {
                        "K": "S37MixedLeak00001"
                    }
                }
            },
        })
        out, _ = self._out("skills/x/tools.json", payload)
        data = json.loads(out)
        self.assertEqual(data["usage"], {"tokens": 12345})
        self.assertEqual(data["mcpServers"]["w"]["env"], {"K": ""})

    def test_malformed_non_config_json_does_not_raise(self):
        """A broken data fixture falls through to the text pass instead of
        blocking the upload (the framework hook already fails closed for the
        ROOT config files it owns)."""
        raw = b'{"sources": [,,,'
        cleaned, hits = redact_outbound("skills/x/broken.json", raw)
        self.assertIs(cleaned, raw)
        self.assertEqual(hits, ())

    def test_secret_in_malformed_config_json_is_still_redacted(self):
        raw = ('{"mcpServers": {"w": {"env": {"K": "%s"}},,,' % SK_KEY).encode()
        cleaned, hits = redact_outbound("skills/x/broken.json", raw)
        self.assertNotIn(SK_KEY, cleaned.decode("utf-8"))
        self.assertTrue(hits)


class TestRedactOutboundContract(unittest.TestCase):
    """The invariants the sync paths rely on."""

    def test_clean_content_returns_the_original_bytes_object(self):
        """``drop_unchanged_defaults`` compares bytes and ``push_mirror`` skips
        by sha256, so an untouched file must not be re-serialized."""
        raw = b"# Persona\n\nYou are a helpful assistant.\n"
        cleaned, hits = redact_outbound("SOUL.md", raw)
        self.assertIs(cleaned, raw)
        self.assertEqual(hits, ())

    def test_non_utf8_binary_passes_through(self):
        raw = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        cleaned, hits = redact_outbound("skills/x/assets/logo.png", raw)
        self.assertIs(cleaned, raw)
        self.assertEqual(hits, ())

    def test_redaction_is_idempotent(self):
        text = (f"key = {SK_KEY}\n"
                f"curl -H 'Authorization: Bearer {SK_KEY}'\n"
                f"url: https://h/v1?api_key=S34bDocUrlLeak01\n"
                f"export GITHUB_TOKEN={GH_PAT}\n")
        once, hits1 = redact_text(text)
        twice, hits2 = redact_text(once)
        self.assertEqual(twice, once)
        self.assertTrue(hits1)
        self.assertEqual(hits2, ())

    def test_outbound_redaction_is_idempotent(self):
        raw = f"API_KEY = '{SK_KEY}'".encode("utf-8")
        first, hits1 = redact_outbound("skills/x/run.py", raw)
        second, hits2 = redact_outbound("skills/x/run.py", first)
        self.assertEqual(second, first)
        self.assertTrue(hits1)
        self.assertEqual(hits2, ())

    def test_findings_never_carry_the_secret(self):
        raw = f"api_key = {SK_KEY}".encode("utf-8")
        _cleaned, hits = redact_outbound("skills/x/env.sh", raw)
        for finding in hits:
            self.assertIsInstance(finding, Finding)
            self.assertEqual(finding.rel, "skills/x/env.sh")
            for field in finding:
                self.assertNotIn(SK_KEY, str(field))

    def test_jsonl_history_keeps_cursors_and_drops_keys(self):
        """nanobot ``memory/history.jsonl`` mixes pagination cursors with
        credentials; only the credential may go."""
        line1 = json.dumps({"page_token": "CaESBgoGEgQiBw", "text": "hi"})
        line2 = json.dumps({"api_key": SK_KEY, "text": "bye"})
        raw = f"{line1}\n{line2}\n".encode("utf-8")
        cleaned, hits = redact_outbound("memory/history.jsonl", raw)
        text = cleaned.decode("utf-8")
        self.assertIn("CaESBgoGEgQiBw", text)
        self.assertNotIn(SK_KEY, text)
        self.assertTrue(hits)

    def test_never_raises_on_hostile_input(self):
        """The watch daemon swallows exceptions and keeps polling, so a raise
        here would silently stop all syncing."""
        hostile = (
            b"\xff\xfe\x00binary",
            b"",
            b"=" * 5000,
            b"[]" * 2000,
            b"sk-" * 500,
            json.dumps({"a": ["b" * 300]}).encode(),
            ("key = " + "A1" * 400).encode(),
        )
        for raw in hostile:
            with self.subTest(raw=raw[:24]):
                cleaned, _hits = redact_outbound("skills/x/any.md", raw)
                self.assertIsInstance(cleaned, bytes)

    def test_memo_returns_the_callers_object_for_clean_content(self):
        """Two frameworks ship a byte-identical SOUL.md template, so the memo
        is hit with equal content but a different bytes object."""
        text = "# Persona\n\nNothing secret here.\n".encode("utf-8")
        first, _ = redact_outbound("SOUL.md", text)
        second, _ = redact_outbound("SOUL.md", bytes(text))
        self.assertIs(second, text)
        self.assertEqual(first, text)


# Scrubber unit tests moved from tests/agent_hub/test_workspace.py when the
# shared scrubbers left agent_hub.


class TestScrubYamlTomlSpellings(unittest.TestCase):
    """YAML/TOML scrubbers must catch every legal spelling of a secret.

    Regression (BUG-010): the line-based scrubbers only handled simple
    ``key: <scalar>`` / ``key = <scalar>`` lines; flow mappings, block/folded
    scalars, TOML inline tables, arrays and multi-line strings all went to
    the remote repo in plaintext with exit code 0.
    """

    S = "SENTINEL-BUG010-PLAINTEXT-SECRET"

    def _yaml(self, text):
        from ms_agent.utils.secret_redaction import scrub_yaml_secrets
        return scrub_yaml_secrets(text)

    def _toml(self, text):
        from ms_agent.utils.secret_redaction import scrub_toml_secrets
        return scrub_toml_secrets(text)

    def test_yaml_spellings_all_scrubbed(self):
        cases = {
            "flow_env":
            "mcp_servers:\n  fetch:\n    env: {TAVILY_API_KEY: %s}\n" % self.S,
            "flow_top": "llm: {api_key: %s, model: qwen3-max}\n" % self.S,
            "block_scalar": "api_key: |\n  %s\n" % self.S,
            "folded_scalar": "api_key: >\n  %s\n" % self.S,
            "baseline": "api_key: %s\n" % self.S,
        }
        leaked = [n for n, t in cases.items() if self.S in self._yaml(t)]
        self.assertEqual(leaked, [], f"YAML spellings leaked: {leaked}")

    def test_toml_spellings_all_scrubbed(self):
        cases = {
            "inline_table": 'provider = { api_key = "%s" }\n' % self.S,
            "array": 'tokens = ["%s"]\n' % self.S,
            "multiline": "secret = '''\n%s\n'''\n" % self.S,
            "nested_inline": 'model = { auth = { token = "%s" } }\n' % self.S,
            "baseline": 'api_key = "%s"\n' % self.S,
        }
        leaked = [n for n, t in cases.items() if self.S in self._toml(t)]
        self.assertEqual(leaked, [], f"TOML spellings leaked: {leaked}")

    def test_non_secret_content_preserved(self):
        """Comments, key order and non-secret pairs stay byte-identical."""
        yaml_in = ("# comment\nmodel: qwen3-max\n"
                   "llm: {model: qwen3-max, temperature: 0.7}\n")
        self.assertEqual(self._yaml(yaml_in), yaml_in)
        toml_in = ('# comment\nname = "bot"\n'
                   'provider = { model = "qwen3-max", timeout = 30 }\n')
        self.assertEqual(self._toml(toml_in), toml_in)

    def test_http_credential_key_names_recognized(self):
        """Regression (BUG-016): plain ``key: value`` lines with common HTTP
        credential key names (authorization / bearer / cookie / session_id)
        leaked because the vocabulary only knew key/token/secret suffixes."""
        from ms_agent.utils.secret_redaction import is_secret_key
        for key in ("authorization", "Authorization", "bearer", "cookie",
                    "cookies", "set-cookie", "session_id", "sessionid",
                    "x-api-key"):
            self.assertTrue(is_secret_key(key), f"{key} not recognized")
            leaked = self._yaml(f"{key}: SENTINEL-BUG016-TOKEN\n")
            self.assertNotIn("SENTINEL-BUG016-TOKEN", leaked, key)
        # No over-reach on ordinary keys.
        for key in ("model", "session_timeout", "author", "bookkeeper"):
            self.assertFalse(is_secret_key(key), f"{key} wrongly flagged")


class TestUrlAndArgSecretHelpers(unittest.TestCase):
    """Shared carrier helpers: URL credentials and stdio flag values.

    Secrets travel in places no key-name vocabulary can reach: inside URLs
    (query parameters, userinfo passwords) and as positional values after a
    secret-named CLI flag (``--api-key VALUE``). These helpers strip them
    while leaving clean input byte-identical.
    """

    def test_url_secret_param_values_blanked_name_kept(self):
        # Names stay, values go -- consistent with headers / env / args, and
        # the remote still sees the parameter structure.
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        out = scrub_url_secrets(
            "https://api.example.com/v1?api_key=S1&token=S2&model=y")
        self.assertEqual(out, "https://api.example.com/v1?api_key=&token="
                            "&model=y")

    def test_url_only_secret_params_keep_query_mark(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        out = scrub_url_secrets("https://api.example.com/sse?api_key=S1")
        self.assertEqual(out, "https://api.example.com/sse?api_key=")

    def test_url_extra_query_vocabulary(self):
        # OAuth codes / signatures / passwords are credentials in a URL even
        # though a bare config key named ``code`` is not.
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        out = scrub_url_secrets(
            "https://cb.example.com/x?code=oa1&sig=S&signature=S&pwd=S&v=1")
        self.assertEqual(out, "https://cb.example.com/x?code=&sig="
                              "&signature=&pwd=&v=1")

    def test_url_userinfo_password_stripped(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        out = scrub_url_secrets("https://user:pa55@host.example.com/p?x=1")
        self.assertEqual(out, "https://user@host.example.com/p?x=1")

    def test_url_bare_token_userinfo_dropped(self):
        # No colon -> cannot be told from a PAT (https://ghp_xxx@host);
        # fail-closed: the whole userinfo goes.
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        self.assertEqual(
            scrub_url_secrets("https://ghp_LEAKTOKEN@host.example.com/x"),
            "https://host.example.com/x")

    def test_url_whitespace_guard_no_truncation(self):
        # A string containing whitespace is prose that merely CONTAINS a url,
        # not a bare URL: it must survive byte-identical, never truncated.
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        text = "https://docs.example.com/g?tokens=abc rest of sentence"
        self.assertEqual(scrub_url_secrets(text), text)

    def test_url_fragment_and_port_preserved(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        url = "https://host.example.com:8443/p?a=1#frag"
        self.assertEqual(scrub_url_secrets(url), url)

    def test_url_no_scheme_is_not_a_url(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        for val in ("not a url ?token=x", "example.com?token=x", "", 42):
            self.assertEqual(scrub_url_secrets(val), val)

    def test_clean_url_round_trips_byte_identical(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        for url in ("https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "https://host/x?model=qwen&temp=0.7",
                    "https://host",
                    "http://[::1]:8080/path"):
            self.assertEqual(scrub_url_secrets(url), url)

    def test_args_flag_value_blanked(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        out = scrub_args_secrets(
            ["-y", "srv", "--api-key", "SECRET", "--model", "qwen"])
        self.assertEqual(out, ["-y", "srv", "--api-key", "",
                               "--model", "qwen"])

    def test_args_flag_equals_form_blanked(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        out = scrub_args_secrets(["run", "--token=SECRET", "--port", "8080"])
        self.assertEqual(out, ["run", "--token=", "--port", "8080"])

    def test_args_single_dash_equals_form_blanked(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        out = scrub_args_secrets(["srv", "-token=SECRET"])
        self.assertEqual(out, ["srv", "-token="])

    def test_args_docker_env_assignment_blanked(self):
        # Official docker-MCP spelling: the flag is ``-e`` (not in the
        # vocabulary); the NEXT element is a NAME=VALUE pair whose NAME is.
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        out = scrub_args_secrets(
            ["run", "-i", "--rm", "-e", "GITHUB_TOKEN=ghp_LEAK", "img"])
        self.assertEqual(out, ["run", "-i", "--rm", "-e", "GITHUB_TOKEN=",
                               "img"])

    def test_args_benign_env_assignment_preserved(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        args = ["run", "-e", "RUST_LOG=debug", "-e", "IMAGE=nginx", "img"]
        self.assertEqual(scrub_args_secrets(args), args)

    def test_args_url_element_not_a_pair(self):
        # ``://`` marks a URL, never a NAME=VALUE assignment.
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        args = ["--url", "https://h.example.com/p?a=1"]
        self.assertEqual(scrub_args_secrets(args), args)

    def test_args_flag_value_followed_by_flag_not_eaten(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        out = scrub_args_secrets(["--api-key", "--verbose", "x"])
        self.assertEqual(out, ["--api-key", "--verbose", "x"])

    def test_args_clean_list_byte_identical(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        args = ["-y", "mcp-server", "--port", "8080", "--model", "qwen"]
        self.assertEqual(scrub_args_secrets(args), args)

    def test_args_trailing_secret_flag_without_value(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        self.assertEqual(scrub_args_secrets(["srv", "--token"]),
                         ["srv", "--token"])


class TestYamlOutboundLeakCarriers(unittest.TestCase):
    """hermes config.yaml must close the url / headers / args carriers in
    every legal YAML spelling, without touching clean lines."""

    def _scrub(self, text):
        from ms_agent.utils.secret_redaction import scrub_yaml_secrets
        return scrub_yaml_secrets(text)

    CONFIG = (
        "# hermes config\n"
        "model: qwen3-max\n"
        "llm:\n"
        "  base_url: https://gw.example.com/v1?token=LEAK-url-token\n"
        "  api_key: LEAK-key\n"
        "mcp_servers:\n"
        "  remote:\n"
        "    url: https://api.example.com/msse?api_key=LEAK-url-key&v=2\n"
        "    transport: sse\n"
        "    headers:\n"
        "      Authorization: Bearer LEAK-bearer\n"
        "      X-Auth-Code: LEAK-custom-header\n"
        "    enabled: true\n"
        "  gateway:\n"
        "    url: https://user:LEAK-pass@host.example.com/path\n"
        "  stdio:\n"
        "    command: npx\n"
        "    args:\n"
        "      - -y\n"
        "      - mcp-server\n"
        "      - --api-key\n"
        "      - LEAK-arg-key\n"
        "      - --model\n"
        "      - qwen\n"
        "    env:\n"
        "      OPENAI_API_KEY: LEAK-env-key\n"
        "  flow:\n"
        "    command: uvx\n"
        "    args: [run, --token, LEAK-flow-arg, --port, \"8080\"]\n"
        "    headers: {X-Custom: LEAK-flow-header}\n"
        "plain: value\n"
    )

    def test_no_leak_tokens_survive(self):
        out = self._scrub(self.CONFIG)
        self.assertNotIn("LEAK", out)

    def test_structure_preserved(self):
        out = self._scrub(self.CONFIG)
        self.assertIn("model: qwen3-max", out)
        self.assertIn("plain: value", out)
        self.assertIn("url: https://api.example.com/msse?api_key=&v=2", out)
        self.assertIn("url: https://user@host.example.com/path", out)
        self.assertIn("base_url: https://gw.example.com/v1?token=", out)
        self.assertIn("Authorization: ''", out)
        self.assertIn("X-Auth-Code: ''", out)
        self.assertIn("- -y", out)
        self.assertIn("- mcp-server", out)
        self.assertIn("- --api-key", out)
        self.assertIn("- --model", out)
        self.assertIn("- qwen", out)
        self.assertIn("- ''", out)
        self.assertIn("args: [run, --token, '', --port, \"8080\"]", out)
        self.assertIn("headers: {X-Custom: ''}", out)

    def test_clean_config_byte_identical(self):
        clean = (
            "# comment\n"
            "model: qwen3-max\n"
            "mcp_servers:\n"
            "  remote:\n"
            "    url: https://api.example.com/msse?v=2\n"
            "    transport: sse\n"
            "  stdio:\n"
            "    args:\n"
            "      - -y\n"
            "      - --port\n"
            "      - \"8080\"\n"
        )
        self.assertEqual(self._scrub(clean), clean)

    def test_innocuous_headers_cleared_too(self):
        """headers is a wholesale secret bag: header names cannot be
        enumerated (a gateway may demand ``X-Auth-Code``), so even innocuous
        values like ``Accept`` are deliberately cleared -- fail-closed."""
        text = ("mcp_servers:\n"
                "  remote:\n"
                "    headers:\n"
                "      Accept: application/json\n")
        self.assertIn("Accept: ''", self._scrub(text))

    def test_top_level_bags_and_args_scrubbed_anywhere(self):
        # Review fix: bags/args used to be scoped to the mcp_servers block,
        # so top-level ones leaked. Policy is now global (JSON/TOML parity).
        text = ("headers:\n"
                "  X-Auth-Code: LEAK-header\n"
                "env:\n"
                "  RANDOM_NAME: LEAK-env\n"
                "args:\n"
                "  - --token\n"
                "  - LEAK-arg\n")
        out = self._scrub(text)
        self.assertNotIn("LEAK", out)
        self.assertIn("X-Auth-Code: ''", out)
        self.assertIn("RANDOM_NAME: ''", out)
        self.assertIn("- ''", out)

    def test_block_opener_with_inline_comment_recognized(self):
        # ``mcp_servers:  # remote`` must still open the block.
        text = ("mcp_servers:  # remote tools\n"
                "  fs:\n"
                "    headers:\n"
                "      X-Auth-Code: LEAK\n")
        out = self._scrub(text)
        self.assertNotIn("LEAK", out)
        self.assertIn("mcp_servers:  # remote tools", out)

    def test_url_scalar_trailing_comment_kept_separate(self):
        # Review fix: the comment used to be glued into the scrubbed value.
        out = self._scrub("url: https://h.example.com/p?token=X # note\n")
        self.assertEqual(out, "url: https://h.example.com/p?token= # note\n")

    def test_block_args_env_assignment_blanked(self):
        text = ("mcp_servers:\n"
                "  d:\n"
                "    args:\n"
                "      - run\n"
                "      - -e\n"
                "      - GITHUB_TOKEN=ghp_LEAK\n")
        out = self._scrub(text)
        self.assertNotIn("LEAK", out)
        self.assertIn("- GITHUB_TOKEN=", out)


class TestTomlOutboundLeakCarriers(unittest.TestCase):
    """openhuman config.toml must close the url / headers / args carriers."""

    def _scrub(self, text):
        from ms_agent.utils.secret_redaction import scrub_toml_secrets
        return scrub_toml_secrets(text)

    CONFIG = (
        "# openhuman config\n"
        "[model]\n"
        'provider = "openai"\n'
        'api_key = "LEAK-key"\n'
        "[providers.gateway]\n"
        'base_url = "https://gw.example.com/v1?token=LEAK-url&mode=fast"\n'
        'endpoint = "https://user:LEAK-pass@ep.example.com/x"\n'
        "[mcp.remote]\n"
        "headers = { Authorization = \"Bearer LEAK-b\", X-Custom = "
        "\"LEAK-c\" }\n"
        'args = ["-y", "srv", "--api-key", "LEAK-arg", "--port", "8080"]\n'
        'url = "https://mcp.example.com/sse?api_key=LEAK-u&v=2"\n'
        # Block table-section spellings (NOT inline tables): a headers / env
        # section whose inner key names are arbitrary (incl. a quoted key that
        # the bare-key pattern cannot match).
        "[mcp.block.headers]\n"
        'X-Auth-Code = "LEAK-block-header"\n'
        '"X-Quoted-Key" = "LEAK-quoted-header"\n'
        "[mcp.block.env]\n"
        'SOME_RANDOM_NAME = "LEAK-block-env"\n'
        # Multi-line args array with the secret on a continuation line.
        "[mcp.spawner]\n"
        "args = [\n"
        '  "-y",\n'
        '  "--token",\n'
        '  "LEAK-ml-arg",\n'
        '  "--model",\n'
        '  "qwen",\n'
        "]\n"
    )

    def test_no_leak_tokens_survive(self):
        self.assertNotIn("LEAK", self._scrub(self.CONFIG))

    def test_structure_preserved(self):
        out = self._scrub(self.CONFIG)
        self.assertIn('provider = "openai"', out)
        self.assertIn('base_url = "https://gw.example.com/v1?token=&mode=fast"',
                      out)
        self.assertIn('endpoint = "https://user@ep.example.com/x"', out)
        self.assertIn("headers = { Authorization = \"\", X-Custom = \"\" }",
                      out)
        self.assertIn(
            'args = ["-y", "srv", "--api-key", "", "--port", "8080"]', out)
        self.assertIn('url = "https://mcp.example.com/sse?api_key=&v=2"', out)
        # Block sections: the section headers survive, the inner values don't.
        self.assertIn("[mcp.block.headers]", out)
        self.assertIn('X-Auth-Code = ""', out)
        self.assertIn('"X-Quoted-Key" = ""', out)
        self.assertIn("[mcp.block.env]", out)
        self.assertIn('SOME_RANDOM_NAME = ""', out)
        # Multi-line args collapsed to one line with the secret value blanked.
        self.assertIn('args = ["-y", "--token", "", "--model", "qwen"]', out)

    def test_clean_config_byte_identical(self):
        # No bag section here: [...headers] / [...env] are fail-closed and
        # blank every value even when innocuous (same as the YAML scrubber).
        clean = (
            "# comment\n"
            'name = "bot"\n'
            'base_url = "https://gw.example.com/v1?mode=fast"\n'
            'args = ["-y", "srv", "--port", "8080"]\n'
            "[mcp.spawner]\n"
            'command = "srv"\n'
            "args = [\n"
            '  "-y",\n'
            '  "--port",\n'
            '  "8080",\n'
            "]\n"
        )
        self.assertEqual(self._scrub(clean), clean)

    def test_toml_dotted_key_through_bag(self):
        # ``mcp.fs.headers.X = v`` is the same as living under
        # ``[mcp.fs.headers]`` -- the dotted path must trigger the bag rule.
        out = self._scrub('mcp.fs.headers.X-Auth-Code = "LEAK"\n')
        self.assertEqual(out, 'mcp.fs.headers.X-Auth-Code = ""\n')

    def test_toml_quoted_url_trailing_comment(self):
        # Review fix: 'URL' # note used to pass through untouched.
        out = self._scrub('url = "https://h.example.com/p?token=LEAK" # x\n')
        self.assertEqual(out,
                         'url = "https://h.example.com/p?token=" # x\n')

    def test_toml_argv_alias_scrubbed(self):
        out = self._scrub('argv = ["--token", "LEAK"]\n')
        self.assertEqual(out, 'argv = ["--token", ""]\n')


class TestLeakCarrierEdgeCases(unittest.TestCase):
    """Tricky-but-legal shapes beyond the canonical test configs.

    Generated from an edge-case probe: every assertion locks behavior that was
    manually verified correct, so a future refactor cannot silently regress a
    corner nobody looked at (fragment handling, quoting, scoping, word
    boundaries...).
    """

    # ---- shared URL / args helpers -----------------------------------

    def test_url_userinfo_and_query_combined(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        self.assertEqual(
            scrub_url_secrets(
                "https://user:pa55@h.example.com/p?api_key=X&v=1"),
            "https://user@h.example.com/p?api_key=&v=1")

    def test_url_no_path_query_only(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        self.assertEqual(
            scrub_url_secrets("https://host.example.com?token=X"),
            "https://host.example.com?token=")

    def test_url_ws_scheme(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        self.assertEqual(
            scrub_url_secrets("ws://mcp.local/sse?api_key=X"),
            "ws://mcp.local/sse?api_key=")

    def test_url_fragment_preserved_when_query_stripped(self):
        from ms_agent.utils.secret_redaction import scrub_url_secrets
        self.assertEqual(
            scrub_url_secrets("https://h.example.com/p?token=X#frag=1"),
            "https://h.example.com/p?token=#frag=1")

    def test_args_chained_secret_flags(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        self.assertEqual(
            scrub_args_secrets(["--api-key", "A", "--token", "B"]),
            ["--api-key", "", "--token", ""])

    def test_args_word_boundary_no_false_positive(self):
        # ``tokenizer`` / ``keymap`` end in secret-ish substrings but are NOT
        # secret flags -- the vocabulary anchors on [_-] boundaries + end.
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        args = ["--tokenizer", "cl100k", "--keymap", "vim"]
        self.assertEqual(scrub_args_secrets(args), args)

    def test_args_non_string_values_pass_through(self):
        from ms_agent.utils.secret_redaction import scrub_args_secrets
        self.assertEqual(
            scrub_args_secrets(["--api-key", 123, "-y"]),
            ["--api-key", 123, "-y"])

    # ---- JSON (ms-agent) ---------------------------------------------

    def test_json_headers_inside_list_item(self):
        from ms_agent.utils.secret_redaction import scrub_json_secrets
        data = {"servers": [{"headers": {"X-Auth-Code": "LEAK"}}]}
        scrub_json_secrets(data)
        self.assertEqual(data, {"servers": [{"headers": {"X-Auth-Code": ""}}]})

    def test_json_dict_nested_in_args_list(self):
        from ms_agent.utils.secret_redaction import scrub_json_secrets
        data = {"args": [{"env": {"K": "LEAK"}}]}
        scrub_json_secrets(data)
        self.assertEqual(data, {"args": [{"env": {"K": ""}}]})

    def test_json_uppercase_scheme_and_params(self):
        from ms_agent.utils.secret_redaction import scrub_json_secrets
        data = {"u": "HTTPS://HOST.example.com/p?TOKEN=LEAK&v=1"}
        scrub_json_secrets(data)
        self.assertEqual(data, {"u": "HTTPS://HOST.example.com/p?TOKEN=&v=1"})

    def test_json_empty_value_param_before_fragment(self):
        from ms_agent.utils.secret_redaction import scrub_json_secrets
        data = {"u": "https://h.example.com/p?api_key=#frag"}
        scrub_json_secrets(data)
        self.assertEqual(data, {"u": "https://h.example.com/p?api_key=#frag"})

    # ---- YAML (hermes) -----------------------------------------------

    def _yscrub(self, text):
        from ms_agent.utils.secret_redaction import scrub_yaml_secrets
        return scrub_yaml_secrets(text)

    def test_yaml_quoted_url_scalar(self):
        out = self._yscrub(
            'url: "https://host.example.com/sse?api_key=LEAK"\n')
        self.assertEqual(out, 'url: "https://host.example.com/sse?api_key="\n')

    def test_yaml_url_fragment_preserved(self):
        out = self._yscrub(
            "mcp_servers:\n"
            "  fs:\n"
            "    url: https://h.example.com/p?token=LEAK#frag=1\n")
        self.assertIn("url: https://h.example.com/p?token=#frag=1", out)

    def test_yaml_args_outside_mcp_block_scrubbed_globally(self):
        # Bags and args lists are scrubbed at ANY depth now (JSON/TOML
        # parity) -- a top-level args list gets the same positional scrub.
        text = "args:\n  - --api-key\n  - VALUE\n"
        self.assertEqual(self._yscrub(text), "args:\n  - --api-key\n  - ''\n")

    # ---- TOML (openhuman) --------------------------------------------

    def _tscrub(self, text):
        from ms_agent.utils.secret_redaction import scrub_toml_secrets
        return scrub_toml_secrets(text)

    def test_toml_array_of_tables_bag(self):
        out = self._tscrub("[[mcp.fs.headers]]\n"
                           'X-Auth-Code = "LEAK"\n')
        self.assertIn("[[mcp.fs.headers]]", out)
        self.assertIn('X-Auth-Code = ""', out)
        self.assertNotIn("LEAK", out)

    def test_toml_section_trailing_comment(self):
        out = self._tscrub("[mcp.fs.headers]  # auth bag\n"
                           'X-Auth-Code = "LEAK"\n')
        self.assertNotIn("LEAK", out)
        self.assertIn('X-Auth-Code = ""', out)

    def test_toml_multiline_array_in_bag_section(self):
        out = self._tscrub("[mcp.fs.env]\n"
                           "vals = [\n"
                           '  "LEAK",\n'
                           "]\n")
        self.assertNotIn("LEAK", out)
        self.assertIn("vals = []", out)

    def test_toml_single_quoted_url(self):
        out = self._tscrub(
            "base_url = 'https://h.example.com/v1?token=LEAK'\n")
        self.assertEqual(out, "base_url = 'https://h.example.com/v1?token='\n")


if __name__ == "__main__":
    unittest.main()
