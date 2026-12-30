"""Offline TLS policy and isolation checks for model clients."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import ssl
import tempfile
import unittest
from unittest.mock import patch

from tests.isolated_runtime import TEST_ROOT, offline_network
import certifi
import httpx
from backend import model_endpoint


class ModelTLSSetupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(offline_network())
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=TEST_ROOT)))
        self.bundle = self.directory / "roots.pem"
        self.enterContext(patch.dict(os.environ, SSL_CERT_FILE=str(self.directory / "missing.pem"),
                                     SSL_CERT_DIR=str(self.directory / "missing")))
        os.environ.pop("SSLKEYLOGFILE", None)

    def test_same_roots_and_verification_as_httpx_without_environment_overrides(self):
        original = ssl.create_default_context(cafile=certifi.where())
        with patch.object(httpx, "HTTPTransport", wraps=httpx.HTTPTransport) as transport, \
                model_endpoint.model_http_client() as first, model_endpoint.model_http_client(probe=True) as probe:
            first.cookies.set("test", "isolated")
            self.assertNotIn("test", probe.cookies)
            self.assertIsNot(first._transport, probe._transport)
            self.assertFalse(first.follow_redirects)
            self.assertFalse(first.trust_env)
        self.assertEqual(transport.call_count, 2)
        contexts = []
        for call in transport.call_args_list:
            self.assertFalse(call.kwargs["trust_env"])
            self.assertEqual(call.kwargs["retries"], 0)
            context = call.kwargs["verify"]
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            for attr in ("protocol", "verify_flags", "minimum_version", "maximum_version", "options"):
                self.assertEqual(getattr(context, attr), getattr(original, attr))
            self.assertEqual(context.cert_store_stats(), original.cert_store_stats())
            self.assertCountEqual(context.get_ca_certs(binary_form=True), original.get_ca_certs(binary_form=True))
            contexts.append(context)
        self.assertIsNot(*contexts)

    def test_concurrent_connections_get_independent_alpn_and_session_state(self):
        def setup(index):
            context = model_endpoint._model_ssl_context()
            if ssl.HAS_ALPN:
                context.set_alpn_protocols(["http/1.1"] if index % 2 else ["http/1.1", "h2"])
            return context

        with ThreadPoolExecutor(max_workers=4) as pool:
            contexts = list(pool.map(setup, range(8)))
        self.assertEqual(len({id(ctx) for ctx in contexts}), len(contexts))
        for context in contexts:
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertGreater(context.cert_store_stats()["x509_ca"], 0)

    def test_fast_path_reloads_even_if_size_and_timestamp_do_not_change(self):
        # Use only public roots already installed with the application.
        pem = Path(certifi.where()).read_bytes()
        first, second = re.findall(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.S)[:2]
        width = max(len(first), len(second)) + 1
        self.bundle.write_bytes(first.ljust(width, b"\n"))
        timestamp = self.bundle.stat().st_mtime_ns
        with patch.object(certifi, "where", return_value=str(self.bundle)), \
                patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as create:
            previous = model_endpoint._model_ssl_context()
            self.bundle.write_bytes(second.ljust(width, b"\n"))
            os.utime(self.bundle, ns=(timestamp, timestamp))
            current = model_endpoint._model_ssl_context()
            self.assertEqual([list(call.kwargs) for call in create.call_args_list], [["cadata"], ["cadata"]])
        self.assertEqual(previous.get_ca_certs(binary_form=True), [ssl.PEM_cert_to_DER_cert(first.decode("ascii"))])
        self.assertEqual(current.get_ca_certs(binary_form=True), [ssl.PEM_cert_to_DER_cert(second.decode("ascii"))])

    def test_missing_empty_and_malformed_bundles_never_fall_back_to_system_trust(self):
        with patch.object(certifi, "where", return_value=str(self.bundle)), \
                patch.object(ssl.SSLContext, "load_default_certs", side_effect=AssertionError("system trust")):
            with self.assertRaises(FileNotFoundError):
                model_endpoint._model_ssl_context()
            for bad in (b"", b"not a bundle", b"-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----"):
                with self.subTest(data=bad), self.assertRaises(ssl.SSLError):
                    self.bundle.write_bytes(bad)
                    model_endpoint._model_ssl_context()

    def test_nonstandard_bundle_retains_original_file_loader(self):
        self.bundle.write_bytes("# 证书\n".encode() + Path(certifi.where()).read_bytes())
        with patch.object(certifi, "where", return_value=str(self.bundle)), \
                patch.object(ssl, "create_default_context", wraps=ssl.create_default_context) as create:
            context = model_endpoint._model_ssl_context()
            create.assert_called_once_with(cafile=str(self.bundle))
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(context.check_hostname)
