import ssl
from pathlib import Path

# Images that ship a source-built Python often miss its OpenSSL defaults, so the
# distribution bundle paths are probed rather than assuming one layout.
_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
    "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt",
)
_DIRS = ("/etc/ssl/certs", "/etc/pki/tls/certs", "/var/lib/ca-certificates")


def _has_authorities(context: ssl.SSLContext) -> bool:
    return context.cert_store_stats()["x509_ca"] > 0


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if _has_authorities(context):
        return context
    for bundle in _BUNDLES:
        path = Path(bundle)
        if path.is_file():
            try:
                context.load_verify_locations(cafile=str(path))
            except ssl.SSLError:
                continue
            if _has_authorities(context):
                return context
    for directory in _DIRS:
        path = Path(directory)
        if path.is_dir():
            try:
                context.load_verify_locations(capath=str(path))
            except ssl.SSLError:
                continue
            if _has_authorities(context):
                return context
    raise RuntimeError("TRUSTED_CA_BUNDLE_MISSING")
