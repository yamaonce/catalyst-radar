import os
import ssl
from pathlib import Path


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not context.cert_store_stats()["x509_ca"] and not os.environ.get("SSL_CERT_FILE") and not os.environ.get("SSL_CERT_DIR"):
        system_bundle = Path("/etc/ssl/cert.pem")
        if system_bundle.is_file():
            context.load_verify_locations(cafile=str(system_bundle))
    if not context.cert_store_stats()["x509_ca"]:
        raise RuntimeError("TRUSTED_CA_BUNDLE_MISSING")
    return context
