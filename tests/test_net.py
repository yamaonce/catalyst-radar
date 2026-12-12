import unittest
from unittest import mock

from radar import net


class _FakeContext:
    def __init__(self, trusted_after_bundle=False):
        self.trusted_after_bundle = trusted_after_bundle
        self.count = 0
        self.calls = []

    def cert_store_stats(self):
        return {"x509_ca": self.count}

    def load_verify_locations(self, cafile=None, capath=None, cadata=None):
        if capath is not None and not self.trusted_after_bundle:
            return
        self.count = 1
        self.calls.append(("cafile" if cafile else "capath", cafile or capath))


class TlsContextTest(unittest.TestCase):
    def test_keeps_default_store_when_python_finds_it(self):
        context = _FakeContext()
        context.count = 5
        with mock.patch.object(net.ssl, "create_default_context", return_value=context):
            self.assertIs(net.tls_context(), context)
        self.assertEqual(context.calls, [])

    def test_probes_distribution_bundle_when_default_store_is_empty(self):
        for probe in (True, False):
            with self.subTest(cafile_visible=probe):
                context = _FakeContext(trusted_after_bundle=not probe)
                with mock.patch.object(net.ssl, "create_default_context", return_value=context), \
                        mock.patch.object(net.Path, "is_file", return_value=probe), \
                        mock.patch.object(net.Path, "is_dir", return_value=not probe):
                    self.assertIs(net.tls_context(), context)
                self.assertEqual(context.calls[0][0], "cafile" if probe else "capath")
                self.assertIn(context.calls[0][1], net._BUNDLES if probe else net._DIRS)

    def test_fails_instead_of_disabling_verification(self):
        context = _FakeContext()
        with mock.patch.object(net.ssl, "create_default_context", return_value=context), \
                mock.patch.object(net.Path, "is_file", return_value=False), \
                mock.patch.object(net.Path, "is_dir", return_value=False):
            with self.assertRaises(RuntimeError) as caught:
                net.tls_context()
        self.assertEqual(str(caught.exception), "TRUSTED_CA_BUNDLE_MISSING")
        self.assertEqual(context.count, 0)


if __name__ == "__main__":
    unittest.main()
